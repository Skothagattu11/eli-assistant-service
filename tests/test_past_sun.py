"""Sun logged after the fact, by text (hos-energy-app cc_s1)."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import MagicMock

from app.services import assistant_tools as tools
from app.services import past_sun as ps
from app.services import workout_reviews as wr

AL = "aaaaaaaa-0000-0000-0000-000000000001"
NY = "America/New_York"


class _Res:
    def __init__(self, data):
        self.data = data


class APIError(Exception):
    """Shaped like postgrest's: the message is what the member should hear."""
    def __init__(self, message):
        super().__init__({"message": message, "code": "23505"})
        self.message = message


class DB:
    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def rpc(self, name, params):
        self.calls.append((name, params))
        ans = self.answers.get(name)
        q = MagicMock()
        if isinstance(ans, Exception):
            q.execute.side_effect = ans
        else:
            q.execute.return_value = _Res(ans(params) if callable(ans) else ans)
        return q

    def logged(self):
        return [p for n, p in self.calls if n == "fn_log_past_sun_as"]


def run(coro):
    return asyncio.run(coro)


def test_ten_to_ten_thirty_is_their_clock_not_utc():
    a, b, ask = ps.window("2026-10-14", "10:00", "10:30", None, NY)
    assert ask is None
    assert a.astimezone(timezone.utc) == datetime(2026, 10, 14, 14, 0, tzinfo=timezone.utc)
    assert (b - a).total_seconds() == 1800


def test_any_two_of_start_end_minutes():
    a, b, _ = ps.window("2026-10-14", "12:00", None, 20, NY)
    assert b.strftime("%H:%M") == "12:20"
    a, b, _ = ps.window("2026-10-14", None, "7:45", 45, NY)
    assert a.strftime("%H:%M") == "07:00"
    assert ps.window("2026-10-14", None, None, 20, NY)[2].startswith("when it started")
    assert ps.window("2026-10-14", "noonish", "13:00", None, NY)[2].startswith("the times")


def test_logs_today_with_the_estimate_and_says_where_it_went():
    db = DB(fn_log_past_sun_as="s1", fn_sun_challenge_routes_as=[{"title": "Sunlight", "status": "pending"}])

    async def est(a, b):
        return {"available": True, "iu": 418.6, "avg_uv": 4.2}

    out = run(ps.log(AL, db, day="2026-10-14", today="2026-10-14", tz_name=NY,
                     start="10:00", end="10:30", minutes=None, estimate=est))
    assert out["logged"] == "sunlight" and out["minutes"] == 30
    assert out["from"] == "10:00" and out["to"] == "10:30"
    assert out["vitamin_d_iu"] == 419
    assert out["challenges"]["waiting_for_approval"] == ["Sunlight"]
    sent = db.logged()[0]
    assert sent["p_user"] == AL and sent["p_iu"] == 418.6 and sent["p_started"].startswith("2026-10-14T10:00:00-04:00")


def test_earlier_day_skips_the_estimate_rather_than_using_todays_sun():
    db = DB(fn_log_past_sun_as="s2", fn_sun_challenge_routes_as=[])
    called = []

    async def est(a, b):
        called.append(1)
        return {"available": True, "iu": 999}

    out = run(ps.log(AL, db, day="2026-10-13", today="2026-10-14", tz_name=NY,
                     start="12:00", end="12:30", minutes=None, estimate=est))
    assert out["logged"] == "sunlight" and not called
    assert db.logged()[0]["p_iu"] is None and "earlier day" in out["note"]
    assert out["challenges"] is None


def test_estimate_failing_still_logs_the_minutes():
    db = DB(fn_log_past_sun_as="s3", fn_sun_challenge_routes_as=[{"title": "Sunlight", "status": "counts"}])

    async def est(a, b):
        raise RuntimeError("uv down")

    out = run(ps.log(AL, db, day="2026-10-14", today="2026-10-14", tz_name=NY,
                     start="09:00", end="09:20", minutes=None, estimate=est))
    assert out["logged"] == "sunlight" and out["challenges"]["counts"] == ["Sunlight"]


def test_the_databases_refusal_is_passed_on():
    db = DB(fn_log_past_sun_as=APIError("You already have sun logged in that time"))
    out = run(ps.log(AL, db, day="2026-10-14", today="2026-10-14", tz_name=NY,
                     start="10:00", end="10:30", minutes=None))
    assert out == {"logged": False, "error": "You already have sun logged in that time"}


def test_missing_times_asks_and_writes_nothing():
    db = DB()
    out = run(ps.log(AL, db, day="2026-10-14", today="2026-10-14", tz_name=NY,
                     start=None, end=None, minutes=None))
    assert out["logged"] is False and "ask" in out and not db.calls


def test_sun_routes_use_the_sun_function():
    db = DB(fn_sun_challenge_routes_as=[{"title": "Sunlight", "status": "skipped", "reason": "too_old"}])
    out = wr.sun_routes(AL, "s1", db)
    assert out["not_counted"] == [{"challenge": "Sunlight", "why": "only the last week can be added"}]
    assert wr.sun_routes(AL, None, db) is None


def test_log_sun_is_a_write_tool():
    assert "log_sun" in tools._WRITE_TOOLS
    assert "log_sun" not in [d.name for d in tools.tools_for(False)[0].function_declarations]
    assert "log_sun" in [d.name for d in tools.tools_for(True)[0].function_declarations]
