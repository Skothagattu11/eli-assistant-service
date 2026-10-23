import pytest
from unittest.mock import MagicMock, AsyncMock


@pytest.fixture(autouse=True)
def ai_consent_granted(monkeypatch):
    """Members in these tests have said yes to AI, unless a test says otherwise
    (tests/test_ai_consent.py). Without this every model path would read
    user_profiles.ai_consent from a real Supabase client."""
    from app.services import ai_consent
    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda user_id: ai_consent.GRANTED)
    monkeypatch.setattr(ai_consent, "set_ai_consent", lambda *a, **k: False)


@pytest.fixture
def mock_supabase(monkeypatch):
    mock = MagicMock()
    mock.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    mock.table.return_value.upsert.return_value.execute.return_value.data = [{}]
    mock.table.return_value.update.return_value.eq.return_value.execute.return_value.data = [{}]
    monkeypatch.setattr("app.core.database.get_supabase", lambda: mock)
    return mock


@pytest.fixture
def mock_twilio(monkeypatch):
    mock = MagicMock()
    mock.send_message = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.twilio_client.TwilioClient.send_message", mock.send_message)
    return mock


@pytest.fixture
def sample_daily_plan():
    return {
        "user_id": "test-user-123",
        "date": "2026-04-02",
        "protocol_name": "Recovery Focus",
        "energy_zone": "yellow",
        "tasks": [
            {
                "task_id": "breathwork_10",
                "name": "Breathwork",
                "category": "mindset",
                "scheduled_time": "07:30",
                "scheduled_time_minutes": 450,
                "duration_minutes": 10,
                "end_time": "07:40",
                "energy_level_needed": "low",
                "reasoning": "HRV down 12% — parasympathetic reset before meetings",
                "health_tag": "optimal",
                "health_reason": "Recovery at 61%, nervous system needs reset",
                "placement_score": 0.9,
                "is_coach_task": False,
                "is_learned_task": False,
                "is_sc_workout": False,
                "alternatives": [
                    {"task_id": "box_breathing_8", "name": "Box breathing", "duration_minutes": 8,
                     "intensity": "LOW", "ideal_time": "MORNING", "category_key": "mindset",
                     "category_name": "Mindset", "match_score": 0.9, "description": "Structured breathing"},
                    {"task_id": "cold_shower_3", "name": "Cold shower", "duration_minutes": 3,
                     "intensity": "LOW", "ideal_time": "MORNING", "category_key": "recovery",
                     "category_name": "Recovery", "match_score": 0.8, "description": "Cold exposure"},
                ],
            }
        ],
        "confidence_score": 0.85,
        "reasoning": "Low HRV, recovery focus day",
        "total_duration_minutes": 10,
        "gaps_analysis": [],
        "calendar_context": "Heavy meeting day",
    }


@pytest.fixture
def sample_session():
    return {
        "user_id": "test-user-123",
        "last_context": {
            "type": "task_reminder",
            "task_id": "breathwork_10",
            "task_name": "Breathwork",
            "scheduled_time": "07:30",
            "duration_minutes": 10,
        },
        "history": [],
        "pending_relay": False,
        "pending_message": None,
    }
