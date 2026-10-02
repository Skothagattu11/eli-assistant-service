"""
Every outbound call to the personalization API carries a credential.

WHY THIS FILE EXISTS

The personalization API ran with ENABLE_AUTH=false, which made
`require_user_or_service` hand an anonymous caller the same result as a verified
internal service. Under that setting a call with no headers worked, so several
were written that way and nothing complained.

The two that mattered here both fail SILENTLY when the setting is corrected:

  `_fetch_plan` catches its own error and returns None, and dispatch then
  substitutes an empty plan — so the assistant loses the member's protocol,
  zone and tasks on every message with nothing raised anywhere.

  `_delete_meal_from_api` runs in a background task whose except only logs, so
  the replace path would leave the old meal in place while adding the new one
  and double-count the day.

A silent regression needs a test, because nothing else will tell you.
"""
from __future__ import annotations

import inspect
from typing import Optional

import pytest

from app.api import meal_routes
from app.core.config import get_p_headers, settings
from app.services import message_dispatch


# ── get_p_headers ────────────────────────────────────────────────────────────

def test_service_key_header_is_present(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "k-123")
    assert get_p_headers()["X-Service-Key"] == "k-123"


def test_bearer_rides_alongside_when_given(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "k-123")
    h = get_p_headers("tok")
    assert h["X-Service-Key"] == "k-123"
    assert h["Authorization"] == "Bearer tok"


# ── the member's bearer must not be downgraded ───────────────────────────────

def test_a_member_request_sends_the_bearer_alone(monkeypatch):
    """The whole point of _p_headers_for.

    `require_user_or_service` checks the service key FIRST and returns None for
    it, which skips `verify_user_authorization`. So sending both would quietly
    turn an authenticated member request into a trusted-service one, and the
    check that the token matches the user_id in the path would never run.
    """
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "k-123")
    h = meal_routes._p_headers_for("member-token")
    assert h == {"Authorization": "Bearer member-token"}
    assert "X-Service-Key" not in h


def test_with_no_member_session_it_falls_back_to_the_service_key(monkeypatch):
    """The vitals page: authenticated by a link code against the personalization
    API, which then reaches these routes through its proxy with no member bearer
    to forward."""
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "k-123")
    h = meal_routes._p_headers_for(None)
    assert h["X-Service-Key"] == "k-123"
    assert "Authorization" not in h


@pytest.mark.parametrize("fn", [
    meal_routes._fetch_existing_meals,
    meal_routes._post_meal_to_api,
    meal_routes._delete_meal_from_api,
])
def test_every_meal_helper_builds_headers_through_the_helper(fn):
    """Guards against the next one being written with a bare dict."""
    src = inspect.getsource(fn)
    assert "_p_headers_for(auth_token)" in src, f"{fn.__name__} builds its own headers"


# ── dispatch's own calls ─────────────────────────────────────────────────────

@pytest.mark.parametrize("fn", [
    message_dispatch._fetch_plan,
    message_dispatch._patch_checkin_rating,
])
def test_dispatch_calls_carry_the_service_key(fn):
    """These are service-to-service: there is no member bearer on the Sendblue
    path at all, so the service key is the only credential available."""
    src = inspect.getsource(fn)
    assert "headers=get_p_headers()" in src, f"{fn.__name__} sends no credential"


async def test_fetch_plan_actually_sends_the_header(monkeypatch):
    """Not just that the source says so — that it reaches the wire."""
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "k-live")
    seen: dict = {}

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"plan": {"protocol_name": "p"}}

    class _Client:
        def __init__(self, *a, **kw):
            seen.update(kw.get("headers") or {})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, _url):
            return _Resp()

    monkeypatch.setattr(message_dispatch.httpx, "AsyncClient", _Client)
    plan = await message_dispatch._fetch_plan("u-1", "2026-10-02")
    assert plan == {"protocol_name": "p"}
    assert seen.get("X-Service-Key") == "k-live"
