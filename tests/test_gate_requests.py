"""
The gate, exercised as real HTTP through the real app.

WHY THIS EXISTS SEPARATELY FROM test_auth_gate.py

That file checks the dependency functions directly and asserts, by reading source
text, that each handler carries `assert_own(caller, user_id)`. Both are useful
and neither proves the thing that actually matters: that a request arriving at
this service with no credentials is refused.

Source-text assertions are especially weak here — a handler could carry the right
line and still be reachable, because FastAPI resolves dependencies by signature.
If `member_or_service` were ever registered wrongly, or a route re-declared
without the parameter, those tests would still pass.

So these go through `TestClient`: real routing, real dependency resolution, real
middleware, real status codes. Nothing is mocked except the database, which these
requests must never reach — a 401 has to happen before any query runs, and that
is itself part of what is being asserted.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core import auth as auth_mod
from app.core.config import settings
from app.main import app

KEY = "svc-key-for-tests"
UID = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def _keyed(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)


@pytest.fixture
def client():
    return TestClient(app, raise_server_exceptions=False)


# Every (method, path) that takes a user_id and must not be reachable anonymously.
GATED = [
    ("get",    f"/api/history/{UID}"),
    ("get",    f"/api/sessions/{UID}/active"),
    ("post",   f"/api/sessions/{UID}/new"),
    ("get",    f"/api/sessions/{UID}"),
    ("get",    f"/api/sessions/{UID}/chat/abc/messages"),
    ("get",    f"/api/history/{UID}/date/2026-10-02"),
    ("get",    f"/api/history/{UID}/chat/abc"),
    ("get",    f"/api/history/{UID}/all"),
    ("post",   f"/api/context/{UID}/refresh"),
    ("get",    f"/api/context/{UID}"),
]


@pytest.mark.parametrize("method,path", GATED)
def test_anonymous_is_refused(client, method, path):
    """The bug this closes: every one of these served any user_id to anyone."""
    resp = getattr(client, method)(path)
    assert resp.status_code == 401, f"{method.upper()} {path} returned {resp.status_code}"


@pytest.mark.parametrize("method,path", GATED)
def test_anonymous_never_reaches_the_database(client, method, path):
    """A refusal must happen in the dependency, before any query.

    If the gate ran after the handler had already read the session, a 401 would
    still be returned but the read would have happened — and on a service holding
    the service-role key that is the whole problem, not a detail.
    """
    db = MagicMock()
    with patch("app.main.get_supabase", return_value=db):
        getattr(client, method)(path)
    assert db.table.call_count == 0, "the database was touched before the refusal"


@pytest.mark.parametrize("method,path", GATED)
def test_a_member_cannot_reach_another_members_data(client, method, path, monkeypatch):
    """A valid token for the wrong person: 403, not 404 and not 200."""
    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: OTHER)
    resp = getattr(client, method)(path, headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 403, f"{method.upper()} {path} returned {resp.status_code}"


@pytest.mark.parametrize("method,path", GATED)
def test_the_service_key_gets_through_the_gate(client, method, path):
    """Past the gate is the assertion — not what happens after.

    With the database mocked these handlers may still fail further in, so this
    checks only that the request was not refused. 401/403 here would mean the
    service key had stopped working, which is what breaks the vitals page proxy
    and the e2e script.
    """
    with patch("app.main.get_supabase", return_value=MagicMock()):
        resp = getattr(client, method)(path, headers={"x-service-key": KEY})
    assert resp.status_code not in (401, 403), f"{method.upper()} {path} was refused"


# ── /api/chat ────────────────────────────────────────────────────────────────

def test_chat_is_refused_anonymously(client):
    resp = client.post("/api/chat", json={"user_id": UID, "message": "hi"})
    assert resp.status_code == 401


def test_chat_ignores_the_body_user_id_when_a_member_calls(client, monkeypatch):
    """The core of the fix.

    An authenticated member naming someone ELSE in the body must have their own
    id used, not the one they asked for. Previously the body was taken verbatim
    on an unauthenticated endpoint, so anyone could write to any account.
    """
    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: OTHER)
    seen = {}

    async def _dispatch(**kw):
        seen.update(kw)
        return "ok", "question"

    with patch("app.main.get_supabase", return_value=MagicMock()), \
         patch("app.services.message_dispatch.dispatch", side_effect=_dispatch), \
         patch("app.crud.sessions.get_or_create_session", return_value={"chat_id": "c1"}):
        resp = client.post(
            "/api/chat",
            json={"user_id": UID, "message": "hi"},
            headers={"Authorization": "Bearer tok"},
        )

    assert resp.status_code == 200
    assert seen.get("user_id") == OTHER, "the body's user_id was used instead of the token's"


# ── activation + link-sunshine: service-only / owner-only ────────────────────

def test_link_sunshine_is_service_only(client, monkeypatch):
    """Binds a conversation to an arbitrary user_id and deletes existing rows in
    `imessage_activations` — the table the Sendblue path treats as identity. Not
    a member's call to make, even their own."""
    body = {"user_id": UID, "conversation_id": "conv-1"}
    assert client.post("/api/link-sunshine", json=body).status_code == 401

    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: UID)
    resp = client.post("/api/link-sunshine", json=body, headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 401, "a member bearer must not be enough here"


def test_deactivate_is_owner_only(client, monkeypatch):
    assert client.delete(f"/activate/{UID}").status_code == 401

    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: OTHER)
    resp = client.delete(f"/activate/{UID}", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 403


# ── what must stay open ──────────────────────────────────────────────────────

def test_health_is_still_anonymous(client):
    """Cloud Run's own probe. Gating this takes the service down."""
    assert client.get("/health").status_code == 200


def test_the_sendblue_webhook_probe_is_still_anonymous(client):
    """Sendblue's dashboard fetches the webhook URL before it will save it. A 401
    here surfaces there as an unexplained failure to save the webhook."""
    assert client.get("/webhooks/sendblue/inbound").status_code == 200
