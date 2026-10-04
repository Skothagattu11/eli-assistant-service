"""/api/media/extract-label: one Gemini call per photo, food or cosmetic.

A cosmetic read returns a personal_care block, is cached in pc_products when
complete and barcoded, and is never treated as food.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import media_routes
from app.main import app


def _gemini(monkeypatch, payload: dict):
    calls = []

    async def generate_content(**kw):
        calls.append(kw)
        return SimpleNamespace(text=json.dumps(payload))

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    monkeypatch.setattr(media_routes, "get_client", lambda: client)
    return calls


@pytest.fixture
def db(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr("app.core.database.get_supabase", lambda: mock)
    return mock


async def _post():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.post("/api/media/extract-label", data={"user_id": "u"},
                            files={"image": ("l.jpg", b"jpeg", "image/jpeg")})


async def test_cosmetic_label_is_cached_as_personal_care_in_one_call(monkeypatch, db):
    calls = _gemini(monkeypatch, {
        "domain": "personal_care", "product_name": "Hand & Body Lotion", "brand": "Olive",
        "barcode_digits": "638827779474", "pc_category": "body_leave_on", "ingredients_legible": True,
        "ingredients_text": "Water, Glycerin, Olea Europaea Fruit Oil, Cetearyl Alcohol, Phenoxyethanol",
        "calories": None,
    })
    body = (await _post()).json()
    assert len(calls) == 1
    assert body["domain"] == "personal_care"
    pc = body["personal_care"]
    assert pc["panel"] == "ingredients" and pc["category"] == "body_leave_on" and pc["saved"] is True
    assert pc["ingredients"][:2] == ["Water", "Glycerin"]
    name, args = db.rpc.call_args.args
    assert name == "upsert_pc_product" and args["p_source"] == "gemini"
    # The domain-only keys never leak into the food facts.
    assert "pc_category" not in body["facts"] and "ingredients_legible" not in body["facts"]


async def test_cosmetic_front_of_pack_looks_up_by_name(monkeypatch, db):
    _gemini(monkeypatch, {"domain": "personal_care", "product_name": "Hydrating Cleanser", "brand": "CeraVe",
                          "ingredients_text": None})
    db.rpc.return_value.execute.return_value.data = [{"barcode": "3337875597180"}]
    pc = (await _post()).json()["personal_care"]
    assert pc["panel"] == "front" and pc["match"]["barcode"] == "3337875597180"
    assert db.rpc.call_args.args[0] == "find_pc_product_by_name"


async def test_partial_cosmetic_read_is_not_cached(monkeypatch, db):
    _gemini(monkeypatch, {"domain": "personal_care", "barcode_digits": "638827779474",
                          "ingredients_legible": False, "ingredients_text": "Water, Glycerin, Olea Europaea Fruit Oil"})
    pc = (await _post()).json()["personal_care"]
    assert pc["saved"] is False and pc["ingredients"]
    db.rpc.assert_not_called()


async def test_food_label_is_unchanged(monkeypatch, db):
    _gemini(monkeypatch, {"domain": "food", "product_name": "Granola Bar", "calories": 190,
                          "ingredients_text": "Oats, Honey, Peanuts"})
    body = (await _post()).json()
    assert body["domain"] == "food" and "personal_care" not in body
    assert body["facts"]["calories"] == 190
    db.rpc.assert_not_called()


async def test_scanned_barcode_is_used_when_photo_shows_none(monkeypatch, db):
    _gemini(monkeypatch, {"domain": "personal_care", "ingredients_legible": True, "barcode_digits": None,
                          "ingredients_text": "Water, Glycerin, Niacinamide, Phenoxyethanol"})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/media/extract-label", data={"user_id": "u", "barcode": "0123456789012"},
                         files={"image": ("l.jpg", b"jpeg", "image/jpeg")})
    assert r.json()["personal_care"]["saved"] is True
    assert db.rpc.call_args.args[1]["p_barcode"] == "0123456789012"
