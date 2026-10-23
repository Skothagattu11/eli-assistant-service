"""AI consent, read and written server-side.

`user_profiles.ai_consent` is 'granted' | 'declined' | NULL (never asked). The
app's "Use AI features?" sheet and Settings → AI features write it; this is the
server's one reader, so every path that hands a member's messages or health
data to Gemini or Claude asks the same question the same way.

Who treats NULL how:

  texting Eli 1:1   signing up for Eli is consent. The first message flips NULL
                    to 'granted' and that reply carries DISCLOSURE, once. The
                    flip is the marker: after it the value is never NULL again.
  background jobs   NULL is not consent. Nobody acted, so no AI.
  app routes        only 'declined' is refused; the app asks before it calls.

user_profiles.user_id is the auth id (TEXT), not user_profiles.id.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

import structlog

from app.core import database

logger = structlog.get_logger(__name__)

GRANTED, DECLINED = "granted", "declined"
#: The read failed. Not NULL: an unreadable row must never be flipped to
#: 'granted', or a DB blip would overwrite a member's 'declined'.
UNREADABLE = "unreadable"

DISCLOSURE = ("Heads-up: Eli uses AI (Google Gemini and Anthropic Claude) to read your messages "
              "and the health data you share with Entropy, never with your name. Text AI OFF "
              "anytime to stop, or use Settings → AI features in the app.")
DECLINED_REPLY = ("AI features are off for your account, so Eli can't read or answer messages. "
                  "Turn them back on by texting AI ON, or in the app under Settings → AI features.")
OFF_REPLY = ("Done, AI features are off. Eli won't read or answer your messages until you text "
             "AI ON, or turn them on in the app under Settings → AI features.")
ON_REPLY = ("Done, AI features are on. Eli uses AI (Google Gemini and Anthropic Claude) to read "
            "your messages and the health data you share with Entropy, never with your name. "
            "Text AI OFF anytime to stop.")
UNREADABLE_REPLY = "I'm having trouble reaching that right now. Try me again in a minute."

_COMMAND = re.compile(r"ai\s+(on|off)", re.I)


def get_ai_consent(user_id: str) -> Optional[str]:
    """'granted' | 'declined' | None (never asked) | UNREADABLE."""
    try:
        rows = (database.get_supabase().table("user_profiles").select("ai_consent")
                .eq("user_id", user_id).limit(1).execute()).data or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("ai_consent.read_failed", error=str(exc)[:160])
        return UNREADABLE
    value = rows[0].get("ai_consent") if rows else None
    return value if value in (GRANTED, DECLINED) else None


def set_ai_consent(user_id: str, value: str, only_if_unset: bool = False) -> bool:
    """Write it. True when a row changed. `only_if_unset` writes only over NULL,
    so of two concurrent first messages exactly one sees True."""
    try:
        q = (database.get_supabase().table("user_profiles")
             .update({"ai_consent": value, "ai_consent_at": datetime.now(timezone.utc).isoformat()})
             .eq("user_id", user_id))
        if only_if_unset:
            q = q.is_("ai_consent", "null")
        return bool(q.execute().data)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ai_consent.write_failed", error=str(exc)[:160])
        return False


def granted(user_id: str) -> bool:
    """For anything the member did not just ask for: only an explicit yes counts."""
    return get_ai_consent(user_id) == GRANTED


def command(text: str) -> Optional[str]:
    """"AI OFF" -> 'declined', "ai on" -> 'granted'. The whole message, nothing else."""
    m = _COMMAND.fullmatch((text or "").strip())
    if not m:
        return None
    return GRANTED if m.group(1).lower() == "on" else DECLINED


def handle_command(user_id: str, text: str) -> Optional[str]:
    """The confirmation to send if `text` is AI ON / AI OFF, else None."""
    value = command(text)
    if not value:
        return None
    set_ai_consent(user_id, value)
    logger.info("ai_consent.command", value=value)
    return ON_REPLY if value == GRANTED else OFF_REPLY


def for_inbound(user_id: str) -> tuple[Optional[str], bool]:
    """A member texting Eli 1:1. (reply, disclose).

    reply set   send it and stop: no model sees this message.
    disclose    answer as usual, and add DISCLOSURE to this reply.
    """
    state = get_ai_consent(user_id)
    if state == GRANTED:
        return None, False
    if state == DECLINED:
        return DECLINED_REPLY, False
    if state == UNREADABLE:
        return UNREADABLE_REPLY, False
    return None, set_ai_consent(user_id, GRANTED, only_if_unset=True)


def refuse_if_declined(user_id: Optional[str]) -> None:
    """An app route about to call a model: 403 {"ai_consent": false} if the member
    said no (or it cannot be read - unreadable consent is not consent)."""
    from fastapi import HTTPException  # noqa: PLC0415

    if user_id and get_ai_consent(user_id) in (DECLINED, UNREADABLE):
        raise HTTPException(status_code=403, detail={
            "ai_consent": False, "message": "Turn on AI features in Settings to use this."})
