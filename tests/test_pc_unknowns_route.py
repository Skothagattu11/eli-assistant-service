import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import personal_care_routes as routes
from app.core.config import settings
from app.main import app
from app.services import pc_rule_pipeline, pc_ruleset

KEY = "test-service-key"
SNAPSHOT = json.loads((Path(__file__).parent / "fixtures" / "pc" / "ruleset_v1.json").read_text())


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)
    monkeypatch.setattr(pc_ruleset, "latest", lambda: SNAPSHOT)
    routes._index_cache = None
    db = MagicMock()
    db.rpc.return_value.execute.return_value.data = 1
    monkeypatch.setattr("app.core.database.get_supabase", lambda: db)
    return db


async def _post(body, headers=None):
    hdrs = {"x-service-key": KEY} if headers is None else headers
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.post("/api/personal-care/unknowns", json=body, headers=hdrs)


async def test_records_only_names_the_server_cannot_rate(env):
    r = await _post({"user_id": "u-1", "items": [
        {"normalized": "bakuchiol", "position": 4, "product_name": "Serum", "brand": "X", "category": "face_leave_on"},
        {"normalized": "glycerin", "position": 2},          # known in the current ruleset
        {"normalized": "hexylparaben", "position": 9},       # known FAMILY → rated, skip
    ]})
    assert r.status_code == 202
    name, args = env.rpc.call_args.args
    assert name == "report_pc_unknowns"
    assert [i["normalized"] for i in args["p_items"]] == ["bakuchiol"]
    assert args["p_items"][0]["product_name"] == "Serum"
    assert "u-1" not in args["p_user_hash"] and len(args["p_user_hash"]) == 64


async def test_no_consent_drops_product_identity(env):
    await _post({"user_id": "u-1", "tracking_consented": False,
                 "items": [{"normalized": "bakuchiol", "product_name": "Serum", "brand": "X"}]})
    item = env.rpc.call_args.args[1]["p_items"][0]
    assert "product_name" not in item and "brand" not in item


async def test_db_failure_never_fails_the_scan(env):
    env.rpc.side_effect = RuntimeError("db down")
    r = await _post({"user_id": "u-1", "items": [{"normalized": "bakuchiol"}]})
    assert r.status_code == 202 and r.json()["recorded"] == 0


async def test_auth_and_validation(env):
    assert (await _post({"items": []}, headers={})).status_code == 401
    assert (await _post({"items": [{"normalized": "x"}]})).status_code == 422  # service call without user_id
    assert (await _post({"user_id": "u", "items": [{"normalized": "x" * 81}]})).status_code == 422


async def test_pipeline_trigger_is_service_only(monkeypatch):
    async def fake():
        return {"candidates": 0}
    monkeypatch.setattr(pc_rule_pipeline, "run_once", fake)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.post("/api/personal-care/pipeline/run")).status_code == 401
        r = await c.post("/api/personal-care/pipeline/run", headers={"x-service-key": KEY})
    assert r.json() == {"candidates": 0}
