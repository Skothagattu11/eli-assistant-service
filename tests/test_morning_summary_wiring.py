"""The morning summary's inputs: gated, and fail-soft.

`digest.build_morning` is tested in test_digest.py. This covers the layer that
feeds it — the one that can take a working message and turn it into silence at
07:00, which is the failure a daily digest cannot afford.
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from app.services import reminder_scheduler as rs


class _Ctx:
    protocol_name = "Foundation"
    tasks = [{"duration_minutes": 20}, {"duration_minutes": 25}]
    sleep_duration_hours = 7.0


@pytest.fixture(autouse=True)
def _clean_env():
    before = os.environ.get("MORNING_SUMMARY_USER_IDS")
    os.environ.pop("MORNING_SUMMARY_USER_IDS", None)
    yield
    if before is None:
        os.environ.pop("MORNING_SUMMARY_USER_IDS", None)
    else:
        os.environ["MORNING_SUMMARY_USER_IDS"] = before


class TestTheGate:
    """Unset means nobody. This is the first proactive message whose CONTENT is
    new, it lands at the member's wake time, and it cannot be recalled."""

    def test_unset_means_nobody(self):
        assert rs._gets_full_summary("u-1") is False

    def test_a_listed_member_is_in(self):
        os.environ["MORNING_SUMMARY_USER_IDS"] = "u-1, u-2"
        assert rs._gets_full_summary("u-1") is True
        assert rs._gets_full_summary("u-2") is True

    def test_an_unlisted_member_is_out(self):
        os.environ["MORNING_SUMMARY_USER_IDS"] = "u-1"
        assert rs._gets_full_summary("u-9") is False

    def test_star_opens_it_to_everyone(self):
        os.environ["MORNING_SUMMARY_USER_IDS"] = "*"
        assert rs._gets_full_summary("anyone-at-all") is True

    async def test_a_gated_out_member_gets_no_extras_and_no_calls(self):
        """Not merely empty — no vitals call either. A member who is not in the
        rollout should cost nothing."""
        with patch.object(rs, "httpx") as http:
            extras = await rs._morning_extras("u-9", "2026-10-02", _Ctx())
        assert extras == {}
        assert not http.AsyncClient.called


class TestFailSoft:
    """Every failure path returns a dict build_morning accepts, so the morning
    degrades to the short text instead of to silence."""

    @pytest.fixture(autouse=True)
    def _allowed(self):
        os.environ["MORNING_SUMMARY_USER_IDS"] = "*"

    async def test_an_unreachable_vitals_api_still_yields_the_plan(self):
        with patch.object(rs, "_vitals_token_safe", create=True), \
             patch("app.services.assistant_tools._vitals_token",
                   side_effect=RuntimeError("boom")), \
             patch.object(rs.log_writer, "get_day", return_value={"meals": []}), \
             patch.object(rs, "get_supabase", side_effect=RuntimeError("no db")):
            extras = await rs._morning_extras("u-1", "2026-10-02", _Ctx())
        assert "readiness" not in extras          # nothing invented
        assert extras["protocol_name"] == "Foundation"
        assert extras["task_count"] == 2
        assert extras["total_minutes"] == 45

    async def test_a_failed_class_count_is_absent_not_zero(self):
        """A read error reported as 0 classes is the zero-is-not-a-reading rule
        applied to a number nobody measured."""
        with patch("app.services.assistant_tools._vitals_token", return_value=None), \
             patch.object(rs.log_writer, "get_day", return_value={"meals": []}), \
             patch.object(rs, "get_supabase", side_effect=RuntimeError("no db")):
            extras = await rs._morning_extras("u-1", "2026-10-02", _Ctx())
        assert "classes_this_week" not in extras

    async def test_everything_failing_is_still_a_usable_dict(self):
        from app.services.digest import build_morning

        with patch("app.services.assistant_tools._vitals_token",
                   side_effect=RuntimeError("x")), \
             patch.object(rs.log_writer, "get_day", side_effect=RuntimeError("x")), \
             patch.object(rs, "get_supabase", side_effect=RuntimeError("x")):
            extras = await rs._morning_extras("u-1", "2026-10-02", _Ctx())
        # The real assertion: it composes, and a member still gets a text.
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None, **extras)
        assert out and "Morning." in out
        assert "Readiness" not in out


class TestTheSnapshotIsReadCorrectly:
    @pytest.fixture(autouse=True)
    def _allowed(self):
        os.environ["MORNING_SUMMARY_USER_IDS"] = "*"

    async def test_readiness_and_petals_come_through(self):
        snap = {"readiness": {"score": 75, "delta": -22, "confidence": "limited"},
                "petals": [{"id": "sleep", "progress": 0.4}]}

        class _R:
            status_code = 200

            @staticmethod
            def json():
                return snap

        class _C:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, *a, **kw): return _R()

        with patch("app.services.assistant_tools._vitals_token", return_value="code123"), \
             patch.object(rs.httpx, "AsyncClient", _C), \
             patch.object(rs.log_writer, "get_day", return_value={"meals": []}), \
             patch.object(rs, "get_supabase", side_effect=RuntimeError("skip")):
            extras = await rs._morning_extras("u-1", "2026-10-02", _Ctx())

        assert extras["readiness"]["score"] == 75
        assert extras["petals"][0]["id"] == "sleep"

    async def test_an_unscored_snapshot_is_passed_through_not_dropped(self):
        """confidence 'none' must REACH build_morning, which is what turns the
        greeting into the sleep ask. Dropping it here would look identical to a
        failed fetch and lose the ask."""
        snap = {"readiness": {"score": 0, "delta": None, "confidence": "none"},
                "petals": []}

        class _R:
            status_code = 200

            @staticmethod
            def json():
                return snap

        class _C:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, *a, **kw): return _R()

        from app.services.digest import build_morning

        with patch("app.services.assistant_tools._vitals_token", return_value="code123"), \
             patch.object(rs.httpx, "AsyncClient", _C), \
             patch.object(rs.log_writer, "get_day", return_value={"meals": []}), \
             patch.object(rs, "get_supabase", side_effect=RuntimeError("skip")):
            extras = await rs._morning_extras("u-1", "2026-10-02", _Ctx())

        assert extras["readiness"]["confidence"] == "none"
        out = build_morning(sleep_hours=None, weight_logged=True, link=None, **extras)
        assert "score your readiness" in out
        assert "Readiness 0" not in out
