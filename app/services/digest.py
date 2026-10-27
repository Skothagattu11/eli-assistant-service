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
import re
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

#: How long before a digest a reminder may be folded into it. Beyond this the
#: reminder sends on its own, because a nudge that arrives 3 hours late is not
#: a reminder.
BATCHED_WITHIN_MINUTES = 45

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


def reminders_for_window(
    reminders: list, window_minute: int, all_windows: Dict[str, int],
) -> list:
    """The reminders this digest should carry.

    A reminder has an exact time; a digest has three. So each reminder is
    claimed by the window that fires NEXT AFTER it, within a limit — a 21:00
    supplement belongs in the 21:30 evening text, and a 10:00 stretch does not
    belong in a 12:45 one.

    BATCHED_WITHIN_MINUTES is what keeps the three-text ceiling. Reminders
    inside it ride along for free; the ones outside it are the reason
    `send_separately` exists, because for "leave for the airport at 14:20" the
    time IS the reminder and batching it is the same as losing it.
    """
    claimed = []
    for r in reminders or []:
        at = _hhmm_to_minutes(r.get("at"))
        if at is None:
            continue
        gap = window_minute - at
        if gap < 0:
            gap += 24 * 60
        # The window nearest after it, and no other window closer.
        nearer = any(
            0 <= ((m - at) % (24 * 60)) < gap for m in all_windows.values()
        )
        if gap <= BATCHED_WITHIN_MINUTES and not nearer:
            claimed.append(r)
    return claimed


def send_separately(reminders: list, all_windows: Dict[str, int]) -> list:
    """Reminders no window can carry in time, which get their own text.

    Deliberately a short list by construction: anything within
    BATCHED_WITHIN_MINUTES of a digest is batched instead, so this is only the
    reminders whose exact time matters.
    """
    out = []
    for r in reminders or []:
        at = _hhmm_to_minutes(r.get("at"))
        if at is None:
            continue
        nearest = min(((m - at) % (24 * 60)) for m in all_windows.values())
        if nearest > BATCHED_WITHIN_MINUTES:
            out.append(r)
    return out


# ── the text ────────────────────────────────────────────────────────────────
#
# Plain text, because that is what Sendblue sends. Short, because it is a text
# message. Numerals for every quantity, no exclamation marks, sentence case —
# the brand voice rules apply here as much as in the app.


def _ampm(hhmm: Optional[str]) -> Optional[str]:
    """`19:00` -> `7 pm`, `07:30` -> `7:30 am`.

    The digest spoke in 24-hour time because that is how the database stores a
    reminder. Nobody reading a text at breakfast converts 19:00 in their head, and
    this is a message rather than a schema.

    `:00` is dropped because "7 pm" is how the time is said out loud; a minute
    component only earns its colon when it is not zero.
    """
    if not hhmm:
        return None
    try:
        h_str, _, m_str = str(hhmm).strip().partition(":")
        h, m = int(h_str), int(m_str or 0)
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    suffix = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {suffix}" if m else f"{h12} {suffix}"


def _ampm_hour(hour: Any) -> Optional[str]:
    """An integer hour to `3 pm`. For the sun slots, which carry hours not times."""
    try:
        h = int(hour)
    except (TypeError, ValueError):
        return None
    if not 0 <= h <= 23:
        return None
    return f"{h % 12 or 12} {'am' if h < 12 else 'pm'}"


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


# ── the morning summary ──────────────────────────────────────────────────────
#
# The morning carries more than the other two: where they stand, what yesterday
# held, what today is for, and one line of steer. Everything below composes into
# `build_morning` and nothing here is used by the afternoon or evening.
#
# THE CEILING, AND WHAT YIELDS
#
# Four prose lines plus whatever reminders the member set, plus the link. That
# is already long for a lock screen, so the order of sacrifice is fixed:
#
#   the greeting line           always — it carries readiness or asks for sleep
#   yesterday                   only when something was logged
#   today                       only when there is a plan
#   the steer                   only when NO reminder is riding along
#   reminders                   always — the member asked for these by name
#   the weight ask              only when the text is otherwise bare
#
# A reminder is a concrete instruction the member chose; a steer is advice we
# chose. When both want the same line, advice is what goes. Same reasoning as
# the digest itself: volume is what gets a thread muted.

#: Below this, a readiness move is noise rather than news.
_DELTA_WORTH_SAYING = 5

#: The lowest-scoring petal is named only when it is actually behind. A metric
#: at 85% of its target did not "move" anything.
_PETAL_BEHIND_BELOW = 0.75

#: Readiness bands for the steer. Deliberately wide: the line should change when
#: the day's advice changes, not every time the number ticks.
_READY_LOW, _READY_HIGH = 55, 75

#: Petal id -> the word a member would use. The KEYS are the ids the vitals API
#: sends, which are the keys of `PALETTE` in hos-personalization-api's
#: vitals_routes — `activity` and `nutrition`, not `steps` and `food`. Getting
#: that backwards is silent: the lookup misses, the "… was behind" clause is
#: dropped, and the line still reads fine. It cost a round of local preview to
#: notice, which is why the ids are spelled out here rather than guessed.
_PETAL_LABEL = {
    "sleep": "sleep",
    "activity": "steps",
    "nutrition": "food",
    "water": "water",
    "sunlight": "sun",
    "weight": "weight",
}


#: Which petals can explain a score AT WAKE TIME.
#:
#: The snapshot's petals are TODAY's, and at the member's wake time every one of
#: them except sleep is empty because the day has not happened yet. A live
#: preview produced "Readiness 75 — food was behind" at 07:00, which is both
#: true and absurd: they had not eaten because they had just woken up.
#:
#: Sleep is the exception. It is last night's, which is the night the score is
#: about, so it is the only petal that can be genuinely behind this early. The
#: other five are naturally zero now and are read again by the afternoon and
#: evening digests, when a zero actually means something.
_MORNING_EXPLAINS = frozenset({"sleep"})


