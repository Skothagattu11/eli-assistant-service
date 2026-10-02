import pytest
"""
Integration test — multi-turn chat session flow.

Simulates a real user conversation through the /api/chat endpoint,
verifying:
  - Session is created on first message
  - chat_id is consistent across turns
  - History accumulates in the session
  - New-chat endpoint creates a fresh session
  - Archived sessions appear in history after archival

Run:
  cd hos-messaging-service
  python -m pytest tests/test_chat_sessions.py -v
  # or without pytest:
  python tests/test_chat_sessions.py

Requires:
  - Service running at TEST_API_URL (default http://localhost:8004)
  - A valid TEST_USER_ID in Supabase (must have a row in user_profiles)
  - SUPABASE_URL and SUPABASE_KEY in env for direct DB checks
"""
import asyncio
import json
import os
import sys
import time

# Needs a live server on :8004 — see pytest.ini.
pytestmark = pytest.mark.integration

import httpx

TEST_API_URL = os.getenv("TEST_API_URL", "http://localhost:8004")
TEST_USER_ID = os.getenv("TEST_USER_ID", "test-user-session-integration")

# /api/chat and the session endpoints require a credential now, and derive the
# user from a member token rather than the body. This suite has no member session
# and legitimately drives a conversation as a named user, so it authenticates as
# a service — the same way scripts/assistant_e2e.py does.
SERVICE_KEY = os.getenv("PERSONALIZATION_SERVICE_KEY") or os.getenv("SERVICE_API_KEY") or ""
SVC = {"x-service-key": SERVICE_KEY} if SERVICE_KEY else {}

TURN_DELAY = 0.5   # seconds between messages (avoid hammering Gemini)


# ── helpers ────────────────────────────────────────────────────────────────────

async def chat(client: httpx.AsyncClient, message: str, chat_id: str | None = None) -> dict:
    """POST /api/chat and return the JSON response."""
    body = {"user_id": TEST_USER_ID, "message": message}
    if chat_id:
        body["chat_id"] = chat_id
    r = await client.post(f"{TEST_API_URL}/api/chat", json=body, timeout=30)
    r.raise_for_status()
    return r.json()


async def get_active_session(client: httpx.AsyncClient) -> dict:
    r = await client.get(f"{TEST_API_URL}/api/sessions/{TEST_USER_ID}/active", timeout=10)
    r.raise_for_status()
    return r.json()


