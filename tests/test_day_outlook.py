"""The day outlook: last day and week-on-week vitals, computed and date-free;
and other members' names kept from the model and put back in the reply."""
from datetime import date, timedelta

from app.services import trends
from app.services.ai_handles import TurnHandles
from app.services.assistant import OUTLOOK_RULES, is_outlook

TODAY = date(2026, 10, 28)  # a Wednesday: this week is Mon 26 - Wed 28


def _series(values: dict) -> list:
    """{days ago: value} over 15 readiness dates ending TODAY."""
    out = []
    for k in range(14, -1, -1):
        d = TODAY - timedelta(days=k)
        out.append({"date": d.isoformat(), "value": values.get(k)})
    return out


def _payload():
    return {
        "score": 71, "band": "MODERATE",
        "history": [{"date": (TODAY - timedelta(days=k)).isoformat(),
                     "score": 60 + k if k < 10 else None} for k in range(15)],
        "metrics": [
            # Last night's sleep is keyed by this morning.
            {"key": "sleep", "unit": "min", "when": "last_night", "usual": 420,
             "values": _series({0: 400, 1: 410, 2: 420, 3: 480, 4: 470, 5: 490, 6: 460})},
            {"key": "hrv", "unit": "ms", "when": "last_night", "values": _series({})},
            # Steps feed the next morning's score: key 0 is yesterday's steps.
            {"key": "activity", "unit": "steps", "when": "yesterday", "usual": 8000,
             "values": _series({0: 12000, 1: 9000, 2: 4000, 3: 3000, 4: 5000})},
        ],
        "more_metrics": [
            {"key": "workouts", "unit": "count", "when": "that_day",
             "values": _series({1: 1, 2: 1, 5: 2})},
            {"key": "weight", "unit": "kg", "when": "that_day", "neutral": True,
             "values": _series({0: 80.0, 9: 81.0})},
        ],
    }


def _week(summary, label):
    return next(w for w in summary["this_week_vs_last_week"] if w["metric"] == label)


def test_last_night_and_yesterday():
    s = trends.week_compare(_payload(), TODAY)
    rows = {r["metric"]: r for r in s["last_day"]}
    assert rows["sleep"]["when"] == "last night"
    assert rows["sleep"]["value"] == "6h 40m"
    assert rows["sleep"]["their_usual"] == "7h 00m"
    assert (rows["steps"]["when"], rows["steps"]["value"]) == ("yesterday", "12,000 steps")
    assert rows["workouts"]["value"] == "1 workout"  # that_day: key 1 is yesterday itself


def test_weeks_split_on_monday_and_shift_the_day_metrics():
    s = trends.week_compare(_payload(), TODAY)
    assert (s["today_is"], s["days_into_this_week"]) == ("Wednesday", 3)
    sleep = _week(s, "sleep")
    # this week: mornings Mon-Wed (k 2,1,0); last week: k 3..9
    assert sleep["this_week_days"] == 3 and sleep["last_week_days"] == 4
    assert sleep["move"].startswith("down") and sleep["is_better"] is False
    steps = _week(s, "steps")
    # readiness keys 0,1 are Tue/Mon steps (this week); 2,3,4 are Sun/Sat/Fri.
    assert (steps["this_week_days"], steps["last_week_days"]) == (2, 3)
    assert steps["this_week"] == "10,500 steps"


def test_workouts_are_totals_and_weight_has_no_better_or_worse():
    s = trends.week_compare(_payload(), TODAY)
    w = _week(s, "workouts")
    assert (w["this_week"], w["last_week"]) == ("2 workouts", "2 workouts")
    assert "note" in w
    weight = _week(s, "weight")
    assert weight["this_week"].startswith("80.0 kg")
    assert weight["move"] == "too few days to compare"
    assert "is_better" not in weight


def test_unmeasured_is_named_not_zeroed():
    s = trends.week_compare(_payload(), TODAY)
    assert "HRV" in s["not_coming_through"]
    block = trends.outlook_block(s)
    assert "NOT COMING THROUGH" in block and "HRV" in block


def test_readiness_weeks():
    r = trends.week_compare(_payload(), TODAY)["readiness"]
    assert r["today"] == 71
    assert r["this_week_average"] == 61   # 60, 61, 62
    assert r["last_week_average"] == 66   # 63..69


def test_no_calendar_dates_reach_the_prompt():
    block = trends.outlook_block(trends.week_compare(_payload(), TODAY))
    assert "2026" not in block and "10-2" not in block and "October" not in block


def test_older_api_without_more_metrics_still_answers():
    p = _payload()
    del p["more_metrics"]
    s = trends.week_compare(p, TODAY)
    assert [w["metric"] for w in s["this_week_vs_last_week"]] == ["sleep", "steps"]


def test_outlook_question_is_recognised():
    assert is_outlook("What's my day outlook? Give me a short summary of today")
    assert is_outlook("how's my day looking")
    assert not is_outlook("log two glasses of water")


def test_challenges_are_a_footnote_in_the_rules():
    assert "at most ONE short line on challenges" in OUTLOOK_RULES


