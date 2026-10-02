"""Three texts a day, instead of one per thing.

WHY A DIGEST AND NOT PROMPTS

The push side sends six protocol types on six separate clocks — 3.2 messages a
day per member before any reminder — and every reminder a member adds becomes
another send, forever. That is the shape that gets a thread muted.

Batching breaks the link between how much a member tracks and how often they
are interrupted. A sixth supplement adds a LINE to the morning text, not a
sixth text. Three sends a day, fixed, whatever they have configured.

It also suits the channel. One text inviting one reply — "182, slept 7h,
chicken and rice" — and the assistant already resolves several tool calls in a
single turn.

ANCHORED TO THE MEMBER'S DAY, WITH A FIXED FALLBACK

A digest at 08:00 is wrong for someone who wakes at 05:30 and wrong again for
someone who wakes at 10:00. So the windows are derived from wake and sleep
where those are known.

They usually are not: 36 of 166 profiles have wake_time and sleep_time set. So
the fallback is the majority path and has to be a real schedule rather than a
grudging default.

The grace period is the subtle part. A member who activated an hour ago may
still be mid-onboarding with real times about to arrive, and pinning them to
generic hours on day one then never revisiting is worse than waiting. So for
the first few days an unanchorable member gets nothing, and after that the
fixed schedule takes over.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

#: Local clock times used when a member's own day is unknown. Chosen to sit
#: inside the windows the push side measures best, and far enough apart that
#: three sends never read as a burst.
FIXED = {"morning": (8, 0), "afternoon": (13, 0), "evening": (20, 30)}

#: How long to wait for real wake/sleep times before giving up and using FIXED.
#: Days since the activation, not since signup — the question is how long this
#: member has had the channel, not the account.
ANCHOR_GRACE_DAYS = 3

#: Offsets from the member's own day, in minutes.
_MORNING_AFTER_WAKE = 15      # not the instant the alarm goes off
_AFTERNOON_AFTER_WAKE = 360   # ~6h in: lunch is behind them, the day is live
_EVENING_BEFORE_SLEEP = 90    # time to act on it before winding down


@dataclass(frozen=True)
class Windows:
    """Minutes since local midnight for each digest, and where they came from."""

    morning: int
    afternoon: int
    evening: int
    source: str  # "anchored" | "fixed"

    def as_dict(self) -> Dict[str, int]:
        return {"morning": self.morning, "afternoon": self.afternoon,
                "evening": self.evening}


def _hhmm_to_minutes(value: Any) -> Optional[int]:
    if not value or not isinstance(value, str):
        return None
    parts = value.split(":")
    try:
        h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    if not (0 <= h < 24 and 0 <= m < 60):
        return None
    return h * 60 + m


def _fixed_windows() -> Windows:
    return Windows(
        morning=FIXED["morning"][0] * 60 + FIXED["morning"][1],
        afternoon=FIXED["afternoon"][0] * 60 + FIXED["afternoon"][1],
        evening=FIXED["evening"][0] * 60 + FIXED["evening"][1],
        source="fixed",
    )


def resolve_windows(
    *,
    profile_wake: Any,
    profile_sleep: Any,
    activated_at: Any,
    now_utc: Optional[datetime] = None,
) -> Optional[Windows]:
    """The three send times for this member, or None to stay quiet today.

    `profile_wake` and `profile_sleep` must come from the PROFILE, not from
    UserContext. `ContextService` does `ctx.wake_time = p.get("wake_time") or
    "07:00"`, so ctx always carries a time and a real 07:00 is
    indistinguishable from the default — for 130 of 166 members that 07:00 is
    a fabrication, and anchoring to it would look anchored while being
    arbitrary.

    Returns None only while an unanchorable member is still inside the grace
    period. After that they get FIXED, so nobody is silent forever.
    """
    wake = _hhmm_to_minutes(profile_wake)
    sleep = _hhmm_to_minutes(profile_sleep)

    if wake is not None and sleep is not None:
        # A sleep time before the wake time is the next morning, which is the
        # normal case rather than an error — the evening digest is anchored off
        # the clock time either way, so no wrap arithmetic is needed.
        evening = sleep - _EVENING_BEFORE_SLEEP
        if evening < 0:
            evening += 24 * 60
        return Windows(
            morning=(wake + _MORNING_AFTER_WAKE) % (24 * 60),
            afternoon=(wake + _AFTERNOON_AFTER_WAKE) % (24 * 60),
            evening=evening % (24 * 60),
            source="anchored",
        )

    now = now_utc or datetime.now(timezone.utc)
    activated = _parse_ts(activated_at)
    if activated is not None and (now - activated) < timedelta(days=ANCHOR_GRACE_DAYS):
        # Still new. Their real wake time may be one onboarding screen away,
        # and a generic schedule set now would quietly outlive the reason for
        # it.
        return None

    return _fixed_windows()


def _parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ── the text ────────────────────────────────────────────────────────────────
#
# Plain text, because that is what Sendblue sends. Short, because it is a text
# message. Numerals for every quantity, no exclamation marks, sentence case —
# the brand voice rules apply here as much as in the app.


def _hm(hours: Optional[float]) -> Optional[str]:
    if hours is None:
        return None
    total = int(round(float(hours) * 60))
    return f"{total // 60}h {total % 60:02d}m"


def _litres(ml: Any) -> Optional[str]:
    try:
        v = int(ml)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return f"{v / 1000:.1f} L" if v >= 1000 else f"{v} ml"


def _kcal(totals: Dict[str, Any]) -> Optional[str]:
    try:
        v = float(totals.get("calories"))
    except (TypeError, ValueError):
        return None
    return f"{int(round(v)):,} kcal" if v > 0 else None


def build_morning(*, sleep_hours: Optional[float], weight_logged: bool,
                  link: Optional[str]) -> Optional[str]:
    """Last night, and what the morning is for. None when there is nothing to say."""
    lines: list[str] = []
    slept = _hm(sleep_hours)
    if slept:
        lines.append(f"Morning. You slept {slept}.")
    else:
        lines.append("Morning. How did you sleep? Reply with the hours.")

    if not weight_logged:
        lines.append("Weight too, if you are near the scale.")

    return _with_link(lines, link)


def build_afternoon(*, totals: Dict[str, Any], water_ml: Any,
                    link: Optional[str]) -> Optional[str]:
    """Midday state. Skipped when the day is already on track and silent is kinder."""
    kcal, water = _kcal(totals or {}), _litres(water_ml)

    if kcal and water:
        lines = [f"So far: {kcal} and {water}."]
    elif kcal:
        lines = [f"So far: {kcal}. Nothing logged for water yet."]
    elif water:
        lines = [f"{water} down. Nothing logged for food yet."]
    else:
        # Nothing at all by mid-afternoon is the one case worth a nudge.
        lines = ["Nothing logged yet today. What have you eaten?"]

    return _with_link(lines, link)


def build_evening(*, totals: Dict[str, Any], water_ml: Any,
                  workout_logged: bool, link: Optional[str]) -> Optional[str]:
    """The close of the day. Always sent, even when empty.

    The other two can be skipped; this one is the member's daily point of
    contact, and a channel that goes quiet on a quiet day is a channel people
    stop checking.
    """
    parts = [p for p in (_kcal(totals or {}), _litres(water_ml)) if p]
    lines = [f"Today: {' and '.join(parts)}." if parts
             else "Nothing logged today — worth catching up before bed?"]

    if not workout_logged:
        lines.append("Did you train? Reply and I will log it.")

    return _with_link(lines, link)


def _with_link(lines: list[str], link: Optional[str]) -> Optional[str]:
    if not lines:
        return None
    if link:
        lines.append(link)
    return "\n".join(lines)
