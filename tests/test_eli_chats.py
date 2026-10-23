"""
Eli in the app's own chats (eli_chats.py) — the rules, one test each.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import eli_chats, eli_groups, eli_scan

NOW = datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc)
ELI = eli_chats.ELI_USER_ID
REAL_PUSH = eli_chats.push_reply  # the autouse fixture stubs it; one test needs the real one
SAM, ALEX = "u-sam", "u-alex"


# ── a small in-memory stand-in for the supabase query builder ────────────────

class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.op, self.payload = db, table, [], "select", None
        self._limit, self._count = None, False

    def select(self, *_a, count=None, **_k):
        self._count = bool(count)
        return self

    def _field(self, row, key):
        if "->>" in key:
            col, sub = key.split("->>")
            v = (row.get(col) or {}).get(sub)
            # ->> renders JSON: true/false, not Python's True/False
            return ("true" if v else "false") if isinstance(v, bool) else str(v)
        return row.get(key)

    def eq(self, k, v):
        self.filters.append(lambda r: str(self._field(r, k)) == str(v))
        return self

    def is_(self, k, v):
        self.filters.append(lambda r: r.get(k) is None)
        return self

    def lt(self, k, v):
        self.filters.append(lambda r: str(r.get(k)) < str(v))
        return self

    def gte(self, k, v):
        self.filters.append(lambda r: str(r.get(k)) >= str(v))
        return self

    def in_(self, k, vs):
        self.filters.append(lambda r: r.get(k) in vs)
        return self

    def order(self, k, desc=False):
        self._order = (k, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def update(self, patch):
        self.op, self.payload = "update", patch
        return self

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "insert":
            row = {"id": f"{self.table}-{len(rows) + 1}", "created_at": NOW.isoformat(), **self.payload}
            rows.append(row)
            return SimpleNamespace(data=[row], count=1)
        hit = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "update":
            for r in hit:
                r.update(self.payload)
            return SimpleNamespace(data=hit, count=len(hit))
        if getattr(self, "_order", None):
            k, d = self._order
            hit = sorted(hit, key=lambda r: str(r.get(k)), reverse=d)
        if self._limit:
            hit = hit[: self._limit]
        return SimpleNamespace(data=hit, count=len(hit))


class FakeDB:
    def __init__(self):
        self.tables = {}

    def table(self, name):
        return _Q(self, name)


def _db(eli_enabled=False, request_status="accepted", sam_shares=False):
    db = FakeDB()
    db.tables["conversations"] = [{"id": "c1", "type": "group", "name": "Water", "goal_id": "g1",
                                   "club_id": None, "request_status": request_status,
                                   "eli_enabled": eli_enabled, "eli_enabled_by": SAM if eli_enabled else None}]
    db.tables["conversation_participants"] = [
        {"conversation_id": "c1", "user_id": SAM, "eli_share_health": sam_shares, "left_at": None},
        {"conversation_id": "c1", "user_id": ALEX, "eli_share_health": False, "left_at": None}]
    db.tables["direct_messages"] = []
    return db


def _send(db, sender, text, ago=timedelta(seconds=5)):
    row = {"id": f"m{len(db.tables['direct_messages']) + 1}", "conversation_id": "c1", "sender_id": sender,
           "message_type": "text", "content": text, "is_deleted": False,
           "created_at": (NOW - ago).isoformat()}
    db.tables["direct_messages"].append(row)
    return row["id"]


def _eli_said(db):
    return [m["content"] for m in db.tables["direct_messages"] if m["sender_id"] == ELI]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    state = {"kind": "group", "plus": True, "used": 0, "limit": 10, "consent": True}
    monkeypatch.setattr(eli_groups, "plus_active", lambda db, uid: state["plus"] and uid is not None)
    monkeypatch.setattr(eli_groups, "names_for", lambda db, ids: {SAM: "sam", ALEX: "alex"})
    monkeypatch.setattr(eli_groups, "route", AsyncMock(side_effect=lambda q, chat_kind=None: state["kind"]))
    monkeypatch.setattr(eli_groups, "build_context", AsyncMock(return_value="CONTEXT"))
    answer = AsyncMock(return_value="Try a walk together tonight.")
    monkeypatch.setattr(eli_groups, "group_answer", answer)
    monkeypatch.setattr(eli_scan, "ai_consent_granted", lambda uid: state["consent"])
    monkeypatch.setattr(eli_scan, "usage_today", lambda uid: (state["used"], state["limit"], False))
    private = AsyncMock(return_value={"id": "eli-conv-1", "reply": "Logged 2 glasses of water."})
    monkeypatch.setattr(eli_chats, "answer_with_tools", private)
    state["push"] = AsyncMock(return_value=1)
    monkeypatch.setattr(eli_chats, "push_reply", state["push"])
    return state, answer, private


# ── pure helpers ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,tagged", [
    ("@Eli who's ahead?", True), ("what do you think @eli", True), ("@ELI: ideas", True),
    ("Eli who's ahead?", False), ("mail@eli.com", False), ("@elisa hi", False),
])
def test_is_tagged(text, tagged):
    assert eli_chats.is_tagged(text) is tagged


@pytest.mark.parametrize("text,ack", [
    ("ok", True), ("Thanks!", True), ("👍", True), ("😂😂", True), ("lol", True), ("sounds good", True),
    ("ok but how far did you walk?", False), ("ideas for tonight?", False),
])
def test_is_ack(text, ack):
    assert eli_chats.is_ack(text) is ack


def test_strip_tag():
    assert eli_chats.strip_tag("@Eli who's ahead?") == "who's ahead?"
    assert eli_chats.strip_tag("ideas for tonight @eli") == "ideas for tonight"


def test_app_prompt_is_not_imessage():
    assert "iMessage" not in eli_chats.APP_SYSTEM
    assert "inside the Entropy app" in eli_chats.APP_SYSTEM


# ── reply(): tagged ──────────────────────────────────────────────────────────

async def test_untagged_message_without_eli_added_is_left_alone(env):
    db = _db()
    out = await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "who's ahead?"), NOW)
    assert out["status"] == "not_for_eli"
    assert _eli_said(db) == []


async def test_a_tag_gets_one_answer_as_a_reply_from_eli(env):
    state, answer, _ = env
    db = _db()
    mid = _send(db, ALEX, "@Eli ideas for tonight?")
    out = await eli_chats.reply(db, ALEX, "c1", mid, NOW)
    assert out["status"] == "answered"
    eli = [m for m in db.tables["direct_messages"] if m["sender_id"] == ELI][0]
    assert eli["content"] == "Try a walk together tonight."
    assert eli["reply_to_id"] == mid
    assert eli["attachment_metadata"] == {"kind": "eli_reply", "asked_by": ALEX, "mode": "tag"}
    assert answer.call_args.args[0] == "ideas for tonight?"
    assert answer.call_args.kwargs["system"] == eli_chats.APP_SYSTEM
    # the same message never gets a second answer
    assert (await eli_chats.reply(db, ALEX, "c1", mid, NOW))["status"] == "already"


async def test_tags_count_against_the_askers_allowance(env):
    state, *_ = env
    state["used"], state["limit"] = 9, 10
    db = _db()
    assert (await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "@Eli one?"), NOW))["status"] == "answered"
    out = await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "@Eli two?"), NOW)
    assert out["status"] == "limit"


async def test_tagging_eli_is_plus(env, monkeypatch):
    state, answer, _ = env
    # Alex is free; Sam has Plus.
    monkeypatch.setattr(eli_groups, "plus_active", lambda db, uid: uid == SAM)
    db = _db()
    out = await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "@Eli ideas for tonight?"), NOW)
    assert out["status"] == "plus_required"
    assert _eli_said(db) == []
    answer.assert_not_awaited()


async def test_a_free_member_is_answered_where_a_plus_member_added_eli(env, monkeypatch):
    monkeypatch.setattr(eli_groups, "plus_active", lambda db, uid: uid == SAM)
    db = _db(eli_enabled=True)
    out = await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "@Eli who's ahead?"), NOW)
    assert out["status"] == "answered"


# ── reply(): added ───────────────────────────────────────────────────────────

async def test_added_eli_answers_without_a_tag_but_not_acks(env):
    db = _db(eli_enabled=True)
    assert (await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "who's ahead?"), NOW))["status"] == "answered"
    assert (await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "thanks!"), NOW))["status"] == "ack"
    assert len(_eli_said(db)) == 1


async def test_added_eli_is_paused_when_the_adders_plus_lapses(env):
    state, *_ = env
    state["plus"] = False
    db = _db(eli_enabled=True)
    out = await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "who's ahead?"), NOW)
    assert out["status"] == "not_for_eli"


async def test_added_mode_does_not_spend_the_askers_allowance(env):
    state, *_ = env
    state["used"] = 10
    db = _db(eli_enabled=True)
    out = await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "who's ahead?"), NOW)
    assert out["status"] == "answered"


# ── reply(): what never gets an answer ───────────────────────────────────────

async def test_only_the_sender_can_ask_for_their_own_message(env):
    db = _db()
    mid = _send(db, ALEX, "@Eli hi?")
    assert (await eli_chats.reply(db, SAM, "c1", mid, NOW))["status"] == "not_yours"


async def test_an_old_message_is_not_answered(env):
    db = _db()
    mid = _send(db, ALEX, "@Eli hi?", ago=timedelta(minutes=30))
    assert (await eli_chats.reply(db, ALEX, "c1", mid, NOW))["status"] == "too_old"


async def test_never_into_a_pending_message_request(env):
    db = _db(request_status="pending")
    mid = _send(db, ALEX, "@Eli hi?")
    assert (await eli_chats.reply(db, ALEX, "c1", mid, NOW))["status"] == "request_pending"
    assert _eli_said(db) == []


async def test_someone_who_left_cannot_ask(env):
    db = _db()
    db.tables["conversation_participants"][1]["left_at"] = "x"
    mid = _send(db, ALEX, "@Eli hi?")
    assert (await eli_chats.reply(db, ALEX, "c1", mid, NOW))["status"] == "not_in_chat"


async def test_no_ai_consent_no_answer(env):
    state, *_ = env
    state["consent"] = False
    db = _db()
    assert (await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "@Eli hi?"), NOW))["status"] == "consent"


# ── reply(): personal and sharing ────────────────────────────────────────────

async def test_own_data_is_answered_in_the_chat_with_the_askers_data(env):
    # Like Meta AI in a group text: asking in the chat shares your own data, for this answer.
    state, answer, private = env
    state["kind"] = "own"
    db = _db()
    out = await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "@Eli how did I sleep?"), NOW)
    assert out["status"] == "answered"
    private.assert_not_called()
    members = eli_groups.build_context.call_args.args[2]
    by_id = {m["user_id"]: m for m in members}
    assert by_id[SAM]["share_health"] is True
    assert by_id[ALEX]["share_health"] is False  # nobody else's health without their switch
    assert _eli_said(db) == ["Try a walk together tonight."]


async def test_a_log_is_done_with_their_account_and_confirmed_in_the_chat(env):
    state, answer, private = env
    state["kind"] = "write"
    db = _db()
    out = await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "@Eli log 2 glasses of water"), NOW)
    assert out["status"] == "logged"
    private.assert_awaited_once_with(SAM, "log 2 glasses of water")
    answer.assert_not_called()
    assert _eli_said(db) == ["Logged 2 glasses of water."]


async def test_the_router_knows_a_challenges_chat(env):
    state, answer, private = env
    db = _db()  # goal_id g1: a challenge's chat
    await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "@Eli what's my status?"), NOW)
    assert eli_groups.route.call_args.args == ("what's my status?", "challenge")


async def test_own_data_with_sharing_is_answered_in_the_chat(env):
    state, answer, private = env
    state["kind"] = "own"
    db = _db(sam_shares=True)
    out = await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "@Eli how did I sleep?"), NOW)
    assert out["status"] == "answered"
    private.assert_not_called()


async def test_sharing_is_switched_from_the_chat(env):
    db = _db()
    out = await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "@Eli share my stats here"), NOW)
    assert out["status"] == "sharing_on"
    assert db.tables["conversation_participants"][1]["eli_share_health"] is True


# ── push ─────────────────────────────────────────────────────────────────────

async def test_an_answer_pushes_the_others_not_the_asker(env):
    state, *_ = env
    db = _db()
    await eli_chats.reply(db, ALEX, "c1", _send(db, ALEX, "@Eli ideas?"), NOW)
    conv, recipients, text, _now = state["push"].call_args.args
    assert conv["id"] == "c1" and recipients == [SAM]
    assert text == "Try a walk together tonight."


async def test_sharing_switches_push_nobody_but_answers_and_logs_do(env):
    state, *_ = env
    db = _db()
    await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "@Eli share my stats here"), NOW)
    state["push"].assert_not_called()
    state["kind"] = "own"
    await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "@Eli how did I sleep?"), NOW)
    state["kind"] = "write"
    await eli_chats.reply(db, SAM, "c1", _send(db, SAM, "@Eli log 2 glasses of water"), NOW)
    assert state["push"].await_count == 2


def test_push_recipients_respect_mute_and_preference():
    parts = [
        {"user_id": SAM}, {"user_id": ALEX}, {"user_id": ELI},
        {"user_id": "u-muted", "is_muted": True},
        {"user_id": "u-none", "notification_preference": "none"},
        {"user_id": "u-ment", "notification_preference": "mentions"},
        {"user_id": "u-ment2", "notification_preference": "mentions"},
    ]
    names = {"u-ment": "maya", "u-ment2": "jordan"}
    got = eli_chats.push_recipients(parts, ALEX, "Maya is ahead today.", names, NOW)
    assert got == [SAM, "u-ment"]


async def test_push_reply_sends_once_a_minute_with_the_service_token(monkeypatch):
    calls = []

    class _C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None):
            calls.append((url, headers, json))
            return SimpleNamespace(status_code=200)

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", _C)
    monkeypatch.setattr(eli_chats, "_last_push", {})
    from app.core.config import settings
    monkeypatch.setattr(settings, "NOTIFICATION_SERVICE_TOKEN", "tok")
    conv = {"id": "c1", "name": "Water"}
    assert await REAL_PUSH(conv, [SAM], "hi", NOW) == 1
    assert await REAL_PUSH(conv, [SAM], "again", NOW + timedelta(seconds=20)) == 0
    assert await REAL_PUSH(conv, [SAM], "later", NOW + timedelta(seconds=90)) == 1
    url, headers, body = calls[0]
    assert url.endswith("/api/v1/events/social/message")
    assert headers == {"X-Service-Token": "tok"}
    assert body == {"user_id": SAM, "sender_id": ELI, "sender_name": "Eli in Water",
                    "conversation_id": "c1", "message_preview": "hi"}
