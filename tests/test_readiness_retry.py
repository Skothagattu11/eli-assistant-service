"""A dropped readiness call must not become "you have no data" (2026-10-22)."""
from __future__ import annotations

from unittest.mock import AsyncMock

from app.services import assistant_tools


async def test_one_dropped_call_is_retried(monkeypatch):
    api = AsyncMock(side_effect=[{"error": "HTTP 503"}, {"metrics": [], "history": []}])
    monkeypatch.setattr(assistant_tools, "_api_get", api)
    assert await assistant_tools._readiness_window("u-1", 7) == {"metrics": [], "history": []}
    assert api.await_count == 2


async def test_two_failures_give_up(monkeypatch):
    api = AsyncMock(return_value={"error": "timed out"})
    monkeypatch.setattr(assistant_tools, "_api_get", api)
    assert await assistant_tools._readiness_window("u-1", 7) is None
    assert api.await_count == 2


async def test_the_failure_reads_as_a_fault_not_as_missing_data(monkeypatch):
    monkeypatch.setattr(assistant_tools, "_readiness_window", AsyncMock(return_value=None))
    out = await assistant_tools.execute("get_trends", {"metric": "sleep", "days": 7}, "u-1", can_write=True)
    assert "NOT missing data" in out["error"]
    assert "never say they have no readings" in out["error"]
