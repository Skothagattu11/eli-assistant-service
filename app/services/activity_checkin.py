"""The message after a workout: how did it go, and were you outside.

WHY 30 MINUTES AFTER IT ENDED, NOT AFTER WE HEARD ABOUT IT

`user_detected_events` carries `end_time` and `created_at` separately, and they
can be hours apart — a provider batches, a phone syncs late, Strava backfills.
Asking "how did that go?" is only ever right relative to when the member finished,
so the window is measured from `end_time`. A session that syncs at midnight is
stale and gets nothing.

WHAT DECIDES INDOOR OR OUTDOOR

The app guesses from the workout's name — `isOutdoorType` matches
run/walk/cycle/bike/hike/swim/outdoor — and lets the member correct it on a
toggle. That list predates this product's actual data: Pickleball is the second
most common activity here at 138 sessions and is not in it.

The activity details are better. Across 500 real workouts:

    elevation_gain_meters > 5   Running 30/70, Hiking 4/8, EVERYTHING ELSE zero.
                                Almost no false positives.
    distance_meters             noisier than it looks. Pickleball logs 161 m and
                                Badminton 1,486 m — that is court movement, not
                                travel — so it only means anything above ~1 km.
    name keyword                the app's list, kept as the last signal.

None of it is trusted far, because the message ASKS. The signal picks the
phrasing and the default; the member's answer is what counts. That is also why
"unknown" is not a reason to stay silent — someone who played pickleball outdoors
has earned the vitamin D either way.

NO GPS, ANYWHERE

Not one of the five providers (Connect, WHOOP, Strava, Oura, Apple Watch) puts
latitude or longitude in the payload, and `zone_offset` is null on 478 of 500. So
the UV for a vitamin D estimate comes from the member's saved home location, and
every reply built from it has to say it is an estimate.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

#: How long after the END of a session to ask. Long enough to be showered and
#: sitting down, short enough that the session is still the thing they are
#: thinking about.
AFTER_END_MINUTES = 30

#: Past this, the moment has gone. A session that syncs the next morning should
#: not produce "how did that go?" about yesterday evening.
STALE_AFTER_HOURS = 6

#: Below this, it is not a session worth a message. The shortest real workout in
#: the data is 2 minutes, which is a mis-detection rather than a workout.
MIN_DURATION_SECONDS = 10 * 60

#: Elevation that cannot be gained indoors. Deliberately low: the signal is the
#: PRESENCE of elevation, not the amount, and only running and hiking have any.
OUTDOOR_ELEVATION_M = 5.0

#: Distance above which travel is real rather than court movement.
OUTDOOR_DISTANCE_M = 1000.0

#: Stems, not whole words — and that difference is a bug in the app worth
#: knowing about.
#:
#: hos-energy-app's WorkoutShareData.isOutdoorType matches
#: ['run','walk','cycle','bike','hike','swim','outdoor'] against the workout
#: name. Providers send gerunds, so:
#:
#:     "Running"  contains "run"    ✓   by luck, the stem is a prefix
#:     "Walking"  contains "walk"   ✓
#:     "Swimming" contains "swim"   ✓
#:     "Hiking"   contains "hike"   ✗   hik-ING, not hik-E
#:     "Cycling"  contains "cycle"  ✗   cycl-ING, not cycl-E
#:
#: So the app reads Hiking and Cycling as indoor. Hiking matters most: 8 sessions
#: averaging 211 minutes and 599 m of climb, which is as outdoor as it gets.
#: Elevation rescues it here when present (4 of 8), and these stems rescue the
#: rest. Worth fixing in the app too.
_APP_OUTDOOR_WORDS = ("run", "walk", "cycl", "bik", "hik", "swim", "outdoor",
                      "jog", "trail", "row")

#: Court and studio sports whose distance is movement inside a room. Named so
#: distance cannot promote them to outdoor on its own.
_COURT_SPORTS = ("pickleball", "badminton", "tennis", "squash", "basketball",
                 "volleyball", "dance", "yoga", "pilates", "treadmill")


def _f(raw: Dict[str, Any], key: str) -> Optional[float]:
    try:
        v = raw.get(key)
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def outdoor_guess(event: Dict[str, Any]) -> tuple[Optional[bool], str]:
    """(outdoor?, why). None means genuinely unknown — ask without a lean.

    Ordered by how much each signal can be trusted, strongest first.
    """
    raw = event.get("raw") or {}
    name = (event.get("name") or raw.get("name") or "").lower()

    elev = _f(raw, "elevation_gain_meters")
    if elev is not None and elev > OUTDOOR_ELEVATION_M:
        return True, f"climbed {int(elev)} m"

    is_court = any(w in name for w in _COURT_SPORTS)

    dist = _f(raw, "distance_meters")
    if dist is not None and dist > OUTDOOR_DISTANCE_M and not is_court:
        return True, f"covered {dist / 1000:.1f} km"

    if any(w in name for w in _APP_OUTDOOR_WORDS):
        return True, "the kind of session that usually is"

    if is_court:
        # Pickleball outdoors is common here, so this is a lean and not a verdict.
        return None, "could be either"

    return None, "no signal either way"


def is_due(event: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Has this session been over long enough, and not so long that it is stale."""
    now = now or datetime.now(timezone.utc)
    end = event.get("end_time")
    if isinstance(end, str):
        try:
            end = datetime.fromisoformat(end.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(end, datetime):
        return False
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)

    secs = event.get("duration_seconds") or 0
    try:
        if int(secs) < MIN_DURATION_SECONDS:
            return False
    except (TypeError, ValueError):
        return False

    age = now - end
    return timedelta(minutes=AFTER_END_MINUTES) <= age <= timedelta(hours=STALE_AFTER_HOURS)


def _minutes(event: Dict[str, Any]) -> Optional[int]:
    try:
        return int(event.get("duration_seconds") or 0) // 60 or None
    except (TypeError, ValueError):
        return None


def build_checkin(event: Dict[str, Any]) -> Optional[str]:
    """The one proactive message. None when there is nothing worth sending.

    ONE MESSAGE, AND THE REST IS A CONVERSATION

    Everything after this — indoors or out, the vitamin D estimate, logging the
    class — happens only if they reply. A member who ignores this gets nothing
    further about this session, which is what keeps a per-workout message from
    becoming the four-text sequence the digest shape exists to prevent.

    So this has to carry the whole offer in one breath: name the session so they
    know it was seen, ask how it went, and ask the one thing that unlocks the
    rest.
    """
    name = (event.get("name") or "").strip()
    if not name or name.lower() == "generic":
        name = "session"
    mins = _minutes(event)
    outdoor, _why = outdoor_guess(event)

    head = f"{mins}-minute {name}" if mins else name

    if outdoor is True:
        # The signal is good enough to assume, so confirm rather than interrogate
        # — and the confirmation is what opens the vitamin D branch.
        return (f"How did the {head} go? Looks like you were outside — "
                f"want me to work out the vitamin D you got?")

    return f"How did the {head} go? Were you indoors or outside?"