def _furthest_behind(petals: Optional[list],
                     eligible: Optional[frozenset] = None) -> Optional[Dict[str, Any]]:
    """The metric costing them the most, by share of its own target.

    `readiness.reasons` is the obvious source for "what moved it" and is often
    empty — it came back empty on a live account carrying a real score — so this
    is the reliable answer rather than the fallback.

    `eligible` restricts which ids may be blamed; see `_MORNING_EXPLAINS` for
    why the morning restricts it to sleep. None means "any".
    """
    worst = None
    for pet in (petals or []):
        if eligible is not None and pet.get("id") not in eligible:
            continue
        prog = pet.get("progress")
        if not isinstance(prog, (int, float)) or prog >= _PETAL_BEHIND_BELOW:
            continue
        if worst is None or prog < worst.get("progress", 1):
            worst = pet
    return worst


def readiness_line(readiness: Optional[Dict[str, Any]],
                   petals: Optional[list] = None) -> Optional[str]:
    """`Readiness 75, down 22 — sleep was behind.` or None.

    THE ZERO TRAP

    `GET /api/v1/vitals/{date}` returns `score: 0` with `confidence: "none"`
    when readiness could not be computed. It does not return null. So the gate
    here is `confidence`, never the number: texting "Readiness 0" to someone who
    slept is the exact failure the assistant's own prompt calls the worst thing
    it can say, and reading the score naively is how it would happen.

    None means no readiness is available, and the caller asks for sleep instead.
    """
    r = readiness or {}
    if (r.get("confidence") or "none") == "none":
        return None
    score = r.get("score")
    if score is None:
        return None

    out = f"Readiness {int(score)}"
    delta = r.get("delta")
    if isinstance(delta, (int, float)) and abs(delta) >= _DELTA_WORTH_SAYING:
        out += f", {'up' if delta > 0 else 'down'} {abs(int(delta))}"
    # Morning-eligible only: at wake time every petal but sleep is empty
    # because the day has not started. See _MORNING_EXPLAINS.
    worst = _furthest_behind(petals, _MORNING_EXPLAINS)
    label = _PETAL_LABEL.get((worst or {}).get("id", ""))
    if label:
        out += f" — {label} was behind"
    return out + "."


def yesterday_bullets(day: Optional[Dict[str, Any]],
                      classes_this_week: Optional[int] = None) -> list[str]:
    """What they actually logged yesterday, one metric per bullet.

    Bullets rather than a sentence because this is a list of readings, and a
    reader at 07:00 scans. "Yesterday: 3 meals, 1.8 L. Third class this week."
    is three unrelated facts joined by commas; as three lines each one is found
    at a glance and none of them hides behind the others.

    Built from what the member logged, because that is what the assistant
    recorded — a recap that ignores it reads as having forgotten the conversation
    they had.

    Empty list on a day with nothing logged. "Yesterday: nothing" is a scolding,
    and they already know; the ask for a backfill belongs in `missing_bullets`,
    phrased as an offer.
    """
    d = day or {}
    out: list[str] = []

    meals = d.get("meals") or []
    kcal = _kcal(d.get("day_totals") or {})
    if meals:
        line = f"{len(meals)} meal{'s' if len(meals) != 1 else ''}"
        if kcal:
            line += f", {kcal}"
        out.append(line)
    elif kcal:
        out.append(kcal)

    water = _litres(d.get("water_ml"))
    if water:
        out.append(f"{water} water")

    weight = d.get("weight_kg")
    if weight:
        out.append(f"{round(float(weight) * 2.20462)} lb")

    # The week trend, only when the number is worth hearing. "First this week"
    # on a Monday is noise; from the third it is a streak.
    if isinstance(classes_this_week, int) and classes_this_week >= 3:
        out.append(f"{_ordinal(classes_this_week)} class this week")

    return out


def today_bullets(*, protocol_name: str = "", task_count: int = 0,
                  total_minutes: Optional[int] = None,
                  reminders: Optional[list] = None,
                  sun: Optional[Dict[str, Any]] = None,
                  coach: Optional[list] = None) -> list[str]:
    """The plan, the reminders and the sun window — what today actually holds.

    REMINDERS ARE PREVIEWED HERE, AND STILL SENT AT THEIR TIME

    `reminders_for_window` decides which reminders a digest DELIVERS, and with a
    45-minute fold window that is only the ones firing around breakfast. Everything
    else sends standalone when it is due, which is right — for "leave for the
    airport at 14:20" the time is the reminder.

    But it left the morning summary unable to say what the day held. A member with
    a 09:00 supplement and a 21:00 magnesium saw neither at 07:00, and the one
    message that reads as the day's agenda had no agenda in it.

    So this lists ALL of today's reminders as a preview. The standalone sends are
    unchanged, which means a 21:00 reminder is named twice across the day: once as
    something coming, once as something to do now. That is how a diary works, and
    it is not the duplication the three-text ceiling exists to prevent — that was
    about one MESSAGE per event, not one mention.

    Times lead the bullet because this is a schedule, and a schedule is read down
    the left edge.
    """
    out: list[str] = []

    # "Protocol — 9 tasks", and nothing else.
    #
    # The name is dropped because it is noise to the person who owns it: every
    # member on the base plan is on "Foundation", so the word distinguishes
    # nothing and still has to be read. The duration is dropped because a total of
    # 105 minutes across nine tasks is not a commitment anyone makes in one go —
    # it reads as a cost, and the per-task times are in the app.
    #
    # protocol_name is still accepted so callers need no change, and it is still
    # used to decide there IS a protocol worth a bullet.
    if task_count:
        out.append(f"Protocol — {task_count} task{'s' if task_count != 1 else ''}")
    elif protocol_name:
        out.append("Protocol — today's plan is in the app")

    out.extend(coach_bullets(coach))

    # Grouped by time, same reason _reminder_lines groups: six supplements at
    # 07:30 is one line, not six.
    by_time: dict[str, list[str]] = {}
    for r in reminders or []:
        what = (r.get("what") or "").strip()
        at = (r.get("at") or "").strip()
        if what and at:
            by_time.setdefault(at, []).append(what)
    for at in sorted(by_time):
        names = by_time[at]
        what = names[0] if len(names) == 1 else (
            ", ".join(names[:-1]) + f" and {names[-1]}")
        # Sorted on the 24-hour string so the order is right, displayed in am/pm
        # so it is readable. Both matter: sorting "7 pm" as text puts it before
        # "9 am".
        out.append(f"{_ampm(at) or at} — {what}")

    sun_line = sun_bullet(sun)
    if sun_line:
        out.append(sun_line)

    return out