# ── people ──────────────────────────────────────────────────────────────────

def _handles():
    h = TurnHandles()
    h.person(["@sam_r", "sam_r", "Sammy"], "Sammy")
    h.person(["@jo"], "@jo")
    h.person(["Mom"], "Mom")  # what family is called is not a name
    return h


def test_names_are_swapped_out_and_back():
    h = _handles()
    hidden = h.hide_people("Sammy leads by 2 days; @jo is 3rd; sam_r poked you. Mom says hi.")
    assert "Sammy" not in hidden and "sam_r" not in hidden and "@jo" not in hidden
    assert "Person A leads" in hidden and "Person B is 3rd" in hidden
    assert "Mom says hi" in hidden
    assert h.restore_people("Person A is ahead, Person B is close.") == "Sammy is ahead, @jo is close."


def test_tool_results_and_arguments():
    h = _handles()
    out = h.outbound({"username": "sam_r", "your_name_for_them": "Sammy",
                      "note": "sam_r did 5 of 7 days"})
    assert out == {"username": "Person A", "your_name_for_them": "Person A",
                   "note": "Person A did 5 of 7 days"}
    assert h.resolve_args({"who": "Person A"}) == {"who": "Sammy"}


def test_short_usernames_are_not_bare_words():
    h = TurnHandles()
    h.person(["@run"], "@run")
    assert h.hide_people("went for a run with @run") == "went for a run with Person A"


def test_readiness_today_falls_back_to_history():
    p = _payload()
    p["score"] = None
    p["history"][0]["score"] = 76  # history[0] is today in this fixture
    assert trends.week_compare(p, TODAY)["readiness"]["today"] == 76


def test_the_button_wording_never_reaches_the_model():
    """The app's button asks about challenges by name; the model answered that
    clause and skipped the vitals (2026-10-28)."""
    import inspect

    from app.services import assistant

    src = inspect.getsource(assistant._run)
    assert src.index("text = OUTLOOK_ASK") < src.index("final_parts = ")
    assert "challenge" not in assistant.OUTLOOK_ASK.lower()
    assert "OUTLOOK DATA is newer than CONTEXT" in OUTLOOK_RULES


# ── a slow API is a failure, never an empty success (2026-10-28) ────────────

def test_a_timeout_is_never_an_empty_error(monkeypatch):
    import asyncio

    import httpx

    from app.services import assistant_tools

    class Slow:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            raise httpx.ReadTimeout("")

    monkeypatch.setattr(assistant_tools.httpx, "AsyncClient", lambda **k: Slow())
    out = asyncio.run(assistant_tools._api_get("/x"))
    assert out["error"] == "ReadTimeout"


def test_readiness_window_rejects_a_reply_without_metrics(monkeypatch):
    import asyncio

    from app.services import assistant_tools

    calls = []

    async def fake_get(path, params=None, timeout=10.0):
        calls.append(timeout)
        return {"error": "ReadTimeout"} if len(calls) == 1 else {}

    monkeypatch.setattr(assistant_tools, "_api_get", fake_get)
    monkeypatch.setattr(assistant_tools.log_writer, "_member_today", lambda uid: TODAY)
    assert asyncio.run(assistant_tools._readiness_window("u", 15)) is None
    assert calls == [assistant_tools.READINESS_TIMEOUT_S]  # no second wait after a timeout


def test_the_outlook_read_starts_before_the_context_read():
    import inspect

    from app.api import eli_routes

    src = inspect.getsource(eli_routes.chat)
    assert src.index("assistant.prefetch_outlook(user_id, ask)") < src.index("_context_service.fetch")


def test_a_prefetched_read_is_used_and_a_stale_one_is_not(monkeypatch):
    import asyncio

    from app.services import assistant, assistant_tools

    async def window(user_id, days, timeout=None):
        return {"metrics": [], "history": [], "score": 70, "band": "MODERATE"}

    monkeypatch.setattr(assistant_tools, "_readiness_window", window)
    monkeypatch.setattr(assistant_tools.log_writer, "_member_today", lambda uid: TODAY)

    async def go():
        assistant.prefetch_outlook("u", "what's my day outlook")
        assert "u" in assistant._OUTLOOK_PREFETCH
        note = await assistant._outlook_note("u")
        assert "Readiness today 70" in note and "u" not in assistant._OUTLOOK_PREFETCH
        assistant.prefetch_outlook("u", "log a glass of water")
        assert "u" not in assistant._OUTLOOK_PREFETCH

    asyncio.run(go())


def test_an_outlook_has_room_after_the_models_thinking():
    """700 tokens, thinking included, cut an outlook off at "sleep was 6h"."""
    import inspect

    from app.services import assistant

    src = inspect.getsource(assistant._run)
    assert "max_tokens=OUTLOOK_MAX_TOKENS if outlook else 700" in src
    assert src.index("outlook = is_outlook(text)") < src.index("max_tokens=OUTLOOK_MAX_TOKENS")
    assert assistant.OUTLOOK_MAX_TOKENS >= 2048
    assert "never give water, food, steps" in OUTLOOK_RULES
