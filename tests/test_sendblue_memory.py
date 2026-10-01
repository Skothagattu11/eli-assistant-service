"""
The iMessage thread's memory, and the bugs that made a new member a stranger.

On 2026-10-01 a member verified their code, was asked "what should I call
you?", answered "Martin", and got "I'm not sure what you mean by Martin". Two
causes, both pinned here:

  - verify_otp ran on the shared service-role client, which supabase-py then
    switched to the member's JWT. The write moving them to awaiting_name was
    refused by RLS and swallowed, so the stage never advanced.
  - even had it advanced, the webhook routed any bound handset to the
    assistant, and onboarding's turns were never in the history it reads.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import sendblue_webhook
from app.crud.sessions import redact_tokens
from app.services import archive_service, assistant, onboarding


# ── the code check never touches the shared client ──────────────────────────

def test_verify_code_uses_a_throwaway_client(monkeypatch):
    shared = MagicMock()
    throwaway = MagicMock()
    throwaway.auth.verify_otp.return_value = MagicMock(user=MagicMock(id="u-1"))
    monkeypatch.setattr(onboarding, "get_supabase", lambda: shared)
    monkeypatch.setattr(onboarding, "new_auth_client", lambda: throwaway)

    assert onboarding._verify_code("a@b.co", "123456") == "u-1"
    shared.auth.verify_otp.assert_not_called()


def test_send_code_uses_a_throwaway_client(monkeypatch):
    shared = MagicMock()
    throwaway = MagicMock()
    monkeypatch.setattr(onboarding, "get_supabase", lambda: shared)
    monkeypatch.setattr(onboarding, "new_auth_client", lambda: throwaway)

    assert onboarding._send_code("a@b.co") is True
    shared.auth.sign_in_with_otp.assert_not_called()


# ── a bound handset still answering the name question ───────────────────────

class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture
def bound_number(monkeypatch):
    """A handset with an activation, as it is the moment after the code."""
    client = MagicMock()
    client.send_message = AsyncMock()
    remembered = []
    dispatched = AsyncMock(return_value=("assistant reply", "question"))

    monkeypatch.setattr(sendblue_webhook, "_verify", lambda r: True)
    monkeypatch.setattr(sendblue_webhook, "get_supabase", lambda: MagicMock())
    monkeypatch.setattr(sendblue_webhook, "_get_activation_by_phone",
                        lambda phone, db: {"user_id": "u-1"})
    monkeypatch.setattr(sendblue_webhook, "get_sendblue_client", lambda: client)
    monkeypatch.setattr(sendblue_webhook, "dispatch", dispatched)
    monkeypatch.setattr(sendblue_webhook, "append_exchange",
                        lambda uid, q, a, db: remembered.append((uid, q, a)))
    return client, dispatched, remembered


async def test_name_reply_goes_to_onboarding_not_the_assistant(monkeypatch, bound_number):
    client, dispatched, remembered = bound_number
    monkeypatch.setattr(onboarding, "is_awaiting_name", lambda phone: True)
    monkeypatch.setattr(onboarding, "handle",
                        lambda phone, text: (["You're in, Martin.", "What can I do?"], None))

    out = await sendblue_webhook.sendblue_inbound(
        _Req({"from_number": "+15550001111", "content": "Martin"}))

    assert out["status"] == "onboarding_name"
    dispatched.assert_not_called()
    assert client.send_message.await_count == 2
    # ...and the assistant will see the exchange next turn.
    assert remembered == [("u-1", "Martin", "You're in, Martin.\n\nWhat can I do?")]


async def test_named_member_goes_to_the_assistant(monkeypatch, bound_number):
    _client, dispatched, _ = bound_number
    monkeypatch.setattr(onboarding, "is_awaiting_name", lambda phone: False)

    out = await sendblue_webhook.sendblue_inbound(
        _Req({"from_number": "+15550001111", "content": "2 glasses of water"}))

    assert out["status"] == "ok"
    dispatched.assert_awaited_once()


async def test_verification_is_remembered_without_the_code(monkeypatch, bound_number):
    _client, _dispatched, remembered = bound_number
    monkeypatch.setattr(sendblue_webhook, "_get_activation_by_phone", lambda phone, db: None)
    monkeypatch.setattr(onboarding, "handle",
                        lambda phone, text: (["Last thing — what should I call you?"], "u-1"))

    await sendblue_webhook.sendblue_inbound(
        _Req({"from_number": "+15550001111", "content": "647391"}))

    assert remembered == [("u-1", "[verification code]", "Last thing — what should I call you?")]
    assert "647391" not in str(remembered)


# ── history never stores a live token ────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Here: https://entropylifestyle.com/v?t=v1.LGRlZ0U0TyO74Lp0.fTzd_OTWt0Pp",
    "Sleep: https://entropylifestyle.com/v/sleep?d=2026-10-01&t=v1.abc.def",
    "Log it: https://entropylifestyle.com/a/Xk3pQ9aZ2mN7bR4t",
])
def test_redact_tokens(text):
    out = redact_tokens(text)
    assert "[redacted]" in out
    for secret in ("LGRlZ0U0", "v1.abc.def", "Xk3pQ9aZ2mN7bR4t"):
        assert secret not in out
    assert "entropylifestyle.com" in out


def test_redact_leaves_ordinary_text_alone():
    assert redact_tokens("ate 2 eggs at=7am") == "ate 2 eggs at=7am"


# ── the archived day carries the member's local date ────────────────────────

def test_session_date_is_the_members_day():
    # A New York session expires at 04:00 UTC on Oct 2 — it covered Oct 1,
    # including the evening hours that are already Oct 2 in UTC.
    s = {"expires_at": "2026-10-02T04:00:00+00:00", "created_at": "2026-10-02T01:30:00+00:00"}
    assert archive_service._session_date(s) == "2026-10-01"


def test_session_date_tokyo():
    s = {"expires_at": "2026-10-01T15:00:00+00:00", "created_at": "2026-09-30T23:00:00+00:00"}
    assert archive_service._session_date(s) == "2026-10-01"


# ── memory: name, earlier today, past days ──────────────────────────────────

def test_build_memory_layers(monkeypatch):
    db = MagicMock()
    (db.table.return_value.select.return_value.eq.return_value
       .not_.is_.return_value.limit.return_value.execute.return_value.data) = [
        {"display_name": "Martin"}
    ]
    monkeypatch.setattr(
        "app.crud.chat_history.get_recent_history_summaries",
        lambda uid, db, limit: [{"date": "2026-09-30", "summary": "Logged oatmeal; avoids dairy."}],
    )
    history = []
    for i in range(15):
        history += [{"role": "user", "content": f"msg {i}"},
                    {"role": "assistant", "content": f"reply {i}"}]

    mem = assistant.build_memory("u-1", history, db)

    assert "Their name: Martin" in mem
    assert "msg 0" in mem            # scrolled out of the window, so summarised
    assert "msg 14" not in mem       # still replayed verbatim
    assert "2026-09-30: Logged oatmeal; avoids dairy." in mem


def test_build_memory_never_raises():
    db = MagicMock()
    db.table.side_effect = RuntimeError("db down")
    assert assistant.build_memory("u-1", [], db) == ""


def test_memory_reaches_the_system_prompt():
    prompt = assistant._system_for(None, "Their name: Martin")
    assert prompt.startswith(assistant.SYSTEM)
    assert "MEMORY" in prompt and "Their name: Martin" in prompt
    assert assistant._system_for(None) == assistant.SYSTEM


# ── archival: one owner per session, empty days skipped ─────────────────────

def _archive_db(sessions, claimed):
    db = MagicMock()
    sel = db.table.return_value.select.return_value.eq.return_value.lt.return_value
    sel.execute.return_value.data = sessions
    upd = db.table.return_value.update.return_value.eq.return_value.eq.return_value
    upd.execute.return_value.data = claimed
    return db


async def test_archive_skips_a_session_another_instance_claimed(monkeypatch):
    s = {"chat_id": "c1", "user_id": "u-1", "title": None, "session_summary": "",
         "history": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}],
         "created_at": "2026-10-01T12:00:00+00:00", "expires_at": "2026-10-02T04:00:00+00:00"}
    db = _archive_db([s], claimed=[])
    archived = MagicMock()
    monkeypatch.setattr(archive_service, "get_supabase", lambda: db)
    monkeypatch.setattr(archive_service, "archive_session", archived)

    assert await archive_service.archive_expired_sessions() == 0
    archived.assert_not_called()


async def test_archive_redacts_and_dates_the_day(monkeypatch):
    s = {"chat_id": "c1", "user_id": "u-1", "title": "t", "session_summary": "",
         "history": [{"role": "user", "content": "vitals"},
                     {"role": "assistant", "content": "https://entropylifestyle.com/v?t=v1.SECRET.sig"}],
         "created_at": "2026-10-01T12:00:00+00:00", "expires_at": "2026-10-02T04:00:00+00:00"}
    db = _archive_db([s], claimed=[{"chat_id": "c1"}])
    archived = MagicMock()
    monkeypatch.setattr(archive_service, "get_supabase", lambda: db)
    monkeypatch.setattr(archive_service, "archive_session", archived)
    monkeypatch.setattr(archive_service, "_summarise_transcript", AsyncMock(return_value="sum"))

    assert await archive_service.archive_expired_sessions() == 1
    kw = archived.call_args.kwargs
    assert kw["session_date"] == "2026-10-01"
    assert "SECRET" not in str(kw["full_transcript"])


async def test_archive_skips_days_nobody_spoke(monkeypatch):
    s = {"chat_id": "c1", "user_id": "u-1", "title": None, "session_summary": "",
         "history": [], "created_at": "2026-10-01T12:00:00+00:00",
         "expires_at": "2026-10-02T04:00:00+00:00"}
    db = _archive_db([s], claimed=[{"chat_id": "c1"}])
    archived = MagicMock()
    monkeypatch.setattr(archive_service, "get_supabase", lambda: db)
    monkeypatch.setattr(archive_service, "archive_session", archived)

    assert await archive_service.archive_expired_sessions() == 0
    archived.assert_not_called()


def test_scheduler_tolerates_cloud_run_wakeups():
    from app.services import reminder_scheduler

    defaults = reminder_scheduler._scheduler._job_defaults
    assert defaults["misfire_grace_time"] >= 60
    assert defaults["coalesce"] is True


# ── short links ──────────────────────────────────────────────────────────────

from app.services import assistant_tools  # noqa: E402


def test_short_url_shapes():
    assert assistant_tools._short_url("k3Pq9aZ2mN", None, []) == \
        "https://entropylifestyle.com/m#k3Pq9aZ2mN"
    assert assistant_tools._short_url("k3Pq9aZ2mN", "sleep", ["d=2026-09-30"]) == \
        "https://entropylifestyle.com/m?d=2026-09-30#k3Pq9aZ2mN/sleep"


def test_redact_fragment_link():
    out = redact_tokens("Sleep: https://entropylifestyle.com/m?d=2026-09-30#k3Pq9aZ2mN/sleep")
    assert "k3Pq9aZ2mN" not in out and "#[redacted]/sleep" in out


def test_split_links_keeps_the_fragment():
    u = "https://entropylifestyle.com/m#k3Pq9aZ2mN"
    assert sendblue_webhook.split_links(f"Your day: {u}") == ["Your day", u]


def test_redact_short_link():
    out = redact_tokens("Your day: https://entropylifestyle.com/m/k3Pq9aZ2mN/sleep")
    assert "k3Pq9aZ2mN" not in out and out.endswith("/m/[redacted]/sleep")


async def test_stop_revokes_vitals_links(monkeypatch, bound_number):
    revoked = AsyncMock()
    monkeypatch.setattr(sendblue_webhook, "revoke_vitals_links", revoked)
    monkeypatch.setattr(sendblue_webhook, "deactivate_user", lambda uid, db: None)

    out = await sendblue_webhook.sendblue_inbound(
        _Req({"from_number": "+15550001111", "content": "STOP"}))

    assert out["status"] == "deactivated"
    revoked.assert_awaited_once_with("u-1")


def test_split_links_puts_each_link_in_its_own_bubble():
    msg = "Here is your day: https://entropylifestyle.com/m/k3Pq9aZ2mN\n\nAnything else?"
    assert sendblue_webhook.split_links(msg) == [
        "Here is your day:\n\nAnything else?",
        "https://entropylifestyle.com/m/k3Pq9aZ2mN",
    ]


def test_split_links_leaves_plain_text_alone():
    assert sendblue_webhook.split_links("Logged 500 ml.") == ["Logged 500 ml."]


def test_split_links_link_only():
    u = "https://entropylifestyle.com/m/k3Pq9aZ2mN/sleep?d=2026-09-30"
    assert sendblue_webhook.split_links(f"Here you go: {u}") == ["Here you go", u]
