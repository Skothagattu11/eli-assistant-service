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
    """Members the scheduler may send to: active, and on Sendblue.

    TWO FILTERS, BOTH LOAD-BEARING

    `channel='sendblue'` because Sendblue is the only outbound channel. Of the
    4 active rows, 2 are sendblue, 1 is sunshine and 1 is twilio — legacy
    registrations on channels nothing sends through. Texting those numbers
    through Sendblue would be messaging a handset that opted into something
    else.

    `phone_number` because that is how Sendblue addresses a message. This used
    to return only user_id, conversation_sid and twilio_identity, and the
    scheduler then did `if not conversation_sid: continue` — a Sinch concept
    that Sendblue rows do not have. So every Sendblue member was discarded
    before reaching a send, and the scheduler could not have delivered to them
    even with Sinch configured.
    """
    result = (
        db.table("imessage_activations")
        .select("user_id, phone_number, conversation_sid, twilio_identity, channel")
        .eq("active", True)
        .eq("channel", "sendblue")
        .execute()
    )
    return [r for r in (result.data or []) if r.get("phone_number")]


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
