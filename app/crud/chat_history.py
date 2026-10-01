"""
Chat history CRUD — chat_history table.

Archived sessions live here after midnight expiry. Each row is one compressed
chat session: title, LLM-generated summary, full transcript, message count.
"""
from datetime import date, datetime, timezone
from typing import Optional

from supabase import Client


# ── Write ──────────────────────────────────────────────────────────────────────

def archive_session(
    user_id: str,
    chat_id: str,
    title: Optional[str],
    summary: str,
    full_transcript: list,
    session_date: str,          # ISO date string "YYYY-MM-DD"
    db: Client,
) -> dict:
    """Write a compressed session to chat_history. Called by archive_service."""
    # Guard: chat_history.user_id FK references user_profiles.user_id.
    # Some auth users have no profile row — skip archiving to avoid 23503 FK violations.
    profile_check = (
        db.table("user_profiles")
        .select("user_id")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not profile_check.data:
        return {}

    result = (
        db.table("chat_history")
        .insert({
            "user_id":         user_id,
            "chat_id":         chat_id,
            "date":            session_date,
            "title":           title,
            "summary":         summary,
            "full_transcript": full_transcript,
            "message_count":   len(full_transcript),
            "archived_at":     datetime.now(timezone.utc).isoformat(),
        })
        .execute()
    )
    return result.data[0] if result.data else {}


# ── Read ───────────────────────────────────────────────────────────────────────

def get_history_by_date(user_id: str, date_str: str, db: Client) -> list:
    """All archived sessions for a user on a given date."""
    result = (
        db.table("chat_history")
        .select("chat_id, date, title, summary, message_count, archived_at")
        .eq("user_id", user_id)
        .eq("date", date_str)
        .order("archived_at", desc=True)
        .execute()
    )
    return result.data or []


def get_chat_transcript(chat_id: str, db: Client) -> Optional[dict]:
    """Full transcript row for a specific archived chat."""
    result = (
        db.table("chat_history")
        .select("*")
        .eq("chat_id", chat_id)
        .execute()
    )
    return result.data[0] if result.data else None


def get_recent_history_summaries(user_id: str, db: Client, limit: int = 5) -> list:
    """
    Return the N most-recent archived session summaries.
    Used by QA handler to prime the model with cross-session context.
    """
    result = (
        db.table("chat_history")
        .select("chat_id, date, title, summary")
        .eq("user_id", user_id)
        .neq("summary", "")
        .order("date", desc=True)
        .limit(limit)
        .execute()
    )
    return result.data or []


def get_user_history(user_id: str, db: Client, limit: int = 20) -> list:
    """All archived sessions for a user, newest first."""
    result = (
        db.table("chat_history")
        .select("chat_id, date, title, summary, message_count, archived_at")
        .eq("user_id", user_id)
        .order("date", desc=True)
        .limit(limit)
        .execute()
    )
    return result.data or []