#: A label that only says which block of the protocol this is. "4-Week" beside
#: "Strength Foundation (week 1 of 4)" repeats the week counter in worse words.
_BLOCK_DESCRIPTOR = re.compile(r"^(?:\d+\s*-?\s*week|week\s*\d+|block\s*\d+|"
                               r"phase\s*\d+)s?$", re.I)


def _session_label(task: str, protocol: str) -> str:
    """Today's session, with the protocol's own name taken back out of it.

    Live data, from the deployed endpoint rather than from a guess: Posture Reset's
    Monday task is called "Posture Reset", and Strength Foundation's Monday is TWO
    tasks — "Strength Foundation 4-Week" and "Day A". Printed as they come those
    give "Posture Reset — Posture Reset" and "Strength Foundation — Strength
    Foundation 4-Week, Day A", both of which read as bugs.

    So the protocol name is stripped as a prefix, and what remains is dropped when
    it is only a block descriptor — "4-Week" next to "(week 1 of 4)" is the same
    fact twice, in worse words. "Day A" survives, because that is the part that
    says which session.

    Returns "" for a label that carries nothing of its own; the caller drops those.
    """
    t, p = (task or "").strip(), (protocol or "").strip()
    if not t:
        return ""
    if not p:
        return t

    if t.lower() == p.lower():
        return ""

    if t.lower().startswith(p.lower()):
        rest = t[len(p):].strip(" -–—,:·").strip()
        if not rest or _BLOCK_DESCRIPTOR.match(rest):
            return ""
        return rest

    # Contains it but does not lead with it: keep the part after the last comma,
    # which is where a "<protocol>, <session>" shape puts the session.
    if p.lower() in t.lower() and "," in t:
        return t.rsplit(",", 1)[-1].strip()
    return t


def coach_bullets(coach: Optional[list]) -> list[str]:
    """Today's session from each coach protocol the member is working.

    WHY ONLY THE PROTOCOLS WITH SOMETHING DUE

    A coach protocol is a weekly schedule, so most of them are resting on most
    days. "Posture Reset — rest day" is a line that asks to be read and then says
    there is nothing to do; a protocol with nothing due today simply does not
    appear. The week counter travels with the session instead, which is where it
    means something.

    The name is NOT repeated when the session is called the same thing as the
    protocol — live data has Posture Reset whose Monday task is also "Posture
    Reset", and "Posture Reset — Posture Reset" reads as a bug.

    Locked assignments never reach here: they are filtered out by the endpoint,
    because locked means intake and coach review are still outstanding and there
    is no plan yet to report.
    """
    out: list[str] = []
    for p in coach or []:
        tasks = p.get("tasks") or []
        if not tasks:
            continue
        name = (p.get("name") or "").strip()
        labels = [str(t.get("name") or "").strip() for t in tasks]
        labels = [t for t in labels if t]

        distinct = [_session_label(t, name) for t in labels]
        body = ", ".join(t for t in distinct if t)

        line = name or body or "Coach protocol"
        if body and name:
            line = f"{name} — {body}"

        week, total = p.get("week"), p.get("weeksTotal")
        if week and total:
            line += f" (week {int(week)} of {int(total)})"
        elif week:
            line += f" (week {int(week)})"
        out.append(line)
    return out


def sun_bullet(sun: Optional[Dict[str, Any]]) -> Optional[str]:
    """`Best sunlight — 12:00 to 15:00, about 13 min outside` or the honest
    alternative.

    WHY NOT "Sun — 10:00 to 17:00 is best, about 3 min"

    That was the first version and it told a member nothing. "Sun" is not a label,
    it is a noun sitting where an instruction should be. Seven hours is not a
    recommendation, it is the daylight. And three minutes was wrong — it came from
    the linear synthesis rate, which overstates speed by two to four times against
    the saturating curve the app itself uses.

    So: the words say what it is for, the hours come from `slots` (tight bands
    around the genuine peak), and the minutes come from the saturating model. The
    legacy start_hour/end_hour keys are still read as a fallback so an older
    payload degrades to the old shape rather than vanishing.
    """
    if not sun:
        return None

    if not sun.get("available"):
        reason = sun.get("reason")
        if reason == "uv_too_low":
            return "Best sunlight — not today, UV is too low to be worth timing"
        if reason == "too_late_today":
            return "Best sunlight — today's useful sun has passed"
        # no_location and no_uv are not the member's problem to hear about every
        # morning. The assistant can ask for a location when it comes up.
        return None

    slots = sun.get("slots") or []
    if not slots:
        # An older payload, or one with only the legacy window.
        start, end = sun.get("start_hour"), sun.get("end_hour")
        if start is None or end is None:
            return None
        slots = [{"start_hour": start, "end_hour": end,
                  "minutes_needed": sun.get("minutes_needed")}]

    spans = " or ".join(
        f"{_ampm_hour(sl['start_hour'])} to {_ampm_hour(sl['end_hour'])}"
        for sl in slots
        if sl.get("start_hour") is not None
        and _ampm_hour(sl.get("start_hour")) and _ampm_hour(sl.get("end_hour"))
    )
    if not spans:
        return None

    line = f"Best sunlight — {spans}"
    # The shortest of the slots: the member picks one, so the number has to be
    # the one that is true for whichever they pick soonest.
    mins = [sl.get("minutes_needed") for sl in slots
            if isinstance(sl.get("minutes_needed"), (int, float))]
    if mins:
        line += f", about {int(round(min(mins)))} min outside"
    return line


