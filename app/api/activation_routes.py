import structlog
from fastapi import APIRouter
from pydantic import BaseModel
from typing import Optional

from app.core.database import get_supabase
from app.crud.activations import get_activation, save_activation, deactivate_user
from app.services.twilio_client import get_twilio_client
from app.services.sunshine_client import get_sunshine_client

logger = structlog.get_logger(__name__)
router = APIRouter()


class ActivateRequest(BaseModel):
    user_id: str
    phone_number: str       # E.164 format: +15555550100  (Twilio SMS)


class SunshineActivateRequest(BaseModel):
    user_id: str
    display_name: Optional[str] = ""   # shown in Zendesk dashboard


@router.post("/activate")
async def activate_messaging(req: ActivateRequest):
    """Register a user for SMS via Twilio Conversations."""
    db = get_supabase()
    existing = get_activation(req.user_id, db)
    if existing and existing.get("active") and existing.get("channel") in (None, "twilio"):
        logger.info("Twilio user already activated", user_id=req.user_id)
        return {"activated": True, "already_existed": True, "channel": "twilio"}

    twilio = get_twilio_client()
    conversation_sid = twilio.create_conversation_for_user(req.phone_number, req.user_id)
    save_activation(req.user_id, req.phone_number, conversation_sid, db, channel="twilio")

    twilio.send_message(
        conversation_sid,
        "HolisticOS reminders activated. You'll receive your daily protocol each morning.\n\nReply STOP any time to unsubscribe.",
    )
    logger.info("Twilio activation complete", user_id=req.user_id, conversation_sid=conversation_sid)
    return {"activated": True, "already_existed": False, "channel": "twilio"}


@router.post("/activate/sunshine")
async def activate_sunshine(req: SunshineActivateRequest):
    """
    Register a user for Apple Messages for Business via Zendesk Sunshine Conversations.

    Creates or retrieves a Sunshine user + conversation, stores the conversation_id
    in imessage_activations so the webhook can route inbound messages.
    """
    db = get_supabase()
    existing = get_activation(req.user_id, db)
    if existing and existing.get("active") and existing.get("channel") == "sunshine":
        logger.info("Sunshine user already activated", user_id=req.user_id)
        return {
            "activated": True,
            "already_existed": True,
            "channel": "sunshine",
            "conversation_id": existing.get("conversation_sid"),
        }

    sunshine = get_sunshine_client()
    conversation_id = await sunshine.get_or_create_conversation(
        external_id=req.user_id,
        display_name=req.display_name or "",
    )
    save_activation(req.user_id, req.user_id, conversation_id, db, channel="sunshine")

    await sunshine.send_message(
        conversation_id,
        "HolisticOS is now connected. You'll receive your daily health protocol each morning.\n\nReply STOP any time to unsubscribe.",
    )
    logger.info("Sunshine activation complete", user_id=req.user_id, conversation_id=conversation_id)
    return {
        "activated": True,
        "already_existed": False,
        "channel": "sunshine",
        "conversation_id": conversation_id,
    }


@router.delete("/activate/{user_id}")
async def deactivate_messaging(user_id: str):
    """Deactivate messaging for a user (any channel)."""
    db = get_supabase()
    deactivate_user(user_id, db)
    return {"deactivated": True}
