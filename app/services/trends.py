"""Trends and correlation, computed here rather than by the model.

WHY THE ARITHMETIC IS NOT THE MODEL'S JOB

A language model asked "how has my sleep been this month" will produce a mean
from a list of 30 numbers and be wrong by a few per cent without any signal that
it guessed. Worse, it will do it confidently over a list that is half nulls and
quote the answer as if the month were complete.

So every number a trend answer contains is computed in this module. The model
gets a structured result and writes a sentence around it. That is the same
division the meal parser uses, for the same reason.

THE COVERAGE PROBLEM, WHICH IS THE REAL ONE

Real data from a real member, over the last 30 days:

    rhr       30/30        activity  30/30
    sleep     19/30        sun       11/30
    water      9/30        food       9/30
    hrv        0/30

A "monthly average" over 9 days is not a monthly average, and an answer that
does not say so is a lie by omission. Every result here carries `days_with_data`
and `days_asked`, and the prompt requires the reply to state it whenever coverage
is partial.

HRV at 0/30 is the case that matters most: asked about it, the honest answer is
"that is not coming through", and the one unacceptable answer is a number.

ON CORRELATION

Pearson's r over daily values, and it is gated hard. With water and food at 9
days each, the overlap with sleep is 6 or 7 days — enough for r to look
impressive and mean nothing. `MIN_PAIRS` refuses below 14, and the result never
contains a causal word. r is reported as a number with its n beside it, and the
prompt forbids the model from turning that into advice.

This is a wellness product, not a study. "Your short nights line up with your
low-water days" is a description a member can check against their own memory.
"Drinking more water will improve your sleep" is a claim we have not earned and
cannot make.
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

#: Paired days below which no correlation is reported at all. Chosen against the
#: real coverage above: water and food sit at 9 days in 30, so anything lower
#: than this would mostly be correlating two short, sparse series and calling the
#: result a pattern.
MIN_PAIRS = 14

#: |r| below this is reported as "no relationship worth mentioning" rather than
#: as a weak one. A member does not need to hear about r = 0.2.
R_WORTH_MENTIONING = 0.45

#: What each metric is called in a text message, and how to render its unit.
METRIC_LABEL = {
    "sleep": "sleep", "hrv": "HRV", "rhr": "resting heart rate",
    "activity": "steps", "water": "water", "food": "food", "sun": "sun",
}


def _fmt(key: str, value: Optional[float], unit: str) -> Optional[str]:
    """A number a member reads, not a raw one.

    459 minutes is 7h 39m to everyone except a database. Done here so the model
    never has to convert, because a model converting units is a model inventing
    numbers with extra steps.
    """
    if value is None:
        return None
    v = float(value)
    if unit == "min" and key == "sleep":
        return f"{int(v) // 60}h {int(v) % 60:02d}m"
    if unit == "min":
        return f"{int(round(v))} min"
    if unit == "ml":
        return f"{v / 1000:.1f} L" if v >= 1000 else f"{int(round(v))} ml"
    if unit == "kcal":
        return f"{int(round(v)):,} kcal"
    if unit == "steps":
        return f"{int(round(v)):,} steps"
    if unit == "bpm":
        return f"{int(round(v))} bpm"
    if unit == "ms":
        return f"{int(round(v))} ms"
    return f"{v:g}"


def _series(metric: Dict[str, Any]) -> List[Tuple[str, float]]:
    """(date, value) for the days that actually have one. Nulls are dropped, not
    zeroed — a day with no reading is not a day with a reading of nothing."""
    out = []
    for v in metric.get("values") or []:
        val = v.get("value")
        if val is None:
            continue
        try:
            out.append((v.get("date"), float(val)))
        except (TypeError, ValueError):
            continue
    return out


def _direction(vals: List[float]) -> Optional[str]:
    """"up", "down" or "flat", from first half against second half.

    Halves rather than a fitted slope: with 9 to 19 sparse points a regression
    line implies a precision the data does not have, and the useful question is
    only ever "is this going the right way".

    None when there is too little to split meaningfully.
    """
    if len(vals) < 6:
        return None
    mid = len(vals) // 2
    first, second = vals[:mid], vals[mid:]
    a, b = sum(first) / len(first), sum(second) / len(second)
    if a == 0:
        return None
    change = (b - a) / abs(a)
    if change > 0.08:
        return "up"
    if change < -0.08:
        return "down"
    return "flat"


def summarise_metric(metric: Dict[str, Any], days_asked: int) -> Dict[str, Any]:
    """One metric over the window: average, baseline, direction, coverage.

    `usual` is the member's OWN baseline and `goal` their own target, both as the
    readiness endpoint computed them. Neither is a population threshold — the
    product's stated rule is to adapt from personal deltas, and comparing someone
    to a textbook is how an app tells a short sleeper they are broken.
    """
    key = metric.get("key") or "?"
    unit = metric.get("unit") or ""
    series = _series(metric)
    vals = [v for _, v in series]

    out: Dict[str, Any] = {
        "metric": key,
        "label": METRIC_LABEL.get(key, key),
        "days_with_data": len(vals),
        "days_asked": days_asked,
        "lower_is_better": bool(metric.get("lower_is_better")),
    }

    if not vals:
        # The hrv case. Said plainly so the model cannot read it as a zero.
        out["no_data"] = True
        out["note"] = (f"No {METRIC_LABEL.get(key, key)} readings in the last "
                       f"{days_asked} days — it is not coming through, which is "
                       f"different from it being low.")
        return out

    avg = sum(vals) / len(vals)
    out["average"] = round(avg, 1)
    out["average_text"] = _fmt(key, avg, unit)
    out["best"] = _fmt(key, min(vals) if out["lower_is_better"] else max(vals), unit)
    out["worst"] = _fmt(key, max(vals) if out["lower_is_better"] else min(vals), unit)
    out["direction"] = _direction(vals)

    usual = metric.get("usual")
    if usual is not None:
        try:
            u = float(usual)
            out["their_usual"] = _fmt(key, u, unit)
            diff = avg - u
            pct = (diff / u) * 100 if u else 0.0
            out["vs_usual_pct"] = round(pct, 1)

            # "55 bpm, above your usual 55 bpm" is what the first version of this
            # said: the average was 55.4, the baseline 55, so diff > 0 while both
            # render as 55. A direction the member cannot see in the numbers
            # beside it reads as a mistake, because it is one.
            #
            # So "same" unless the gap survives BOTH the rounding and a 2%
            # floor — below that it is noise in a sparse series, not a move.
            indistinguishable = out["their_usual"] == out["average_text"]
            if indistinguishable or abs(pct) < 2.0:
                out["vs_usual"] = "same"
                out["vs_usual_is_better"] = None
                out["vs_usual_note"] = "Effectively their usual — do not call it a move."
            else:
                out["vs_usual"] = "above" if diff > 0 else "below"
                out["vs_usual_is_better"] = (diff < 0 if out["lower_is_better"]
                                             else diff > 0)
        except (TypeError, ValueError):
            pass

    goal = metric.get("goal")
    if goal is not None:
        try:
            g = float(goal)
            out["their_goal"] = _fmt(key, g, unit)
            out["hit_goal_days"] = sum(
                1 for v in vals if (v <= g if out["lower_is_better"] else v >= g)
            )
        except (TypeError, ValueError):
            pass

    if len(vals) < days_asked:
        out["coverage_note"] = (
            f"{len(vals)} of the last {days_asked} days have a reading. Say so — "
            f"this is not a full {days_asked}-day picture."
        )
    return out


def summarise(payload: Dict[str, Any], days_asked: int,
              only: Optional[str] = None) -> Dict[str, Any]:
    """The whole readiness payload turned into something answerable."""
    metrics = payload.get("metrics") or []
    if only:
        metrics = [m for m in metrics if (m.get("key") or "") == only]
        if not metrics:
            return {"error": f"no metric called {only!r}",
                    "valid": sorted(METRIC_LABEL)}

    hist = [h for h in (payload.get("history") or []) if h.get("score") is not None]
    scores = [float(h["score"]) for h in hist]

    out: Dict[str, Any] = {
        "window_days": days_asked,
        "metrics": [summarise_metric(m, days_asked) for m in metrics],
    }
    if scores:
        out["readiness"] = {
            "days_with_data": len(scores),
            "days_asked": days_asked,
            "average": round(sum(scores) / len(scores), 1),
            "lowest": int(min(scores)),
            "highest": int(max(scores)),
            "direction": _direction(scores),
            "today": payload.get("score"),
            "band": payload.get("band"),
        }
    else:
        out["readiness"] = {"no_data": True,
                            "note": "No readiness scores in this window."}
    out["note"] = (
        "Every number here is computed from their own logs. Nulls were dropped, "
        "never counted as zero. State the coverage whenever it is partial."
    )
    return out


# ── correlation ──────────────────────────────────────────────────────────────

def _pearson(xs: List[float], ys: List[float]) -> Optional[float]:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        # One series never moved. There is no relationship to measure, which is
        # not the same as there being none.
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / (sx * sy)


def correlate(payload: Dict[str, Any], a: str, b: str,
              days_asked: int) -> Dict[str, Any]:
    """Pearson's r between two metrics on the days both have a reading.

    REFUSES more often than it answers, on purpose. The gate is `MIN_PAIRS`, and
    with this product's real coverage most pairs will not clear it — water and
    food sit at 9 days in 30, so pairing either with sleep leaves 6 or 7 days.
    An r computed on 7 points swings wildly on one bad night and would be quoted
    back to a member as a finding.

    The result never contains a causal claim and never recommends anything. It
    reports r, n, and which days were compared. What that means is the member's
    to decide, and the system prompt forbids the model from deciding for them.
    """
    metrics = {m.get("key"): m for m in (payload.get("metrics") or [])}
    if a not in metrics or b not in metrics:
        return {"error": "unknown metric", "valid": sorted(METRIC_LABEL)}
    if a == b:
        return {"error": "those are the same metric"}

    sa, sb = dict(_series(metrics[a])), dict(_series(metrics[b]))
    both = sorted(set(sa) & set(sb))
    xs = [sa[d] for d in both]
    ys = [sb[d] for d in both]

    la, lb = METRIC_LABEL.get(a, a), METRIC_LABEL.get(b, b)

    if len(both) < MIN_PAIRS:
        return {
            "enough_data": False,
            "pairs": len(both),
            "needed": MIN_PAIRS,
            "a": la, "b": lb,
            "note": (
                f"Only {len(both)} day(s) in the last {days_asked} have BOTH {la} "
                f"and {lb} logged — too few to say anything. Tell them that "
                f"plainly and say which one needs logging more often. Do NOT "
                f"describe a pattern, a trend or a link from this."
            ),
        }

    r = _pearson(xs, ys)
    if r is None:
        return {"enough_data": False, "pairs": len(both), "a": la, "b": lb,
                "note": f"{la} or {lb} did not vary over these days, so there is "
                        f"nothing to compare."}

    strength = ("they move together" if r >= R_WORTH_MENTIONING
                else "they move opposite" if r <= -R_WORTH_MENTIONING
                else "no relationship worth mentioning")

    return {
        "enough_data": True,
        "a": la, "b": lb,
        "pairs": len(both),
        "r": round(r, 2),
        "reads_as": strength,
        "window_days": days_asked,
        "note": (
            "DESCRIBE ONLY. This is r over "
            f"{len(both)} days — an observation about days that coincided, not "
            "evidence that one causes the other. Never say one improves, drives, "
            "boosts, helps or affects the other, and never turn it into advice. "
            "Say what the days show, give the number of days, and leave the "
            "conclusion to them."
        ),
    }


# ── the day outlook: last day, this week against last week ──────────────────
#
# "What's my day outlook?" is a question about how they come into today, and
# that is three windows at once: last night and yesterday, the week so far,
# and the week before it as the yardstick. Computed here for the same reason
# as everything above: the model writes the sentences, never the averages.
#
# NO DATES GO TO THE MODEL. Days are named relative to today ("yesterday",
# "day 2 of the week"): a calendar date tied to one person's health readings is
# an identifier on HIPAA's Safe Harbor list, and the outlook does not need one.

#: The metrics the outlook reads, in the order a reply would mention them.
OUTLOOK_ORDER = ["sleep", "hrv", "rhr", "respiratory_rate", "spo2", "sleep_efficiency",
                 "deep_sleep", "rem_sleep", "activity", "workouts", "water", "food", "sun",
                 "weight"]

OUTLOOK_LABEL = {
    **METRIC_LABEL,
    "respiratory_rate": "breathing rate", "spo2": "blood oxygen",
    "sleep_efficiency": "sleep efficiency", "deep_sleep": "deep sleep",
    "rem_sleep": "REM sleep", "workouts": "workouts", "weight": "weight",
}

#: Week-on-week moves smaller than this are "about the same".
WEEK_SAME_PCT = 3.0

_LB_PER_KG = 2.20462


def _fmt_outlook(key: str, value: Optional[float], unit: str) -> Optional[str]:
    if value is None:
        return None
    v = float(value)
    if unit == "brpm":
        return f"{v:.1f} breaths/min"
    if unit == "%":
        return f"{v:.1f}%" if key == "spo2" else f"{v:.0f}%"
    if unit == "kg":
        return f"{v:.1f} kg ({v * _LB_PER_KG:.0f} lbs)"
    if unit == "count":
        n = int(round(v))
        return f"{n} workout" + ("" if n == 1 else "s")
    return _fmt(key, v, unit)


def _actual_days(metric: Dict[str, Any]) -> Dict[date, float]:
    """{the day it happened: value}. `metrics` entries marked "yesterday" are
    keyed by the readiness date they feed, one day after they happened."""
    shift = timedelta(days=1) if metric.get("when") == "yesterday" else timedelta(0)
    out: Dict[date, float] = {}
    for d, v in _series(metric):
        try:
            out[date.fromisoformat(str(d)[:10]) - shift] = v
        except ValueError:
            continue
    return out


def _change(key: str, this: float, last: float, unit: str,
            lower_is_better: bool, neutral: bool) -> Dict[str, Any]:
    this_t, last_t = _fmt_outlook(key, this, unit), _fmt_outlook(key, last, unit)
    pct = ((this - last) / abs(last) * 100) if last else 0.0
    if this_t == last_t or abs(pct) < WEEK_SAME_PCT:
        return {"move": "about the same"}
    up = this > last
    out: Dict[str, Any] = {"move": f"{'up' if up else 'down'} {abs(pct):.0f}%"}
    if not neutral:
        out["is_better"] = (not up) if lower_is_better else up
    return out


def week_compare(payload: Dict[str, Any], today: date) -> Dict[str, Any]:
    """Last night and yesterday, then this week (Monday to today) against last
    week (Monday to Sunday), for every vital the payload carries."""
    this_start = today - timedelta(days=today.weekday())
    last_start = this_start - timedelta(days=7)
    yday = today - timedelta(days=1)

    last_day: List[Dict[str, Any]] = []
    weeks: List[Dict[str, Any]] = []
    missing: List[str] = []
    every = {m.get("key"): m for m in
             (payload.get("metrics") or []) + (payload.get("more_metrics") or [])}

    for key in OUTLOOK_ORDER:
        m = every.get(key)
        if not m:
            continue
        unit = m.get("unit") or ""
        label = OUTLOOK_LABEL.get(key, key)
        lower, neutral = bool(m.get("lower_is_better")), bool(m.get("neutral"))
        days = _actual_days(m)
        night = m.get("when") == "last_night"
        total = key == "workouts"  # a count adds up; everything else averages

        # Last night's reading is keyed by this morning; a day's by yesterday.
        latest = days.get(today if night else yday)
        if latest is not None:
            row: Dict[str, Any] = {"metric": label,
                                   "when": "last night" if night else "yesterday",
                                   "value": _fmt_outlook(key, latest, unit)}
            if m.get("usual"):
                row["their_usual"] = _fmt_outlook(key, float(m["usual"]), unit)
            last_day.append(row)

        this_vals = [v for d, v in days.items() if this_start <= d <= today]
        last_vals = [v for d, v in days.items() if last_start <= d < this_start]
        if not this_vals and not last_vals:
            missing.append(label)
            continue

        def agg(vals: List[float]) -> Optional[float]:
            if not vals:
                return None
            return sum(vals) if total else sum(vals) / len(vals)

        this_v, last_v = agg(this_vals), agg(last_vals)
        w: Dict[str, Any] = {
            "metric": label,
            "this_week": _fmt_outlook(key, this_v, unit) if this_v is not None else "no readings",
            "this_week_days": len(this_vals),
            "last_week": _fmt_outlook(key, last_v, unit) if last_v is not None else "no readings",
            "last_week_days": len(last_vals),
        }
        if total:
            w["note"] = "a total for the week, and this week is not over"
        elif this_v is not None and last_v is not None and min(len(this_vals), len(last_vals)) >= 2:
            w.update(_change(key, this_v, last_v, unit, lower, neutral))
        else:
            w["move"] = "too few days to compare"
        weeks.append(w)

    hist: Dict[date, float] = {}
    for h in payload.get("history") or []:
        try:
            if h.get("score") is not None:
                hist[date.fromisoformat(str(h["date"])[:10])] = float(h["score"])
        except (KeyError, ValueError):
            continue
    this_r = [v for d, v in hist.items() if this_start <= d <= today]
    last_r = [v for d, v in hist.items() if last_start <= d < this_start]
    # The header score can be missing while today's history row has one.
    score = payload.get("score")
    readiness: Dict[str, Any] = {"today": score if score is not None else
                                 (round(hist[today]) if today in hist else None),
                                 "band": payload.get("band")}
    if this_r:
        readiness["this_week_average"] = round(sum(this_r) / len(this_r))
    if last_r:
        readiness["last_week_average"] = round(sum(last_r) / len(last_r))

    return {
        "today_is": today.strftime("%A"),
        "days_into_this_week": (today - this_start).days + 1,
        "readiness": readiness,
        "last_day": last_day,
        "this_week_vs_last_week": weeks,
        "not_coming_through": missing,
    }


def outlook_block(summary: Dict[str, Any]) -> str:
    """The week_compare result as prompt text, one fact per line."""
    lines = [f"Today is {summary['today_is']}, day {summary['days_into_this_week']} of the week."]
    r = summary.get("readiness") or {}
    if r.get("today") is not None:
        bits = [f"Readiness today {r['today']}" + (f" ({r['band']})" if r.get("band") else "")]
        if r.get("this_week_average") is not None:
            bits.append(f"this week averages {r['this_week_average']}")
        if r.get("last_week_average") is not None:
            bits.append(f"last week {r['last_week_average']}")
        lines.append(", ".join(bits) + ".")
    else:
        lines.append("No readiness score today.")
    if summary["last_day"]:
        lines.append("LAST NIGHT AND YESTERDAY")
        for row in summary["last_day"]:
            usual = f" (their usual {row['their_usual']})" if row.get("their_usual") else ""
            lines.append(f"• {row['metric']}, {row['when']}: {row['value']}{usual}")
    if summary["this_week_vs_last_week"]:
        lines.append("THIS WEEK SO FAR vs LAST WEEK (average per day with a reading; "
                     "days counted in brackets)")
        for w in summary["this_week_vs_last_week"]:
            tail = w.get("move") or w.get("note") or ""
            if "is_better" in w:
                tail += ", better for them" if w["is_better"] else ", worse for them"
            lines.append(f"• {w['metric']}: {w['this_week']} ({w['this_week_days']}d) vs "
                         f"{w['last_week']} ({w['last_week_days']}d) — {tail}")
    if summary["not_coming_through"]:
        lines.append("NOT COMING THROUGH (no readings either week — unmeasured, not zero): "
                     + ", ".join(summary["not_coming_through"]))
    return "\n".join(lines)
