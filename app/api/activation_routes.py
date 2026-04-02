import structlog
from fastapi import APIRouter
from pydantic import BaseModel

from app.core.database import get_supabase
from app.crud.activations import get_activation, save_activation, deactivate_user
from app.services.twilio_client import get_twilio_client

logger = structlog.get_logger(__name__)
router = APIRouter()


class ActivateRequest(BaseModel):
    user_id: str
    phone_number: str  # E.164 format: +15555550100


@router.post("/activate")
async def activate_messaging(req: ActivateRequest):
    """Register a user's phone number and create their Twilio Conversation."""
    db = get_supabase()
    existing = get_activation(req.user_id, db)

    if existing and existing.get("active"):
        logger.info("User already activated", user_id=req.user_id)
        return {"activated": True, "already_existed": True}

    twilio = get_twilio_client()
    conversation_sid = twilio.create_conversation_for_user(req.phone_number, req.user_id)
    save_activation(req.user_id, req.phone_number, conversation_sid, db)

    twilio.send_message(
        conversation_sid,
        "HolisticOS reminders activated. You'll get your daily protocol each morning and task reminders throughout the day.\n\nReply STOP any time to unsubscribe.",
    )

    logger.info("Activated messaging for user", user_id=req.user_id, conversation_sid=conversation_sid)
    return {"activated": True, "already_existed": False}


@router.delete("/activate/{user_id}")
async def deactivate_messaging(user_id: str):
    """Deactivate messaging for a user."""
    db = get_supabase()
    deactivate_user(user_id, db)
    return {"deactivated": True}
