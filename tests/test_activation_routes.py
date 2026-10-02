"""
Activation routes — the gate, and the one live handler.

WHAT WAS REMOVED FROM THIS FILE

Two tests posted to `/activate` and patched `get_twilio_client`. Neither exists:
the route is `/activate/sunshine` and the Twilio client was deleted. They had
been failing for as long as that was true, which nobody saw because two unrelated
Twilio test modules were aborting collection and taking the whole suite with
them.

WHAT THESE COVER

`imessage_activations` is the only table this service treats as proof of
identity — `sendblue_webhook` resolves a member by matching a phone number
against it. Both of these handlers write it for a `user_id` they are handed, and
both were unauthenticated, so `DELETE /activate/{user_id}` switched off any
member's messaging and the POST bound a handset to any account.
"""
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.activation_routes import router
from app.core.config import settings

KEY = "svc-key-for-tests"


@pytest.fixture(autouse=True)
def _keyed(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)


def make_app():
    app = FastAPI()
    app.include_router(router)
    return app


def test_deactivate_as_a_service():
    mock_db = MagicMock()
    mock_db.table.return_value.update.return_value.eq.return_value.execute.return_value.data = []

    with patch("app.api.activation_routes.get_supabase", return_value=mock_db):
        client = TestClient(make_app())
        resp = client.delete("/activate/u1", headers={"x-service-key": KEY})

    assert resp.status_code == 200
    assert resp.json()["deactivated"] is True


def test_deactivate_is_refused_without_credentials():
    """The gate. Unauthenticated, this turned off any member's messaging by id."""
    with patch("app.api.activation_routes.get_supabase", return_value=MagicMock()):
        resp = TestClient(make_app()).delete("/activate/u1")
    assert resp.status_code == 401


def test_deactivate_is_refused_for_another_member(monkeypatch):
    from app.core import auth as auth_mod

    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: "u-someone-else")
    with patch("app.api.activation_routes.get_supabase", return_value=MagicMock()):
        resp = TestClient(make_app()).delete(
            "/activate/u1", headers={"Authorization": "Bearer tok"}
        )
    assert resp.status_code == 403


def test_activate_sunshine_is_refused_without_credentials():
    """Binds `imessage_activations` for an arbitrary user_id — the table the
    Sendblue path reads to decide who a phone number belongs to."""
    resp = TestClient(make_app()).post("/activate/sunshine", json={"user_id": "u1"})
    assert resp.status_code == 401


def test_activate_sunshine_is_refused_for_another_member(monkeypatch):
    from app.core import auth as auth_mod

    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: "u-someone-else")
    resp = TestClient(make_app()).post(
        "/activate/sunshine", json={"user_id": "u1"}, headers={"Authorization": "Bearer tok"}
    )
    assert resp.status_code == 403
