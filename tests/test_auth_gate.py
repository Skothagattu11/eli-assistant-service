"""
The gate on this service: who may call, and who may write.

TWO INVARIANTS, AND NEITHER WAS TESTED

1. `can_write=False` must withhold the write tools — at BOTH layers. The design's
   claim in assistant_tools.execute is that "the two together mean no single
   mistake is sufficient": the declaration is removed so the model never sees
   logging exists, and execute refuses anyway in case a name leaks through a
   prompt injection. A claim like that is worth exactly as much as its test, and
   it had none.

2. An endpoint that takes a `user_id` must not trust the one it was handed. The
   bug this replaces: `/api/chat` read `user_id` from an unauthenticated request
   body on a service where Cloud Run grants `allUsers` the invoker role, and
   `dispatch` hardcoded `can_write=True` — so anyone with a user id could log and
   delete that member's meals and get a working vitals link for them back in the
   response.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.core import auth as auth_mod
from app.core.auth import assert_own, member_or_service, service_only
from app.core.config import settings
from app.services import assistant_tools
from app.services.assistant_tools import _WRITE_TOOLS, tools_for

KEY = "svc-key-for-tests"


@pytest.fixture(autouse=True)
def _keyed(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)


# ── invariant 1: can_write=False withholds the writes ────────────────────────

def _declared(can_write: bool) -> set[str]:
    return {d.name for t in tools_for(can_write) for d in t.function_declarations}


def test_read_only_callers_never_see_a_write_tool():
    """Asserted against the set, not a hardcoded list, so a write tool added
    later is covered without anyone remembering to update this."""
    assert _declared(False).isdisjoint(_WRITE_TOOLS)


def test_a_writing_caller_sees_every_offered_write():
    """Not `_WRITE_TOOLS <= declared(True)` — that is false on purpose.

    `log_meal` was retired as a declaration ("log_meal is no longer offered; a
    stale call still only estimates") but deliberately kept in `_WRITE_TOOLS`, so
    that a model calling the old name is still refused when can_write is False.
    The invariant is that nothing *offered* is missing, and that retired names
    stay guarded — the parametrised execute test below covers the second half.
    """
    offered_writes = _declared(True) & _WRITE_TOOLS
    assert offered_writes, "no write tools are offered at all"
    assert offered_writes == _declared(True) - _declared(False)


def test_retired_write_names_are_still_guarded():
    retired = _WRITE_TOOLS - _declared(True)
    assert retired == {"log_meal"}, (
        f"unexpected retired write tools {retired} — if a tool was removed on "
        "purpose, confirm execute() still refuses it and update this"
    )


def test_read_tools_survive_either_way():
    """The gate must withhold writes, not cripple the assistant."""
    for tool in ("get_logged_day", "vitals_link", "log_link", "get_clubs"):
        assert tool in _declared(False), tool


@pytest.mark.parametrize("tool", sorted(_WRITE_TOOLS))
async def test_execute_refuses_every_write_without_permission(tool, monkeypatch):
    """The second layer. If a declaration ever leaks through — a prompt-injected
    tool name, a stale model call — this is what still stops the write."""
    def _boom(*a, **kw):  # noqa: ANN002, ANN003
        raise AssertionError(f"{tool} reached the writer with can_write=False")

    monkeypatch.setattr(assistant_tools, "log_writer", type("X", (), {
        "add_water": _boom, "set_water": _boom, "set_weight": _boom,
        "estimate_meal": _boom, "confirm_meal": _boom, "discard_meal": _boom,
        "remove_meal": _boom, "clear_metric": _boom, "get_day": _boom,
        "GLASS_ML": 250,
    })())

    out = await assistant_tools.execute(tool, {}, "u-1", can_write=False)
    assert "error" in out


# ── invariant 2: the caller is verified, not asserted ────────────────────────

def test_a_service_key_is_accepted():
    assert member_or_service(authorization=None, x_service_key=KEY) is None


def test_nothing_is_refused():
    with pytest.raises(HTTPException) as e:
        member_or_service(authorization=None, x_service_key=None)
    assert e.value.status_code == 401


def test_a_wrong_key_alone_is_refused():
    with pytest.raises(HTTPException) as e:
        member_or_service(authorization=None, x_service_key="nope")
    assert e.value.status_code == 401


def test_an_unset_key_refuses_everything(monkeypatch):
    """Fails closed. These endpoints write on a member's behalf, so an
    unconfigured service must reject rather than wave callers through."""
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "")
    with pytest.raises(HTTPException):
        member_or_service(authorization=None, x_service_key="anything")
    with pytest.raises(HTTPException):
        service_only(x_service_key="anything")


def test_a_member_bearer_resolves_to_its_own_user(monkeypatch):
    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: "user-7" if t == "good" else None)
    assert member_or_service(authorization="Bearer good", x_service_key=None) == "user-7"


def test_a_bad_bearer_is_refused(monkeypatch):
    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: None)
    with pytest.raises(HTTPException) as e:
        member_or_service(authorization="Bearer stale", x_service_key=None)
    assert e.value.status_code == 401


def test_a_good_bearer_survives_a_stale_service_key(monkeypatch):
    """A caller may send both. The bearer is the stronger claim, so a wrong key
    must not short-circuit it into a 401."""
    monkeypatch.setattr(auth_mod, "_user_from_bearer", lambda t: "user-7")
    assert member_or_service(authorization="Bearer good", x_service_key="stale") == "user-7"


# ── ownership ────────────────────────────────────────────────────────────────

def test_a_member_may_act_on_themselves():
    assert_own("user-7", "user-7")  # no raise


def test_a_member_may_not_act_on_anyone_else():
    with pytest.raises(HTTPException) as e:
        assert_own("user-7", "user-8")
    assert e.value.status_code == 403


def test_a_service_may_act_on_anyone():
    """caller is None for a verified service — that is the point of the key."""
    assert_own(None, "user-8")  # no raise


# ── the endpoints actually carry it ──────────────────────────────────────────

def test_every_user_scoped_endpoint_is_gated():
    """Catches the next handler added with a bare `user_id: str`."""
    import inspect

    from app import main

    names = [
        "get_history", "get_active_session", "create_new_session", "list_sessions",
        "get_session_messages", "get_history_by_date", "get_archived_chat",
        "get_all_history", "refresh_user_context", "get_user_context",
    ]
    for name in names:
        fn = getattr(main, name)
        assert "caller" in inspect.signature(fn).parameters, f"{name} is ungated"
        assert "assert_own(caller, user_id)" in inspect.getsource(fn), (
            f"{name} takes a caller but never checks ownership"
        )


def test_chat_takes_the_user_from_the_token_not_the_body():
    import inspect

    from app import main

    src = inspect.getsource(main.chat_message)
    assert "caller" in inspect.signature(main.chat_message).parameters
    assert 'caller or payload.get("user_id"' in src, (
        "/api/chat must prefer the verified caller over the request body"
    )


# ── key rotation ─────────────────────────────────────────────────────────────
#
# PERSONALIZATION_SERVICE_KEY may hold "new,old" so the four services sharing
# this secret do not have to cut over in the same instant. Verification accepts
# any entry; senders use only the first.

def test_both_keys_verify_during_a_rotation(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "new-key,old-key")
    assert member_or_service(authorization=None, x_service_key="new-key") is None
    assert member_or_service(authorization=None, x_service_key="old-key") is None


def test_a_third_key_is_still_refused(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "new-key,old-key")
    with pytest.raises(HTTPException):
        member_or_service(authorization=None, x_service_key="other-key")


def test_senders_use_only_the_first_key(monkeypatch):
    """The reason this matters: sending the raw setting during a rotation would
    put "new-key,old-key" in the header, which matches nothing."""
    from app.core.auth import primary_service_key
    from app.core.config import get_p_headers

    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "new-key,old-key")
    assert primary_service_key() == "new-key"
    assert get_p_headers()["X-Service-Key"] == "new-key"


def test_whitespace_around_keys_is_tolerated(monkeypatch):
    """`KEY=new , old` is what a human actually types into a console."""
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", " new-key , old-key ")
    assert member_or_service(authorization=None, x_service_key="old-key") is None
    from app.core.auth import primary_service_key
    assert primary_service_key() == "new-key"


def test_an_unset_key_sends_nothing_and_accepts_nothing(monkeypatch):
    from app.core.auth import primary_service_key
    from app.core.config import get_p_headers

    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", "")
    assert primary_service_key() == ""
    assert "X-Service-Key" not in get_p_headers()
    with pytest.raises(HTTPException):
        member_or_service(authorization=None, x_service_key="anything")
