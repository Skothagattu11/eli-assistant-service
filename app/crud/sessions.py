"""
Session CRUD — chat_sessions table.

Design:
  - One row per chat (multiple chats per user per day allowed)
  - Full history stored; no hard trim on every save (soft cap at MAX_HISTORY)
  - LLM receives last LLM_WINDOW messages + running session_summary
  - Sessions expire at midnight (user's local tz); archived by nightly scheduler
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from supabase import Client

MAX_HISTORY    = 200   # keep up to 200 messages per session
SUMMARY_EVERY  = 4     # rebuild summary every N exchanges (1 = 1 Q + 1 A)
LLM_WINDOW     = 30    # most-recent messages passed to LLM in context


# A vitals link carries a token that reads and writes the member's day, and an
# action link is one too. History is replayed to the model, archived for good,
# and served by the history endpoints — none of which should hold a live one.
_TOKEN_RES = (
    re.compile(r"([?&]t=)[A-Za-z0-9._~\-]+"),
    re.compile(r"(entropylifestyle\.com/a/)[A-Za-z0-9_\-]+"),
    re.compile(r"(entropylifestyle\.com/m/)[A-Za-z0-9]+"),
    re.compile(r"(entropylifestyle\.com/m(?:\?[^\s#]*)?#)[A-Za-z0-9]+"),
)


def redact_tokens(text: str) -> str:
    for rx in _TOKEN_RES:
        text = rx.sub(r"\1[redacted]", text or "")
    return text


def _user_tz(user_id: str, db: Client) -> str:
    """The member's timezone, so a session ends at THEIR midnight.

    Sessions created without one expired at UTC midnight — 8pm in New York —
    which split an evening's conversation across two archived "days".
    """
    try:
        rows = (
            db.table("user_profiles").select("timezone").eq("user_id", user_id)
            .limit(1).execute()
        ).data or []
        return (rows[0].get("timezone") if rows else None) or "America/New_York"
    except Exception:
        return "America/New_York"


# ── Expiry helpers ─────────────────────────────────────────────────────────────

def _midnight_utc(user_tz: str = "UTC") -> datetime:
    """Tonight's midnight in user_tz, returned as UTC datetime."""
    try:
        tz = ZoneInfo(user_tz)
    except Exception:
        tz = ZoneInfo("UTC")
    now_local = datetime.now(tz)
    midnight_local = (now_local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return midnight_local.astimezone(ZoneInfo("UTC"))


# ── Fetch ──────────────────────────────────────────────────────────────────────

def get_active_session(user_id: str, db: Client) -> Optional[dict]:
    """Return the user's most-recent active non-expired session, or None."""
    now = datetime.now(timezone.utc).isoformat()
    result = (
        db.table("chat_sessions")
        .select("*")
        .eq("user_id", user_id)
        .eq("is_active", True)
        .gt("expires_at", now)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    return result.data[0] if result.data else None


def get_session_by_id(chat_id: str, db: Client) -> Optional[dict]:
    """Fetch a session by its UUID regardless of active/expiry status."""
    result = (
        db.table("chat_sessions")
        .select("*")
        .eq("chat_id", chat_id)
        .execute()
    )
    return result.data[0] if result.data else None


def get_session(user_id: str, db: Client, chat_id: Optional[str] = None) -> Optional[dict]:
    """
    Backward-compatible getter.
    If chat_id supplied → fetch that specific session.
    Otherwise → return the active session for the user.
    """
    if chat_id:
        return get_session_by_id(chat_id, db)
    return get_active_session(user_id, db)


def list_user_sessions(user_id: str, db: Client, limit: int = 20) -> list:
    """All sessions for a user, newest first (active + recently expired)."""
    result = (
        db.table("chat_sessions")
        .select("chat_id, title, is_active, expires_at, created_at, updated_at, session_summary")
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    return result.data or []


# ── Create / update ────────────────────────────────────────────────────────────

def create_session(user_id: str, db: Client, user_tz: Optional[str] = None) -> dict:
    """Create a new chat session expiring at tonight's midnight in user_tz."""
    expires_at = _midnight_utc(user_tz or _user_tz(user_id, db))
    now = datetime.now(timezone.utc).isoformat()
    result = (
        db.table("chat_sessions")
        .insert({
            "user_id":         user_id,
            "title":           None,
            "history":         [],
            "session_summary": "",
            "last_context":    None,
            "pending_relay":   False,
            "pending_message": None,
            "is_active":       True,
            "expires_at":      expires_at.isoformat(),
            "created_at":      now,
            "updated_at":      now,
        })
        .execute()
    )
    return result.data[0]


def get_or_create_session(user_id: str, db: Client, user_tz: Optional[str] = None) -> dict:
    """Return active session or create one if none exists or all are expired."""
    session = get_active_session(user_id, db)
    if not session:
        session = create_session(user_id, db, user_tz)
    return session


def save_session(
    user_id: str,
    db: Client,
    last_context: Optional[dict] = None,
    history: Optional[list] = None,
    pending_relay: bool = False,
    pending_message: Optional[str] = None,
    session_summary: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> Optional[dict]:
    """Upsert session state. Finds active session when chat_id not supplied."""
    now = datetime.now(timezone.utc).isoformat()

    if chat_id:
        existing = get_session_by_id(chat_id, db) or {}
    else:
        existing = get_active_session(user_id, db) or {}
        chat_id = existing.get("chat_id")

    if not chat_id:
        new_s = create_session(user_id, db)
        chat_id = new_s["chat_id"]
        existing = new_s

    updates = {
        "last_context":    last_context    if last_context    is not None else existing.get("last_context"),
        "history":         history         if history         is not None else existing.get("history", []),
        "pending_relay":   pending_relay,
        "pending_message": pending_message,
        "session_summary": session_summary if session_summary is not None else existing.get("session_summary", ""),
        "updated_at":      now,
    }
    result = (
        db.table("chat_sessions")
        .update(updates)
        .eq("chat_id", chat_id)
        .execute()
    )
    return result.data[0] if result.data else None


def append_exchange(
    user_id: str,
    user_text: str,
    assistant_text: str,
    db: Client,
    chat_id: Optional[str] = None,
) -> str:
    """
    Append Q+A exchange to session history in one DB write.
    Auto-sets session title from first user message.
    Rebuilds session_summary every SUMMARY_EVERY exchanges.
    Returns the current summary string.
    """
    if chat_id:
        existing = get_session_by_id(chat_id, db) or {}
    else:
        existing = get_active_session(user_id, db) or {}
        chat_id = existing.get("chat_id")

    if not chat_id:
        new_s = create_session(user_id, db)
        chat_id = new_s["chat_id"]
        existing = new_s

    history: list = list(existing.get("history") or [])
    history.append({"role": "user",      "content": redact_tokens(user_text)})
    history.append({"role": "assistant", "content": redact_tokens(assistant_text)})

    # Soft cap — trim oldest when significantly over limit
    if len(history) > MAX_HISTORY:
        history = history[-MAX_HISTORY:]

    exchange_count   = len([h for h in history if h["role"] == "user"])
    current_summary  = existing.get("session_summary", "")
    if exchange_count % SUMMARY_EVERY == 0 or not current_summary:
        current_summary = _build_summary(history)

    now = datetime.now(timezone.utc).isoformat()
    updates: dict = {
        "history":         history,
        "session_summary": current_summary,
        "updated_at":      now,
    }

    # Set title once from first user message
    if not existing.get("title") and user_text:
        updates["title"] = user_text[:60].replace("\n", " ").strip()

    db.table("chat_sessions").update(updates).eq("chat_id", chat_id).execute()
    return current_summary


def deactivate_session(chat_id: str, db: Client) -> None:
    """Manually close a session (user creates new chat)."""
    db.table("chat_sessions").update({"is_active": False}).eq("chat_id", chat_id).execute()


def clear_pending_relay(user_id: str, db: Client, chat_id: Optional[str] = None) -> None:
    session = get_session(user_id, db, chat_id=chat_id)
    if session:
        db.table("chat_sessions").update({
            "pending_relay":   False,
            "pending_message": None,
        }).eq("chat_id", session["chat_id"]).execute()


# ── Summary builder ────────────────────────────────────────────────────────────

def _build_summary(history: list) -> str:
    """
    Compact running summary — last 4 exchanges, no LLM cost.
    Full LLM compression happens at midnight via archive_service.
    """
    recent = history[-8:]  # last 4 exchanges
    pairs = []
    for i in range(0, len(recent) - 1, 2):
        if recent[i]["role"] == "user" and i + 1 < len(recent):
            q = recent[i]["content"][:80].replace("\n", " ")
            a = recent[i + 1]["content"][:80].replace("\n", " ")
            pairs.append(f'Asked: "{q}" → "{a}"')
    return " | ".join(pairs) if pairs else ""


# ── a meal waiting for "yes" ──────────────────────────────────────────────────
#
# Kept in the active session's last_context so it survives between texts and
# across instances. Only the one key is touched: save_session rewrites the
# relay flags, which a pending meal must not disturb.

PENDING_MEAL = "pending_meal"


def get_pending(user_id: str, db: Client, key: str = PENDING_MEAL) -> Optional[dict]:
    s = get_active_session(user_id, db) or {}
    return ((s.get("last_context") or {}).get(key)) or None


def set_pending(user_id: str, db: Client, value: Optional[dict], key: str = PENDING_MEAL) -> None:
    s = get_active_session(user_id, db) or create_session(user_id, db)
    lc = dict(s.get("last_context") or {})
    if value is None:
        lc.pop(key, None)
    else:
        lc[key] = value
    db.table("chat_sessions").update({"last_context": lc}).eq("chat_id", s["chat_id"]).execute()
