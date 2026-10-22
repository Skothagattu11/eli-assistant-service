"""
Eli group chats (docs/2026-10-22-eli-group-chats.md) — the rules, one test each.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import sendblue_webhook
from app.services import eli_groups

NOW = datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc)
ELI = "+15555550142"
SAM, ALEX, GUEST, STRANGER = "+15550000001", "+15550000002", "+15550000003", "+15550000009"


# ── pure helpers ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,code", [
    ("JOIN K7Q2XA", "K7Q2XA"), ("join k7q2xa", "K7Q2XA"), ("  Join K7Q2XA! ", "K7Q2XA"),
    ("I want to join K7Q2XA please", None),  # a sentence never spends an invitation
    ("JOIN K7Q2X", None), ("JOIN K7Q2X0", None),  # 0 is not in the alphabet
])
def test_parse_join(text, code):
    assert eli_groups.parse_join(text) == code


@pytest.mark.parametrize("text,named", [
    ("Eli who's ahead?", True), ("hey @eli", True), ("what do you think, Eli", True),
    ("I did it!", False), ("Elizabeth said hi", False), ("deli run?", False),
])
def test_is_named(text, named):
    assert eli_groups.is_named(text) is named


def test_strip_name():
    assert eli_groups.strip_name("Hey Eli, who's ahead?") == "who's ahead?"
    assert eli_groups.strip_name("@eli: ideas for Saturday") == "ideas for Saturday"
    assert eli_groups.strip_name("thanks eli") == "thanks eli"


def test_follow_up_only_for_the_person_eli_just_answered():
    hist = [
        {"role": "eli", "content": "Try a walk.", "created_at": (NOW - timedelta(seconds=40)).isoformat()},
        {"role": "member", "from_number": SAM, "content": "Eli ideas?",
         "created_at": (NOW - timedelta(seconds=60)).isoformat()},
    ]
    assert eli_groups.is_follow_up(hist, SAM, NOW) is True
    assert eli_groups.is_follow_up(hist, ALEX, NOW) is False
    assert eli_groups.is_follow_up(hist, SAM, NOW + timedelta(minutes=10)) is False


def test_context_never_carries_phone_numbers():
    members = [{"phone_number": SAM, "user_id": "u-sam"}, {"phone_number": GUEST, "user_id": None}]
    block = eli_groups.context_block({"kind": "family", "name": "Home"}, members,
                                     {"u-sam": "sam"}, [], None)
    assert "sam" in block and "a guest without an account" in block
    assert SAM not in block and GUEST not in block


def test_shared_challenges_show_only_people_in_the_group():
    db = MagicMock()
    db.rpc.return_value.execute.return_value.data = [
        {"id": "c1", "title": "Walk 8k", "people": [
            {"user_id": "u-alex", "done_today": True},
            {"user_id": "u-outsider", "done_today": False}]},
        {"id": "c2", "title": "Solo thing", "people": [{"user_id": "u-outsider"}]},
    ]
    members = [{"phone_number": SAM, "user_id": "u-sam"}, {"phone_number": ALEX, "user_id": "u-alex"}]
    out = eli_groups.shared_challenges(db, members)
    titles = [c["title"] for c in out]
    assert titles == ["Walk 8k"]
    assert "u-outsider" not in out[0]["people"]


# ── handle(): one inbound group message ──────────────────────────────────────

@pytest.fixture
def group(monkeypatch):
    """An active family group: Sam (owner, Plus), Alex (member), a guest."""
    state = {
        "group": {"id": "g1", "owner_id": "u-sam", "kind": "family", "name": "Home",
                  "status": "active", "club_id": None, "paused_notice_at": None},
        "members": [
            {"phone_number": SAM, "user_id": "u-sam", "role": "owner", "joined_at": "x", "left_at": None},
            {"phone_number": ALEX, "user_id": "u-alex", "role": "member", "joined_at": "x", "left_at": None},
            {"phone_number": GUEST, "user_id": None, "role": "member", "joined_at": "x", "left_at": None},
        ],
        "history": [], "stored": [], "plus": True, "personal_q": False,
    }
    m = eli_groups
    monkeypatch.setattr(m, "group_by_sendblue", lambda db, sb: state["group"])
    monkeypatch.setattr(m, "members", lambda db, gid: state["members"])
    monkeypatch.setattr(m, "sync_participants", lambda db, g, p, known: known)
    monkeypatch.setattr(m, "recent", lambda db, gid, n=20: state["history"])
    monkeypatch.setattr(m, "store", lambda db, gid, role, content, *a, **k: state["stored"].append((role, content)))
    monkeypatch.setattr(m, "plus_active", lambda db, uid: state["plus"])
    monkeypatch.setattr(m, "replies_today", lambda db, gid: 0)
    monkeypatch.setattr(m, "names_for", lambda db, ids: {"u-sam": "sam", "u-alex": "alex"})
    monkeypatch.setattr(m, "activation_for", lambda db, phone: None)
    monkeypatch.setattr(m, "shared_challenges", lambda db, mem: [])
    monkeypatch.setattr(m, "is_personal", AsyncMock(side_effect=lambda q: state["personal_q"]))
    answer = AsyncMock(return_value="Try a family walk after dinner.")
    monkeypatch.setattr(m, "group_answer", answer)
    client = MagicMock()
    client.send_group_message = AsyncMock(return_value={})
    personal = AsyncMock()
    return state, client, personal, answer


def _body(sender, text):
    return {"group_id": "sb-1", "from_number": sender, "content": text,
            "participants": [ELI, SAM, ALEX, GUEST]}


async def test_unaddressed_chatter_is_only_listened_to(group):
    state, client, personal, answer = group
    out = await eli_groups.handle(_body(ALEX, "running late, 10 min"), MagicMock(), client, personal, NOW)
    assert out["status"] == "group_listened"
    client.send_group_message.assert_not_called()
    answer.assert_not_called()
    assert state["stored"] == [("member", "running late, 10 min")]


async def test_a_group_question_is_answered_in_the_group(group):
    state, client, personal, answer = group
    out = await eli_groups.handle(_body(ALEX, "Eli, ideas for a Sunday together?"),
                                  MagicMock(), client, personal, NOW)
    assert out["status"] == "group_answered"
    q, sender_name = answer.call_args.args[0], answer.call_args.args[1]
    assert q == "ideas for a Sunday together?" and sender_name == "alex"
    client.send_group_message.assert_awaited_once_with("Try a family walk after dinner.", group_id="sb-1")
    personal.assert_not_called()


async def test_own_data_goes_to_the_personal_thread_never_the_group(group):
    state, client, personal, answer = group
    state["personal_q"] = True
    out = await eli_groups.handle(_body(SAM, "Eli how did I sleep last night?"),
                                  MagicMock(), client, personal, NOW)
    assert out["status"] == "group_personal"
    personal.assert_awaited_once_with("u-sam", SAM, "how did I sleep last night?")
    answer.assert_not_called()
    said = client.send_group_message.call_args.args[0]
    assert "own thread" in said and "sleep" not in said


async def test_a_guest_asking_about_their_data_is_told_to_text_1to1(group):
    state, client, personal, answer = group
    state["personal_q"] = True
    await eli_groups.handle(_body(GUEST, "Eli log my lunch"), MagicMock(), client, personal, NOW)
    personal.assert_not_called()
    assert "1:1" in client.send_group_message.call_args.args[0]


async def test_lapsed_plus_pauses_eli_with_one_notice(group):
    state, client, personal, answer = group
    state["plus"] = False
    db = MagicMock()
    out = await eli_groups.handle(_body(ALEX, "Eli?"), db, client, personal, NOW)
    assert out["status"] == "group_paused"
    assert "paused" in client.send_group_message.call_args.args[0]
    state["group"]["paused_notice_at"] = (NOW - timedelta(hours=1)).isoformat()
    client.send_group_message.reset_mock()
    await eli_groups.handle(_body(ALEX, "Eli??"), db, client, personal, NOW)
    client.send_group_message.assert_not_called()
    answer.assert_not_called()


async def test_stop_mutes_that_member_and_owner_stop_closes(group):
    state, client, personal, answer = group
    db = MagicMock()
    out = await eli_groups.handle(_body(ALEX, "stop"), db, client, personal, NOW)
    assert out["status"] == "group_left"
    assert "won't reply to you" in client.send_group_message.call_args.args[0]

    state["members"][1]["left_at"] = "x"
    out = await eli_groups.handle(_body(ALEX, "Eli hello?"), db, client, personal, NOW)
    assert out["status"] == "group_muted_member"

    out = await eli_groups.handle(_body(SAM, "STOP"), db, client, personal, NOW)
    assert "stepping out" in client.send_group_message.call_args.args[0]


async def test_closed_group_is_silent(group):
    state, client, personal, answer = group
    state["group"]["status"] = "closed"
    out = await eli_groups.handle(_body(SAM, "Eli hi"), MagicMock(), client, personal, NOW)
    assert out["status"] == "group_closed"
    client.send_group_message.assert_not_called()


async def test_router_failure_counts_as_personal(monkeypatch):
    def boom():
        raise RuntimeError("vertex down")
    monkeypatch.setattr("app.services.gemini_client.get_client", boom)
    assert await eli_groups.is_personal("who is ahead?") is True


# ── join(): "JOIN CODE" sent 1:1 ─────────────────────────────────────────────

def _join_db(result):
    db = MagicMock()
    db.rpc.return_value.execute.return_value.data = result
    return db


@pytest.fixture
def join_env(monkeypatch):
    monkeypatch.setattr(eli_groups, "activation_for", lambda db, phone: None)
    bound = []
    monkeypatch.setattr(eli_groups, "_bind", lambda db, gid, sb: bound.append((gid, sb)))
    monkeypatch.setattr(eli_groups, "store", lambda *a, **k: None)
    undone = []
    monkeypatch.setattr(eli_groups, "_undo_join", lambda db, gid, phone: undone.append(phone))
    client = MagicMock()
    client.send_group_message = AsyncMock(return_value={"group_id": "sb-new"})
    client.add_to_group = AsyncMock(return_value=True)
    client.send_message = AsyncMock()
    return client, bound, undone


@pytest.mark.parametrize("reason,word", [("no_group", "recognise"), ("paused", "paused"),
                                         ("club_only", "club"), ("full", "full")])
async def test_join_refusals_say_why(join_env, reason, word):
    client, *_ = join_env
    msg = await eli_groups.join(_join_db({"ok": False, "reason": reason}), client, GUEST, "K7Q2XA")
    assert word in msg
    client.send_group_message.assert_not_called()


async def test_first_joiner_starts_the_group_when_creation_is_on(monkeypatch, join_env):
    client, bound, _ = join_env
    monkeypatch.setattr(eli_groups.settings, "SENDBLUE_GROUP_CREATE", True)
    db = _join_db({"ok": True, "group_id": "g1", "name": "Home", "sendblue_group_id": None,
                   "numbers": [SAM, GUEST]})
    msg = await eli_groups.join(db, client, GUEST, "K7Q2XA")
    assert client.send_group_message.call_args.kwargs["numbers"] == [SAM, GUEST]
    assert bound == [("g1", "sb-new")]
    assert "started the thread" in msg


async def test_without_creation_the_owner_is_told_to_start_it(monkeypatch, join_env):
    client, bound, _ = join_env
    monkeypatch.setattr(eli_groups.settings, "SENDBLUE_GROUP_CREATE", False)
    monkeypatch.setattr(eli_groups, "_owner_phone", lambda db, gid: SAM)
    db = _join_db({"ok": True, "group_id": "g1", "name": "Home", "sendblue_group_id": None,
                   "numbers": [SAM, GUEST]})
    await eli_groups.join(db, client, GUEST, "K7Q2XA")
    client.send_group_message.assert_not_called()
    assert client.send_message.call_args.args[0] == SAM
    assert bound == []


async def test_joining_an_existing_thread_adds_them_or_undoes(join_env):
    client, _, undone = join_env
    db = _join_db({"ok": True, "group_id": "g1", "name": "Home", "sendblue_group_id": "sb-1",
                   "numbers": [SAM, GUEST]})
    assert "You're in" in await eli_groups.join(db, client, GUEST, "K7Q2XA")
    client.add_to_group.return_value = False
    assert "iMessage" in await eli_groups.join(db, client, GUEST, "K7Q2XA")
    assert undone == [GUEST]


# ── the webhook ──────────────────────────────────────────────────────────────

async def test_group_messages_are_ignored_while_the_feature_is_off(monkeypatch):
    monkeypatch.setattr(sendblue_webhook.settings, "ELI_GROUPS_ENABLED", False)
    handled = AsyncMock()
    monkeypatch.setattr(eli_groups, "handle", handled)
    inbound = AsyncMock()
    monkeypatch.setattr(sendblue_webhook, "process_inbound", inbound)
    await sendblue_webhook._process_in_order(_body(STRANGER, "eli hi"))
    handled.assert_not_called()
    inbound.assert_not_called()  # never answered as if it were 1:1


async def test_join_code_is_taken_before_onboarding(monkeypatch):
    monkeypatch.setattr(sendblue_webhook.settings, "ELI_GROUPS_ENABLED", True)
    monkeypatch.setattr(sendblue_webhook, "get_supabase", lambda: MagicMock())
    monkeypatch.setattr(sendblue_webhook, "_get_activation_by_phone", lambda p, db: None)
    client = MagicMock()
    client.send_message = AsyncMock()
    monkeypatch.setattr(sendblue_webhook, "get_sendblue_client", lambda: client)
    join = AsyncMock(return_value="You're in Home.")
    monkeypatch.setattr(eli_groups, "join", join)
    onboard = MagicMock()
    monkeypatch.setattr(sendblue_webhook.onboarding, "handle", onboard)

    out = await sendblue_webhook.process_inbound({"from_number": STRANGER, "content": "JOIN K7Q2XA"})
    assert out["status"] == "group_join"
    assert join.call_args.args[2:] == (STRANGER, "K7Q2XA")
    onboard.assert_not_called()
    client.send_message.assert_awaited_once_with(STRANGER, "You're in Home.")
