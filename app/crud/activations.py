from datetime import datetime, timezone
from typing import Optional
from supabase import Client


def get_activation(user_id: str, db: Client) -> Optional[dict]:
    result = (
        db.table("imessage_activations")
        .select("*")
        .eq("user_id", user_id)
        .execute()
    )
    return result.data[0] if result.data else None


def get_activation_by_conversation(conversation_sid: str, db: Client) -> Optional[dict]:
    result = (
        db.table("imessage_activations")
        .select("*")
        .eq("conversation_sid", conversation_sid)
        .execute()
    )
    return result.data[0] if result.data else None


def get_active_activations(db: Client) -> list[dict]:
    result = (
        db.table("imessage_activations")
        .select("user_id, conversation_sid, twilio_identity")
        .eq("active", True)
        .execute()
    )
    return result.data or []


def save_activation(
    user_id: str,
    phone_number: str,
    conversation_sid: str,
    db: Client,
    channel: str = "twilio",   # "twilio" | "sunshine"
) -> Optional[dict]:
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "user_id": user_id,
        "twilio_identity": phone_number,
        "phone_number": phone_number,
        "conversation_sid": conversation_sid,
        "active": True,
        "activated_at": now,
        "updated_at": now,
    }
    # channel column may not exist yet (migration 003)
    try:
        record["channel"] = channel
        result = db.table("imessage_activations").upsert(record).execute()
    except Exception:
        record.pop("channel", None)
        result = db.table("imessage_activations").upsert(record).execute()
    return result.data[0] if result.data else None


def deactivate_user(user_id: str, db: Client) -> None:
    db.table("imessage_activations").update({"active": False}).eq("user_id", user_id).execute()


def update_last_reminder_sent(user_id: str, db: Client) -> None:
    now = datetime.now(timezone.utc).isoformat()
    db.table("imessage_activations").update({"last_reminder_sent_at": now}).eq("user_id", user_id).execute()
