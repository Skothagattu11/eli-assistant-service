"""
Zendesk Sunshine Conversations v2 inbound webhook.

Configure in Zendesk dashboard:
  Settings → Sunshine Conversations → Webhooks → Add webhook
  URL:    https://your-domain.com/webhooks/sunshine/inbound
  Events: conversation:message

Webhook verification:
  Sunshine sends x-api-key header matching your SUNSHINE_WEBHOOK_SECRET env var.
  (Set this as the "shared secret" when creating the webhook in the dashboard.)
"""
import hashlib
import hmac
import structlog
from fastapi import APIRouter, HTTPException, Request

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import get_activation_by_conversation, deactivate_user
from app.services.message_dispatch import dispatch
from app.services.sunshine_client import get_sunshine_client

logger = structlog.get_logger(__name__)
router = APIRouter()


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
    }

    for event in events:
        event_type = event.get("type")
        ep = event.get("payload", {})
        conversation_id = ep.get("conversation", {}).get("id", "")

        # ── Extract text from message or postback ───────────────────────
        text = ""
        if event_type == "conversation:message":
            message = ep.get("message", {})
            author = message.get("author", {})
            # Ignore our own outbound messages
            if author.get("type") == "business":
                continue
            text = (message.get("content", {}).get("text") or "").strip()

        elif event_type == "conversation:postback":
            postback = ep.get("postback", {})
            payload = postback.get("payload", "")
            text = _POSTBACK_MAP.get(payload, payload)

        else:
            continue

        if not text or not conversation_id:
            continue

        # Look up user from conversation_id stored in imessage_activations
        activation = get_activation_by_conversation(conversation_id, db)
        if not activation:
            logger.warning("Unknown Sunshine conversation", conversation_id=conversation_id)
            continue

        user_id = activation["user_id"]
        is_test = conversation_id.startswith("SCtest_")

        # Send typing indicator while we process
        if not is_test:
            await sunshine.send_typing(conversation_id)

        async def _send(conv_id: str, body: str) -> None:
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
