"""Meals a member was shown and never confirmed — one nudge, one last call.

Companion A2 (docs/2026-10-12-companion-relationships-and-drafts.md). Members
text a meal, get "Good to log?", and move on believing it was logged. The reply
itself now asks about an older draft (assistant._with_draft_reminder); this is
for the member who never texts again that day.

RULES, each one a test:

  One nudge         45 minutes after the draft, once, while it is still open.
                    Not if the assistant already reminded them inline in the
                    last 45 minutes — that would be the same sentence twice.
  One last call     From 21:30 local, every draft still open from today, in one
                    text. Never per draft.
  Never at night    06:00-23:00 local only. Outside it, nothing is sent.
  Not mid-thread    No text while the member has messaged in the last 10
                    minutes: they are talking to the assistant, which sees the
                    draft and asks itself.
  Expire, never log A draft from an earlier day is closed as `expired`. Nothing
                    is ever logged without a yes.
  Claim, then send  nudged_at / last_call_at are stamped with a conditional
                    UPDATE before the text goes, so two scheduler instances
                    cannot both send it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, List, Optional

import structlog

from app.crud import meal_drafts

logger = structlog.get_logger(__name__)

NUDGE_AFTER_MIN = 45
LAST_CALL = (21, 30)
WAKING_START, WAKING_END = 6, 23
QUIET_AFTER_INBOUND_MIN = 10


def _ts(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _name(d: dict) -> str:
    from app.services.assistant import _meal_name  # noqa: PLC0415

    return _meal_name(meal_drafts.summary(d)["title"])


def _label(d: dict) -> str:
    s = meal_drafts.summary(d)
    return _name(d) + (f" ({s['calories']} kcal)" if s["calories"] is not None else "")


def nudge_text(drafts: List[dict]) -> str:
    if len(drafts) == 1:
        return f"Still not logged from earlier: {_label(drafts[0])}. Want me to log it?"
    names = ", ".join(_name(d) for d in drafts)
    return f"{len(drafts)} meals from earlier aren't logged yet: {names}. Want me to log them?"


def last_call_text(drafts: List[dict]) -> str:
    if len(drafts) == 1:
        return f"Before the day closes: {_label(drafts[0])} isn't logged. Log it, or let it go?"
    names = ", ".join(_name(d) for d in drafts)
    return (f"Before the day closes, {len(drafts)} meals aren't logged: {names}. "
            "Log them, or let them go?")


def due_nudges(drafts: List[dict], now: datetime) -> List[dict]:
    out = []
    for d in drafts:
        created = _ts(d.get("created_at"))
        if not created or d.get("nudged_at") or d.get("last_call_at"):
            continue
        if now - created < timedelta(minutes=NUDGE_AFTER_MIN):
            continue
        reminded = _ts(d.get("reminded_at"))
        if reminded and now - reminded < timedelta(minutes=NUDGE_AFTER_MIN):
            continue
        out.append(d)
    return out


def _recently_active(user_id: str, db, now: datetime) -> bool:
    """The member texted in the last few minutes. False on error: one text
    that lands mid-thread is better than a meal nobody asks about."""
    try:
        from app.crud.sessions import get_active_session  # noqa: PLC0415

        s = get_active_session(user_id, db) or {}
        ts = _ts(s.get("updated_at"))
        return bool(ts and now - ts < timedelta(minutes=QUIET_AFTER_INBOUND_MIN))
    except Exception:  # noqa: BLE001
        return False


async def run(
    activations: list,
    db,
    send: Callable[[str, dict], Awaitable[bool]],
    local_now: Callable[[str], datetime],
    now: Optional[datetime] = None,
) -> int:
    """Nudge assistant members about unconfirmed meals. Returns texts sent."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    for act in activations:
        user_id, number = act.get("user_id"), act.get("phone_number")
        if not user_id or not number:
            continue
        try:
            drafts = meal_drafts.open_drafts(user_id, db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("nudges.read_failed", error=str(exc)[:140])
            continue
        if not drafts:
            continue

        local = local_now(user_id)
        today = local.date().isoformat()

        # Yesterday's drafts close, whatever the hour. Never logged.
        live = []
        for d in drafts:
            if str(d.get("log_date")) < today:
                meal_drafts.close(user_id, db, d, "expired", reason="day_over")
            else:
                live.append(d)
        if not live or not (WAKING_START <= local.hour < WAKING_END):
            continue
        if _recently_active(user_id, db, now):
            continue

        if (local.hour, local.minute) >= LAST_CALL:
            due = [d for d in live if not d.get("last_call_at")]
            claimed = [d for d in due if meal_drafts.mark(db, d, "last_call_at")]
            if claimed and await send(number, {"text": last_call_text(claimed)}):
                sent += 1
                for d in claimed:
                    meal_drafts.event("last_call", user_id, d)
            continue

        claimed = [d for d in due_nudges(live, now) if meal_drafts.mark(db, d, "nudged_at")]
        if claimed and await send(number, {"text": nudge_text(claimed)}):
            sent += 1
            for d in claimed:
                meal_drafts.event("nudged", user_id, d)
    return sent
