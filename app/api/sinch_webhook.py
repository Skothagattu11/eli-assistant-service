"""
Sinch Conversation API inbound webhook for Apple Messages for Business.

Configure in Sinch dashboard:
  Conversation API → your app → Webhooks → Add webhook
  URL:     https://your-domain.com/webhooks/sinch/inbound
  Triggers: MESSAGE_INBOUND, CONVERSATION_START
  Secret:  set SINCH_WEBHOOK_SECRET (used to verify x-sinch-webhook-signature)
"""
import base64
import hashlib
import hmac
import structlog
from fastapi import APIRouter, Request, HTTPException

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import get_activation_by_conversation, save_activation, deactivate_user
from app.services import ai_consent
from app.services.message_dispatch import dispatch
from app.services.sinch_client import get_sinch_client

logger = structlog.get_logger(__name__)
router = APIRouter()

# Maps text sent by Apple Messages button taps back to intent keywords.
_POSTBACK_MAP: dict[str, str] = {
    "Done": "done",
    "Skip": "skip",
    "Why?": "why",
    "1-3 Low": "1",
    "4-6 Medium": "5",
    "7-10 High": "8",
}


def _verify_signature(raw_body: bytes, nonce: str, timestamp: str, signature: str) -> bool:
    secret = settings.SINCH_WEBHOOK_SECRET
    if not secret:
        return True
    mac = hmac.new(secret.encode(), (nonce + timestamp + raw_body.decode("utf-8", errors="replace")).encode(), hashlib.sha256)
    expected = base64.b64encode(mac.digest()).decode()
    return hmac.compare_digest(expected, signature)


@router.post("/webhooks/sinch/inbound")
async def sinch_inbound(request: Request):
    raw_body = await request.body()
    nonce     = request.headers.get("x-sinch-webhook-signature-nonce", "")
    timestamp = request.headers.get("x-sinch-webhook-signature-timestamp", "")
    signature = request.headers.get("x-sinch-webhook-signature", "")

    if not _verify_signature(raw_body, nonce, timestamp, signature):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload = await request.json()
    except Exception:
        return {"status": "ignored"}

    trigger = payload.get("trigger", "")

    if trigger == "CONVERSATION_START":
        # New conversation — will be linked on first real message
        return {"status": "ok"}

    if trigger != "MESSAGE_INBOUND":
        return {"status": "ignored"}

    message = payload.get("message", {})
    contact_id = payload.get("contact_id") or message.get("contact_id", "")
    if not contact_id:
        return {"status": "no_contact"}

    # Extract text from Apple Messages native JSON or plain text
    text = _extract_text(message)
    if not text:
        return {"status": "no_text"}

    # Normalise button tap payloads → intent keywords
    text = _POSTBACK_MAP.get(text, text)

    db = get_supabase()
    activation = get_activation_by_conversation(contact_id, db)

    if not activation:
        # Auto-register and send auth link
        save_activation(
            user_id=f"sinch_pending_{contact_id[:16]}",
            phone_number=contact_id,
            conversation_sid=contact_id,
            db=db,
            channel="sinch",
        )
        sinch = get_sinch_client()
        base_url = settings.PERSONALIZATION_API_URL.replace("/api", "").rstrip("/")
        auth_url = f"{base_url}/link-imessage?cid={contact_id}"
        await sinch.send_message(
            contact_id,
            f"Hi! To connect your HolisticOS account, tap this link:\n{auth_url}",
        )
        return {"status": "auth_sent"}

    user_id = activation["user_id"]

    if text.lower() in ("stop", "unsubscribe"):
        deactivate_user(user_id, db)
        sinch = get_sinch_client()
        await sinch.send_message(contact_id, "You've been unsubscribed from HolisticOS reminders.")
        return {"status": "deactivated"}

    sinch = get_sinch_client()

    # AI consent, before the assistant sees the message (as sendblue_webhook).
    confirm = ai_consent.handle_command(user_id, text)
    refusal, disclose = (confirm, False) if confirm else ai_consent.for_inbound(user_id)
    if refusal:
        await sinch.send_message(contact_id, refusal)
        return {"status": "ai_consent"}

    # Two arguments, as dispatch calls it. Same latent TypeError as the Sendblue
    # handler had.
    async def _send(_conversation_id: str, msg: str) -> None:
        await sinch.send_message(contact_id, msg)

    reply, intent = await dispatch(
        user_id=user_id,
        text=text,
        conversation_id=contact_id,
        db=db,
        send_fn=_send,
        is_test=False,
        can_write=True,   # resolved from an activation row, as Sendblue does
    )

    # dispatch already sent it through send_fn.
    if disclose:
        await sinch.send_message(contact_id, ai_consent.DISCLOSURE)

    return {"status": "ok", "intent": intent}


def _extract_text(message: dict) -> str:
    """Pull plain text out of a Sinch inbound message body."""
    # Plain text message
    if message.get("text_message"):
        return message["text_message"].get("text", "").strip()

    # Apple native interactive — list picker selection sends identifier as text
    if message.get("explicit_channel_message"):
        apple_raw = message["explicit_channel_message"].get("APPLEBC", "")
        if apple_raw:
            import json
            try:
                apple = json.loads(apple_raw)
                # replySelect / listPicker selection
                reply_items = (
                    apple.get("interactiveData", {}).get("selectedItems")
                    or apple.get("interactiveData", {}).get("replyItems")
                )
                if reply_items:
                    return reply_items[0].get("identifier") or reply_items[0].get("title", "")
                # Plain interactive body text
                body = apple.get("interactiveData", {}).get("body", {})
                if isinstance(body, dict):
                    return body.get("text", "").strip()
                return str(body).strip()
            except (json.JSONDecodeError, TypeError):
                return apple_raw.strip()

    # Fallback: any "body" field
    body = message.get("body", {})
    if isinstance(body, dict):
        return body.get("text", "").strip()
    return str(body).strip() if body else ""
