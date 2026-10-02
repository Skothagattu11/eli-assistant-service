"""
Activation routes.

Only Sunshine Conversations (Apple Messages for Business) is wired up.
Twilio SMS has been removed — chat UI is the primary interface.
"""
import structlog
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from typing import Optional

from app.core.auth import assert_own, member_or_service
from app.core.database import get_supabase
from app.crud.activations import get_activation, save_activation, deactivate_user
from app.services.sunshine_client import get_sunshine_client

logger = structlog.get_logger(__name__)
router = APIRouter()


class SunshineActivateRequest(BaseModel):
    user_id: str
    display_name: Optional[str] = ""


@router.post("/activate/sunshine")
async def activate_sunshine(req: SunshineActivateRequest,
                            caller: Optional[str] = Depends(member_or_service)):
    """
    Register a user for Apple Messages for Business via Zendesk Sunshine Conversations.
    Creates or retrieves a Sunshine user + conversation and stores the conversation_id.

    Writes `imessage_activations`, which is the one table this service treats as
    proof of identity — the Sendblue path resolves a member by matching a phone
    number against it. So the user_id comes from the member's own token when one
    is present, and only a service key may name somebody else.
    """
    if caller:
        assert_own(caller, req.user_id)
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
        "Eli is connected. You'll receive your daily health protocol each morning.\n\nReply STOP any time to unsubscribe.",
    )
    logger.info("Sunshine activation complete", user_id=req.user_id, conversation_id=conversation_id)
    return {
        "activated": True,
        "already_existed": False,
        "channel": "sunshine",
        "conversation_id": conversation_id,
    }


@router.delete("/activate/{user_id}")
async def deactivate_messaging(user_id: str,
                               caller: Optional[str] = Depends(member_or_service)):
    """Deactivate messaging for a user.

    Gated: unauthenticated, this switched off any member's messaging by user_id.
    """
    assert_own(caller, user_id)
    db = get_supabase()
    deactivate_user(user_id, db)
    return {"deactivated": True}
