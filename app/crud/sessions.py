from datetime import datetime, timezone
from typing import Optional
from supabase import Client

MAX_HISTORY = 20        # messages kept in full
SUMMARY_EVERY = 4       # rebuild summary every N exchanges (1 exchange = 1 Q + 1 A)


def get_session(user_id: str, db: Client) -> Optional[dict]:
    result = (
        db.table("imessage_sessions")
        .select("*")
        .eq("user_id", user_id)
        .execute()
    )
    return result.data[0] if result.data else None


def save_session(
    user_id: str,
    db: Client,
    last_context: Optional[dict] = None,
    history: Optional[list] = None,
    pending_relay: bool = False,
    pending_message: Optional[str] = None,
    session_summary: Optional[str] = None,
) -> Optional[dict]:
    now = datetime.now(timezone.utc).isoformat()
    existing = get_session(user_id, db)
    current = existing or {}

    record = {
        "user_id": user_id,
        "last_context": last_context if last_context is not None else current.get("last_context"),
        "history": history if history is not None else current.get("history", []),
        "pending_relay": pending_relay,
        "pending_message": pending_message,
        "session_summary": session_summary if session_summary is not None else current.get("session_summary", ""),
        "updated_at": now,
    }
    result = db.table("imessage_sessions").upsert(record).execute()
    return result.data[0] if result.data else None


def append_exchange(
    user_id: str,
    user_text: str,
    assistant_text: str,
    db: Client,
) -> str:
    """
    Append a full Q+A exchange in one DB write.
    Rebuilds session_summary every SUMMARY_EVERY exchanges.
    Returns the current summary string.
    """
    existing = get_session(user_id, db) or {}
    history: list = existing.get("history", [])
    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": assistant_text})
    if len(history) > MAX_HISTORY:
        history = history[-MAX_HISTORY:]

    # Rebuild summary periodically — simple template, no LLM cost
    exchange_count = len([h for h in history if h["role"] == "user"])
    current_summary: str = existing.get("session_summary", "")
    if exchange_count % SUMMARY_EVERY == 0 or not current_summary:
        current_summary = _build_summary(history)

    save_session(user_id, db=db, history=history, session_summary=current_summary,
                 pending_relay=existing.get("pending_relay", False),
                 pending_message=existing.get("pending_message"),
                 last_context=existing.get("last_context"))
    return current_summary


def _build_summary(history: list) -> str:
    """
    Build a compact session summary from history.
    Format: 'User asked about X (answered Y). Asked about Z (answered W).'
    Uses last 6 messages (3 exchanges) only — keeps it short.
    """
    recent = history[-6:]
    pairs = []
    for i in range(0, len(recent) - 1, 2):
        if recent[i]["role"] == "user" and i + 1 < len(recent):
            q = recent[i]["content"][:80].replace("\n", " ")
            a = recent[i + 1]["content"][:80].replace("\n", " ")
            pairs.append(f'User asked: "{q}" → "{a}"')
    return " | ".join(pairs) if pairs else ""


def clear_pending_relay(user_id: str, db: Client) -> None:
    save_session(user_id, db=db, pending_relay=False, pending_message=None)
