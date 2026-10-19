"""Voice notes, photos and short videos to Eli: whose files, what kinds, how big, and what Eli is given."""
import asyncio
import os

os.environ.setdefault("SUPABASE_URL", "https://x.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "x")

import pytest

from app.api import eli_routes
from app.services import eli_media, eli_scan
from tests.test_eli_scan import _client, _FakeDB

U = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


def att(kind="image", path=None, mime="image/jpeg", seconds=None):
    a = {"kind": kind, "path": path or f"{U}/2026-10-19/a.jpg", "mime": mime}
    if seconds is not None:
        a["seconds"] = seconds
    return a


def test_check_accepts_own_file():
    assert eli_media.check(U, att())[:3] == ("image", f"{U}/2026-10-19/a.jpg", "image/jpeg")


@pytest.mark.parametrize("bad", [
    att(path=f"{OTHER}/x.jpg"),                    # someone else's folder
    att(path=f"{U}/../{OTHER}/x.jpg"),             # climbing out
    att(kind="pdf"),                               # not a kind Eli takes
    att(mime="application/pdf"),                   # wrong type for an image
    att(kind="video", mime="video/mp4", seconds=16),   # over 15 s
    att(kind="audio", mime="audio/mp4", seconds=121),  # over 2 min
])
def test_check_refuses(bad):
    with pytest.raises(eli_media.MediaError):
        eli_media.check(U, bad)


def test_video_at_fifteen_seconds_is_fine():
    eli_media.check(U, att(kind="video", path=f"{U}/v.mp4", mime="video/mp4", seconds=15.0))


def test_load_refuses_oversize_and_missing(monkeypatch):
    monkeypatch.setattr(eli_media, "_download", lambda p: b"x" * (8 * 1024 * 1024 + 1))
    with pytest.raises(eli_media.MediaError):
        asyncio.run(eli_media.load(U, [att()]))
    monkeypatch.setattr(eli_media, "_download", lambda p: b"")
    with pytest.raises(eli_media.MediaError):
        asyncio.run(eli_media.load(U, [att()]))


def test_load_caps_the_count():
    with pytest.raises(eli_media.MediaError):
        asyncio.run(eli_media.load(U, [att()] * 4))


def test_history_note():
    assert eli_media.history_note([{"kind": "image"}, {"kind": "video"}]) == "[They sent a photo, a video.]"
    assert eli_media.history_note([{"kind": "audio"}]) == ""  # the transcript is the message
    assert eli_media.history_note(None) == ""


def _chat_env(monkeypatch, run_seen):
    from app.services import assistant

    monkeypatch.setattr(eli_scan, "ai_consent_granted", lambda u: True)
    monkeypatch.setattr(eli_scan, "usage_today", lambda u: (2, 10, False))
    db = _FakeDB()
    monkeypatch.setattr(eli_routes, "get_supabase", lambda: db)
    monkeypatch.setattr("app.core.database.get_user_local_date", lambda u: ("2026-10-19", "America/New_York"))

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(eli_scan._context_service, "fetch", _none)
    monkeypatch.setattr(eli_scan, "summarize", _none)

    async def _run(user_id, text, **kw):
        run_seen.update(kw, text=text)
        return "Looks like good depth on that squat.", []

    monkeypatch.setattr(assistant, "run", _run)
    return db


def test_photo_with_no_words_reaches_the_model_and_counts_once(monkeypatch):
    seen = {}
    db = _chat_env(monkeypatch, seen)
    monkeypatch.setattr(eli_media, "_download", lambda p: b"\xff\xd8jpeg")
    r = _client(user=U).post("/api/eli/chat", json={"surface": "today", "attachments": [att()]})
    assert r.status_code == 200, r.text
    assert seen["media"] == [(b"\xff\xd8jpeg", "image/jpeg")]
    assert seen["text"] == "(They sent a photo.)"
    assert r.json()["usage"]["used"] == 3
    users = [row for (t, row) in db.inserts if t == "eli_messages" and row.get("role") == "user"]
    assert len(users) == 1 and users[0]["attachments"] == [{"kind": "image", "path": f"{U}/2026-10-19/a.jpg", "mime": "image/jpeg"}]


def test_voice_note_is_transcribed_and_answered_as_words(monkeypatch):
    seen = {}
    _chat_env(monkeypatch, seen)
    monkeypatch.setattr(eli_media, "_download", lambda p: b"m4a")

    async def _hear(m):
        return "how much protein did I have today"

    monkeypatch.setattr(eli_media, "transcribe", _hear)
    r = _client(user=U).post("/api/eli/chat", json={
        "surface": "today", "attachments": [att(kind="audio", path=f"{U}/v.m4a", mime="audio/mp4", seconds=4)]})
    assert r.status_code == 200, r.text
    assert seen["text"] == "how much protein did I have today"
    assert seen["media"] is None          # audio goes as its transcript, not as bytes
    assert r.json()["heard"] == "how much protein did I have today"


def test_someone_elses_file_is_400(monkeypatch):
    _chat_env(monkeypatch, {})
    r = _client(user=U).post("/api/eli/chat", json={"surface": "today", "attachments": [att(path=f"{OTHER}/x.jpg")]})
    assert r.status_code == 400


def test_nothing_at_all_is_422(monkeypatch):
    _chat_env(monkeypatch, {})
    r = _client(user=U).post("/api/eli/chat", json={"surface": "today", "text": "  "})
    assert r.status_code == 422


def test_total_size_is_capped(monkeypatch):
    monkeypatch.setattr(eli_media, "_download", lambda p: b"x" * (7 * 1024 * 1024))
    with pytest.raises(eli_media.MediaError):
        asyncio.run(eli_media.load(U, [att(), att(), att()]))