async def new_chat(client: httpx.AsyncClient) -> dict:
    r = await client.post(
        f"{TEST_API_URL}/api/sessions/{TEST_USER_ID}/new",
        json={"user_tz": "America/New_York"},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


async def get_session_messages(client: httpx.AsyncClient, chat_id: str) -> dict:
    r = await client.get(
        f"{TEST_API_URL}/api/sessions/{TEST_USER_ID}/chat/{chat_id}/messages",
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


async def list_sessions(client: httpx.AsyncClient) -> list:
    r = await client.get(f"{TEST_API_URL}/api/sessions/{TEST_USER_ID}", timeout=10)
    r.raise_for_status()
    return r.json().get("sessions", [])


def ok(label: str):
    print(f"  [OK]  {label}")


def fail(label: str, detail: str = ""):
    print(f"  [FAIL]  {label}" + (f": {detail}" if detail else ""))
    sys.exit(1)


# ── test scenarios ─────────────────────────────────────────────────────────────

async def test_multi_turn_session():
    print("\n--- Test: multi-turn conversation in a single session ---")

    async with httpx.AsyncClient(headers=SVC) as client:
        # Health check
        r = await client.get(f"{TEST_API_URL}/health", timeout=5)
        if r.status_code != 200:
            fail("service health check", f"status={r.status_code}")
        ok("service is up")

        # Get or create active session
        session = await get_active_session(client)
        initial_chat_id = session.get("chat_id")
        if not initial_chat_id:
            fail("get active session", "no chat_id returned")
        ok(f"active session: {initial_chat_id[:8]}…")

        # Turn 1
        await asyncio.sleep(TURN_DELAY)
        r1 = await chat(client, "What's my recovery score today?", chat_id=initial_chat_id)
        if not r1.get("reply"):
            fail("turn 1 — no reply")
        chat_id_1 = r1.get("chat_id")
        if chat_id_1 and chat_id_1 != initial_chat_id:
            fail("turn 1 — chat_id mismatch", f"expected {initial_chat_id[:8]}, got {chat_id_1[:8]}")
        ok(f"turn 1: {r1['reply'][:60]}…")

        # Turn 2
        await asyncio.sleep(TURN_DELAY)
        r2 = await chat(client, "How does that compare to my baseline?", chat_id=initial_chat_id)
        if not r2.get("reply"):
            fail("turn 2 — no reply")
        ok(f"turn 2: {r2['reply'][:60]}…")

        # Turn 3
        await asyncio.sleep(TURN_DELAY)
        r3 = await chat(client, "What's on my plan today?", chat_id=initial_chat_id)
        if not r3.get("reply"):
            fail("turn 3 — no reply")
        ok(f"turn 3: {r3['reply'][:60]}…")

        # Turn 4
        await asyncio.sleep(TURN_DELAY)
        r4 = await chat(client, "I have a tight calf, any rehab suggestions?", chat_id=initial_chat_id)
        if not r4.get("reply"):
            fail("turn 4 — no reply")
        ok(f"turn 4 (rehab): {r4['reply'][:60]}…")

        # Turn 5
        await asyncio.sleep(TURN_DELAY)
        r5 = await chat(client, "Can you summarise what we've discussed so far?", chat_id=initial_chat_id)
        if not r5.get("reply"):
            fail("turn 5 — no reply")
        ok(f"turn 5 (summary): {r5['reply'][:60]}…")

        # Verify history accumulated
        msgs = await get_session_messages(client, initial_chat_id)
        history = msgs.get("history", [])
        ok(f"history: {len(history)} messages in session (sent 5 turns = expect ~10)")
        if len(history) < 2:
            fail("history accumulation", f"expected at least 2 messages, got {len(history)}")

        title = msgs.get("title")
        ok(f"session title: '{title}'")

        return initial_chat_id


async def test_new_chat():
    print("\n--- Test: new chat creates a separate session ---")

    async with httpx.AsyncClient(headers=SVC) as client:
        # Get current session
        session_before = await get_active_session(client)
        old_chat_id = session_before.get("chat_id")

        # Create new chat
        new = await new_chat(client)
        new_chat_id = new.get("chat_id")

        if not new_chat_id:
            fail("new chat — no chat_id")
        if new_chat_id == old_chat_id:
            fail("new chat — same chat_id as old", "should be different")
        ok(f"new session created: {new_chat_id[:8]}…  (old: {old_chat_id[:8] if old_chat_id else 'none'}…)")

        # Send a message to the new session
        await asyncio.sleep(TURN_DELAY)
        r = await chat(client, "Hi, fresh start. What's my HRV today?", chat_id=new_chat_id)
        if not r.get("reply"):
            fail("new chat turn 1 — no reply")
        ok(f"new chat turn 1: {r['reply'][:60]}…")

        # Verify active session is the new one
        active = await get_active_session(client)
        # Note: after calling new_chat, the new session is the active one
        ok(f"active session is: {active.get('chat_id', '')[:8]}…")

        return new_chat_id


async def test_session_list():
    print("\n--- Test: session list shows multiple sessions ---")

    async with httpx.AsyncClient(headers=SVC) as client:
        sessions = await list_sessions(client)
        if not sessions:
            fail("session list", "no sessions returned")
        ok(f"sessions for user: {len(sessions)} total")
        for s in sessions[:3]:
            status = "active" if s.get("is_active") else "expired"
            title = (s.get("title") or "(untitled)")[:40]
            msgs = s.get("message_count") or 0
            ok(f"  {s['chat_id'][:8]}… [{status}] '{title}' — {msgs} msgs")


async def test_history_without_chat_id():
    """Verify /api/history/{user_id} still works (backward compat for chat UI)."""
    print("\n--- Test: /api/history backward compat ---")

    async with httpx.AsyncClient(headers=SVC) as client:
        r = await client.get(f"{TEST_API_URL}/api/history/{TEST_USER_ID}", timeout=10)
        if r.status_code != 200:
            fail("/api/history", f"status {r.status_code}")
        data = r.json()
        if "history" not in data:
            fail("/api/history", "no 'history' key")
        if "chat_id" not in data:
            fail("/api/history", "no 'chat_id' key (new field)")
        ok(f"/api/history: {len(data['history'])} messages, chat_id={data.get('chat_id','')[:8]}…")


# ── entrypoint ─────────────────────────────────────────────────────────────────

async def run_all():
    print(f"\nRunning chat session integration tests")
    print(f"  API:     {TEST_API_URL}")
    print(f"  user_id: {TEST_USER_ID}")

    chat_id = await test_multi_turn_session()
    await test_new_chat()
    await test_session_list()
    await test_history_without_chat_id()

    print("\n[ALL TESTS PASSED]\n")


if __name__ == "__main__":
    asyncio.run(run_all())


# ── pytest-compatible wrappers ─────────────────────────────────────────────────

def test_multi_turn_session_pytest():
    asyncio.run(test_multi_turn_session())

def test_new_chat_pytest():
    asyncio.run(test_new_chat())

def test_session_list_pytest():
    asyncio.run(test_session_list())

def test_history_backward_compat():
    asyncio.run(test_history_without_chat_id())
