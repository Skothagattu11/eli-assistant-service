"""Live challenge moments, texted by the assistant instead of pushed.

hos-messaging-service#3. When a member's day counts, or a teammate's does, the
app's database queues the moment in `pending_social_notifications`:

    challenge_goal_reached     "Goal reached in Steps / 9,412 steps today..."
    challenge_teammate_goal    "maya hit today's goal in Steps / 2 of 4 done"

For members on this assistant (fn_is_assistant_member, hos-energy-app cc_c27:
an active Sendblue activation with consent), hos-notification-system skips the
push and leaves the row. This module texts it.

RULES, each one a test:

  Fresh or not at all   A row older than 3 hours is dropped, never sent late.
                        Same rule as the push side.
  Not at night          Outside 06:00-23:00 local the row waits; it goes out
                        in the morning if still fresh, or ages out.
  Claim, then send      The row is marked processed with a conditional UPDATE
                        before the text goes, so two scheduler instances on the
                        same tick cannot both send it. A crash between the two
                        costs one text, never a duplicate.
  Two per run           A burst (everyone finishing at once) is spread over
                        the 5-minute ticks rather than landing as five texts.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

import structlog

logger = structlog.get_logger(__name__)

TYPES = ("challenge_goal_reached", "challenge_teammate_goal", "challenge_approval_needed")
STALE_AFTER_HOURS = 3
# A teammate's workout waiting for approval doesn't go off like news: it still
# needs deciding tomorrow morning (cc_w1). The reply goes to review_workouts.
STALE_AFTER = {"challenge_approval_needed": 48}
APPROVAL_ASK = 'Reply "approve" and I\'ll count it, or "decline".'
MAX_PER_RUN = 2
WAKING_START, WAKING_END = 6, 23


def _parse_ts(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def is_stale(created_at, now: datetime, kind: Optional[str] = None) -> bool:
    """Older than the freshness window. Unparseable counts as fresh: one late
    text is better than a dropped one."""
    ts = _parse_ts(created_at)
    hours = STALE_AFTER.get(kind or "", STALE_AFTER_HOURS)
    return ts is not None and now - ts > timedelta(hours=hours)


def is_waking(local_now: datetime) -> bool:
    return WAKING_START <= local_now.hour < WAKING_END


def format_moment(row: dict) -> Optional[str]:
    """The text: the title, then the line under it. None when there is nothing
    to say (a malformed row is dropped rather than sent as 'None')."""
    extra = row.get("extra_data") or {}
    title = (extra.get("title") or "").strip()
    body = (extra.get("body") or row.get("reference_preview") or "").strip()

    # Who the teammate is to THIS member (companion C1b puts it on their own
    # row): "Sammy hit today's goal" becomes "Your wife Sammy hit today's goal".
    rel, name = (extra.get("relationship") or "").strip(), (extra.get("source_name") or "").strip()
    if rel and name and title.startswith(name):
        title = f"Your {rel} {title}"
    if not title and not body:
        return None
    if row.get("notification_type") == "challenge_approval_needed":
        body = f"{body.replace('Tap to review.', '').strip()}\n{APPROVAL_ASK}".strip()
    return f"{title}\n{body}".strip() if title and body else (title or body)


def _pending(user_id: str, db) -> list:
    return (
        db.table("pending_social_notifications")
        .select("id, notification_type, extra_data, reference_preview, created_at")
        .eq("user_id", user_id).eq("processed", False)
        .in_("notification_type", list(TYPES))
        .order("created_at")
        .limit(20)
        .execute()
    ).data or []


def _claim(row_id: str, db, now: datetime) -> bool:
    """Mark processed only if still unprocessed. True means this run owns it."""
    res = (
        db.table("pending_social_notifications")
        .update({"processed": True, "processed_at": now.isoformat()})
        .eq("id", row_id).eq("processed", False)
        .execute()
    )
    return bool(res.data)


def _is_assistant_member(user_id: str, db) -> bool:
    """The same rule the push side uses (cc_c27). False on error: then the
    push side keeps the moment, which is the safe direction."""
    try:
        return db.rpc("fn_is_assistant_member", {"p_user": user_id}).execute().data is True
    except Exception as exc:  # noqa: BLE001
        logger.warning("moments.member_check_failed", error=str(exc)[:140])
        return False


async def run(
    activations: list,
    db,
    send: Callable[[str, dict], Awaitable[bool]],
    local_now: Callable[[str], datetime],
    now: Optional[datetime] = None,
) -> int:
    """Text pending moments to assistant members. Returns how many were sent.

    `send(number, {"text": ...})` is the scheduler's _send_text; `local_now(user_id)`
    gives the member's local time. Both injected so this is testable.
    """
    now = now or datetime.now(timezone.utc)
    sent_total = 0
    for act in activations:
        user_id, number = act.get("user_id"), act.get("phone_number")
        if not user_id or not number:
            continue
        try:
            rows = _pending(user_id, db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("moments.read_failed", error=str(exc)[:140])
            continue
        if not rows or not _is_assistant_member(user_id, db):
            continue

        waking = is_waking(local_now(user_id))
        sent = 0
        for row in rows:
            if is_stale(row.get("created_at"), now, row.get("notification_type")):
                _claim(row["id"], db, now)  # drop: processed, never sent
                continue
            if not waking or sent >= MAX_PER_RUN:
                continue  # wait for morning, or the next tick
            text = format_moment(row)
            if not _claim(row["id"], db, now):
                continue  # another instance has it
            if not text:
                continue
            if await send(number, {"text": text}):
                sent += 1
                logger.info("moments.sent", kind=row.get("notification_type"))
            else:
                logger.warning("moments.send_failed", kind=row.get("notification_type"))
        sent_total += sent
    return sent_total
