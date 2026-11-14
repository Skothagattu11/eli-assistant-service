import pytest
import httpx
from unittest.mock import patch, AsyncMock, MagicMock
from app.services.context_service import ContextService, UserContext

BASE = "http://testhost:8002"


def _make_mock_get(response_map: dict):
    """
    Returns an async mock for httpx.AsyncClient.get that dispatches by URL prefix.
    response_map: {url_substring: (status_code, json_body)}
    """
    async def _mock_get(self, url, **kwargs):
        for key, (status, body) in response_map.items():
            if key in url:
                mock_resp = MagicMock(spec=httpx.Response)
                mock_resp.status_code = status
                mock_resp.json.return_value = body
                mock_resp.raise_for_status = MagicMock()
                if status >= 400:
                    mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
                        "error", request=MagicMock(), response=mock_resp
                    )
                return mock_resp
        raise httpx.ConnectError(f"No mock for {url}")

    return _mock_get


@pytest.mark.asyncio
async def test_fetch_user_context_builds_object():
    snapshot_data = {
        "user_id": "u1",
        "profile": {
            "timezone": "America/New_York",
            "wake_time": "06:45",
            "sleep_time": "23:00",
            "primary_goals": ["focus"],
            "blockers": ["calendar_explodes"],
            "meeting_load": "6+h",
        },
        "health": {
            "recovery_score": 61,
            "hrv_rmssd": 52,
            "sleep_duration_hours": 6.8,
        },
        "protocol": {
            "protocol_name": "Recovery Focus",
            "energy_zone": "yellow",
            "tasks": [],
        },
        "sources_fetched": ["sahha"],
        "sources_failed": [],
    }

    mock_get = _make_mock_get({"/snapshot": (200, snapshot_data)})

    with patch("app.services.context_service.settings") as mock_settings:
        mock_settings.PERSONALIZATION_API_URL = BASE
        with patch("httpx.AsyncClient.get", new=mock_get):
            svc = ContextService()
            ctx = await svc.fetch("u1", "2026-04-02")

    assert ctx.user_id == "u1"
    assert ctx.protocol_name == "Recovery Focus"
    assert ctx.recovery_score == 61
    assert ctx.wake_time == "06:45"


@pytest.mark.asyncio
async def test_fetch_handles_api_failure_gracefully():
    mock_get = _make_mock_get({"/snapshot": (500, {})})

    with patch("app.services.context_service.settings") as mock_settings:
        mock_settings.PERSONALIZATION_API_URL = BASE
        with patch("httpx.AsyncClient.get", new=mock_get):
            svc = ContextService()
            ctx = await svc.fetch("u1", "2026-04-02")

    assert ctx.user_id == "u1"
    assert ctx.protocol_name == ""
    assert ctx.recovery_score is None


# ── shared cache, refreshed ahead of expiry ───────────────────────────────────

@pytest.mark.asyncio
async def test_max_age_refreshes_inside_the_ttl_and_plain_reads_still_hit():
    svc = ContextService()
    calls = []

    async def _fake_fetch_all(user_id, for_date, auth_token=None):
        calls.append(user_id)
        return UserContext(user_id=user_id)

    clock = [1000.0]
    with patch.object(svc, "_fetch_all", side_effect=_fake_fetch_all), \
         patch("app.services.context_service.time.monotonic", side_effect=lambda: clock[0]):
        await svc.fetch("u1", "2026-11-14")              # cold: fetch
        clock[0] += 21 * 60
        await svc.fetch("u1", "2026-11-14")              # chat read at 21 min: cache hit
        assert len(calls) == 1
        await svc.fetch("u1", "2026-11-14", max_age_s=20 * 60)  # loop: older than 20 min, refresh
        assert len(calls) == 2
        clock[0] += 25 * 60
        await svc.fetch("u1", "2026-11-14")              # 25 min after the refresh: still warm
        assert len(calls) == 2


def test_chat_and_reminder_loop_share_one_cache():
    from app.services import context_service as cs, message_dispatch, reminder_scheduler
    assert message_dispatch._context_service is cs.context_service
    assert reminder_scheduler._context_service is cs.context_service
