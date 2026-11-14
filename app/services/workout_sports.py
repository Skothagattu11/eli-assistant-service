"""The sport a typed workout is recorded under.

Workout challenges count a workout by matching its recorded name against the
challenge's pattern (club_goals target / pillar `category_pattern`, e.g.
`\\m(pickleball)`, `\\m(run|jog|…)`, `\\m(strength|weight|…)`), in
fn_cc_route_workout. Eli used to record the member's words as typed, so
"pickle ball" (2026-11-14) missed a pickleball challenge the member was in:
the pattern wants the one word.

So the workout is recorded under a canonical sport. The model chooses it from
what the member meant (the `sport` argument of log_workout); `canonical_sport`
is the fallback when it does not, and the check that what it chose is real.
Every name here matches the challenge patterns in use (checked against
club_goals 2026-11-14).
"""
from __future__ import annotations

import asyncio
import re
from typing import Optional

#: The names a workout can be recorded under. "Other" keeps the member's words.
SPORTS = [
    "Running", "Walking", "Hiking", "Cycling", "Swimming",
    "Strength training", "HIIT", "Yoga", "Pilates",
    "Pickleball", "Tennis", "Padel", "Badminton", "Squash",
    "Basketball", "Soccer", "Volleyball", "Other",
]

# Spelling-insensitive keys: lowercase, spaces and hyphens removed, so
# "pickle ball", "Pickle-ball" and "pickleball" are one key.
_ALIASES = {
    "run": "Running", "running": "Running", "jog": "Running", "jogging": "Running",
    "treadmill": "Running", "trailrun": "Running", "sprint": "Running",
    "5k": "Running", "10k": "Running", "marathon": "Running",
    "walk": "Walking", "walking": "Walking",
    "hike": "Hiking", "hiking": "Hiking",
    "ride": "Cycling", "cycling": "Cycling", "cycle": "Cycling", "bike": "Cycling",
    "biking": "Cycling", "spin": "Cycling", "peloton": "Cycling",
    "swim": "Swimming", "swimming": "Swimming",
    "strength": "Strength training", "strengthtraining": "Strength training",
    "weights": "Strength training", "weightlifting": "Strength training",
    "lifting": "Strength training", "lift": "Strength training",
    "crossfit": "Strength training", "legday": "Strength training",
    "upperbody": "Strength training", "lowerbody": "Strength training",
    "fullbody": "Strength training", "kettlebell": "Strength training",
    "hiit": "HIIT", "bootcamp": "HIIT", "circuit": "HIIT",
    "yoga": "Yoga", "pilates": "Pilates",
    "pickleball": "Pickleball", "pickle": "Pickleball", "dinks": "Pickleball",
    "tennis": "Tennis", "padel": "Padel", "badminton": "Badminton", "squash": "Squash",
    "basketball": "Basketball", "hoops": "Basketball",
    "soccer": "Soccer", "football": "Soccer", "volleyball": "Volleyball",
}
_BY_LOWER = {s.lower(): s for s in SPORTS}


def _key(text: str) -> str:
    return re.sub(r"[\s\-_]+", "", text.lower())


def canonical_sport(text: Optional[str]) -> Optional[str]:
    """The sport in a member's words, or None when it names none.

    Whole phrase first, then each word and each adjacent pair of words, so
    "pickle ball doubles" finds "pickleball" and "45 min run" finds "run".
    """
    if not text or not text.strip():
        return None
    whole = _key(text)
    if whole in _ALIASES:
        return _ALIASES[whole]
    words = [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w]
    for a, b in zip(words, words[1:]):  # "pickle ball", "leg day", "upper body"
        if a + b in _ALIASES:
            return _ALIASES[a + b]
    for w in words:
        if w in _ALIASES:
            return _ALIASES[w]
    return None


#: `\m(pickleball|paddle)` -> ["pickleball", "paddle"]. A pattern that is not a
#: simple word list ("." = any workout) is reported as None: anything counts.
_WORD_LIST = re.compile(r"^\\m\(([^()]+)\)$")


def _sports_in(pattern: Optional[str]) -> Optional[list[str]]:
    if not pattern:
        return None
    m = _WORD_LIST.match(pattern.strip())
    if not m:
        return None
    return [w.replace("[- ]?", " ").strip() for w in m.group(1).split("|") if w.strip()]


def workout_rules(target: Optional[dict]) -> list[dict]:
    """What a challenge counts as a workout, from its club_goals.target.

    [{"label": "Play", "sports": ["pickleball"], "min_minutes": 20}] for a
    routine's workout pillars; one entry for a workout challenge with a
    top-level pattern. sports None = any workout. [] = no workout target.
    """
    t = target or {}
    out = []
    for p in t.get("pillars") or []:
        if p.get("object") == "workout" or p.get("metric_type") == "workout_sessions":
            out.append({"label": p.get("label") or "Workout",
                        "sports": _sports_in(p.get("category_pattern")),
                        "min_minutes": p.get("min_session")})
    if not out and (t.get("category_pattern") or t.get("metric_type") == "workout_sessions"):
        out.append({"label": "Workouts", "sports": _sports_in(t.get("category_pattern")),
                    "min_minutes": t.get("min_session")})
    return out


async def attach_workout_rules(challenges: list[dict]) -> None:
    """Add `workoutRules` to each challenge (in place), read from club_goals.

    The active-challenges endpoint gives a routine's targets by label and
    minutes but not which sports count, so Eli knew Rally Strong had a "Play"
    target without knowing it meant pickleball. Best-effort: on any failure
    the challenges are left as they were.
    """
    ids = [c["id"] for c in challenges if c.get("id")]
    if not ids:
        return
    try:
        from app.core.database import get_supabase  # noqa: PLC0415

        def _read():
            return (get_supabase().table("club_goals").select("id, target")
                    .in_("id", ids).execute().data) or []

        rows = await asyncio.to_thread(_read)  # the client is sync; keep the loop free
    except Exception:  # noqa: BLE001
        return
    by_id = {r["id"]: workout_rules(r.get("target")) for r in rows}
    for c in challenges:
        rules = by_id.get(c.get("id"))
        if rules:
            c["workoutRules"] = rules


def describe_rules(rules: list[dict]) -> str:
    """"Play = pickleball, 20+ min" — one line for the prompt."""
    parts = []
    for r in rules:
        what = " or ".join(r["sports"]) if r.get("sports") else "any workout"
        mins = f", {int(r['min_minutes'])}+ min" if r.get("min_minutes") else ""
        parts.append(f"{r['label']} = {what}{mins}")
    return "; ".join(parts)


def recorded_name(sport: Optional[str], activity: str) -> str:
    """What the workout row is named: the chosen sport when it is one of
    SPORTS (whatever its casing), else the sport found in their words, else
    their words as typed."""
    chosen = _BY_LOWER.get((sport or "").strip().lower())
    if chosen and chosen != "Other":
        return chosen
    return canonical_sport(activity) or activity.strip()
