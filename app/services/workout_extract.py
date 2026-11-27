"""Reading a workout off a screenshot, for "Log from a screenshot" in the app.

WHY A SECOND READER, WHEN photo_reader ALREADY SEES WORKOUT SCREENSHOTS

photo_reader's `workout_screenshot` read exists to IDENTIFY a session so the
assistant can answer from the row already in the member's account; it copies
every number verbatim and never converts one. This one exists to LOG a session
that is not in the account (a treadmill, a friend's watch, an app we do not
integrate), so it has to come back as numbers the app can save.

THE MODEL TRANSCRIBES, THIS FILE CONVERTS

The model is asked for each value as printed ("5.2", "mi"; "45:12") plus its own
confidence. Units, durations and paces are converted here, deterministically,
because a model asked to convert miles to metres is a model that can get it
wrong without saying so. Every number is then checked against what a human body
can do; one that fails is dropped (null, confidence 0) rather than clamped into
something plausible-looking, because a plausible wrong number is the worst kind.

Nothing here calls the model: `validate` is a pure function of the model's JSON,
which is what the tests exercise.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from app.services.workout_sports import SPORTS, canonical_sport

#: The fields a confirm sheet shows, in the order it shows them.
FIELDS = (
    "sport", "start_local", "duration_s", "distance_m", "pace_s_per_km",
    "avg_hr", "max_hr", "calories", "elevation_gain_m", "source_app",
)

#: Below this the model is not sure the picture is a workout at all.
MIN_WORKOUT_CONFIDENCE = 0.5

#: Plausible ranges. Generous on purpose: an ultra is 100+ km, a long hike is
#: 12 h, a day in the mountains climbs 3,000 m. Outside these it is a misread.
BOUNDS = {
    "duration_s": (30, 24 * 3600),
    "distance_m": (10, 400_000),
    "pace_s_per_km": (60, 60 * 60),      # 1:00 /km (a fast bike) to 60:00 /km
    "avg_hr": (30, 230),
    "max_hr": (40, 240),
    "calories": (1, 15_000),
    "elevation_gain_m": (0, 10_000),
}

_KNOWN_APPS = {
    "strava": "Strava", "garmin": "Garmin", "garmin connect": "Garmin", "whoop": "WHOOP",
    "oura": "Oura", "apple": "Apple Fitness", "apple fitness": "Apple Fitness",
    "apple health": "Apple Health", "apple watch": "Apple Fitness", "fitness": "Apple Fitness",
    "nike": "Nike Run Club", "nike run club": "Nike Run Club", "nrc": "Nike Run Club",
    "peloton": "Peloton", "fitbit": "Fitbit", "polar": "Polar", "coros": "COROS",
    "suunto": "Suunto", "zwift": "Zwift", "runna": "Runna", "ladder": "Ladder",
    "samsung health": "Samsung Health", "google fit": "Google Fit", "wahoo": "Wahoo",
    "map my run": "MapMyRun", "mapmyrun": "MapMyRun", "treadmill": "Treadmill",
}

PROMPT = """You are reading ONE screenshot to log a workout. Return ONE JSON object, no markdown.

First decide whether the image shows ONE workout or activity that already happened,
from a fitness app, a watch, or a gym machine display (Strava, Garmin, Apple Fitness,
WHOOP, Oura, Nike Run Club, Peloton, a treadmill screen...). It must show at least one
of: duration, distance, pace, heart rate, calories for that session, or elevation.
NOT a workout: a food or calorie log, a macro ring, a weight chart, a sleep score, a
day's step count, a training plan or schedule, a list of many workouts, a social post
with no stats, a photo of a person, anything else.

