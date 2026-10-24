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
import re

import structlog
from datetime import datetime, timedelta, timezone

from app.core.database import get_supabase
from app.crud.chat_history import archive_session
from app.crud.sessions import redact_tokens
from app.services import ai_consent, ai_gateway
from app.services.gemini_client import get_client, make_config, FLASH_LITE

logger = structlog.get_logger(__name__)

# This summary is not only a record. The assistant reads the last week of them
# on every turn (assistant.build_memory), so it is the member's long-term memory
# — write what a person who remembered the conversation would carry forward.
_ARCHIVE_PROMPT = """You are summarising one day of chat between a member and their Entropy assistant.
Another assistant will read this tomorrow as its memory of the member, so write
what it needs to pick up where this left off. In 3-6 sentences cover:
- What they logged or asked to change (foods, water, weight, classes), with numbers
- Anything they told you about themselves: preferences, goals, routines,
  injuries, foods they avoid, how they like to be talked to
- Anything left open: a question you asked that they did not answer, something
  they said they would do, an offer they accepted
- What they seemed to need from the conversation

Be specific and factual. Never include links, codes or tokens, and never their
name, email, phone number, address or birthday. Never write down a wearable
reading (sleep hours, HRV, heart rate, recovery, steps, strain, stress, SpO2,
temperature): say what the conversation was about ("talked about a poor week of
sleep"), not the numbers. No bullet points, no markdown."""


# Wearable readings must not settle into memory. This summary is fed back to
# the model every turn for weeks, and Garmin's terms (privacy policy §7) bar
# building an AI knowledge base from their data. The prompt asks; this checks.
_WEARABLE = re.compile(
    r"\b(hrv|heart rate|rhr|bpm|pulse|sleep|slept|recovery|readiness|strain|stress|"
    r"body battery|spo2|oxygen|temperature|temp|respirat\w*|steps?|vo2)\b", re.I)
_READING = re.compile(
    r"\b\d+(?:[.:,]\d+)?\s*(?:h\d{1,2}(?:m(?:in)?)?|h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|ms|bpm|%|k|steps|°\s*[cf]?|"
    r"degrees)?(?:\s*\d+\s*m(?:in)?s?)?(?![\w])", re.I)


def strip_wearable_numbers(summary: str) -> str:
    """Numbers out of every sentence that mentions a wearable signal. Food,
    water and weight sentences keep theirs: the member typed those themselves."""
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", summary or ""):
        if _WEARABLE.search(sentence) and re.search(r"\d", sentence):
            sentence = re.sub(r"\s{2,}", " ", _READING.sub("", sentence)).replace(" ,", ",").replace(" .", ".")
        out.append(sentence)
    return " ".join(out).strip()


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
        return strip_wearable_numbers(response.text.strip())
    except Exception as e:
        logger.warning("Archive summary generation failed", error=str(e))
        # Fallback: use the existing session_summary if LLM fails
        return ""


def _session_date(s: dict) -> str:
    """The member's local date the session covered.

    A session expires at the member's midnight, so the instant twelve hours
    before expiry falls on their day in UTC for any offset within ±12h. The UTC
    date of created_at did not: a New York evening chat started after 8pm
    landed on tomorrow.
    """
    try:
        expires = datetime.fromisoformat(s["expires_at"].replace("Z", "+00:00"))
        return (expires - timedelta(hours=12)).date().isoformat()
    except Exception:
        try:
            created = datetime.fromisoformat(s["created_at"].replace("Z", "+00:00"))
            return created.date().isoformat()
        except Exception:
            return datetime.now(timezone.utc).date().isoformat()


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
        .select("chat_id, user_id, title, history, session_summary, created_at, expires_at")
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

        # Claim it before the slow part. Cloud Run runs up to three instances,
        # each with this job, and an unclaimed session would be summarised and
        # inserted into chat_history once per instance. Only the instance whose
        # update flips is_active owns it.
        try:
            claimed = (
                db.table("chat_sessions").update({"is_active": False})
                .eq("chat_id", chat_id).eq("is_active", True).execute()
            ).data
        except Exception as e:
            logger.error("Failed to claim session", chat_id=chat_id, error=str(e))
            continue
        if not claimed:
            continue

        # Reminders open a session every day whether or not anyone replies.
        # An empty day is not worth a row, and it would take one of the week's
        # slots in the assistant's memory.
        if not any(m.get("role") == "user" for m in history):
            continue

        # Sessions written before redaction existed still hold live link tokens.
        history = [{**m, "content": redact_tokens(m.get("content") or "")} for m in history]
        session_date = _session_date(s)

        try:
            # Generate LLM summary; fall back to existing session_summary.
            # Only with an explicit AI yes: a nightly job is nobody's request,
            # so NULL is not consent here (ai_consent.py).
            summary = ""
            if ai_consent.granted(user_id):
                with ai_gateway.use_subject(user_id, "summary", background=True):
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

            archived += 1
            logger.info("Session archived", chat_id=chat_id, user_id=user_id,
                        messages=len(history))

        except Exception as e:
            logger.error("Failed to archive session", chat_id=chat_id,
                         user_id=user_id, error=str(e))
            # Hand it back so the next run retries, rather than leaving a day
            # that is neither active nor archived.
            try:
                db.table("chat_sessions").update({"is_active": True}).eq("chat_id", chat_id).execute()
            except Exception:
                pass

    return archived
