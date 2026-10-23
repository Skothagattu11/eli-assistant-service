"""
Zendesk Sunshine Conversations v2 inbound webhook.

Configure in Zendesk dashboard:
  Settings → Sunshine Conversations → Webhooks → Add webhook
  URL:    https://your-domain.com/webhooks/sunshine/inbound
  Events: conversation:message, postback

Webhook verification:
  Sunshine sends x-api-key header matching your SUNSHINE_WEBHOOK_SECRET env var.
  (Set this as the "shared secret" when creating the webhook in the dashboard.)
"""
import hashlib
import hmac
import structlog
import httpx
from fastapi import APIRouter, HTTPException, Request

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import get_activation_by_conversation, save_activation, deactivate_user
from app.crud.sessions import append_exchange
from app.services import ai_consent
from app.services.message_dispatch import dispatch
from app.services.sunshine_client import get_sunshine_client

logger = structlog.get_logger(__name__)
router = APIRouter()


def _deep_link_label(uri: str) -> str:
    """Convert an entropy:// deep link URI to a human-readable button label."""
    # entropy://plan/today → "View Today's Plan"
    # entropy://session/task_123 → "Start Session"
    # entropy://insights/sleep → "Sleep Insights"
    # entropy://rehab/runners_knee/phase/1 → "Rehab Protocol"
    # entropy://catalog/sport/tennis → "Tennis Workouts"
    # entropy://micro-session/mobility/15 → "15-min Mobility Session"
    # entropy://prehab/tennis → "Tennis Prehab"
    path = uri.replace("entropy://", "")
    parts = path.split("/")
    prefix = parts[0] if parts else ""

    labels = {
        "plan": "View Today's Plan",
        "session": "Start Session",
        "shopping": "View Cart",
    }
    if prefix in labels:
        return labels[prefix]
    if prefix == "insights" and len(parts) > 1:
        return f"{parts[1].replace('_', ' ').title()} Insights"
    if prefix == "rehab":
        injury = parts[1].replace("_", " ").title() if len(parts) > 1 else "Rehab"
        return f"{injury} Protocol"
    if prefix == "catalog" and len(parts) > 2:
        return f"{parts[2].replace('_', ' ').title()} Workouts"
    if prefix == "micro-session" and len(parts) > 2:
        return f"{parts[2]}-min {parts[1].replace('_', ' ').title()} Session"
    if prefix == "prehab" and len(parts) > 1:
        return f"{parts[1].replace('_', ' ').title()} Prehab"
    # Fallback: humanize the path
    return path.replace("/", " · ").replace("_", " ").title()


async def _handle_media(user_id: str, media_url: str, media_type: str,
                        conversation_id: str, sunshine, db) -> None:
    """Download media from Sunshine and analyze via Gemini (photo-meal or voice-meal)."""
    from google.genai import types
    from app.services.gemini_client import get_client, make_config, extract_json, FLASH
    from app.api.media_routes import (
        _VOICE_MEAL_PROMPT, _PHOTO_MEAL_PROMPT, _format_nutrition_reply,
    )

    try:
        # Sunshine media URLs require Basic auth (same creds as API)
        from app.services.sunshine_client import _auth_header
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as http:
            r = await http.get(media_url, headers=_auth_header())
            if r.status_code != 200:
                logger.warning("Media download failed", url=media_url, status=r.status_code)
                await sunshine.send_message(conversation_id, "Couldn't download the media. Try sending again.")
                return
            media_bytes = r.content
    except Exception as e:
        logger.warning("Media download exception", url=media_url, error=str(e))
        await sunshine.send_message(conversation_id, "Couldn't download the media. Try sending again.")
        return

    # Pick prompt based on media type
    is_audio = media_type.startswith("audio/")
    prompt = _VOICE_MEAL_PROMPT if is_audio else _PHOTO_MEAL_PROMPT
    label = "voice meal" if is_audio else "photo meal"

    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=4096)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=[
                prompt,
                types.Part.from_bytes(data=media_bytes, mime_type=media_type),
            ],
            config=config,
        )
        parsed = extract_json(response.text)
    except Exception as e:
        logger.warning(f"{label} analysis failed", user_id=user_id, error=str(e))
        await sunshine.send_message(conversation_id, f"Couldn't analyze the {label.split()[0]}. Try describing what you ate instead.")
        return

    if isinstance(parsed, list):
        parsed = {"meal_type": "snack", "items": parsed, "estimated_calories": 0,
                  "protein_g": 0, "carbs_g": 0, "fat_g": 0}

    transcription = parsed.get("transcription") if is_audio else None
    reply_text = _format_nutrition_reply(parsed, transcription=transcription)

    # Save to conversation history and store parsed meal for type confirmation
    user_text = transcription or f"[{label}]"
    try:
        append_exchange(user_id, user_text, reply_text, db)
    except Exception:
        pass
    # Store parsed meal data so meal-type postback can log it
    try:
        from app.crud.sessions import save_session
        save_session(user_id, db=db, last_context={
            "type": "pending_meal",
            "parsed": parsed,
            "raw_text": user_text,
        })
    except Exception:
        pass

    # Strip any entropy:// deep links from reply text (handled as buttons instead)
    import re
    clean_text = re.sub(r'\n*\s*entropy://\S+', '', reply_text).strip()

    # Send analysis with meal type selection buttons
    cal = parsed.get("estimated_calories", 0)
    await sunshine.send_rich(conversation_id, {
        "type": "text",
        "text": clean_text,
        "actions": [
            {"type": "reply", "text": "Breakfast", "payload": "LOG_MEAL_breakfast"},
            {"type": "reply", "text": "Lunch", "payload": "LOG_MEAL_lunch"},
            {"type": "reply", "text": "Dinner", "payload": "LOG_MEAL_dinner"},
            {"type": "reply", "text": "Snack", "payload": "LOG_MEAL_snack"},
            {"type": "reply", "text": "Post Workout", "payload": "LOG_MEAL_post_workout"},
        ],
    })
    logger.info(f"{label} analyzed via iMessage", user_id=user_id, calories=cal)


