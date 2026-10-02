"""Matching a workout screenshot to the session already in the member's account.

WHY THIS EXISTS

A member who texts a Strava screenshot and asks "why was my run bad?" is almost
always showing us a run we already have. The same phone synced it through Open
Wearables minutes earlier, and `user_detected_events` holds the real row — exact
duration in seconds, real elevation, the provider's own heart rate.

Reading those numbers off the pixels instead is how an assistant ends up
contradicting the member's own app. OCR sees "5.2 km" where the row says 5,247 m;
it reads 7:34 as 7:54; it cannot tell a lap pace from an average. Worse, it is
confidently wrong — there is no signal in the reply that a digit was guessed.

So the screenshot is used to IDENTIFY, and the stored event is used to ANSWER. OCR
numbers are the fallback for a session that genuinely is not in the account —
someone's partner's watch, a gym treadmill, a provider we do not integrate — and
when they are used, the reply has to say where they came from.

HOW MATCHING WORKS, AND WHY IT IS DELIBERATELY STRICT

Confirming a wrong event is worse than confirming none: answering about Tuesday's
easy jog when they asked about today's hard one produces a confident, coherent and
entirely wrong reply, and the member has no way to spot it. A miss just means the
answer is based on the picture and says so.

So two independent things have to agree — the activity and the duration — or the
screenshot has to be the only candidate in a narrow window. Duration is the
discriminator because it is the one number OCR reads reliably (it is rendered as
text, not derived) and the one that differs between two sessions of the same sport.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

#: How far back to look for the session in the picture. A screenshot is nearly
#: always shared the same day; three days covers "look at Saturday's run" without
#: opening the field up to every session of the month.
LOOKBACK_DAYS = 3

#: Durations within this of each other are the same session. Generous because a
#: screenshot may show moving time while the row holds elapsed, which differ by
#: however long they stood at a crossing.
DURATION_TOLERANCE_SECONDS = 180

#: Alone in a window this tight, a single candidate is accepted without the
#: duration agreeing — a member sharing a screenshot an hour after their only
#: session of the day is not ambiguous.
SOLE_CANDIDATE_HOURS = 6

_SPORT_ALIASES = {
    "run": "run", "running": "run", "jog": "run", "jogging": "run",
    "treadmill": "run", "trail run": "run",
    "walk": "walk", "walking": "walk", "hike": "hike", "hiking": "hike",
    "ride": "cycle", "cycling": "cycle", "cycle": "cycle", "bike": "cycle",
    "biking": "cycle", "spin": "cycle", "peloton": "cycle",
    "swim": "swim", "swimming": "swim",
    "pickleball": "pickleball", "padel": "padel", "tennis": "tennis",
    "badminton": "badminton", "squash": "squash",
    "basketball": "basketball", "soccer": "soccer", "football": "soccer",
    "yoga": "yoga", "pilates": "pilates",
    "strength": "strength", "strength training": "strength", "weights": "strength",
    "lifting": "strength", "gym": "strength", "workout": None, "activity": None,
}


def sport_of(name: Optional[str]) -> Optional[str]:
    """A comparable sport from a provider's or an app's label.

    None means "no opinion" — either unreadable, or a generic word like "Workout"
    that matches everything and therefore must match nothing.
    """
    if not name:
        return None
    low = re.sub(r"[^a-z ]", " ", str(name).lower()).strip()
    if not low:
        return None
    if low in _SPORT_ALIASES:
        return _SPORT_ALIASES[low]
    # Substring, longest alias first, so "trail run" beats "run".
    for alias in sorted(_SPORT_ALIASES, key=len, reverse=True):
        if alias in low:
            return _SPORT_ALIASES[alias]
    return None


def parse_duration(text: Optional[str]) -> Optional[int]:
    """Seconds from whatever a fitness app printed.

    Handles "1:23:45", "42:30", "42 min", "1h 23m", "1h23m", "90m", "42m 30s".
    Returns None rather than a guess — a duration invented here would be compared
    against a real one and could confirm the wrong session.
    """
    if not text:
        return None
    s = str(text).strip().lower()

    # Clock forms first: 1:23:45 or 42:30. Ambiguous on its own — 42:30 could be
    # 42m30s or 42h30m — but no workout runs for 42 hours, so m:s is right.
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if clock:
        a, b, c = clock.group(1), clock.group(2), clock.group(3)
        if c is not None:
            return int(a) * 3600 + int(b) * 60 + int(c)
        return int(a) * 60 + int(b)

    # Units longest-first, or "hrs" matches as "h" and leaves "rs" behind. The
    # trailing lookahead is (?![a-z]) and not \b because "1h23m" has no word
    # boundary between the h and the 2 — with \b that reads as 23 minutes, losing
    # the hour silently.
    total, found = 0, False
    for value, unit in re.findall(
        r"(\d+(?:\.\d+)?)\s*(hours|hour|hrs|hr|h|minutes|minute|mins|min|m|seconds|second|secs|sec|s)(?![a-z])",
        s,
    ):
        v = float(value)
        if unit.startswith("h"):
            total += v * 3600
        elif unit.startswith("s"):
            total += v
        else:
            total += v * 60
        found = True
    if found:
        return int(total)

    # A bare number in a field labelled duration is minutes — that is how every
    # app prints it.
    bare = re.fullmatch(r"(\d{1,3})(?:\.\d+)?", s)
    if bare:
        return int(bare.group(1)) * 60
    return None


#: Numbers only a workout screen shows. Calories are deliberately absent: a
#: nutrition screen is mostly calories, so counting them as evidence of a workout
#: is how a food log gets mistaken for a run.
_WORKOUT_FIELDS = ("duration", "distance", "pace", "elevation", "avg_hr",
                   "max_hr", "heart_rate", "speed", "cadence", "power")


def _looks_like_a_workout(details: Dict[str, Any]) -> bool:
    """Is there anything here that only a workout screen would show?

    Used to decide whether an unidentifiable screenshot may be matched to a
    session at all. Returning False means the answer comes from the picture, which
    is always safe; returning True on a nutrition screen is not.
    """
    if details.get("duration_text") or details.get("time_text"):
        return True
    shown = details.get("as_shown")
    if not isinstance(shown, dict):
        return False
    return any(
        any(f in str(key).lower() for f in _WORKOUT_FIELDS)
        for key, value in shown.items() if value not in (None, "")
    )


def _ended(ev: Dict[str, Any]) -> Optional[datetime]:
    raw = ev.get("end_time")
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def candidates(user_id: str, db: Any, days: int = LOOKBACK_DAYS) -> List[Dict[str, Any]]:
    """Recent workouts, newest first. Read-only."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        return (
            db.table("user_detected_events")
            .select("id, name, start_time, end_time, duration_seconds, raw")
            .eq("user_id", user_id).eq("category", "workout")
            .gte("end_time", since)
            .order("end_time", desc=True).limit(25).execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("screenshot_match.events_read_failed", error=str(exc)[:160])
        return []


