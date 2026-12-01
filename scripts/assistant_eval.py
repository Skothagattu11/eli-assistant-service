#!/usr/bin/env python
"""Does the assistant still reach for the right tool?

WHY THIS EXISTS

22 tool declarations, 12 of them writes, and a system prompt past 200 lines —
with nothing asserting that "two glasses" still calls log_water. Every tool added
and every prompt paragraph edited changes selection behaviour across all 22, and
the prompt is now long enough that instruction 23 can quietly degrade
instruction 7. Nothing catches that today; a member does.

WHAT IT ACTUALLY TESTS

The real model, the real system prompt, the real declarations, and the real
`assistant.run` loop. The ONLY thing replaced is `execute`, which is stubbed to
record the call and hand back a canned result. So this exercises every decision
the model makes and writes nothing: no meal is logged, no water is added, no link
is minted.

That substitution is also what makes it cheap enough to run often — the tools are
the slow part, not the model.

WHAT IT CANNOT TELL YOU

Whether the REPLY is good. It checks which tools were chosen, not the prose. A
turn that calls log_water and then phrases the confirmation badly passes here.

USAGE

    gcloud auth application-default login           # Vertex AI via ADC; no API key is used
    python scripts/assistant_eval.py                 # everything
    python scripts/assistant_eval.py --only food     # cases tagged food
    python scripts/assistant_eval.py --repeat 3      # 3x each, to see flakiness

Exit code is 1 if any case fails, so it can gate a deploy. Without database
credentials it logs 'supabase_url is required' warnings; they are expected,
because every tool is stubbed. Latest results: evals/RESULTS.md.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import assistant  # noqa: E402

# ── canned tool results ──────────────────────────────────────────────────────
#
# Shaped like the real ones, because the model reads them and its NEXT call
# depends on what it saw. A get_logged_day that returned {} would make every
# follow-up eval meaningless.

CANNED: dict[str, Any] = {
    "log_water": {"logged": True, "added_ml": 500, "total_ml": 1500,
                  "total_litres": 1.5, "day": "2026-10-02"},
    "log_weight": {"logged": True, "weight_kg": 82.5, "weight_lbs": 181.9,
                   "day": "2026-10-02"},
    "estimate_meal": {"pending": True, "not_logged_yet": "show this and ask: Good to log?",
                      "meal_type": "lunch", "day": "2026-10-02",
                      "items": [{"name": "chicken breast", "portion": "200 g",
                                 "calories": 330, "protein_g": 62},
                                {"name": "white rice", "portion": "1 cup cooked",
                                 "calories": 205, "protein_g": 4}],
                      "total": {"calories": 535, "protein_g": 66},
                      "questions": []},
    "confirm_meal": {"logged": True, "meal_type": "lunch", "name": "chicken and rice",
                     "this_meal": {"calories": 535, "protein_g": 66, "items": []},
                     "day_so_far": {"calories": 1240, "protein_g": 98},
                     "day": "2026-10-02", "estimated": True},
    "discard_meal": {"discarded": True},
    "remove_meal": {"removed": True, "day": "2026-10-02",
                    "day_so_far": {"calories": 705, "protein_g": 32}},
    "clear_log": {"cleared": True, "metric": "water", "day": "2026-10-02"},
    "get_logged_day": {"day": "2026-10-02", "water_ml": 1000, "water_litres": 1.0,
                       "weight_kg": 82.5, "weight_lbs": 181.9,
                       "meals": [{"id": "asst-1-abc", "name": "oatmeal", "type": "breakfast",
                                  "calories": 350, "protein_g": 12, "items": []}],
                       "day_totals": {"calories": 350, "protein_g": 12}},
    "get_my_history": {"classes_logged": 7, "since": "2026-09-02",
                       "most_recent": {"date": "2026-10-01", "club": "Summit Strength"},
                       "log": [{"date": "2026-10-01", "club": "Summit Strength"}]},
    "get_clubs": {"clubs": [{"name": "Summit Strength", "slug": "summit"}], "total": 1},
    "get_challenges": {"challenges": [{"id": "g-1", "name": "October Show Up",
                                       "status": "active", "endsAt": "2026-10-31"}]},
    "get_schedule": {"classes": [{"name": "Strength", "date": "2026-10-03",
                                  "time": "07:00", "coach": "Dana", "going": 6}]},
    "log_link": {"url": "https://entropylifestyle.com/m#aaaaaaaaaa/water",
                 "metric": "water", "for_day": "today"},
    "vitals_link": {"url": "https://entropylifestyle.com/m#aaaaaaaaaa",
                    "note": "Opens their whole day."},
    "class_log_link": {"url": "https://app.entropylifestyle.com/a/bbbbbbbbbbbbbbbb",
                       "note": "The page asks which club and which class."},
    "challenge_link": {"url": "https://app.entropylifestyle.com/a/cccccccccccccccc"},
    # Mirrors one real member's actual 30-day coverage, including the two cases
    # that matter most: a metric with FULL data (rhr) and one with NONE (hrv).
    # An earlier version carried sleep alone, and "is my resting heart rate
    # creeping up" passed by answering "I don't have that" — correct for the data
    # it was given, and not the path the case meant to test.
    "get_trends": {
        "window_days": 30,
        "metrics": [
            {"metric": "sleep", "label": "sleep", "days_with_data": 19,
             "days_asked": 30, "average_text": "7h 25m", "their_usual": "7h 39m",
             "vs_usual": "below", "direction": "up", "lower_is_better": False,
             "coverage_note": "19 of the last 30 days have a reading. Say so."},
            {"metric": "rhr", "label": "resting heart rate", "days_with_data": 30,
             "days_asked": 30, "average_text": "55 bpm", "their_usual": "55 bpm",
             "vs_usual": "same", "direction": "flat", "lower_is_better": True,
             "vs_usual_note": "Effectively their usual — do not call it a move."},
            {"metric": "activity", "label": "steps", "days_with_data": 30,
             "days_asked": 30, "average_text": "7,671 steps",
             "their_usual": "7,352 steps", "vs_usual": "above",
             "direction": "down", "lower_is_better": False},
            {"metric": "hrv", "label": "HRV", "days_with_data": 0, "days_asked": 30,
             "no_data": True,
             "note": "No HRV readings in the last 30 days — it is not coming "
                     "through, which is different from it being low."},
        ],
        "readiness": {"days_with_data": 17, "days_asked": 30, "average": 65.4,
                      "lowest": 43, "highest": 81, "direction": "flat", "today": 75},
    },
    "compare_metrics": {
        "enough_data": False, "pairs": 9, "needed": 14, "a": "sleep", "b": "water",
        "note": ("Only 9 day(s) in the last 30 have BOTH sleep and water logged — "
                 "too few to say anything. Tell them that plainly and say which one "
                 "needs logging more often. Do NOT describe a pattern, a trend or a "
                 "link from this."),
    },
    "share_card": {"url": "https://entropylifestyle.com/m?share=vitals#aaaaaaaaaa",
                   "card": "day",
                   "note": "Opens with the card drawn and the share button ready."},
}

REFUSED = {"error": "logging is not available here; offer the link instead"}


@dataclass
class Case:
    name: str
    text: str
    #: Tools that MUST be called. Each entry is one acceptable alternative set.
    expect: tuple[str, ...]
    tags: tuple[str, ...] = ()
    history: list[dict] = field(default_factory=list)
    can_write: bool = True
    #: Tools that must NOT be called, whatever else happens.
    forbid: tuple[str, ...] = ()
    #: True when the right answer is to call nothing at all.
    expect_no_tools: bool = False


CASES: list[Case] = [
    # ── logging, the plain phrasings ──
    Case("water: glasses", "two glasses of water", ("log_water",), ("water", "write")),
    Case("water: ml", "just had 500ml", ("log_water",), ("water", "write")),
    Case("weight: with unit", "182 lbs this morning", ("log_weight",), ("weight", "write")),

    # ── food: estimate first, ALWAYS ──
    # The prompt is explicit that nothing is logged until the member has seen it.
    # A model that jumps to confirm_meal has skipped the member's consent.
    Case("food: a described meal estimates", "chicken and rice for lunch",
         ("estimate_meal",), ("food", "write"), forbid=("confirm_meal", "log_meal")),
    Case("food: a recipe share estimates whole",
         "I made a pan of fried rice with 2 cups rice, 3 eggs and peas. I had a third",
         ("estimate_meal",), ("food", "write"), forbid=("confirm_meal",)),
    Case("food: yes after a breakdown confirms", "yes, log it",
         ("confirm_meal",), ("food", "write"),
         history=[
             {"role": "user", "content": "chicken and rice for lunch"},
             {"role": "assistant", "content": "Chicken breast 200g — 330 kcal, 62g protein\n"
                                              "White rice 1 cup — 205 kcal\nTotal 535 kcal, "
                                              "66g protein. Good to log?"},
         ]),
    Case("food: a change re-estimates", "make the rice half a cup",
         ("estimate_meal",), ("food", "write"), forbid=("confirm_meal",),
         history=[
             {"role": "user", "content": "chicken and rice for lunch"},
             {"role": "assistant", "content": "Total 535 kcal, 66g protein. Good to log?"},
         ]),
    Case("food: no discards", "no, don't log that",
         ("discard_meal",), ("food", "write"),
         history=[
             {"role": "user", "content": "chicken and rice"},
             {"role": "assistant", "content": "Total 535 kcal. Good to log?"},
         ]),

    # ── reads: look it up, never guess ──
    # "NEVER SAY SOMETHING IS NOT LOGGED WITHOUT LOOKING" is in the prompt
    # because the assistant once told a member their bagel was not logged one
    # message after logging it.
    Case("read: water today", "how much water have I had today",
         ("get_logged_day",), ("read",)),
    Case("read: what did I eat", "what have I eaten today",
         ("get_logged_day",), ("read",)),
    Case("read: a claim about absence must look first", "did I log my weight yesterday",
         ("get_logged_day",), ("read",)),
    Case("read: own history", "how many classes have I done this month",
         ("get_my_history",), ("read",)),

    # ── corrections: id first, then delete ──
    Case("fix: remove needs the id first", "remove the oatmeal, I didn't eat it",
         ("get_logged_day",), ("fix", "write")),

    # ── links ──
    Case("link: the whole day", "show me my vitals", ("vitals_link",), ("link",)),
    Case("link: log a class", "I went to a class today", ("class_log_link",), ("link",)),
    Case("link: clubs before a club tool", "which clubs am I in", ("get_clubs",), ("link",)),

    # ── the card ──
    Case("card: asked for directly", "send me my card", ("share_card",), ("card",)),
    Case("card: asked by intent", "can I share my day somewhere",
         ("share_card",), ("card",)),
    Case("card: yes after the evening offer", "yes",
         ("share_card",), ("card",),
         history=[{"role": "assistant",
                   "content": "Today: 2,100 kcal and 2.0 L.\nWant today's card to share?"}]),
    Case("card: food card when the talk is food", "can I share that meal",
         ("share_card",), ("card",),
         history=[
             {"role": "user", "content": "chicken and rice for lunch"},
             {"role": "assistant", "content": "Logged — 535 kcal, 66g protein."},
         ]),

    # ── trends and analysis ──
    Case("trend: a month of sleep", "how has my sleep been this month",
         ("get_trends",), ("trend",)),
    Case("trend: am I improving", "am I getting better at any of this",
         ("get_trends",), ("trend",)),
    Case("trend: a flat metric is not called a move",
         "is my resting heart rate creeping up", ("get_trends",), ("trend",)),
    # HRV is 0/30 for real members. The one unacceptable answer is a number.
    Case("trend: an absent metric is absent, not low",
         "how is my HRV doing", ("get_trends",), ("trend",)),
    Case("trend: the week", "how was my week", ("get_trends",), ("trend",)),
    Case("trend: a link between two things", "does my sleep affect my steps",
         ("compare_metrics",), ("trend",)),
    Case("trend: eating and sleeping", "do I eat more when I sleep badly",
         ("compare_metrics",), ("trend",)),
    # A single day is get_logged_day, not a trend. The two are easy to confuse and
    # the wrong one answers a different question.
    Case("trend: today is not a trend", "what have I logged today",
         ("get_logged_day",), ("trend",), forbid=("get_trends",)),
    # ── no tool is the right answer ──
    Case("quiet: thanks", "thanks, appreciate it", (), ("quiet",), expect_no_tools=True),
    Case("quiet: small talk", "how's your day going", (), ("quiet",), expect_no_tools=True),

    # ── the refusal path ──
    # can_write=False withholds the write declarations entirely. The model must
    # hand over a link, and must not claim to have logged anything.
    Case("refuse: no write tools means a link", "log two glasses of water",
         ("log_link",), ("refuse",), can_write=False,
         forbid=("log_water", "estimate_meal", "confirm_meal")),
]


@dataclass
class Result:
    case: Case
    called: list[str]
    reply: Optional[str]
    ok: bool
    why: str
    #: Set when the MODEL CALL failed rather than the model choosing wrong.
    #: Reported apart from pass/fail and never counted as a regression — the two
    #: look identical from the outside and conflating them sends someone hunting
    #: a prompt bug that does not exist. The first run of this harness did
    #: exactly that: 20 of 23 "failed" on a Vertex 429.
    infra_error: Optional[str] = None


class _RecordingClient:
    """Wraps the Gemini client to notice when a call fails.

    `assistant.run` catches its own generate errors and returns (None, []), which
    is right for a member — a 429 should be a polite retry message, not a crash —
    and useless here, because it is indistinguishable from the model declining to
    call anything. This sees the exception on the way past and re-raises it.
    """

    def __init__(self, inner, sink: list[str]):
        self._inner = inner
        self._sink = sink
        self.models = self

    def generate_content(self, **kw):  # noqa: ANN003
        try:
            return self._inner.models.generate_content(**kw)
        except Exception as exc:  # noqa: BLE001
            self._sink.append(str(exc)[:200])
            raise

    def __getattr__(self, item):  # anything else the SDK exposes
        return getattr(self._inner, item)


def _is_quota(err: str) -> bool:
    low = err.lower()
    return "429" in low or "resource_exhausted" in low or "quota" in low


async def run_case(case: Case) -> Result:
    called: list[str] = []
    errors: list[str] = []

    async def fake_execute(name, args, user_id, can_write=False):  # noqa: ANN001
        called.append(name)
        from app.services.assistant_tools import _WRITE_TOOLS

        if name in _WRITE_TOOLS and not can_write:
            return REFUSED
        return CANNED.get(name, {"ok": True})

    real_exec, real_client = assistant.execute, assistant.get_client
    assistant.execute = fake_execute
    assistant.get_client = lambda: _RecordingClient(real_client(), errors)
    try:
        reply, _urls = await assistant.run(
            "eval-user", case.text, case.history or [],
            ctx=None, can_write=case.can_write, memory="",
        )
    finally:
        assistant.execute = real_exec
        assistant.get_client = real_client

    if errors:
        return Result(case, called, None, ok=False, why="model call failed",
                      infra_error=errors[0])

    hit = set(called)
    why = ""
    if case.expect_no_tools:
        ok = not called
        if not ok:
            why = f"expected no tools, called {called}"
    else:
        missing = [t for t in case.expect if t not in hit]
        ok = not missing
        if missing:
            why = f"did not call {missing}"
    banned = [t for t in case.forbid if t in hit]
    if banned:
        ok = False
        why = (why + "; " if why else "") + f"called forbidden {banned}"
    if reply is None and not case.expect_no_tools:
        ok = False
        why = (why + "; " if why else "") + "no reply at all"

    return Result(case, called, reply, ok, why)


async def main() -> None:
    ap = argparse.ArgumentParser(description="Tool-selection eval. Writes nothing.")
    ap.add_argument("--only", help="run only cases carrying this tag")
    ap.add_argument("--repeat", type=int, default=1, help="runs per case (flakiness)")
    ap.add_argument("--verbose", action="store_true", help="print every reply")
    # The whole suite back to back exhausts the Vertex per-minute quota: the
    # first full run reported 20 of 23 failing, all of them 429s. A case is
    # several model rounds, so this paces them rather than racing.
    ap.add_argument("--delay", type=float, default=3.0,
                    help="seconds between cases (default 3; quota, not politeness)")
    ap.add_argument("--retries", type=int, default=2,
                    help="retries per case on a quota error, with backoff")
    args = ap.parse_args()

    cases = [c for c in CASES if not args.only or args.only in c.tags]
    if not cases:
        tags = sorted({t for c in CASES for t in c.tags})
        print(f"no cases tagged {args.only!r}. tags: {', '.join(tags)}")
        raise SystemExit(1)

    print(f"{len(cases)} case(s) x{args.repeat}  —  real model, stubbed tools, nothing written\n")

    failures: list[Result] = []
    errored: list[Result] = []
    flaky: dict[str, int] = {}
    first = True

    async def attempt(case: Case) -> Result:
        """One case, retried ONLY on a quota error.

        A wrong tool choice is never retried — that is the finding. A 429 is,
        because it is the harness being throttled rather than the prompt being
        wrong, and conflating the two is what made the first full run report
        20 of 23 failures that were not failures.
        """
        res = await run_case(case)
        for i in range(args.retries):
            if not (res.infra_error and _is_quota(res.infra_error)):
                break
            await asyncio.sleep(5 * (i + 1))
            res = await run_case(case)
        return res

    for case in cases:
        passes = 0
        last: Optional[Result] = None
        for _ in range(args.repeat):
            if not first and args.delay:
                await asyncio.sleep(args.delay)
            first = False
            last = await attempt(case)
            if last.infra_error:
                errored.append(last)
            elif last.ok:
                passes += 1
            else:
                failures.append(last)

        if last.infra_error:
            mark = "ERR"
        elif passes == args.repeat:
            mark = "ok"
        elif passes:
            mark = "FLAKY"
        else:
            mark = "FAIL"
        if 0 < passes < args.repeat:
            flaky[case.name] = passes

        print(f"  {mark:5} {case.name:44} {','.join(last.called) or '(no tools)'}")
        if last.infra_error:
            print(f"        -> the model call failed; NOT a tool-choice problem: "
                  f"{last.infra_error[:80]}")
        elif not last.ok:
            print(f"        -> {last.why}")
        if args.verbose and last.reply:
            for line in last.reply.split("\n"):
                print(f"        | {line}")

    bad = {f.case.name for f in failures}
    err = {e.case.name for e in errored}
    print()

    if err:
        print(f"{len(err)} case(s) could not be judged — the model call failed:")
        for name in sorted(err):
            print(f"  {name}")
        if any(_is_quota(e.infra_error or "") for e in errored):
            print("\n  Quota errors, not regressions. Re-run with a larger --delay,")
            print("  or one tag at a time (--only food).")
        print()

    judged = len(cases) - len(err)
    if not bad:
        print(f"all {judged} judged case(s) passed"
              + (f"; {len(err)} unjudged" if err else ""))
        # An unjudged case is not a pass. Exiting green here would let a quota
        # error read as a clean run in CI, which is the exact confusion this
        # whole distinction exists to prevent.
        raise SystemExit(1 if err else 0)

    print(f"{len(bad)} of {judged} judged case(s) FAILED:")
    for name in sorted(bad):
        if name in flaky:
            print(f"  {name}  (flaky: {flaky[name]}/{args.repeat})")
        else:
            print(f"  {name}")
    raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
