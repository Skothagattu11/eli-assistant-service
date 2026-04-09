"""
Twilio Conversations inbound webhook.
Thin adapter: parses Twilio form data → calls shared dispatch.
"""
import structlog
from fastapi import APIRouter, Form

from app.core.database import get_supabase
from app.crud.activations import get_activation_by_conversation
from app.services.message_dispatch import dispatch
from app.services.twilio_client import get_twilio_client

logger = structlog.get_logger(__name__)
router = APIRouter()


@router.post("/webhooks/twilio/inbound")
async def twilio_inbound(
    ConversationSid: str = Form(...),
    Body: str = Form(""),
    Author: str = Form(""),
    MessageSid: str = Form(""),
):
    # Ignore our own outbound messages echoed back
    if Author == "system":
        return {"status": "ignored"}

    db = get_supabase()
    activation = get_activation_by_conversation(ConversationSid, db)
    if not activation:
        logger.warning("Unknown Twilio conversation", conversation_sid=ConversationSid)
        return {"status": "ignored"}

    user_id = activation["user_id"]
    text = Body.strip()

    # Test conversations (CHtest_ prefix) skip real Twilio send
    is_test = ConversationSid.startswith("CHtest_")

    twilio = get_twilio_client()

    async def _send(conv_id: str, body: str) -> None:
        twilio.send_message(conv_id, body)

    reply, intent = await dispatch(
        user_id=user_id,
        text=text,
        conversation_id=ConversationSid,
        db=db,
        send_fn=_send,
        is_test=is_test,
    )

    return {"status": "ok", "reply": reply, "intent": intent}