def match(details: Dict[str, Any], events: List[Dict[str, Any]],
          now: Optional[datetime] = None) -> tuple[Optional[Dict[str, Any]], str]:
    """(event, why). None means answer from the picture and say so.

    `details` is photo_reader's `workout_screenshot` extraction.
    """
    now = now or datetime.now(timezone.utc)
    if not events:
        return None, "no recent sessions in their account"

    shot_sport = sport_of(details.get("activity"))
    shot_secs = parse_duration(
        details.get("duration_text")
        or (details.get("as_shown") or {}).get("duration"))

    # Same sport, and the durations agree. Two independent signals, which is what
    # makes a confident answer safe.
    if shot_sport and shot_secs:
        for ev in events:
            if sport_of(ev.get("name")) != shot_sport:
                continue
            ev_secs = ev.get("duration_seconds")
            try:
                ev_secs = int(ev_secs) if ev_secs is not None else None
            except (TypeError, ValueError):
                ev_secs = None
            if ev_secs and abs(ev_secs - shot_secs) <= DURATION_TOLERANCE_SECONDS:
                return ev, f"{shot_sport} of about {shot_secs // 60} minutes"

    # Sport agrees and it is the only session of that sport in the window.
    if shot_sport:
        same = [e for e in events if sport_of(e.get("name")) == shot_sport]
        if len(same) == 1:
            return same[0], f"their only recent {shot_sport}"

    # Nothing readable about the sport, but one session just ended. A member
    # sharing a screenshot right after their only recent workout is not ambiguous.
    #
    # Gated on the screenshot actually LOOKING like a workout, because "no
    # readable sport" covers two very different situations: a workout screenshot
    # whose title did not parse, and a screenshot that was never a workout at all.
    #
    # The second one is real. A screenshot of a food log classifies as
    # `workout_screenshot` often enough — it is an app screen full of numbers —
    # and `sport_of("Food Log")` is None, so without this guard a member sharing
    # their calorie total gets told about their run, with the run's real figures
    # attached. That answer is coherent, sourced and about the wrong thing
    # entirely.
    #
    # A workout screen shows at least one of time, distance, pace, climb or heart
    # rate. A nutrition screen shows calories and macros and none of these.
    if not shot_sport and _looks_like_a_workout(details):
        recent = [e for e in events
                  if (_ended(e) or now - timedelta(days=99))
                  >= now - timedelta(hours=SOLE_CANDIDATE_HOURS)]
        if len(recent) == 1:
            return recent[0], "the only session in the last few hours"

    if shot_sport:
        return None, f"no {shot_sport} in their account that matches"
    return None, "could not tell which session this is"


def describe(ev: Dict[str, Any]) -> Dict[str, Any]:
    """The stored event, flattened for the model.

    Named so the model cannot confuse these with the screenshot's numbers: every
    key says it came from their account. Without that separation the two sets of
    figures arrive as one undifferentiated blob and the reply mixes them.
    """
    raw = ev.get("raw") or {}

    def _num(key):
        v = raw.get(key)
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    secs = ev.get("duration_seconds")
    try:
        secs = int(secs) if secs is not None else None
    except (TypeError, ValueError):
        secs = None

    out = {
        "source": "their account (synced from their device)",
        "activity": ev.get("name"),
        "ended_at": ev.get("end_time"),
        "duration_minutes": round(secs / 60) if secs else None,
    }
    for key, label in (("distance_meters", "distance_meters"),
                       ("elevation_gain_meters", "elevation_gain_meters"),
                       ("average_heart_rate", "average_heart_rate"),
                       ("max_heart_rate", "max_heart_rate"),
                       ("calories", "calories"),
                       ("active_calories", "active_calories")):
        v = _num(key)
        if v is not None:
            out[label] = round(v, 1)
    return {k: v for k, v in out.items() if v is not None}
