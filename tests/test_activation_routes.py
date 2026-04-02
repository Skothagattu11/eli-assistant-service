import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, patch
from fastapi import FastAPI
from app.api.activation_routes import router


def make_app():
    app = FastAPI()
    app.include_router(router)
    return app


def test_activate_creates_conversation_and_saves():
    mock_db = MagicMock()
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    mock_db.table.return_value.upsert.return_value.execute.return_value.data = [{"user_id": "u1"}]

    mock_twilio = MagicMock()
    mock_twilio.create_conversation_for_user.return_value = "CHnew"
    mock_twilio.send_message.return_value = True

    with patch("app.api.activation_routes.get_supabase", return_value=mock_db), \
         patch("app.api.activation_routes.get_twilio_client", return_value=mock_twilio):
        client = TestClient(make_app())
        resp = client.post("/activate", json={"user_id": "u1", "phone_number": "+15555550100"})

    assert resp.status_code == 200
    assert resp.json()["activated"] is True
    assert resp.json()["already_existed"] is False


def test_activate_skips_if_already_active():
    mock_db = MagicMock()
    existing = {"user_id": "u1", "conversation_sid": "CHexisting", "active": True}
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [existing]

    mock_twilio = MagicMock()

    with patch("app.api.activation_routes.get_supabase", return_value=mock_db), \
         patch("app.api.activation_routes.get_twilio_client", return_value=mock_twilio):
        client = TestClient(make_app())
        resp = client.post("/activate", json={"user_id": "u1", "phone_number": "+15555550100"})

    assert resp.status_code == 200
    assert resp.json()["already_existed"] is True
    mock_twilio.create_conversation_for_user.assert_not_called()


def test_deactivate():
    mock_db = MagicMock()
    mock_db.table.return_value.update.return_value.eq.return_value.execute.return_value.data = []

    with patch("app.api.activation_routes.get_supabase", return_value=mock_db):
        client = TestClient(make_app())
        resp = client.delete("/activate/u1")

    assert resp.status_code == 200
    assert resp.json()["deactivated"] is True
