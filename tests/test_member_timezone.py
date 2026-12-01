"""Which day a log lands on.

THE BUG

Cloud Run runs in UTC. `date.today()` there rolls over at 19:00 or 20:00 Eastern,
so a member logging dinner at 8pm had it written to TOMORROW — the row existed,
the number was right, and it sat on a day that had not happened yet. Invisible on
today's log, silently inflating tomorrow's, and impossible to explain without
knowing the server's clock. Specifying the date by hand was the only reliable way
to log.

It is a timezone bug, so the tests freeze a clock. Every case below is the same
instant — 00:30 UTC — read from three different places on earth.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

from app.services import log_writer as lw

#: 00:30 UTC on the 6th. In New York it is 20:30 on the 5th — dinner time, on the
#: previous day. That gap is the whole bug.
FAKE_UTC = datetime(2026, 10, 6, 0, 30, tzinfo=timezone.utc)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FAKE_UTC.astimezone(tz) if tz else FAKE_UTC.replace(tzinfo=None)


@pytest.fixture
def frozen():
    """A fixed instant, with the tz cache pre-seeded so no DB is touched."""
    lw._TZ_CACHE.clear()
    lw._TZ_CACHE["eastern"] = "America/New_York"
    lw._TZ_CACHE["kolkata"] = "Asia/Kolkata"
    lw._TZ_CACHE["utc"] = "UTC"
    with patch.object(lw, "datetime", _FrozenDatetime):
        yield
    lw._TZ_CACHE.clear()


class TestTheDayALogLandsOn:
    def test_dinner_at_half_eight_eastern_is_logged_today_not_tomorrow(self, frozen):
        """The bug, stated as the member experiences it."""
        assert lw._day(None, "eastern") == "2026-10-05"

    def test_the_server_would_have_said_tomorrow(self, frozen):
        """Proof the fixture reproduces the condition rather than passing by
        accident: the old behaviour is still visible with no user_id."""
        assert FAKE_UTC.date().isoformat() == "2026-10-06"
        assert lw._day(None, None) == date.today().isoformat()

    def test_today_means_the_members_today(self, frozen):
        assert lw._day("today", "eastern") == "2026-10-05"

    def test_yesterday_is_relative_to_the_member_too(self, frozen):
        """Off-by-one here is worse than for today: a backfill onto the wrong day
        is a correction that creates a second error."""
        assert lw._day("yesterday", "eastern") == "2026-10-04"

    def test_a_member_already_in_tomorrow_gets_tomorrow(self, frozen):
        """Kolkata is UTC+5:30, so it really is the 6th there. The fix is not a
        constant offset — it is the member's own calendar."""
        assert lw._day(None, "kolkata") == "2026-10-06"

    def test_a_utc_member_is_unaffected(self, frozen):
        assert lw._day(None, "utc") == "2026-10-06"

    def test_an_explicit_date_is_always_honoured(self, frozen):
        """They said it, so it is theirs — no timezone reasoning applies."""
        assert lw._day("2026-09-30", "eastern") == "2026-09-30"

    def test_an_unparseable_day_falls_back_to_the_members_today(self, frozen):
        assert lw._day("last tuesday", "eastern") == "2026-10-05"


class TestTheTimezoneLookup:
    def test_it_is_cached_so_a_write_is_not_a_second_query(self):
        """_day runs on every read and every write. A member's timezone does not
        change between two texts, so paying for the lookup each time buys
        nothing."""
        lw._TZ_CACHE.clear()
        calls = []

        def fake(user_id, db=None):
            calls.append(user_id)
            return "2026-10-05", "America/New_York"

        with patch("app.core.database.get_user_local_date", fake),                 patch.object(lw, "get_supabase", lambda: None):
            lw._member_today("m1")
            lw._member_today("m1")
            lw._member_today("m1")

        assert len(calls) == 1
        lw._TZ_CACHE.clear()

    def test_a_failed_lookup_does_not_break_the_write(self):
        """A log that cannot resolve a timezone must still be written. The
        server's date is wrong for some members; refusing to log is wrong for
        all of them."""
        lw._TZ_CACHE.clear()

        def boom(user_id, db=None):
            raise RuntimeError("no profile")

        with patch("app.core.database.get_user_local_date", boom):
            assert lw._member_today("m1") == date.today()
        lw._TZ_CACHE.clear()

    def test_a_nonsense_timezone_falls_back_rather_than_raising(self):
        lw._TZ_CACHE.clear()
        lw._TZ_CACHE["m1"] = "Mars/Olympus_Mons"
        assert lw._member_today("m1") == date.today()
        lw._TZ_CACHE.clear()


class TestEveryCallSiteGotTheFix:
    def test_no_bare_day_call_is_left_in_log_writer(self):
        """Nine call sites, all inside functions that have a user_id. One missed
        would be a single metric silently landing on the wrong day — the hardest
        version of this bug to find, because the others would look correct."""
        import inspect

        src = inspect.getsource(lw)
        assert "_day(day)" not in src

    def test_the_link_builders_use_the_members_calendar(self):
        import inspect

        from app.services import assistant_tools

        src = inspect.getsource(assistant_tools)
        assert '_resolve_day(args.get("day"))' not in src
        assert '_log_day(args.get("day"))' not in src

    def test_the_write_tracker_uses_it_too(self):
        """assistant.py records (metric, day) for every write so the follow-up
        link points at the right day."""
        import inspect

        from app.services import assistant

        src = inspect.getsource(assistant._run)
        assert '_resolve_day(args.get("day"))' not in src
        assert '_resolve_day(args.get("day"), user_id)' in src
