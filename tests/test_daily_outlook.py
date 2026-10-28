"""Outlook numbers built ahead of the question, and the trend tools reading them."""
import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.services import assistant, assistant_tools, daily_outlook, trends

NY = ZoneInfo("America/New_York")


def _at(hour: int) -> datetime:
    return datetime(2026, 10, 28, hour, 0, tzinfo=NY)


def _built(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


# ── when a row is built ─────────────────────────────────────────────────────

def test_nothing_before_the_morning():
    assert daily_outlook._due(_at(4), None) is False


def test_first_build_after_the_morning():
    assert daily_outlook._due(_at(6), None) is True


def test_a_row_with_last_night_is_kept():
    assert daily_outlook._due(_at(8), {"has_last_night": True, "built_at": _built(300)}) is False


def test_a_row_waiting_for_the_night_is_retried_not_hammered():
    waiting = {"has_last_night": False}
    assert daily_outlook._due(_at(8), {**waiting, "built_at": _built(10)}) is False
    assert daily_outlook._due(_at(8), {**waiting, "built_at": _built(60)}) is True
    # By the afternoon the night is not coming.
    assert daily_outlook._due(_at(14), {**waiting, "built_at": _built(600)}) is False


def test_last_night_is_read_from_the_summary():
    assert daily_outlook.has_last_night({"last_day": [{"metric": "sleep", "when": "last night"}]})
    assert not daily_outlook.has_last_night({"last_day": [{"metric": "steps", "when": "yesterday"}]})


# ── the stored window, cut to what a tool asks for ──────────────────────────

def _payload(days: int = 30):
    vals = [{"date": f"d{k}", "value": k} for k in range(days)]
    return {"score": 70, "history": [{"date": f"d{k}", "score": k} for k in range(days)],
            "metrics": [{"key": "sleep", "unit": "min", "values": vals}],
            "more_metrics": [{"key": "weight", "unit": "kg", "values": vals}]}


def test_window_keeps_the_last_n_days_of_everything():
    w = daily_outlook.window(_payload(), 7)
    assert [v["value"] for v in w["metrics"][0]["values"]] == list(range(23, 30))
    assert len(w["more_metrics"][0]["values"]) == 7
    assert len(w["history"]) == 7
    assert w["score"] == 70
    assert len(_payload()["metrics"][0]["values"]) == 30  # the stored copy is untouched


def test_trend_tools_read_the_stored_window_and_skip_the_api(monkeypatch):
    async def stored(user_id):
        return {"payload": _payload(), "summary": {}}

    async def api(*a, **k):
        raise AssertionError("the slow read should not run when today's window is stored")

    monkeypatch.setattr(daily_outlook, "today", stored)
    monkeypatch.setattr(assistant_tools, "_readiness_window", api)
    out = asyncio.run(assistant_tools.execute("get_trends", {"metric": "sleep", "days": 7}, "u"))
    sleep = out["metrics"][0]
    assert sleep["days_with_data"] == 7 and sleep["average"] == 26.0


def test_trend_tools_fall_back_to_the_api_without_a_row(monkeypatch):
    async def none(user_id):
        return None

    async def api(user_id, days):
        return _payload(days)

    monkeypatch.setattr(daily_outlook, "today", none)
    monkeypatch.setattr(assistant_tools, "_readiness_window", api)
    out = asyncio.run(assistant_tools.execute("get_trends", {"metric": "sleep", "days": 14}, "u"))
    assert out["metrics"][0]["days_with_data"] == 14


# ── the assistant ───────────────────────────────────────────────────────────

def _summary():
    return {"today_is": "Wednesday", "days_into_this_week": 3,
            "readiness": {"today": 76, "band": "HIGH"}, "last_day": [],
            "this_week_vs_last_week": [], "not_coming_through": []}


def test_the_outlook_uses_todays_row(monkeypatch):
    async def row(user_id):
        return {"payload": {}, "summary": _summary()}

    monkeypatch.setattr(daily_outlook, "today_or_build", row)
    note = asyncio.run(assistant._outlook_note("u"))
    assert "Readiness today 76" in note and "this morning" in note


def test_other_turns_get_todays_numbers_only_when_built(monkeypatch):
    async def row(user_id):
        return {"payload": {}, "summary": _summary()}

    async def none(user_id):
        return None

    async def never(user_id):
        raise AssertionError("a turn that is not an outlook must never build")

    monkeypatch.setattr(daily_outlook, "build", never)
    monkeypatch.setattr(daily_outlook, "today", row)
    assert "THEIR NUMBERS TODAY" in asyncio.run(assistant._numbers_note("u"))
    monkeypatch.setattr(daily_outlook, "today", none)
    assert asyncio.run(assistant._numbers_note("u")) == ""


def test_run_due_builds_only_the_due_members(monkeypatch):
    built = []
    members = [
        {"user_id": "early", "now": _at(4), "row": None},
        {"user_id": "fresh", "now": _at(7), "row": None},
        {"user_id": "done", "now": _at(7), "row": {"has_last_night": True, "built_at": _built(5)}},
    ]
    monkeypatch.setattr(daily_outlook, "_candidates", lambda: members)

    async def build(uid, timeout=None):
        built.append(uid)
        return {"summary": {}}

    monkeypatch.setattr(daily_outlook, "build", build)
    assert asyncio.run(daily_outlook.run_due()) == 1
    assert built == ["fresh"]


def test_the_job_is_scheduled():
    import inspect

    from app.services import reminder_scheduler

    assert 'id="daily_outlooks"' in inspect.getsource(reminder_scheduler.start_scheduler)
    assert trends.week_compare  # the summary is the same computation the live path used


def test_background_builds_wait_longer_and_failures_cool_down(monkeypatch):
    """The first run timed out every member at 40 s while the API took 42-75 s,
    and a member with no data would have been retried every 15 minutes."""
    seen = []

    async def window(user_id, days, timeout=None):
        seen.append(timeout)
        return None  # e.g. a 404: no data

    monkeypatch.setattr(assistant_tools, "_readiness_window", window)
    monkeypatch.setattr(daily_outlook, "_local_now", lambda uid: _at(7))
    monkeypatch.setattr(daily_outlook, "_candidates",
                        lambda: [{"user_id": "nodata", "now": _at(7), "row": None}])
    daily_outlook._failed.clear()
    assert asyncio.run(daily_outlook.run_due()) == 0
    assert seen == [daily_outlook.BUILD_TIMEOUT_S] and daily_outlook.BUILD_TIMEOUT_S > 40
    assert asyncio.run(daily_outlook.run_due()) == 0
    assert len(seen) == 1  # cooling down, not retried
    daily_outlook._failed.clear()
