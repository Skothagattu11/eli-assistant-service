"""Sun the member already had, by text (cc_s1): "I was out 10 to 10:30".

fn_log_past_sun_as saves the window to their sun log, marked as hand-entered,
so it shows in their sun log and vitamin D at once. In a Sunlight challenge it
counts the way a hand-logged workout does: at once when they are alone in it
or the challenge trusts hand entries, otherwise once someone else approves it
(review_workouts, which lists sunlight next to workouts).

The vitamin D estimate comes from the UV at their saved home location, and the
estimator only has TODAY's UV, so an earlier day is logged with the minutes and
no estimate rather than with another day's sun.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import structlog

from app.services import workout_reviews

logger = structlog.get_logger()

_HHMM = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*$")


def _clock(s: Optional[str]) -> Optional[Tuple[int, int]]:
    m = _HHMM.match(s or "")
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    return (h, mi) if 0 <= h <= 23 and 0 <= mi <= 59 else None


def window(day: str, start: Optional[str], end: Optional[str], minutes: Optional[int],
           tz_name: str) -> Tuple[Optional[datetime], Optional[datetime], Optional[str]]:
    """(start, end, None), or (None, None, what to ask). Times are the member's
    clock on `day`; any two of start, end and minutes make a window."""
    tz = ZoneInfo(tz_name)
    d = date.fromisoformat(day)
    s, e = _clock(start), _clock(end)
    if (start and not s) or (end and not e):
        return None, None, "the times as HH:MM on a 24h clock"
    at = lambda hm: datetime(d.year, d.month, d.day, hm[0], hm[1], tzinfo=tz)  # noqa: E731
    if s and e:
        a, b = at(s), at(e)
    elif s and minutes:
        a = at(s)
        b = a + timedelta(minutes=int(minutes))
    elif e and minutes:
        b = at(e)
        a = b - timedelta(minutes=int(minutes))
    else:
        return None, None, "when it started and when it ended (or how long it was)"
    return a, b, None


def _error(exc: Exception) -> str:
    """The database's refusal in its own words ("You already have sun logged in
    that time"), which is something the member can act on."""
    msg = getattr(exc, "message", None) or str(exc)
    if isinstance(msg, str) and "'message'" in msg:
        m = re.search(r"'message': '([^']+)'", msg)
        msg = m.group(1) if m else msg
    return str(msg)[:160]


async def log(user_id: str, db: Any, *, day: str, today: str, tz_name: str,
              start: Optional[str], end: Optional[str], minutes: Optional[int],
              estimate: Optional[Callable[[datetime, datetime], Awaitable[Optional[Dict[str, Any]]]]] = None
              ) -> Dict[str, Any]:
    a, b, ask = window(day, start, end, minutes, tz_name)
    if ask:
        return {"logged": False, "ask": ask}
    assert a is not None and b is not None

    iu = uv = None
    if estimate is not None and day == today:
        try:
            est = await estimate(a, b) or {}
            if est.get("available"):
                iu, uv = est.get("iu"), est.get("avg_uv")
        except Exception as exc:  # noqa: BLE001 - the minutes still count without it
            logger.info("past_sun.estimate_failed", error=str(exc)[:140])

    try:
        sid = db.rpc("fn_log_past_sun_as", {
            "p_user": user_id, "p_started": a.isoformat(), "p_ended": b.isoformat(),
            "p_iu": iu, "p_uv": uv}).execute().data
    except Exception as exc:  # noqa: BLE001
        return {"logged": False, "error": _error(exc)}

    mins = int((b - a).total_seconds() // 60)
    out: Dict[str, Any] = {
        "logged": "sunlight", "day": day,
        "from": a.strftime("%H:%M"), "to": b.strftime("%H:%M"), "minutes": mins,
        "challenges": workout_reviews.sun_routes(user_id, sid, db),
    }
    if iu:
        out["vitamin_d_iu"] = round(iu)
        out["note"] = "Vitamin D is estimated from the UV at their saved home area; say it is an estimate, once."
    elif day != today:
        out["note"] = "No vitamin D estimate for an earlier day; the minutes are what the challenge counts."
    return out