#: How a metric is said, and in what unit. The instruction is built from the
#: challenge's own day minimum rather than from a stock phrase, because the
#: minimum IS the instruction — "60 active min" says everything "get your active
#: minutes in" says, in a third of the words.
_CHALLENGE_UNIT = {
    "active_minutes": ("active min", 0),
    "active_days": ("active min", 0),
    "steps": ("steps", 0),
    "water": ("ml water", 0),
    "showup": (None, 0),
    "nutrition": ("kcal", 0),
    "protein_g": ("g protein", 0),
}

#: What to do when a challenge states no number worth repeating. A monthly
#: show-up has a minimum of 1, and "1 showup" is not how anyone says it.
_CHALLENGE_PLAIN = {
    "showup": "Show up — a class or check-in counts",
    "nutrition_log": "Log your food",
    "workout_session": "Get a workout in",
    # An expert-led challenge: the coach's plan for the day, which counts at
    # five minutes of its session (fn_run_settle_day).
    "coach_session": "Do today's session",
}


def _num(v: Any, places: int = 0) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return f"{f:,.{places}f}" if places else f"{round(f):,}"


def _challenge_instruction(c: Dict[str, Any]) -> Optional[str]:
    """One short instruction, built from the day minimum.

    None when the metric is unknown, which drops the challenge rather than
    rendering a bullet that says nothing.
    """
    metric = c.get("metric") or ""
    req = c.get("requirement") or {}
    minimum = req.get("dayMinimum")

    plain = _CHALLENGE_PLAIN.get(metric)
    unit, places = _CHALLENGE_UNIT.get(metric, (None, 0))

    if unit and minimum:
        core = f"{_num(minimum, places)} {unit}"
        days = req.get("daysPerWeek")
        return f"{core}, {int(days)} days this week" if days else core
    if plain:
        return plain
    if unit:
        return f"Get your {unit} in"
    return None


def _and(names: list[str]) -> str:
    """Prose join, for a sentence rather than a list."""
    if len(names) <= 1:
        return names[0] if names else ""
    return ", ".join(names[:-1]) + f" and {names[-1]}"


def _join(names: list[str]) -> str:
    return ", ".join(names)


def _by_group(challenges: Optional[list]) -> list:
    """Same-titled challenges told apart by group: a member in the public and a
    private group of Posture Reset is in two challenges, and each is named.
    "Posture Reset (public group)", "Posture Reset (private group)"."""
    cs = list(challenges or [])
    titles = [(c.get("title") or "").strip() for c in cs]
    out = []
    for c, t in zip(cs, titles):
        g = c.get("group")
        if t and titles.count(t) > 1 and g in ("public", "private"):
            c = {**c, "title": f"{t} ({g} group)"}
        out.append(c)
    return out


def challenge_bullets(challenges: Optional[list]) -> list[str]:
    """What today needs, grouped by WHAT TO DO rather than listed per challenge.

    THE GROUPING IS THE POINT

    Real data: this member is in eight running challenges and five of them want
    the same thing — 60 active minutes. Listed separately that is five
    near-identical bullets for one piece of work, which reads as five obligations
    and buries the three that are actually different.

    So the instruction leads and the challenges it counts for follow. One bullet
    per thing to do.

    ALREADY DONE TODAY IS SAID, NOT REPEATED

    A challenge whose day is already banked is not a thing to do, but dropping it
    silently loses the only good news in the section. Those collapse into one
    closing line instead.
    """
    groups: dict[tuple, dict] = {}
    done: list[str] = []

    for c in challenges or []:
        title = (c.get("title") or "").strip()
        # A coach's rest day asks for nothing, so it is not a to-do.
        if (c.get("today") or {}).get("rest"):
            continue
        if (c.get("today") or {}).get("counted"):
            if title:
                done.append(title)
            continue

        instruction = _challenge_instruction(c)
        if not instruction:
            continue

        banked = c.get("daysCounted")
        target = (c.get("requirement") or {}).get("daysPerWeek")
        has_count = isinstance(banked, int) and bool(target)

        # THE DAY COUNT IS PART OF THE KEY, NOT A SUMMARY OF THE GROUP.
        #
        # Five challenges wanting 60 active minutes still group — that is one
        # piece of work. But they are at different points: on real data Move test
        # had 3 of 4 days banked while three others had 1. Grouping them and
        # showing the highest read as "3 of 4" for all four, which overstates
        # three of them, and showing the lowest understates the one.
        #
        # So same instruction AND same position group; different positions are
        # genuinely different lines, because "one more day keeps this" is true of
        # one of them and not the others.
        key = (instruction, banked if has_count else None,
               target if has_count else None)
        g = groups.setdefault(key, {"titles": [], "banked": None, "needed": None})
        if title:
            g["titles"].append(title)
        if has_count:
            g["banked"], g["needed"] = banked, target

    out: list[str] = []
    for (instruction, _banked, _needed), g in groups.items():
        line = instruction
        if g["needed"]:
            line += f" ({g['banked']} of {int(g['needed'])} days)"
        if g["titles"]:
            # set(): one challenge joined twice (a public and a private group)
            # is one name to read.
            line += f" — {_join(sorted(set(g['titles'])))}"
        out.append(line)

    if done:
        out.append(f"Already done today — {_join(sorted(set(done)))}")
    return out


