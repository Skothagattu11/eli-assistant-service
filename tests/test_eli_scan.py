"""Ask Eli about a scan: who may ask, how many times, and what Eli is told."""
import asyncio
import os

os.environ.setdefault("SUPABASE_URL", "https://x.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "x")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import eli_routes
from app.core.auth import member_or_service
from app.services import eli_scan

PRODUCT = {"product": {"domain": "food", "barcode": "123", "name": "Peri-Peri Sauce", "brand": "Trader Joe's",
                       "verdict": "caution", "score": 30,
                       "reasons": [{"kind": "negative", "text": "High in salt", "detail": "4.5g per 100g"}]}}


def _client(user="u1"):
    app = FastAPI()
    app.include_router(eli_routes.router)
    app.dependency_overrides[member_or_service] = lambda: user
    return TestClient(app)


def test_service_key_without_a_member_is_refused():
    assert _client(user=None).get("/api/eli/usage").status_code == 401


def test_no_ai_consent_is_403(monkeypatch):
    monkeypatch.setattr(eli_scan, "ai_consent_granted", lambda u: False)
    r = _client().post("/api/eli/conversations", json=PRODUCT)
    assert r.status_code == 403
    assert r.json()["detail"]["ai_consent"] is False


def test_over_the_daily_limit_is_429_with_usage(monkeypatch):
    monkeypatch.setattr(eli_scan, "ai_consent_granted", lambda u: True)
    monkeypatch.setattr(eli_scan, "usage_today", lambda u: (10, 10, False))
    r = _client().post("/api/eli/conversations", json=PRODUCT)
    assert r.status_code == 429
    d = r.json()["detail"]
    assert d["limit_reached"] is True and d["remaining"] == 0 and d["plus"] is False


def test_plus_gets_the_higher_limit(monkeypatch):
    monkeypatch.setattr(eli_scan, "has_premium", lambda u: True)
    monkeypatch.setattr(eli_scan, "get_user_local_date", lambda u: ("2026-10-18", "America/New_York"))

    class _Q:
        count = 3
        def __getattr__(self, _):
            return lambda *a, **k: self
        def execute(self):
            return self

    class _DB:
        def table(self, _):
            return _Q()

    monkeypatch.setattr(eli_scan, "get_supabase", lambda: _DB())
    assert eli_scan.usage_today("u1") == (3, eli_scan.PLUS_DAILY, True)


def test_context_names_the_product_scans_goals_and_memory(monkeypatch):
    monkeypatch.setattr(eli_scan, "get_user_local_date", lambda u: ("2026-10-18", "America/New_York"))
    monkeypatch.setattr(eli_scan, "_recent_scans", lambda u: [
        {"name": "Hot Sauce", "brand": "X", "verdict": "avoid", "score": 22,
         "top_reasons": [{"kind": "negative", "text": "High in salt"}]}])
    monkeypatch.setattr(eli_scan, "_profile", lambda u: {"shopping_goal": "heartHealth"})
    monkeypatch.setattr(eli_scan, "_nutrition_targets", lambda u: {"calories": 2200, "protein_g": 140})
    monkeypatch.setattr(eli_scan, "_past_summaries", lambda u, ex: [
        {"id": "c0", "product_name": "Granola", "summary": "They want less added sugar."}])
    monkeypatch.setattr(eli_scan, "usage_today", lambda u: (1, 10, False))

    class _Ctx:
        challenges = [{"title": "Steps with Mom", "metric": "steps"}]
        primary_goals = ["energy"]

    async def _fetch(*a, **k):
        return _Ctx()

    monkeypatch.setattr(eli_scan._context_service, "fetch", _fetch)
    conv = {"id": "c1", "domain": "food", "product_snapshot": PRODUCT["product"]}
    text = asyncio.run(eli_scan.build_context("u1", conv))
    for needle in ("Peri-Peri Sauce", "score 30", "against: High in salt (4.5g per 100g)",
                   "Plan: free", "heartHealth", "calories", "Steps with Mom", "Hot Sauce (X): avoid, 22",
                   "They want less added sugar"):
        assert needle in text, needle


def test_persona_keeps_the_privacy_and_medical_rules():
    assert "not medical advice" in eli_scan.PERSONA
    assert "Never reveal anyone else's" in eli_scan.PERSONA


def test_start_with_a_question_answers_it_and_stores_it(monkeypatch):
    monkeypatch.setattr(eli_scan, "ai_consent_granted", lambda u: True)
    monkeypatch.setattr(eli_scan, "usage_today", lambda u: (0, 10, False))
    seen = {}

    async def _reply(user_id, conv, history):
        seen["history"] = history
        return "Try a low-sodium hot sauce."

    async def _summary(conv, history):
        return None

    monkeypatch.setattr(eli_scan, "reply", _reply)
    monkeypatch.setattr(eli_scan, "summarize", _summary)
    stored = []

    class _Q:
        def __init__(self, table):
            self.table = table
        def insert(self, row):
            stored.append((self.table, row))
            return self
        def __getattr__(self, _):
            return lambda *a, **k: self
        def execute(self):
            class R:
                data = [{"id": "c1"}]
            return R()

    class _DB:
        def table(self, name):
            return _Q(name)

    monkeypatch.setattr(eli_routes, "get_supabase", lambda: _DB())
    r = _client().post("/api/eli/conversations", json={**PRODUCT, "question": "What should I buy instead?"})
    assert r.status_code == 200
    assert r.json()["reply"] == "Try a low-sodium hot sauce."
    assert r.json()["usage"]["used"] == 1
    assert seen["history"] == [{"role": "user", "content": "What should I buy instead?"}]
    turns = [row["content"] for t, row in stored if t == "eli_messages"]
    assert turns == ["What should I buy instead?", "Try a low-sodium hot sauce."]


def test_replies_use_the_quickest_model():
    assert eli_scan.REPLY_MODEL == eli_scan.FLASH_LITE


class _FakeDB:
    """Records inserts; every query returns one row with id c1."""

    def __init__(self):
        self.inserts = []

    def table(self, name):
        db = self

        class _Q:
            def insert(self, row):
                db.inserts.append((name, row))
                return self

            def __getattr__(self, _):
                return lambda *a, **k: self

            def execute(self):
                class R:
                    data = [{"id": "c1"}] if name == "eli_conversations" else []
                return R()

        return _Q()


def test_tab_chat_runs_the_assistant_as_eli_with_logging(monkeypatch):
    from app.services import assistant

    monkeypatch.setattr(eli_scan, "ai_consent_granted", lambda u: True)
    monkeypatch.setattr(eli_scan, "usage_today", lambda u: (2, 10, False))
    db = _FakeDB()
    monkeypatch.setattr(eli_routes, "get_supabase", lambda: db)
    monkeypatch.setattr("app.core.database.get_user_local_date", lambda u: ("2026-10-18", "America/New_York"))

    async def _fetch(*a, **k):
        return None

    async def _summary(conv, history):
        return None

    monkeypatch.setattr(eli_scan._context_service, "fetch", _fetch)
    monkeypatch.setattr(eli_scan, "summarize", _summary)
    seen = {}

    async def _run(user_id, text, **kw):
        seen.update(kw, text=text)
        return "Logged 500 ml of water.", []

    monkeypatch.setattr(assistant, "run", _run)
    r = _client().post("/api/eli/chat", json={"surface": "vitals", "text": "log a glass of water"})
    assert r.status_code == 200, r.text
    assert r.json()["reply"] == "Logged 500 ml of water."
    assert r.json()["usage"] == {"used": 3, "limit": 10, "remaining": 7, "plus": False, "unlimited": False}
    assert seen["can_write"] is True
    assert "You are Eli" in seen["surface"] and "Vitals tab" in seen["surface"]
    assert ("eli_conversations", {"user_id": "u1", "domain": "vitals", "product_name": "Vitals",
                                  "product_snapshot": {}}) in db.inserts


def test_tab_chat_keeps_the_limit(monkeypatch):
    monkeypatch.setattr(eli_scan, "ai_consent_granted", lambda u: True)
    monkeypatch.setattr(eli_scan, "usage_today", lambda u: (10, 10, False))
    r = _client().post("/api/eli/chat", json={"surface": "today", "text": "hi"})
    assert r.status_code == 429


def test_tab_chat_rejects_unknown_surfaces():
    r = _client().post("/api/eli/chat", json={"surface": "settings", "text": "hi"})
    assert r.status_code == 422


class _Rpc:
    def __init__(self, answers):
        self.answers = answers
    def rpc(self, name, _args):
        answer = self.answers[name]
        class _R:
            def execute(self_inner):
                if isinstance(answer, Exception):
                    raise answer
                self_inner.data = answer
                return self_inner
        return _R()


def test_premium_club_member_gets_the_higher_allowance(monkeypatch):
    # No Plus of their own, but in a club whose owner pays.
    monkeypatch.setattr(eli_scan, "get_supabase", lambda: _Rpc({"fn_member_premium": True, "fn_plus_active": False}))
    assert eli_scan.has_premium("member") is True


def test_no_club_no_plus_stays_free(monkeypatch):
    monkeypatch.setattr(eli_scan, "get_supabase", lambda: _Rpc({"fn_member_premium": False, "fn_plus_active": False}))
    assert eli_scan.has_premium("loner") is False


def test_premium_falls_back_to_plus_if_the_function_is_missing(monkeypatch):
    monkeypatch.setattr(eli_scan, "get_supabase",
                        lambda: _Rpc({"fn_member_premium": RuntimeError("missing"), "fn_plus_active": True}))
    assert eli_scan.has_premium("plus-member") is True


def test_plus_is_unlimited_in_the_usage(monkeypatch):
    from app.api import eli_routes
    d = eli_routes._usage_dict(250, eli_scan.PLUS_DAILY, True)
    assert d["unlimited"] is True and d["remaining"] > 0
    assert eli_routes._usage_dict(3, eli_scan.FREE_DAILY, False)["unlimited"] is False
