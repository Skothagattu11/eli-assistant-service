"""
Archive service — compresses expired chat sessions and writes to chat_history.

Called by the scheduler every hour. Finds sessions where:
  - is_active = True
  - expires_at < now()

For each expired session:
1. Generate a 3-5 sentence Gemini Flash Lite summary of the transcript
2. Write to chat_history
3. Mark chat_session is_active = False
"""
import structlog
from datetime import datetime, timezone

from app.core.database import get_supabase
from app.crud.chat_history import archive_session
from app.services.gemini_client import get_client, make_config, FLASH_LITE

logger = structlog.get_logger(__name__)

_ARCHIVE_PROMPT = """You are summarising a chat session between a user and their AI health coach.
Write a concise 3-5 sentence summary covering:
- The main topics the user asked about
- Key data mentioned (recovery scores, sleep, tasks)
- Any decisions, plans, or actions discussed
- The overall tone / what the user seemed to need

Be specific — include numbers and task names where relevant. No bullet points, no markdown."""


async def _summarise_transcript(history: list) -> str:
    """Generate a compact LLM summary of the full conversation history."""
    if not history:
        return ""

    # Build a compact text version of the transcript
    lines = []
    for msg in history:
        role = "User" if msg.get("role") == "user" else "Coach"
        content = (msg.get("content") or "")[:500]  # cap each turn to 500 chars
        lines.append(f"{role}: {content}")

    transcript_text = "\n".join(lines[-60:])  # cap at ~60 turns to stay within token limit

    prompt = f"{_ARCHIVE_PROMPT}\n\nTranscript:\n{transcript_text}"

    try:
        client = get_client()
        config = make_config(temperature=0.2)
        response = await client.aio.models.generate_content(
            model=FLASH_LITE,
            contents=prompt,
            config=config,
        )
        return response.text.strip()
    except Exception as e:
        logger.warning("Archive summary generation failed", error=str(e))
        # Fallback: use the existing session_summary if LLM fails
        return ""


async def archive_expired_sessions() -> int:
    """
    Find all expired active sessions and archive them.
    Returns count of sessions archived.
    """
    db = get_supabase()
    now = datetime.now(timezone.utc).isoformat()

    # Find expired active sessions
    result = (
        db.table("chat_sessions")
        .select("chat_id, user_id, title, history, session_summary, created_at")
        .eq("is_active", True)
        .lt("expires_at", now)
        .execute()
    )

    sessions = result.data or []
    if not sessions:
        return 0

    logger.info("Archiving expired sessions", count=len(sessions))
    archived = 0

    for s in sessions:
        chat_id = s["chat_id"]
        user_id = s["user_id"]
        history = s.get("history") or []
        existing_summary = s.get("session_summary", "")
        title = s.get("title")

        # Derive session date from created_at
        try:
            created = datetime.fromisoformat(s["created_at"].replace("Z", "+00:00"))
            session_date = created.date().isoformat()
        except Exception:
            session_date = datetime.now(timezone.utc).date().isoformat()

        try:
            # Generate LLM summary; fall back to existing session_summary
            summary = await _summarise_transcript(history)
            if not summary and existing_summary:
                summary = existing_summary

            archive_session(
                user_id=user_id,
                chat_id=chat_id,
                title=title,
                summary=summary,
                full_transcript=history,
                session_date=session_date,
                db=db,
            )

            # Mark session inactive
            db.table("chat_sessions").update({"is_active": False}).eq("chat_id", chat_id).execute()

            archived += 1
            logger.info("Session archived", chat_id=chat_id, user_id=user_id,
                        messages=len(history))

        except Exception as e:
            logger.error("Failed to archive session", chat_id=chat_id,
                         user_id=user_id, error=str(e))

    return archived
