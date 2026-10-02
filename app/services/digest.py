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


def yesterday_line(day: Optional[Dict[str, Any]],
                   classes_this_week: Optional[int] = None) -> Optional[str]:
    """`Yesterday: 3 meals, 1.8 L. Third class this week.` or None.

    Built from what the member actually logged, because that is what the
    assistant recorded — a recap that ignores it reads as having forgotten the
    conversation they had.

    None on a day with nothing logged. "Yesterday: nothing" is a scolding, and
    they already know.
    """
    d = day or {}
    bits: list[str] = []

    meals = d.get("meals") or []
    if meals:
        bits.append(f"{len(meals)} meal{'s' if len(meals) != 1 else ''}")
    water = _litres(d.get("water_ml"))
    if water:
        bits.append(water)
    kcal = _kcal(d.get("day_totals") or {})
    if kcal and not meals:
        bits.append(kcal)

    if not bits:
        return None

    out = f"Yesterday: {', '.join(bits)}."
    # The week trend, only when the number is worth hearing. "First this week"
    # on a Monday is noise; from the third it is a streak.
    if isinstance(classes_this_week, int) and classes_this_week >= 3:
        out += f" {_ordinal(classes_this_week)} class this week."
    return out


def today_line(*, protocol_name: str = "", task_count: int = 0,
               total_minutes: Optional[int] = None) -> Optional[str]:
    """`Today: Foundation · 5 tasks · 45 min.` or None when there is no plan."""
    if not protocol_name and not task_count:
        return None
    bits = [b for b in [
        protocol_name or None,
        f"{task_count} task{'s' if task_count != 1 else ''}" if task_count else None,
        f"{int(total_minutes)} min" if total_minutes else None,
    ] if b]
    return "Today: " + " · ".join(bits) + "."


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
        # The count is already in yesterday_line; repeating it here would be the
        # same number twice in a four-line text.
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

    # No score and nothing else to go on. Silence beats a generic line: the
    # greeting is already asking them for sleep.
    return None


def _ordinal(n: int) -> str:
    return {3: "Third", 4: "Fourth", 5: "Fifth",
            6: "Sixth", 7: "Seventh"}.get(n, f"{n}th")


def build_morning(*, sleep_hours: Optional[float], weight_logged: bool,
                  link: Optional[str], reminders: Optional[list] = None,
                  readiness: Optional[Dict[str, Any]] = None,
                  petals: Optional[list] = None,
                  yesterday: Optional[Dict[str, Any]] = None,
                  classes_this_week: Optional[int] = None,
                  protocol_name: str = "",
                  task_count: int = 0,
                  total_minutes: Optional[int] = None) -> Optional[str]:
    """Last night, where they stand, what today is for, and one line of steer.

    Every argument after `reminders` is optional, so a caller that knows only
    the night still gets the original two-line text. That is deliberate: the
    enrichment arrives one source at a time, and a half-wired caller should
    degrade to the old message rather than to an exception.

    READINESS NEEDS SLEEP, AND SAYS SO

    The score is computed from the night, so before sleep is logged there is no
    score to give. When that happens the ask replaces the score and EVERY OTHER
    SECTION STILL SENDS — the summary stands on its own, and withholding it
    until someone logs sleep punishes them for the thing being asked for.

    The ask only promises a score when `readiness` was actually passed and came
    back unscored. A caller that was never wired for readiness should not make
    a promise on behalf of code that is not running.
    """
    lines: list[str] = []

    ready = readiness_line(readiness, petals)
    slept = _hm(sleep_hours)

    if ready:
        lines.append(f"Morning. {ready}")
    elif slept:
        # Sleep is known but readiness is not — a wearable gap, or too little
        # else logged to score it. Report the night; do not invent a score.
        lines.append(f"Morning. You slept {slept}.")
    elif readiness is not None:
        lines.append("Morning. How did you sleep? Reply with the hours and "
                     "I'll score your readiness.")
    else:
        lines.append("Morning. How did you sleep? Reply with the hours.")

    yday = yesterday_line(yesterday, classes_this_week)
    if yday:
        lines.append(yday)
    today = today_line(protocol_name=protocol_name, task_count=task_count,
                       total_minutes=total_minutes)
    if today:
        lines.append(today)

    # The steer yields to a reminder — see the ordering note above.
    if not reminders:
        steer = steer_line(
            readiness=readiness, petals=petals,
            # None, not False, when nobody passed yesterday's data: "we did not
            # look" and "they logged nothing" are different facts.
            logged_yesterday=(yday is not None) if yesterday is not None else None,
            classes_this_week=classes_this_week,
        )
        if steer:
            lines.append(steer)

    # Only when the morning is otherwise bare. Alongside readiness, a plan and
    # a steer this is a fifth line in a text already at its ceiling.
    if not weight_logged and len(lines) == 1:
        lines.append("Weight too, if you are near the scale.")

    lines.extend(_reminder_lines(reminders))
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
