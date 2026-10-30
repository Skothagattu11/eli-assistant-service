"""Ruleset distribution: 304 when current, snapshot when not, auth required."""
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.services import pc_ruleset

KEY = "test-service-key"
SNAPSHOT = json.loads((Path(__file__).parent / "fixtures" / "pc" / "ruleset_v1.json").read_text())


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)
    pc_ruleset.invalidate()
    yield
    pc_ruleset.invalidate()


def _db_returning(rows):
    db = MagicMock()
    (db.table.return_value.select.return_value.order.return_value
       .limit.return_value.execute.return_value.data) = rows
    return db


@pytest.fixture
def db(monkeypatch):
    mock = _db_returning([{"version": SNAPSHOT["version"], "checksum": SNAPSHOT["checksum"], "snapshot": SNAPSHOT}])
    monkeypatch.setattr("app.core.database.get_supabase", lambda: mock)
    return mock


async def _get(path, headers=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(path, headers={"x-service-key": KEY, **(headers or {})})


async def test_returns_snapshot_when_caller_has_nothing(db):
    r = await _get("/api/personal-care/ruleset")
    assert r.status_code == 200
    body = r.json()
    assert body["version"] == SNAPSHOT["version"]
    assert len(body["rules"]) == len(SNAPSHOT["rules"])
    assert r.headers["etag"] == f'"pc-v{SNAPSHOT["version"]}"'


async def test_304_when_caller_is_current(db):
    r = await _get(f"/api/personal-care/ruleset?have={SNAPSHOT['version']}")
    assert r.status_code == 304
    assert r.content == b""


async def test_304_on_matching_etag(db):
    r = await _get("/api/personal-care/ruleset", {"if-none-match": f'"pc-v{SNAPSHOT["version"]}"'})
    assert r.status_code == 304


async def test_stale_caller_gets_new_snapshot(db):
    r = await _get(f"/api/personal-care/ruleset?have={SNAPSHOT['version'] - 1}")
    assert r.status_code == 200


async def test_cache_spares_the_database(db):
    await _get("/api/personal-care/ruleset")
    await _get("/api/personal-care/ruleset?have=1")
    assert db.table.call_count == 1


async def test_503_when_nothing_published(monkeypatch):
    monkeypatch.setattr("app.core.database.get_supabase", lambda: _db_returning([]))
    r = await _get("/api/personal-care/ruleset")
    assert r.status_code == 503


async def test_503_not_500_when_db_fails(monkeypatch):
    def boom():
        raise RuntimeError("connection reset")
    monkeypatch.setattr("app.core.database.get_supabase", boom)
    r = await _get("/api/personal-care/ruleset")
    assert r.status_code == 503


async def test_requires_credentials(db):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/personal-care/ruleset")
    assert r.status_code == 401


async def test_publish_is_service_only_and_invalidates_cache(db):
    db.rpc.return_value.execute.return_value.data = [
        {"version": 2, "checksum": "md5:x", "rule_count": 113, "published": True}]
    await _get("/api/personal-care/ruleset")          # warm cache
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        denied = await c.post("/api/personal-care/ruleset/publish", json={})
        ok = await c.post("/api/personal-care/ruleset/publish", json={"notes": "t"},
                          headers={"x-service-key": KEY})
    assert denied.status_code == 401
    assert ok.status_code == 200 and ok.json()["version"] == 2
    db.rpc.assert_called_once_with("publish_pc_ruleset", {"p_notes": "t"})
    await _get("/api/personal-care/ruleset")          # cache was dropped → re-read
    assert db.table.call_count == 2


async def test_snapshot_is_gzipped_for_a_client_that_takes_it(db):
    """With the CosIng dictionary the snapshot is megabytes; phones get it compressed."""
    r = await _get("/api/personal-care/ruleset", {"accept-encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["content-encoding"] == "gzip" and r.headers["vary"] == "Accept-Encoding"
    assert r.json()["version"] == SNAPSHOT["version"]  # httpx decodes it


async def test_snapshot_is_plain_for_a_client_that_does_not(db):
    r = await _get("/api/personal-care/ruleset", {"accept-encoding": "identity"})
    assert r.status_code == 200 and "content-encoding" not in r.headers
    assert r.json()["version"] == SNAPSHOT["version"]