{
  "is_workout": true | false,
  "workout_confidence": 0.0-1.0,
  "reason": "if not a workout: 3-8 words on what it is, else null",
  "sport":      {"text": "activity as the app names it, e.g. Morning Run, Outdoor Cycle", "confidence": 0-1},
  "start_date": {"text": "date as shown, verbatim, e.g. 'Today', 'Yesterday', 'Nov 24, 2026', 'Mon 24/11'", "iso": "YYYY-MM-DD or null", "confidence": 0-1},
  "start_time": {"text": "START time as shown, verbatim, e.g. '7:02 AM'", "hhmm": "HH:MM 24h or null", "confidence": 0-1},
  "duration":   {"text": "as shown, e.g. '45:12', '1:02:33', '1h 2m', '45 min'", "confidence": 0-1},
  "distance":   {"value": number, "unit": "km|mi|m|yd", "confidence": 0-1},
  "pace":       {"text": "AVERAGE pace as shown, e.g. '5:12 /km', '8:22 /mi'", "confidence": 0-1},
  "speed":      {"value": number, "unit": "km/h|mph", "confidence": 0-1},
  "avg_hr":     {"value": number, "confidence": 0-1},
  "max_hr":     {"value": number, "confidence": 0-1},
  "calories":   {"value": number, "confidence": 0-1},
  "elevation":  {"value": number, "unit": "m|ft", "confidence": 0-1},
  "source_app": {"text": "app or device name if a logo, name or layout makes it clear, else null", "confidence": 0-1}
}

Rules:
- Use null for any field that is not visible. NEVER estimate, compute or infer a
  missing value: no pace from distance and time, no calories from duration.
- Copy numbers as printed. Do not convert units or round.
- Use the session's AVERAGE pace, speed and heart rate, never a lap, split or
  "best" value. Elevation means total GAIN / climb, not max altitude.
- "Duration" is the session's total or moving time, not a lap time or time of day.
- For start_date iso: today's date for the member is {today}. Resolve "Today",
  "Yesterday" and weekday names against it; if no year is shown, use the most
  recent such date that is not in the future. null if no date is shown.
