import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, AsyncMock, patch
from fastapi import FastAPI
from app.api.twilio_webhook import router


def make_app():
    app = FastAPI()
    app.include_router(router)
    return app


def twilio_form(conversation_sid, body, author="+15555550100"):
    return {
        "ConversationSid": conversation_sid,
        "Body": body,
        "Author": author,
        "MessageSid": "IMtest",
    }


def test_done_routes_to_task_complete(monkeypatch):
    mock_db = MagicMock()
    activation = {"user_id": "u1", "conversation_sid": "CHxxx", "active": True}
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [activation]

    session_data = {
        "user_id": "u1",
        "last_context": {"type": "task_reminder", "task_id": "breathwork_10", "task_name": "Breathwork"},
        "history": [],
        "pending_relay": False,
    }

    plan_data = {
        "user_id": "u1", "date": "2026-04-02", "protocol_name": "Recovery Focus",
        "energy_zone": "yellow", "tasks": [], "confidence_score": 0.85,
        "reasoning": "", "total_duration_minutes": 0, "gaps_analysis": [],
        "calendar_context": "",
    }

    with patch("app.api.twilio_webhook.get_supabase", return_value=mock_db), \
         patch("app.api.twilio_webhook.get_activation_by_conversation", return_value=activation), \
         patch("app.api.twilio_webhook.get_session", return_value=session_data), \
         patch("app.api.twilio_webhook._fetch_plan", new_callable=AsyncMock, return_value=plan_data), \
         patch("app.api.twilio_webhook.handle_task_complete", new_callable=AsyncMock, return_value="Breathwork done ✓"), \
         patch("app.api.twilio_webhook.get_twilio_client") as mock_twilio_cls:

        mock_twilio = MagicMock()
        mock_twilio.send_message.return_value = True
        mock_twilio_cls.return_value = mock_twilio

        client = TestClient(make_app())
        resp = client.post("/webhooks/twilio/inbound", data=twilio_form("CHxxx", "done"))

    assert resp.status_code == 200
    mock_twilio.send_message.assert_called_once()
    call_args = mock_twilio.send_message.call_args
    assert "Breathwork done ✓" in call_args[0][1]


def test_unknown_conversation_returns_200():
    with patch("app.api.twilio_webhook.get_supabase", return_value=MagicMock()), \
         patch("app.api.twilio_webhook.get_activation_by_conversation", return_value=None):
        client = TestClient(make_app())
        resp = client.post("/webhooks/twilio/inbound", data=twilio_form("CHunknown", "hello"))
    assert resp.status_code == 200
