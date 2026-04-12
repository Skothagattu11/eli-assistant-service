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

    # Save to conversation history
    user_text = transcription or f"[{label}]"
    try:
        append_exchange(user_id, user_text, reply_text, db)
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
            {"type": "reply", "text": "Breakfast", "payload": f"LOG_MEAL_breakfast"},
            {"type": "reply", "text": "Lunch", "payload": f"LOG_MEAL_lunch"},
            {"type": "reply", "text": "Dinner", "payload": f"LOG_MEAL_dinner"},
            {"type": "reply", "text": "Snack", "payload": f"LOG_MEAL_snack"},
            {"type": "reply", "text": "Post Workout", "payload": f"LOG_MEAL_post_workout"},
        ],
    })
    logger.info(f"{label} analyzed via iMessage", user_id=user_id, calories=cal)


def _verify_signature(raw_body: bytes, signature_header: str) -> bool:
    """
    Sunshine sends X-Api-Key matching the webhook secret,
    OR an HMAC-SHA256 signature in X-Smooch-Webhooks-Signature.
    We support both — whichever is configured.
    """
    secret = settings.SUNSHINE_WEBHOOK_SECRET
    if not secret:
        return True  # No secret configured — skip verification (dev only)

    # Simple API key check
    if signature_header == secret:
        return True

    # HMAC-SHA256 check (Sunshine v2 signature format)
    mac = hmac.new(secret.encode(), raw_body, hashlib.sha256)
    expected = "sha256=" + mac.hexdigest()
    return hmac.compare_digest(expected, signature_header)


@router.post("/webhooks/sunshine/inbound")
async def sunshine_inbound(request: Request):
    raw_body = await request.body()

    # Verify webhook authenticity
    sig = (
        request.headers.get("x-api-key")
        or request.headers.get("x-smooch-webhooks-signature")
        or ""
    )
    if not _verify_signature(raw_body, sig):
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
            # Auto-register first-time iMessage / AMB users
            # Extract Sunshine userId from the event payload
            sun_user = (
                ep.get("message", {}).get("author", {})
                or ep.get("postback", {}).get("user", {})
            )
            sun_user_id = sun_user.get("userId") or sun_user.get("externalId") or ""
            if not sun_user_id:
                logger.warning("Unknown conversation, no author ID", conversation_id=conversation_id)
                continue

            # Create activation so future messages are recognized
            display_name = sun_user.get("displayName", "")
            try:
                activation = save_activation(
                    user_id=sun_user_id,
                    phone_number=display_name or sun_user_id,
                    conversation_sid=conversation_id,
                    db=db,
                    channel="sunshine",
                )
            except Exception as e:
                logger.error("Auto-registration failed", conversation_id=conversation_id, error=str(e))
                await sunshine.send_message(conversation_id, "Something went wrong registering your account. Please try again in a moment.")
                continue

            logger.info("Auto-registered iMessage user",
                        user_id=sun_user_id, conversation_id=conversation_id)

            # Send welcome message
            await sunshine.send_rich(conversation_id, {
                "type": "text",
                "text": "Welcome to Entropy! I'm your health assistant.\n\nYou can ask me anything, send a food photo for nutrition analysis, or record a voice note.",
                "actions": [
                    {"type": "link", "text": "View Today's Plan", "uri": "entropy://plan/today"},
                    {"type": "postback", "text": "What's first?", "payload": "WHATS_NEXT"},
                ],
            })

        user_id = activation["user_id"]
        is_test = conversation_id.startswith("SCtest_")

        # Send typing indicator while we process
        if not is_test:
            await sunshine.send_typing(conversation_id)

        # ── Handle media (photo/voice) via Gemini ───────────────────────
        if media_url and not is_test:
            await _handle_media(user_id, media_url, media_type, conversation_id, sunshine, db)
            results.append({"user_id": user_id, "intent": "media_analysis", "replied": True})
            continue

        # ── Handle text via dispatch pipeline ───────────────────────────
        async def _send(conv_id: str, body: str) -> None:
            """Send reply, converting entropy:// deep links to tappable buttons."""
            import re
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
        )

        logger.info("Sunshine message dispatched",
                    user_id=user_id, conversation_id=conversation_id,
                    intent=intent, has_reply=bool(reply))
        results.append({"user_id": user_id, "intent": intent, "replied": bool(reply)})

    return {"status": "ok", "processed": len(results)}