def _place(n: int) -> str:
    """'2nd', '11th': a board position, in digits (the existing _ordinal spells words)."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def _gap_words(gap: Any, unit: str) -> str:
    """'1 day', '2 sessions', '30%'."""
    try:
        n = int(round(float(gap)))
    except (TypeError, ValueError):
        return ""
    if unit == "%":
        return f"{n}%"
    word = {"days": "day", "sessions": "session", "classes": "class"}.get(unit, unit)
    plural = "classes" if word == "class" else f"{word}s"
    return f"{n} {word if n == 1 else plural}"


#: A digest that lists every race reads like a spreadsheet. Three is enough to
#: say where the member stands where it matters.
_MAX_STANDINGS = 3


def standing_bullets(challenges: Optional[list]) -> list[str]:
    """Where the member stands in each group challenge, from the live board.

    hos-messaging-service#3. One line each, from `standing` (cc_c28 via the
    personalization API): "You're 2nd in Step Stampede, maya leads by 2 days ·
    1 of 4 done today". The leader is named by handle only.

    Solo challenges have no standing and say nothing here. "0 of N done today"
    is left off: first thing in the morning it is always true and never news.
    """
    out: list[str] = []
    for c in challenges or []:
        st = c.get("standing") or {}
        title = (c.get("title") or "").strip()
        rank, members = st.get("rank"), st.get("members")
        if not title or not isinstance(rank, int) or not isinstance(members, int) or members < 2:
            continue
        gap = _gap_words(st.get("gap"), st.get("unit") or "days")
        if st.get("tied"):
            line = f"You're tied {_place(rank)} in {title}"
        elif rank == 1:
            line = f"You lead {title}" + (f" by {gap}" if gap else "")
        else:
            leader = st.get("leaderName") or "Someone"
            line = f"You're {_place(rank)} in {title}, {leader} leads" + (f" by {gap}" if gap else "")
        done = st.get("doneToday")
        if isinstance(done, int) and done > 0:
            line += f" · {done} of {members} done today"
        out.append(line)
        if len(out) >= _MAX_STANDINGS:
            break
    return out


def challenge_yesterday_bullet(challenges: Optional[list]) -> Optional[str]:
    """How yesterday went for the challenges, as one line under Yesterday.

    WHY ONE LINE AND NOT ONE PER CHALLENGE

    Yesterday is a recap, and the member cannot act on it. Eight challenges would
    be eight lines of history above the three things they can still do today,
    which inverts what the message is for.

    WHAT COUNTS AS DONE

    Only what can be shown. `counted` is true on evidence — the board's own flag,
    or a figure clearing a minimum that can be stated — and None when neither is
    available. A challenge with no verdict is left out of the tally rather than
    counted as missed: yesterday's water read 2,750 against a 2,500 target and the
    flag still said no, and reporting that as a miss would be telling a member
    they failed at something they did.
    """
    judged = [c for c in (challenges or [])
              if (c.get("yesterday") or {}).get("counted") is not None]
    if not judged:
        return None

    kept = [c for c in judged if (c.get("yesterday") or {}).get("counted")]
    if not kept:
        return None

    titles = [c.get("title") or "Challenge" for c in kept]

    if len(kept) == len(judged):
        # "ALL" ONLY WHEN IT IS ACTUALLY ALL OF THEM.
        #
        # The tally covers judged challenges, which is not always every challenge:
        # one that started today has no yesterday to report. With three challenges
        # and two judged, "All 2 challenges kept" reads as though there were two —
        # it quietly shrinks the member's list to make a cleaner sentence.
        #
        # So the count is only spoken when it is the whole set. Otherwise the kept
        # ones are named, which is both shorter at these sizes and unambiguous
        # about what is being claimed.
        if len(judged) == len(challenges or []):
            if len(judged) == 1:
                return f"{titles[0]} — kept"
            return f"All {len(judged)} challenges kept"
        if len(titles) <= 3:
            return f"{_and(titles)} — kept"
        return f"{len(kept)} challenges kept"
    return f"{len(kept)} of {len(judged)} challenges kept"


def challenge_steer(challenges: Optional[list]) -> Optional[str]:
    """One line of motivation for the challenges, read off the data.

    Chosen, never generated — the same rule as steer_line. The order is what a
    person would lead with:

      1. everything already done today, which deserves saying
      2. a streak about to break, which is the only urgent case here
      3. one challenge left, which is the easiest thing to finish
      4. otherwise, the count

    Nothing here invents a number or a stake. "Keep it going" with no evidence
    behind it is the kind of line that teaches people to stop reading.
    """
    live = [c for c in (challenges or [])
            if c.get("metric") and not (c.get("today") or {}).get("rest")]
    if not live:
        return None

    todo = [c for c in live if not (c.get("today") or {}).get("counted")]
    if not todo:
        return "Every challenge is already done today."

    # A week's quota that is one day short, where the week is nearly gone.
    for c in todo:
        req = c.get("requirement") or {}
        target, banked = req.get("daysPerWeek"), c.get("daysCounted")
        if target and isinstance(banked, int) and target - banked == 1:
            return f"One more day keeps {c.get('title') or 'your challenge'}."

    if len(todo) == 1:
        return f"One left today — {todo[0].get('title') or 'your challenge'}."
    return f"{len(todo)} challenges still want a day from you."


def missing_bullets(*, sleep_hours: Optional[float] = None,
                    weight_logged: bool = True,
                    yesterday: Optional[Dict[str, Any]] = None,
                    readiness_scored: bool = True) -> list[str]:
    """What has no reading yet, and how to give it one.

    PHRASED AS AN OFFER, NOT A LIST OF FAILURES

    Every line here says what to do and for which day, because "log your sleep"
    leaves a member wondering whether it means last night or tonight. Naming the
    day is the difference between an instruction and a chore.

    Sleep leads when it is missing, because it is the only one that unblocks
    something: readiness is computed from the night, so until it is logged there is
    no score to give — and the summary still sends everything else, because
    withholding it would punish them for the thing being asked for.

    `yesterday` being None means nobody looked, which is not the same as nothing
    being logged. Only a dict that came back empty earns the backfill offer — the
    absence of a reading is not a reading of zero.
    """
    out: list[str] = []

    if sleep_hours is None:
        ask = "Sleep — reply with last night's hours"
        if not readiness_scored:
            ask += " and I'll score your readiness"
        out.append(ask)

    if yesterday is not None and not yesterday_bullets(yesterday):
        # An offer to backfill, which is a thing the assistant can genuinely do:
        # every log tool takes a day, so "yesterday" is a valid target.
        out.append("Yesterday — nothing logged. Tell me what you ate or drank "
                   "and I'll put it on yesterday")

    if not weight_logged:
        # Named against yesterday's reading when there is one. Without this the
        # message said "164 lb" under Yesterday and "Weight — if you are near the
        # scale" under Not logged yet, which are both true and read as a
        # contradiction: the member has to work out that the two lines are about
        # different days.
        last = (yesterday or {}).get("weight_kg")
        if last:
            out.append(f"Weight — none today; you were "
                       f"{round(float(last) * 2.20462)} lb yesterday")
        else:
            out.append("Weight — if you are near the scale")

    return out


def steer_line(*, readiness: Optional[Dict[str, Any]] = None,
               petals: Optional[list] = None,
               logged_yesterday: Optional[bool] = None,
               classes_this_week: Optional[int] = None) -> Optional[str]:
    """One line saying what to do with the number. Chosen, never generated.

    WHY THIS IS NOT WARMTH

    The ask was for companionship, and the brand voice bans the obvious way to
    give it: no exclamation marks, none of the banned vocabulary, and the
    assistant's own prompt says "a training partner who keeps score" and "no
    wellness-coach warmth". Those only look contradictory until support and
    cheerleading are treated as different things — "keep today easy and protect
    tonight" is on the member's side; "you've got this" is noise.

    So every line here is a decision about the day, read off the data, in the
    voice the rest of the product already uses. Deterministic for the same
    reason the numbers are: a model composing encouragement about somebody's
    health at 07:00 unsupervised is a risk with no matching upside.

    One line, by what a coach would lead with:
      1. a real readiness signal, high or low
      2. coming back after a blank day
      3. a streak worth protecting
      4. the metric furthest behind

    `logged_yesterday` is THREE-STATE on purpose. None means "we did not look",
    and a caller that never passed yesterday's data must not be told it was
    blank — the absence of a reading is not a reading of zero, which is the same
    mistake `readiness_line` exists to avoid. Only an explicit False earns the
    comeback line.

    Every string here is numerals-only and exclamation-free, because
    test_quantities_are_numerals_and_there_are_no_exclamations enforces the
    brand voice across all three digests and it caught three of these.
    """
    r = readiness or {}
    scored = (r.get("confidence") or "none") != "none" and r.get("score") is not None
    score = int(r["score"]) if scored else None

    if score is not None and score < _READY_LOW:
        return "Keep today easy and protect tonight."
    if score is not None and score >= _READY_HIGH:
        return "Good day to start with the hardest thing."
    if logged_yesterday is False:
        # Deliberately not "you missed yesterday". They know, and the useful
        # half is that today restarts it.
        return "Nothing logged yesterday — pick it back up today."
    if isinstance(classes_this_week, int) and classes_this_week >= 3:
        # The count is already a bullet under Yesterday; repeating it here would
        # be the same number twice in one message.
        return "That is the habit forming. Keep it."
    label = _PETAL_LABEL.get((_furthest_behind(petals, _MORNING_EXPLAINS) or {}).get("id", ""))
    if label:
        return f"If you fix anything today, make it {label}."

    # Mid-band, nothing logged badly, no streak yet. A live preview found a real
    # member landing here with readiness 73 and getting no steer at all, which
    # fails the brief — the line is meant to be there every morning. Saying
    # "nothing needs fixing" is the honest content of that state, and it is a
    # different sentence from having nothing to say.
    if score is not None:
        return "Steady. Nothing needs fixing today."

    # No score and nothing else to go on. Silence beats a generic line — and the
    # morning is not left without an action: with no readiness there is no sleep
    # logged, so "Not logged yet" is carrying the ask. (It used to be the greeting
    # that asked, before the summary was sectioned.)
    return None


def _ordinal(n: int) -> str:
    return {3: "Third", 4: "Fourth", 5: "Fifth",
            6: "Sixth", 7: "Seventh"}.get(n, f"{n}th")


#: Bullet glyph. A hyphen reads as a dash mid-sentence and iMessage does not
#: render markdown, so the character has to carry the list on its own.
_BULLET = "\u2022 "


def _section(title: str, bullets: list[str]) -> list[str]:
    """A titled block, or nothing at all.

    Never a header with an empty body: a "Yesterday" heading over no bullets
    reads as data that failed to load, which is worse than the section being
    absent. Every caller relies on this returning [] so it can concatenate
    unconditionally.
    """
    if not bullets:
        return []
    return [title] + [_BULLET + b for b in bullets]


def build_morning(*, sleep_hours: Optional[float], weight_logged: bool,
                  link: Optional[str], reminders: Optional[list] = None,
                  readiness: Optional[Dict[str, Any]] = None,
                  petals: Optional[list] = None,
                  yesterday: Optional[Dict[str, Any]] = None,
                  classes_this_week: Optional[int] = None,
                  protocol_name: str = "",
                  task_count: int = 0,
                  total_minutes: Optional[int] = None,
                  agenda: Optional[list] = None,
                  sun: Optional[Dict[str, Any]] = None,
                  challenges: Optional[list] = None,
                  coach: Optional[list] = None) -> Optional[str]:
    """Where they stand, what yesterday held, what today holds, what is missing.

    WHY THIS IS SECTIONED AND BULLETED

    It used to be four dense lines — readiness, yesterday, today, steer — each a
    sentence with commas doing the work of structure. Everything was in there and
    none of it was findable: "Yesterday: 3 meals, 1.8 L. Third class this week."
    is three unrelated facts in one breath, and the reminder sat below the plan
    with no indication it was a different kind of thing.

    A member reads this once, at wake, on a phone. So it is a document now: a
    headline they always get, then only the sections that have content, each a
    short list. Length is not the thing to minimise here — scanability is. Four
    lines nobody can parse is worse than twelve they can.

    This does NOT loosen the three-text ceiling. That rule is about how many
    MESSAGES a member gets, and this is still one.

    EVERY ARGUMENT AFTER `reminders` IS OPTIONAL

    A caller that knows only the night still gets a usable message. The enrichment
    arrived one source at a time and a half-wired caller should degrade to a
    smaller summary rather than to an exception.

    READINESS NEEDS SLEEP, AND SAYS SO

    The score is computed from the night, so before sleep is logged there is no
    score. When that happens the ask moves into "Not logged yet" and EVERY OTHER
    SECTION STILL SENDS — withholding the summary until someone logs sleep
    punishes them for the thing being asked for.

    `challenges` is the member's active challenges from
    GET /api/v1/community/challenges/active, grouped here by what they ask for
    rather than listed one by one — see challenge_bullets.

    `agenda` is all of today's reminders, for the preview; `reminders` is the
    subset this digest DELIVERS. When only `reminders` is passed the preview falls
    back to it, so an un-updated caller shows what it carries rather than nothing.
    """
    ready = readiness_line(readiness, petals)
    slept = _hm(sleep_hours)
    scored = bool(ready)

    # ── the headline, always present ─────────────────────────────────────────
    if ready:
        head = f"Morning. {ready}"
    elif slept:
        # Sleep is known, readiness is not — a wearable gap, or too little else
        # logged to score it. Report the night; never invent a score.
        head = f"Morning. You slept {slept}."
    else:
        head = "Morning."

    lines = [head]

    # The challenge recap rides in the Yesterday section rather than the
    # Challenges one: it is history, and Challenges is the list of things that can
    # still be done today. Appended last so the metrics they logged come first.
    challenges = _by_group(challenges)
    y_bullets = yesterday_bullets(yesterday, classes_this_week)
    kept = challenge_yesterday_bullet(challenges)
    if kept and y_bullets:
        y_bullets.append(kept)
    y = _section("Yesterday", y_bullets)
    # NO PROTOCOLS IN THE MORNING. The plan's "Protocol — N tasks" line and the
    # coach-protocol sessions are left out on purpose: the day's commitments are
    # the challenges, and expert-led ones arrive in `challenges` like any other
    # (the API folds run-engine challenges into /challenges/active). The
    # protocol_name / task_count / coach arguments are still accepted so callers
    # need no change, and are ignored here.
    t = _section("Today", today_bullets(
        reminders=agenda if agenda is not None else reminders,
        sun=sun,
    ))
    # Between Today and what is missing, deliberately. A challenge is a reason to
    # do the things in Today, so it reads after them; and it is not a gap in their
    # logging, so it does not belong under Not logged yet.
    c_bullets = challenge_bullets(challenges)
    # Where they stand, after what to do: the to-do is the action, the standing
    # is the reason (hos-messaging-service#3).
    c_bullets.extend(standing_bullets(challenges))
    # One line of motivation, inside the section it is about. The day's overall
    # steer closes the whole message and speaks to readiness; this speaks only to
    # the challenges, and putting it at the end of the message would make the two
    # compete.
    c_steer = challenge_steer(challenges)
    if c_bullets and c_steer:
        c_bullets.append(c_steer)
    c = _section("Challenges", c_bullets)
    m = _section("Not logged yet", missing_bullets(
        sleep_hours=sleep_hours,
        weight_logged=weight_logged,
        yesterday=yesterday,
        readiness_scored=scored or readiness is None,
    ))

    for block in (y, t, c, m):
        if block:
            lines.append("")          # a blank line between sections
            lines.extend(block)

    # The steer closes it, because a decision about the day belongs after the
    # day has been described. It is chosen from the data, never generated —
    # see steer_line.
    steer = steer_line(
        readiness=readiness, petals=petals,
        # None, not False, when nobody passed yesterday's data: "we did not look"
        # and "they logged nothing" are different facts.
        logged_yesterday=(bool(yesterday_bullets(yesterday, classes_this_week))
                          if yesterday is not None else None),
        classes_this_week=classes_this_week,
    )
    if steer:
        lines.append("")
        lines.append(steer)

    return _with_link(lines, link)


def build_afternoon(*, totals: Dict[str, Any], water_ml: Any,
                    link: Optional[str], reminders: Optional[list] = None) -> Optional[str]:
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

    lines.extend(_reminder_lines(reminders))
    return _with_link(lines, link)


#: A card is worth offering once the day has enough on it to look like a day.
#: Below this the flower is mostly empty petals, and a member who asks for the
#: card gets something they would not want to post.
_CARD_WORTH_OFFERING_KCAL = 400


def card_offer(*, totals: Optional[Dict[str, Any]] = None, water_ml: Any = None,
               sun_logged: bool = False, meals: int = 0) -> Optional[str]:
    """`Want today's card to share?` — or None when the day has nothing on it.

    OFFERED, NOT SENT

    The link itself is not in this text. The member replies, the assistant calls
    `share_card`, and the link arrives then.

    That is one more round trip than attaching it here, and it is the right
    trade twice over: a link nobody asked for is the thing that makes a daily
    text feel like marketing, and the card is only worth the tap on a day that
    actually has something to show. Asking also tells us whether anyone wants
    this at all, which attaching it never would.
    """
    kcal = 0.0
    try:
        kcal = float((totals or {}).get("calories") or 0)
    except (TypeError, ValueError):
        kcal = 0.0
    try:
        ml = int(water_ml or 0)
    except (TypeError, ValueError):
        ml = 0

    substantial = (
        meals > 0
        or kcal >= _CARD_WORTH_OFFERING_KCAL
        or ml >= 1000
        or sun_logged
    )
    if not substantial:
        return None
    return "Want today's card to share?"


def build_evening(*, totals: Dict[str, Any], water_ml: Any,
                  workout_logged: bool, link: Optional[str],
                  reminders: Optional[list] = None,
                  offer_card: bool = False, meals: int = 0,
                  sun_logged: bool = False) -> Optional[str]:
    """The close of the day. Always sent, even when empty.

    The other two can be skipped; this one is the member's daily point of
    contact, and a channel that goes quiet on a quiet day is a channel people
    stop checking.

    `offer_card` is off by default so a caller that has not been wired for cards
    behaves exactly as before — the same degrade-to-old-text rule the morning
    summary follows.
    """
    parts = [p for p in (_kcal(totals or {}), _litres(water_ml)) if p]
    lines = [f"Today: {' and '.join(parts)}." if parts
             else "Nothing logged today — worth catching up before bed?"]

    if not workout_logged:
        lines.append("Did you train? Reply and I will log it.")

    # Before the reminders, which are the member's own business and belong last.
    # Only one ask per text: "did you train" is already a question, so the card
    # offer waits for a day that did not need asking.
    if offer_card and workout_logged:
        offer = card_offer(totals=totals, water_ml=water_ml,
                           sun_logged=sun_logged, meals=meals)
        if offer:
            lines.append(offer)

    lines.extend(_reminder_lines(reminders))
    return _with_link(lines, link)


def _reminder_lines(reminders: Optional[list]) -> list[str]:
    """Reminders, grouped by the time they are due.

    ONE LINE PER TIME, NOT PER REMINDER

    Every member-created reminder in production is a supplement, and people
    take several at once: six at 07:30 produced six lines and a ten-line text.
    That is the per-reminder growth the digest exists to prevent, reappearing
    inside the digest — the message stopped multiplying and the lines started.

    So a time is a line: `Vitamin D, Creatine and Zinc (07:30)`. A seventh
    supplement at the same hour costs three words, not a line.

    Times are kept in order and named, because "Zinc" alone does not say
    whether this is the 09:00 one or the 21:00 one when they have both.
    """
    by_time: dict[str, list[str]] = {}
    for r in reminders or []:
        what = (r.get("what") or "").strip()
        if not what:
            continue
        by_time.setdefault((r.get("at") or "").strip(), []).append(what)

    lines = []
    for at, names in by_time.items():
        if len(names) == 1:
            joined = names[0]
        else:
            joined = ", ".join(names[:-1]) + f" and {names[-1]}"
        lines.append(f"Reminder: {joined}" + (f" ({at})" if at else ""))
    return lines


def build_reminder_only(reminder: Dict[str, Any]) -> Optional[str]:
    """A reminder too far from any digest to batch, sent on its own.

    IT SAYS HOW TO STOP IT, AND THE WORD IS NOT "STOP"

    These repeat every 20 minutes until the member ends them, so the way out
    has to travel with the message — a repeating notification that does not
    say how to stop is the definition of nagging.

    "STOP" is unavailable and must stay that way. `^stop$` already maps to
    Intent.DEACTIVATE and switches off the entire channel, the onboarding
    message promises exactly that ("Reply STOP any time to turn these off"),
    and it is the legally required unsubscribe keyword for the SMS half of
    Sendblue. A member who sent STOP to silence a vitamin nudge would
    unsubscribe from the assistant entirely.

    "Done" is the word: it already routes to Intent.TASK_COMPLETE, it is what
    the push buttons have always said, and it means the true thing — the
    reminder is finished because the task is.
    """
    what = (reminder.get("what") or "").strip()
    if not what:
        return None
    # Only on the first send. Repeating the instruction every 20 minutes is
    # its own kind of nagging, and by the second message they have read it.
    if reminder.get("fires"):
        return f"Still: {what}"
    return ("Reminder: " + what + chr(10)
            + "Reply done when it is, or I will say it again in 20 minutes.")


def _with_link(lines: list[str], link: Optional[str]) -> Optional[str]:
    if not lines:
        return None
    if link:
        lines.append(link)
    return "\n".join(lines)
