"""
AI consent server-side (ai_consent.py) and no identifiers in prompts.

Privacy policy and Garmin's license §15.10: AI providers never get a member's
name or contact details, and health data reaches them only with consent the
member can withdraw. One test per rule.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api import sendblue_webhook
from app.services import ai_consent, archive_service, assistant, eli_groups, onboarding
from app.services import reminder_scheduler
from app.services.context_service import UserContext
from tests.test_eli_groups import ALEX, NOW, SAM, _body, group  # noqa: F401  (fixture)

# The autouse fixture in conftest grants consent; these tests need the real reader.
from app.services.ai_consent import get_ai_consent as _real_get, set_ai_consent as _real_set


# ── the helper ───────────────────────────────────────────────────────────────

def _profiles(monkeypatch, rows=None, error=None):
    db = MagicMock()
    sel = db.table.return_value.select.return_value.eq.return_value.limit.return_value
    if error:
        sel.execute.side_effect = error
    else:
        sel.execute.return_value.data = rows or []
    monkeypatch.setattr(ai_consent.database, "get_supabase", lambda: db)
    return db


@pytest.mark.parametrize("rows,want", [
    ([{"ai_consent": "granted"}], "granted"),
    ([{"ai_consent": "declined"}], "declined"),
    ([{"ai_consent": None}], None),
    ([], None),  # no profile row: never asked
])
def test_get_ai_consent(monkeypatch, rows, want):
    _profiles(monkeypatch, rows)
    assert _real_get("u-1") == want


def test_an_unreadable_consent_is_not_never_asked(monkeypatch):
    # Treating a DB blip as NULL would flip a member's 'declined' to 'granted'.
    _profiles(monkeypatch, error=RuntimeError("db down"))
    assert _real_get("u-1") == ai_consent.UNREADABLE


def test_set_only_if_unset_writes_over_null_only(monkeypatch):
    db = _profiles(monkeypatch)
    upd = db.table.return_value.update.return_value.eq.return_value
    upd.is_.return_value.execute.return_value.data = [{"user_id": "u-1"}]
    assert _real_set("u-1", "granted", only_if_unset=True) is True
    upd.is_.assert_called_once_with("ai_consent", "null")
    assert db.table.return_value.update.call_args.args[0]["ai_consent"] == "granted"
    upd.is_.return_value.execute.return_value.data = []  # someone else flipped it first
    assert _real_set("u-1", "granted", only_if_unset=True) is False


@pytest.mark.parametrize("text,want", [
    ("AI OFF", "declined"), ("ai off", "declined"), ("  Ai Off ", "declined"),
    ("AI ON", "granted"), ("ai  on", "granted"),
    ("turn ai off please", None), ("AI OFFICE", None), ("ai", None), ("", None),
])
def test_command_is_the_whole_message(text, want):
    assert ai_consent.command(text) == want


def test_refuse_if_declined(monkeypatch):
    state = {"v": "declined"}
    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda uid: state["v"])
    with pytest.raises(HTTPException) as e:
        ai_consent.refuse_if_declined("u-1")
    assert e.value.status_code == 403 and e.value.detail["ai_consent"] is False
    for ok in ("granted", None):  # the app asks before it calls; NULL is not a refusal here
        state["v"] = ok
        ai_consent.refuse_if_declined("u-1")


# ── no identifiers in what the model sees ────────────────────────────────────

def test_build_memory_never_carries_the_name():
    db = MagicMock()
    (db.table.return_value.select.return_value.eq.return_value
       .not_.is_.return_value.limit.return_value.execute.return_value.data) = [
        {"display_name": "Martina Legalname"}]
    mem = assistant.build_memory("u-1", [], db)
    assert "Martina" not in mem and "Their name" not in mem


def test_welcome_in_history_has_no_name():
    msgs = onboarding.welcome_messages("Martina")
    assert "Martina" in msgs[0]  # the text itself still greets them
    assert all("Martina" not in m for m in onboarding.without_name(msgs))


# ── the iMessage thread ──────────────────────────────────────────────────────

@pytest.fixture
def thread(monkeypatch):
    """A bound handset; consent in `state`, writes recorded the way the DB would."""
    state = {"consent": "granted", "writes": []}

    def _set(uid, value, only_if_unset=False):
        state["writes"].append((value, only_if_unset))
        if only_if_unset and state["consent"] is not None:
            return False
        state["consent"] = value
        return True

    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda uid: state["consent"])
    monkeypatch.setattr(ai_consent, "set_ai_consent", _set)
    client = MagicMock()
    client.send_message = AsyncMock()
    dispatched = AsyncMock(return_value=("assistant reply", "question"))
    monkeypatch.setattr(sendblue_webhook, "get_supabase", lambda: MagicMock())
    monkeypatch.setattr(sendblue_webhook, "_get_activation_by_phone", lambda phone, db: {"user_id": "u-1"})
    monkeypatch.setattr(sendblue_webhook, "get_sendblue_client", lambda: client)
    monkeypatch.setattr(sendblue_webhook, "dispatch", dispatched)
    monkeypatch.setattr(sendblue_webhook, "append_exchange", lambda *a, **k: None)
    monkeypatch.setattr(onboarding, "is_awaiting_name", lambda phone: False)
    return state, client, dispatched


def _sent(client):
    return [c.args[1] for c in client.send_message.await_args_list]


async def _text(content, **extra):
    return await sendblue_webhook.process_inbound({"from_number": "+15550001111", "content": content, **extra})


async def test_granted_is_unchanged(thread):
    state, client, dispatched = thread
    out = await _text("how did I sleep?")
    assert out["status"] == "ok"
    dispatched.assert_awaited_once()
    assert ai_consent.DISCLOSURE not in _sent(client)
    assert state["writes"] == []


async def test_declined_gets_a_fixed_reply_and_no_model(thread, monkeypatch):
    state, client, dispatched = thread
    state["consent"] = "declined"
    photo = AsyncMock()
    monkeypatch.setattr(sendblue_webhook, "_handle_photo", photo)
    out = await _text("how did I sleep?", media_url="https://x/img.jpg")
    assert out["status"] == "ai_consent_off"
    dispatched.assert_not_called()
    photo.assert_not_called()
    assert _sent(client) == [ai_consent.DECLINED_REPLY]


async def test_never_asked_is_granted_and_told_once(thread):
    state, client, dispatched = thread
    state["consent"] = None
    await _text("2 glasses of water")
    assert state["consent"] == "granted"
    assert state["writes"] == [("granted", True)]
    dispatched.assert_awaited_once()
    assert _sent(client) == [ai_consent.DISCLOSURE]  # dispatch's own send is mocked away

    client.send_message.reset_mock()
    await _text("and a coffee")
    assert ai_consent.DISCLOSURE not in _sent(client)  # the flip was the marker


async def test_an_unreadable_consent_answers_without_a_model(thread):
    state, client, dispatched = thread
    state["consent"] = ai_consent.UNREADABLE
    await _text("hi")
    dispatched.assert_not_called()
    assert state["writes"] == []  # never flipped to granted on a read failure
    assert _sent(client) == [ai_consent.UNREADABLE_REPLY]


async def test_ai_off_and_ai_on(thread):
    state, client, dispatched = thread
    out = await _text("ai off")
    assert out["status"] == "ai_consent_set" and state["consent"] == "declined"
    assert _sent(client) == [ai_consent.OFF_REPLY]

    await _text("what's my HRV?")
    assert _sent(client)[-1] == ai_consent.DECLINED_REPLY

    await _text("AI ON")
    assert state["consent"] == "granted" and _sent(client)[-1] == ai_consent.ON_REPLY
    dispatched.assert_not_called()  # none of the three reached the assistant


async def test_signing_up_grants_in_the_welcome_not_twice(thread, monkeypatch):
    state, client, dispatched = thread
    state["consent"] = None
    monkeypatch.setattr(onboarding, "_save", lambda phone, patch: None)
    monkeypatch.setattr(onboarding, "_get", lambda phone: {"stage": "awaiting_name", "user_id": "u-1"})
    monkeypatch.setattr(onboarding, "_set_nickname", lambda uid, name: None)
    msgs, _ = onboarding.handle("+15550001111", "Martina")
    assert ai_consent.DISCLOSURE in msgs[-1] and state["consent"] == "granted"

    await _text("hello")  # first message after the welcome
    assert ai_consent.DISCLOSURE not in _sent(client)


async def test_welcome_keeps_a_no_from_the_app(thread, monkeypatch):
    state, _client, _dispatched = thread
    state["consent"] = "declined"
    monkeypatch.setattr(onboarding, "_save", lambda phone, patch: None)
    monkeypatch.setattr(onboarding, "_get", lambda phone: {"stage": "awaiting_name", "user_id": "u-1"})
    monkeypatch.setattr(onboarding, "_set_nickname", lambda uid, name: None)
    msgs, _ = onboarding.handle("+15550001111", "Martina")
    assert all(ai_consent.DISCLOSURE not in m for m in msgs)
    assert state["consent"] == "declined"


# ── groups ───────────────────────────────────────────────────────────────────

async def test_group_declined_sender_gets_no_ai(group, monkeypatch):
    state, client, personal, answer = group
    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda uid: "declined" if uid == "u-alex" else "granted")
    out = await eli_groups.handle(_body(ALEX, "Eli, ideas for Sunday?"), MagicMock(), client, personal, NOW)
    assert out["status"] == "group_ai_off"
    eli_groups.route.assert_not_called()
    answer.assert_not_called()
    client.send_group_message.assert_awaited_once_with(eli_groups.GROUP_AI_OFF, group_id="sb-1")


async def test_group_never_asked_sender_is_told_privately(group, monkeypatch):
    state, client, personal, answer = group
    client.send_message = AsyncMock()
    consent = {"u-sam": None}
    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda uid: consent.get(uid, "granted"))
    monkeypatch.setattr(ai_consent, "set_ai_consent",
                        lambda uid, v, only_if_unset=False: consent.update({uid: v}) or True)
    out = await eli_groups.handle(_body(SAM, "Eli, ideas for Sunday?"), MagicMock(), client, personal, NOW)
    assert out["status"] == "group_answered"
    client.send_message.assert_awaited_once_with(SAM, ai_consent.DISCLOSURE)  # 1:1, not the group


async def test_group_context_drops_health_of_members_without_consent(monkeypatch):
    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda uid: "granted" if uid == "u-sam" else None)
    health = AsyncMock(return_value={})
    monkeypatch.setattr(eli_groups, "health_for", health)
    monkeypatch.setattr(eli_groups, "shared_challenges", lambda db, live: [])
    monkeypatch.setattr(eli_groups, "clubs_in_common", lambda db, uids: [])
    members = [{"phone_number": SAM, "user_id": "u-sam", "share_health": True},
               {"phone_number": ALEX, "user_id": "u-alex", "share_health": True}]
    await eli_groups.build_context(MagicMock(), {"kind": "friends"}, members, {})
    health.assert_awaited_once_with(["u-sam"])


# ── background jobs: NULL is not consent ─────────────────────────────────────

@pytest.mark.parametrize("consent", [None, "declined"])
async def test_morning_and_evening_use_the_template_without_consent(monkeypatch, consent):
    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda uid: consent)
    llm = MagicMock(side_effect=AssertionError("no model without consent"))
    monkeypatch.setattr(reminder_scheduler, "get_client", llm)
    ctx = UserContext(user_id="u-1", recovery_score=61.0)
    morning = await reminder_scheduler._build_morning_message(ctx, {})
    evening = await reminder_scheduler._build_evening_summary(ctx, 2, 5)
    assert morning.startswith("Good morning.") and "Recovery 61%" in morning
    assert evening.startswith("End of day")
    llm.assert_not_called()


async def test_nightly_summary_skips_a_member_without_consent(monkeypatch):
    monkeypatch.setattr(ai_consent, "get_ai_consent", lambda uid: None)
    s = {"chat_id": "c1", "user_id": "u-1", "title": "t", "session_summary": "asked about sleep",
         "history": [{"role": "user", "content": "sleep?"}, {"role": "assistant", "content": "7h"}],
         "created_at": "2026-10-01T12:00:00+00:00", "expires_at": "2026-10-02T04:00:00+00:00"}
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.lt.return_value.execute.return_value.data = [s]
    db.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value.data = [s]
    archived = MagicMock()
    summarise = AsyncMock(return_value="LLM")
    monkeypatch.setattr(archive_service, "get_supabase", lambda: db)
    monkeypatch.setattr(archive_service, "archive_session", archived)
    monkeypatch.setattr(archive_service, "_summarise_transcript", summarise)

    assert await archive_service.archive_expired_sessions() == 1
    summarise.assert_not_called()
    assert archived.call_args.kwargs["summary"] == "asked about sleep"  # the non-AI running summary