def _verify_signature(raw_body: bytes, signature_header: str,
                       zd_sig: str = "", zd_ts: str = "") -> bool:
    """
    Supports three Zendesk/Sunshine webhook signature formats:
    1. x-api-key: simple match against secret (old Smooch)
    2. x-smooch-webhooks-signature: "sha256=<hex>" HMAC (Sunshine v2)
    3. x-zendesk-webhook-signature: base64(HMAC-SHA256(timestamp+body)) (Conversations API)
    """
    import base64
    secret = settings.SUNSHINE_WEBHOOK_SECRET
    if not secret:
        return True  # dev only

    if signature_header and signature_header == secret:
        return True

    if signature_header:
        mac = hmac.new(secret.encode(), raw_body, hashlib.sha256)
        expected = "sha256=" + mac.hexdigest()
        if hmac.compare_digest(expected, signature_header):
            return True

    if zd_sig and zd_ts:
        mac2 = hmac.new(secret.encode(), (zd_ts + raw_body.decode("utf-8", errors="replace")).encode(), hashlib.sha256)
        expected2 = base64.b64encode(mac2.digest()).decode()
        if hmac.compare_digest(expected2, zd_sig):
            return True

    return False


@router.post("/webhooks/sunshine/inbound")
async def sunshine_inbound(request: Request):
    raw_body = await request.body()

    # Verify webhook authenticity — support old Smooch headers and new Conversations API header
    sig = (
        request.headers.get("x-api-key")
        or request.headers.get("x-smooch-webhooks-signature")
        or ""
    )
    zd_sig = request.headers.get("x-zendesk-webhook-signature", "")
    zd_ts = request.headers.get("x-zendesk-webhook-signature-timestamp", "")
    if not _verify_signature(raw_body, sig, zd_sig=zd_sig, zd_ts=zd_ts):
        logger.warning("Sunshine webhook signature mismatch")
        raise HTTPException(status_code=401, detail="Invalid signature")

    payload = await request.json()
    events = payload.get("events", [])

    results = []
    db = get_supabase()
    sunshine = get_sunshine_client()

    # Map postback payloads to text commands for dispatch
    _POSTBACK_MAP = {
        "TASK_COMPLETE": "done",
        "TASK_SKIP": "skip",
        "TASK_SWAP": "swap",
        "TASK_WHY": "why",
        "WHATS_NEXT": "what's next?",
        "CHECKIN_LOW": "2",
        "CHECKIN_MID": "5",
        "CHECKIN_GOOD": "8",
        "CHECKIN_GREAT": "10",
        "LOG_MEAL_breakfast": "log breakfast",
        "LOG_MEAL_lunch": "log lunch",
        "LOG_MEAL_dinner": "log dinner",
        "LOG_MEAL_snack": "log snack",
        "LOG_MEAL_post_workout": "log post workout meal",
    }

    for event in events:
        event_type = event.get("type")
        ep = event.get("payload", {})
        conversation_id = ep.get("conversation", {}).get("id", "")

        # ── Extract text from message or postback ───────────────────────
        text = ""
        media_url = ""
        media_type = ""

        if event_type == "conversation:message":
            message = ep.get("message", {})
            author = message.get("author", {})
            # Ignore our own outbound messages
            if author.get("type") == "business":
                continue
            content = message.get("content", {})
            content_type = content.get("type", "text")

            if content_type == "text":
                text = (content.get("text") or "").strip()
            elif content_type in ("image", "file"):
                # User sent a photo — analyze as meal
                media_url = content.get("mediaUrl", "")
                media_type = content.get("mediaType", "image/jpeg")
                text = (content.get("text") or "").strip()  # optional caption
            # Audio messages (voice notes)
            elif content_type == "audio":
                media_url = content.get("mediaUrl", "")
                media_type = content.get("mediaType", "audio/mp4")

        elif event_type == "conversation:postback":
            postback = ep.get("postback", {})
            pb_payload = postback.get("payload", "")
            text = _POSTBACK_MAP.get(pb_payload, pb_payload)

        else:
            continue

        if (not text and not media_url) or not conversation_id:
            continue

        # Look up user from conversation_id stored in imessage_activations
        activation = get_activation_by_conversation(conversation_id, db)
        if not activation:
            # First-time iMessage user — send login link so we can associate
            # their Sunshine conversation with their real Supabase user ID.
            import os
            base_url = os.environ.get("RENDER_EXTERNAL_URL", "https://hos-messaging-service.onrender.com")
            link_url = f"{base_url}/link-imessage?conversation_id={conversation_id}"

            logger.info("New iMessage user, sending auth link", conversation_id=conversation_id)

            await sunshine.send_rich(conversation_id, {
                "type": "text",
                "text": "Welcome to Entropy! To get started, please link your account so I can access your health data and protocols.",
                "actions": [
                    {"type": "link", "text": "Link My Account", "uri": link_url},
                ],
            })
            results.append({"conversation_id": conversation_id, "intent": "auth_link_sent", "replied": True})
            continue

        user_id = activation["user_id"]
        is_test = conversation_id.startswith("SCtest_")

        # Send typing indicator while we process
        if not is_test:
            await sunshine.send_typing(conversation_id)

        # ── Handle meal type confirmation (postback or reply from photo analysis) ─
        _MEAL_TYPE_MAP = {
            "breakfast": "breakfast", "lunch": "lunch", "dinner": "dinner",
            "snack": "snack", "post workout": "post_workout",
            "log breakfast": "breakfast", "log lunch": "lunch",
            "log dinner": "dinner", "log snack": "snack",
            "log post workout meal": "post_workout",
        }
        meal_type = _MEAL_TYPE_MAP.get(text.lower().strip())
        if meal_type:
            from app.crud.sessions import get_session as _get_session
            from app.core.database import get_user_local_date
            import uuid
            from datetime import datetime as _dt, timezone as _tz

            session = _get_session(user_id, db)
            ctx = (session or {}).get("last_context") or {}
            parsed = ctx.get("parsed") if ctx.get("type") == "pending_meal" else None

            if parsed:
                now = _dt.now(_tz.utc).isoformat()
                today, _ = get_user_local_date(user_id, db)
                raw_items = parsed.get("items") or []
                checkin_items = [
                    {
                        "name": i.get("name", ""),
                        "calories": i.get("calories") or i.get("estimated_calories", 0),
                        "protein_g": i.get("protein_g", 0),
                        "carbs_g": i.get("carbs_g", 0),
                        "fat_g": i.get("fat_g", 0),
                    }
                    for i in raw_items
                ]
                total_cal = sum(i["calories"] for i in checkin_items)
                meal_id = uuid.uuid4().hex
                meal_payload = {
                    "id": meal_id,
                    "type": meal_type,
                    "time": now[11:16],
                    "logged_at": now,
                    "notes": ctx.get("raw_text", ""),
                    "items": checkin_items,
                    "totals": {
                        "calories": total_cal,
                        "protein_g": sum(i["protein_g"] for i in checkin_items),
                        "carbs_g": sum(i["carbs_g"] for i in checkin_items),
                        "fat_g": sum(i["fat_g"] for i in checkin_items),
                    },
                }
                try:
                    async with httpx.AsyncClient(timeout=5.0) as http:
                        r = await http.post(
                            f"{settings.PERSONALIZATION_API_URL}/api/v1/checkins/{user_id}/{today}/nutrition/meal",
                            json=meal_payload,
                        )
                        logger.info("Meal logged via iMessage", user_id=user_id, meal_type=meal_type, status=r.status_code)
                except Exception as e:
                    logger.warning("Meal checkin sync failed", error=str(e))

                # Also save to local meal_logs
                try:
                    db.table("meal_logs").insert({
                        "user_id": user_id, "date": today, "logged_at": now,
                        "raw_text": ctx.get("raw_text", ""),
                        "items": [i["name"] for i in checkin_items],
                        "estimated_calories": total_cal,
                        "protein_g": sum(i["protein_g"] for i in checkin_items),
                    }).execute()
                except Exception:
                    pass

                label = meal_type.replace("_", " ").capitalize()
                await sunshine.send_message(conversation_id, f"Logged as {label} ({total_cal} cal).")

                # Fetch and send today's full meal summary
                try:
                    async with httpx.AsyncClient(timeout=6.0) as http:
                        r = await http.get(
                            f"{settings.PERSONALIZATION_API_URL}/api/v1/checkins/{user_id}/{today}"
                        )
                        if r.status_code == 200:
                            nutrition_log = r.json().get("nutrition_log") or {}
                            meals = nutrition_log.get("meals") or []
                            totals = nutrition_log.get("daily_totals") or {}
                            if meals:
                                lines = ["Today's meals:"]
                                for m in meals:
                                    mt = (m.get("type") or "meal").capitalize()
                                    items_raw = m.get("items") or []
                                    items_str = ", ".join(
                                        i.get("name", str(i)) if isinstance(i, dict) else str(i)
                                        for i in items_raw
                                    )
                                    mcal = (m.get("totals") or {}).get("calories") or 0
                                    lines.append(f"· {mt}: {items_str} ({mcal} kcal)")
                                if totals.get("calories"):
                                    lines.append(f"\nTotal: {totals['calories']} kcal · {totals.get('protein_g',0)}g protein · {totals.get('carbs_g',0)}g carbs · {totals.get('fat_g',0)}g fat")
                                await sunshine.send_message(conversation_id, "\n".join(lines))
                except Exception as e:
                    logger.warning("Meal summary after log failed", error=str(e))
            else:
                # No pending meal — let it fall through to dispatch
                pass

            if parsed:
                results.append({"user_id": user_id, "intent": "meal_confirm", "replied": True})
                continue

        # ── AI consent, before Gemini sees media or text (as sendblue_webhook) ─
        confirm = ai_consent.handle_command(user_id, text)
        refusal, disclose = (confirm, False) if confirm else ai_consent.for_inbound(user_id)
        if refusal:
            if not is_test:
                await sunshine.send_message(conversation_id, refusal)
            results.append({"user_id": user_id, "intent": "ai_consent", "replied": True})
            continue

        # ── Handle media (photo/voice) via Gemini ───────────────────────
        if media_url and not is_test:
            await _handle_media(user_id, media_url, media_type, conversation_id, sunshine, db)
            if disclose:
                await sunshine.send_message(conversation_id, ai_consent.DISCLOSURE)
            results.append({"user_id": user_id, "intent": "media_analysis", "replied": True})
            continue

        # ── Handle text via dispatch pipeline ───────────────────────────
        async def _send(conv_id: str, body: str) -> None:
            """Send reply, stripping markdown and converting deep links to buttons."""
            import re
            # Strip markdown formatting (iMessage is plain text)
            body = re.sub(r'\*\*(.+?)\*\*', r'\1', body)  # **bold** → bold
            body = re.sub(r'\*(.+?)\*', r'\1', body)      # *italic* → italic
            body = re.sub(r'__(.+?)__', r'\1', body)       # __bold__ → bold
            body = re.sub(r'_(.+?)_', r'\1', body)         # _italic_ → italic
            body = re.sub(r'`(.+?)`', r'\1', body)         # `code` → code
            body = re.sub(r'^#{1,6}\s+', '', body, flags=re.MULTILINE)  # ### Header → Header
            lines = body.split("\n")
            text_lines = []
            link_actions = []
            for line in lines:
                stripped = line.strip()
                # Check if line contains an entropy:// deep link (anywhere in line)
                match = re.search(r'(entropy://\S+)', stripped)
                if match:
                    uri = match.group(1)
                    label = _deep_link_label(uri)
                    link_actions.append({"type": "link", "text": label, "uri": uri})
                    # Keep the text portion (before the link) if any
                    text_part = stripped[:match.start()].strip()
                    if text_part:
                        text_lines.append(text_part)
                else:
                    text_lines.append(line)

            text_body = "\n".join(text_lines).strip()
            if link_actions:
                await sunshine.send_rich(conv_id, {
                    "type": "text",
                    "text": text_body or body,
                    "actions": link_actions[:10],  # Sunshine max 10 actions
                })
            else:
                await sunshine.send_message(conv_id, body)

        reply, intent = await dispatch(
            user_id=user_id,
            text=text,
            conversation_id=conversation_id,
            db=db,
            send_fn=_send,
            is_test=is_test,
            can_write=True,   # resolved from an activation row
        )

        if disclose and not is_test:
            await sunshine.send_message(conversation_id, ai_consent.DISCLOSURE)
        logger.info("Sunshine message dispatched",
                    user_id=user_id, conversation_id=conversation_id,
                    intent=intent, has_reply=bool(reply))
        results.append({"user_id": user_id, "intent": intent, "replied": bool(reply)})

    return {"status": "ok", "processed": len(results)}
