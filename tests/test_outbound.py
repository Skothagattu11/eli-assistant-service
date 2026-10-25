"""POST /api/messaging/outbound: one text from another of our services.

hos-notification-system sends share-card campaigns' Eli deliveries here. Only
a service may call it, only an opted-in member is texted, and the link goes on
its own line so iMessage previews the card. Sendblue is never called for real.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import messaging_admin_routes
from app.core import auth
from app.core.config import settings
from app.services import outbound

KEY = "svc-key-for-tests"
USER = "11111111-1111-4111-8111-111111111111"
LINK = "https://app.entropylifestyle.com/card/" + "A" * 32
NUMBER = "+15555550123"


def _db(member=True, rows=None):
    db = MagicMock()
    db.rpc.return_value.execute.return_value.data = member
    q = db.table.return_value.select.return_value
    q.eq.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = (
        [{"phone_number": NUMBER}] if rows is None else rows)
    return db


@pytest.fixture
def sendblue(monkeypatch):
    client = MagicMock()
    client.send_rich = AsyncMock(return_value={"message_handle": "mh-1"})
    monkeypatch.setattr(outbound, "get_sendblue_client", lambda: client)
    return client


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)
    monkeypatch.setattr(auth, "_user_from_bearer", lambda t: USER if t == "good" else None)
    app = FastAPI()
    app.include_router(messaging_admin_routes.router)
    return TestClient(app)


def _use_db(monkeypatch, db):
    monkeypatch.setattr("app.core.database.get_supabase", lambda: db)


BODY = {"user_id": USER, "text": "Your card from this morning:", "link": LINK}
SVC = {"x-service-key": KEY}


def test_needs_the_service_key(client, monkeypatch, sendblue):
    _use_db(monkeypatch, _db())
    assert client.post("/api/messaging/outbound", json=BODY).status_code == 401
    r = client.post("/api/messaging/outbound", json=BODY, headers={"Authorization": "Bearer good"})
    assert r.status_code == 401, "a member, even a signed-in one, cannot text anybody"
    assert client.post("/api/messaging/outbound", json=BODY,
                       headers={"x-service-key": "guess"}).status_code == 401
    sendblue.send_rich.assert_not_called()


def test_sends_the_link_as_its_own_preview_line(client, monkeypatch, sendblue):
    db = _db()
    _use_db(monkeypatch, db)
    r = client.post("/api/messaging/outbound", json=BODY, headers=SVC)
    assert r.status_code == 200
    assert r.json() == {"status": "sent", "message_handle": "mh-1"}
    number, content = sendblue.send_rich.call_args.args
    assert number == NUMBER
    assert content == {"type": "text", "text": "Your card from this morning:",
                       "actions": [{"type": "link", "uri": LINK}]}
    db.rpc.assert_called_with("fn_is_assistant_member", {"p_user": USER})


def test_not_opted_in_is_refused(client, monkeypatch, sendblue):
    _use_db(monkeypatch, _db(member=False))
    r = client.post("/api/messaging/outbound", json=BODY, headers=SVC)
    assert r.status_code == 409
    sendblue.send_rich.assert_not_called()


def test_consent_without_an_active_sendblue_number_is_refused(client, monkeypatch, sendblue):
    _use_db(monkeypatch, _db(rows=[]))
    assert client.post("/api/messaging/outbound", json=BODY, headers=SVC).status_code == 409
    sendblue.send_rich.assert_not_called()


def test_an_unreadable_consent_is_not_consent(client, monkeypatch, sendblue):
    db = _db()
    db.rpc.side_effect = RuntimeError("db down")
    _use_db(monkeypatch, db)
    assert client.post("/api/messaging/outbound", json=BODY, headers=SVC).status_code == 409
    sendblue.send_rich.assert_not_called()


def test_a_sendblue_refusal_is_a_502(client, monkeypatch, sendblue):
    _use_db(monkeypatch, _db())
    sendblue.send_rich.return_value = {}
    assert client.post("/api/messaging/outbound", json=BODY, headers=SVC).status_code == 502


@pytest.mark.parametrize("patch", [
    {"user_id": "not-a-uuid"},
    {"text": ""},
    {"link": "http://insecure.example/card/x"},
    {"link": "javascript:alert(1)"},
])
def test_bad_bodies_are_rejected_before_anything_is_read(client, monkeypatch, sendblue, patch):
    db = _db()
    _use_db(monkeypatch, db)
    r = client.post("/api/messaging/outbound", json={**BODY, **patch}, headers=SVC)
    assert r.status_code == 422
    db.rpc.assert_not_called()
    sendblue.send_rich.assert_not_called()


def test_without_a_link_it_is_plain_text(client, monkeypatch, sendblue):
    _use_db(monkeypatch, _db())
    body = {k: v for k, v in BODY.items() if k != "link"}
    assert client.post("/api/messaging/outbound", json=body, headers=SVC).status_code == 200
    _, content = sendblue.send_rich.call_args.args
    assert "actions" not in content
