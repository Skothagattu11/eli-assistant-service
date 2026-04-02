import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from datetime import datetime, timezone


def test_format_morning_brief():
    from app.services.reminder_scheduler import _format_morning_brief
    msg = _format_morning_brief(
        protocol_name="Recovery Focus",
        energy_zone="yellow",
        recovery_score=61,
        hrv_rmssd=52,
        sleep_hours=6.8,
        task_count=5,
        total_minutes=45,
    )
    assert "Recovery Focus" in msg
    assert "61" in msg
    assert "entropy://plan/today" in msg


def test_format_task_reminder():
    from app.services.reminder_scheduler import _format_task_reminder
    task = {
        "task_id": "breathwork_10",
        "name": "Breathwork",
        "duration_minutes": 10,
        "scheduled_time": "07:30",
    }
    msg = _format_task_reminder(task)
    assert "Breathwork" in msg
    assert "10 min" in msg
    assert "entropy://session/breathwork_10" in msg
    assert "Done" in msg


def test_format_evening_checkin():
    from app.services.reminder_scheduler import _format_evening_checkin
    msg = _format_evening_checkin(tasks_completed=4, tasks_total=5)
    assert "4/5" in msg
    assert "1\u201310" in msg or "1-10" in msg
