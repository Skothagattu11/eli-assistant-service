import pytest
import httpx
import respx
from app.services.context_service import ContextService, UserContext


@pytest.mark.asyncio
@respx.mock
async def test_fetch_user_context_builds_object(monkeypatch):
    monkeypatch.setenv("PERSONALIZATION_API_URL", "http://localhost:8002")

    profile_data = {
        "user_id": "u1",
        "timezone": "America/New_York",
        "onboarding_data": {
            "wake_time": "06:45",
            "sleep_time": "23:00",
            "primary_goals": ["focus"],
            "blockers": ["calendar_explodes"],
            "meeting_load": "6+h",
        },
    }
    plan_data = {
        "user_id": "u1",
        "date": "2026-04-02",
        "protocol_name": "Recovery Focus",
        "energy_zone": "yellow",
        "tasks": [],
        "confidence_score": 0.85,
        "reasoning": "Low HRV",
        "total_duration_minutes": 0,
        "gaps_analysis": [],
        "calendar_context": "Heavy meetings",
    }
    metrics_data = {
        "user_id": "u1",
        "metrics": [{"recovery_score": 61, "hrv_rmssd": 52, "sleep_duration_hours": 6.8, "date": "2026-04-02"}],
    }

    respx.get("http://localhost:8002/api/v1/users/u1/profile").mock(
        return_value=httpx.Response(200, json=profile_data)
    )
    respx.get("http://localhost:8002/api/v1/personalization/daily-plan/u1/2026-04-02").mock(
        return_value=httpx.Response(200, json=plan_data)
    )
    respx.get("http://localhost:8002/api/v1/health/metrics").mock(
        return_value=httpx.Response(200, json=metrics_data)
    )

    svc = ContextService()
    ctx = await svc.fetch("u1", "2026-04-02")

    assert ctx.user_id == "u1"
    assert ctx.protocol_name == "Recovery Focus"
    assert ctx.recovery_score == 61
    assert ctx.wake_time == "06:45"


@pytest.mark.asyncio
@respx.mock
async def test_fetch_handles_api_failure_gracefully(monkeypatch):
    monkeypatch.setenv("PERSONALIZATION_API_URL", "http://localhost:8002")

    respx.get("http://localhost:8002/api/v1/users/u1/profile").mock(
        return_value=httpx.Response(500)
    )
    respx.get("http://localhost:8002/api/v1/personalization/daily-plan/u1/2026-04-02").mock(
        return_value=httpx.Response(404)
    )
    respx.get("http://localhost:8002/api/v1/health/metrics").mock(
        return_value=httpx.Response(500)
    )

    svc = ContextService()
    ctx = await svc.fetch("u1", "2026-04-02")

    # Should return defaults, not raise
    assert ctx.user_id == "u1"
    assert ctx.protocol_name == ""
    assert ctx.recovery_score is None