- If a time range is shown ("7:02 - 7:47 AM"), start_time is the first one.
- confidence is how sure you are you READ that field correctly from the picture.
"""


def prompt(today: date) -> str:
    return PROMPT.replace("{today}", today.isoformat())


# ── parsing what the model transcribed ──────────────────────────────────────


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"-?\d[\d,]*(?:\.\d+)?", v)
        if m:
            try:
                return float(m.group().replace(",", ""))
            except ValueError:
                return None
    return None


def _conf(block: Any) -> float:
    c = _num(block.get("confidence")) if isinstance(block, dict) else None
    if c is None:
        return 0.5
    if c > 1:  # a model answering in percent
        c = c / 100
    return round(min(max(c, 0.0), 1.0), 2)


def parse_clock(text: Optional[str]) -> Optional[int]:
    """'45:12' -> 2712, '1:02:33' -> 3753, '1h 2m 5s' -> 3725, '45 min' -> 2700."""
    if not text or not isinstance(text, str):
        return None
    t = text.strip().lower()
    m = re.search(r"(\d+):(\d{1,2}):(\d{1,2})", t)
    if m:
        h, mi, s = (int(x) for x in m.groups())
        return h * 3600 + mi * 60 + s if mi < 60 and s < 60 else None
    m = re.search(r"(\d+):(\d{1,2})(?:\.\d+)?", t)
    if m:
        mi, s = int(m.group(1)), int(m.group(2))
        return mi * 60 + s if s < 60 else None
    total, found = 0, False
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", t):
        found = True
        n = float(amount)
        if unit.startswith("h"):
            total += n * 3600
        elif unit.startswith("m"):
            total += n * 60
        else:
            total += n
    return int(round(total)) if found else None


def parse_pace(text: Optional[str]) -> Optional[int]:
    """'5:12 /km' -> 312 s/km, '8:22 /mi' -> 312 s/km. A pace with no unit is per km."""
    secs = parse_clock(text)
    if secs is None:
        return None
    per_mile = bool(re.search(r"/\s*mi|per\s*mi|min/mi|\bmi\b", text.lower()))
    return int(round(secs / 1.609344)) if per_mile else secs


_DIST_TO_M = {"km": 1000.0, "mi": 1609.344, "m": 1.0, "yd": 0.9144}
_ELEV_TO_M = {"m": 1.0, "ft": 0.3048}


def _unit(raw: Any, table: Dict[str, float], default: str) -> Optional[float]:
    u = str(raw or default).strip().lower().rstrip(".")
    u = {"kilometers": "km", "kilometres": "km", "miles": "mi", "mile": "mi", "meters": "m",
         "metres": "m", "yards": "yd", "feet": "ft", "foot": "ft"}.get(u, u)
    return table.get(u)


def _source_app(text: Any) -> Optional[str]:
    if not isinstance(text, str) or not text.strip() or text.strip().lower() in ("unknown", "null", "none"):
        return None
    key = text.strip().lower()
    if key in _KNOWN_APPS:
        return _KNOWN_APPS[key]
    for k, v in _KNOWN_APPS.items():
        if re.search(rf"\b{re.escape(k)}\b", key):
            return v
    return text.strip()[:40]


def _sport(text: Any) -> Tuple[Optional[str], Optional[str]]:
    """(canonical sport, the label as the app showed it)."""
    if not isinstance(text, str) or not text.strip():
        return None, None
    label = text.strip()[:60]
    canon = canonical_sport(label)
    if canon is None and label.title() in SPORTS:
        canon = label.title()
    return canon or "Other", label


def _start(parsed: Dict[str, Any], today: date) -> Tuple[Optional[str], float]:
    d_block = parsed.get("start_date") if isinstance(parsed.get("start_date"), dict) else {}
    t_block = parsed.get("start_time") if isinstance(parsed.get("start_time"), dict) else {}
    iso, hhmm = d_block.get("iso"), t_block.get("hhmm")
    day: Optional[date] = None
    if isinstance(iso, str):
        try:
            day = date.fromisoformat(iso.strip()[:10])
        except ValueError:
            day = None
    if day is None and isinstance(d_block.get("text"), str):
        word = d_block["text"].strip().lower()
        day = today if word == "today" else (today - timedelta(days=1) if word == "yesterday" else None)
    clock = None
    if isinstance(hhmm, str):
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", hhmm)
        if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
            clock = (int(m.group(1)), int(m.group(2)))
    if day is None and clock is None:
        return None, 0.0
    # A time with no date is today's: the member is logging what they just did.
    if day is None:
        day = today
    # Not in the future (a day of slack for time zones) and not older than a year.
    if day > today + timedelta(days=1) or day < today - timedelta(days=366):
        return None, 0.0
    h, mi = clock or (12, 0)
    value = datetime(day.year, day.month, day.day, h, mi).isoformat(timespec="minutes")
    conf = min(_conf(d_block) if d_block else 0.5, _conf(t_block) if clock else 0.3)
    return value, round(conf, 2)


# ── the whole read ──────────────────────────────────────────────────────────


def validate(parsed: Any, today: date) -> Dict[str, Any]:
    """The model's JSON -> {"status": "ok", workout, confidence, dropped, derived}
    or {"status": "error", "reason": "not_workout" | "no_fields", ...}."""
    if not isinstance(parsed, dict):
        return {"status": "error", "reason": "unreadable"}

    wc = _num(parsed.get("workout_confidence"))
    wc = 0.5 if wc is None else (wc / 100 if wc > 1 else wc)
    if parsed.get("is_workout") is not True or wc < MIN_WORKOUT_CONFIDENCE:
        saw = parsed.get("reason") if isinstance(parsed.get("reason"), str) else None
        return {"status": "error", "reason": "not_workout", "saw": (saw or None) and saw[:80]}

    def block(name: str) -> Dict[str, Any]:
        b = parsed.get(name)
        return b if isinstance(b, dict) else {}

    workout: Dict[str, Any] = {f: None for f in FIELDS}
    conf: Dict[str, float] = {f: 0.0 for f in FIELDS}
    dropped: list[str] = []
    derived: list[str] = []

    sport, label = _sport(block("sport").get("text"))
    workout["sport"], workout["sport_label"] = sport, label
    conf["sport"] = _conf(block("sport")) if sport else 0.0

    workout["start_local"], conf["start_local"] = _start(parsed, today)

    dur = parse_clock(block("duration").get("text"))
    if dur is not None:
        workout["duration_s"], conf["duration_s"] = dur, _conf(block("duration"))

    dist = _num(block("distance").get("value"))
    factor = _unit(block("distance").get("unit"), _DIST_TO_M, "km")
    if dist is not None and factor:
        workout["distance_m"], conf["distance_m"] = round(dist * factor, 1), _conf(block("distance"))

    pace = parse_pace(block("pace").get("text"))
    if pace is not None:
        workout["pace_s_per_km"], conf["pace_s_per_km"] = pace, _conf(block("pace"))
    else:
        speed = _num(block("speed").get("value"))
        unit = str(block("speed").get("unit") or "km/h").lower()
        kmh = speed * 1.609344 if speed and "mph" in unit else speed
        if kmh and kmh > 0:
            workout["pace_s_per_km"], conf["pace_s_per_km"] = int(round(3600 / kmh)), _conf(block("speed"))

    for f, name in (("avg_hr", "avg_hr"), ("max_hr", "max_hr"), ("calories", "calories")):
        v = _num(block(name).get("value"))
        if v is not None:
            workout[f], conf[f] = int(round(v)), _conf(block(name))

    elev = _num(block("elevation").get("value"))
    efactor = _unit(block("elevation").get("unit"), _ELEV_TO_M, "m")
    if elev is not None and efactor:
        workout["elevation_gain_m"], conf["elevation_gain_m"] = round(elev * efactor, 1), _conf(block("elevation"))

    workout["source_app"] = _source_app(block("source_app").get("text"))
    conf["source_app"] = _conf(block("source_app")) if workout["source_app"] else 0.0

    # Outside what a body can do: a misread, so dropped, never clamped.
    for f, (lo, hi) in BOUNDS.items():
        v = workout.get(f)
        if v is not None and not (lo <= v <= hi):
            workout[f], conf[f] = None, 0.0
            dropped.append(f)

    # Max below average is two numbers read the wrong way round, or one misread;
    # we cannot tell which, so keep the average and drop the max.
    if workout["avg_hr"] and workout["max_hr"] and workout["max_hr"] < workout["avg_hr"]:
        workout["max_hr"], conf["max_hr"] = None, 0.0
        dropped.append("max_hr")

    d, t, p = workout["distance_m"], workout["duration_s"], workout["pace_s_per_km"]
    if d and t:
        implied = t / (d / 1000)
        if p is None:
            if BOUNDS["pace_s_per_km"][0] <= implied <= BOUNDS["pace_s_per_km"][1]:
                workout["pace_s_per_km"] = int(round(implied))
                conf["pace_s_per_km"] = round(min(conf["distance_m"], conf["duration_s"]) * 0.9, 2)
                derived.append("pace_s_per_km")
        elif abs(implied - p) / p > 0.2:
            # Moving vs elapsed time explains up to ~20%; beyond that one of the
            # three is wrong. Say so through the confidence, not by guessing which.
            for f in ("distance_m", "duration_s", "pace_s_per_km"):
                conf[f] = round(min(conf[f], 0.4), 2)

    if not any(workout[f] is not None for f in ("duration_s", "distance_m", "avg_hr", "calories", "elevation_gain_m")):
        return {"status": "error", "reason": "no_fields", "saw": label}

    return {
        "status": "ok",
        "workout": workout,
        "confidence": conf,
        "workout_confidence": round(min(max(wc, 0.0), 1.0), 2),
        "dropped": dropped,
        "derived": derived,
    }
