"""Phase 3: Open Beauty Facts client + route, Gemini ingredient extraction + route."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.services import obf_client, pc_extract

KEY = "test-service-key"
H = {"x-service-key": KEY}

# Shape of a real OBF v2 response (CeraVe Hydrating Cleanser, 2026-10-04),
# trimmed to the requested fields.
CERAVE = {
    "status": 1,
    "product": {
        "code": "3337875597180",
        "product_name": "Hydrating Cleanser",
        "brands": "CeraVe, L'Oréal",
        "categories_tags": ["nl:Beauty", "nl:Dermacare"],
        "ingredients_text": "aqua/water, glycerin, cetearyl alcohol, peg-40 stearate, stearyl alcohol, "
                            "potassium phosphate, ceramide np, ceramide ap, ceramide eop, phenoxyethanol",
    },
}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)


def _mock_obf(status=200, body=None, exc=None):
    def handler(request: httpx.Request):
        assert "contact@example.com" in request.headers["user-agent"]
        if exc:
            raise exc
        return httpx.Response(status, json=body or {})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ── obf_client ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tags,name,expected", [
    (["en:shampoos"], None, "hair_rinse_off"),
    (["en:Sunscreen"], None, "sunscreen"),
    (["en:lip-balms"], None, "lip"),
    (["en:toothpastes"], None, "oral_paste"),
    (["en:mouthwashes"], None, "oral_rinse"),
    (["en:face-creams"], None, "face_leave_on"),
    (["nl:Beauty"], "Hydrating Cleanser", "face_rinse_off"),
    ([], "Gentle Body Cleanser", "body_rinse_off"),
    (["en:open-beauty-facts"], "Triple action mint toothpaste", "oral_paste"),
    ([], None, "other"),
])
def test_map_category(tags, name, expected):
    assert obf_client.map_category(tags, name) == expected


async def test_lookup_maps_fields():
    p = await obf_client.lookup("3337875597180", client=_mock_obf(body=CERAVE))
    assert p["name"] == "Hydrating Cleanser"
    assert p["brand"] == "CeraVe"  # owner first of a comma-separated list
    assert p["category"] == "face_rinse_off"
    assert p["ingredients_text"].startswith("aqua/water")


async def test_lookup_miss_is_none():
    assert await obf_client.lookup("1", client=_mock_obf(body={"status": 0})) is None
    assert await obf_client.lookup("1", client=_mock_obf(status=404)) is None


async def test_outage_is_distinct_from_miss():
    with pytest.raises(obf_client.ObfUnavailable):
        await obf_client.lookup("1", client=_mock_obf(status=503))
    with pytest.raises(obf_client.ObfUnavailable):
        await obf_client.lookup("1", client=_mock_obf(exc=httpx.ConnectTimeout("t")))


# ── /obf route ──────────────────────────────────────────────────────────────

@pytest.fixture
def db(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr("app.core.database.get_supabase", lambda: mock)
    return mock


async def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_obf_route_hit_writes_back(monkeypatch, db):
    async def fake(barcode, client=None):
        return {"barcode": barcode, "name": "Hydrating Cleanser", "brand": "CeraVe",
                "category": "face_rinse_off", "ingredients_text": CERAVE["product"]["ingredients_text"]}
    monkeypatch.setattr(obf_client, "lookup", fake)
    async with await _client() as c:
        r = await c.get("/api/personal-care/obf/3337875597180", headers=H)
    body = r.json()
    assert r.status_code == 200 and body["has_ingredients"] is True
    assert body["attribution"] == "Open Beauty Facts"
    assert body["product"]["ingredients"][:2] == ["aqua/water", "glycerin"]
    name, args = db.rpc.call_args.args
    assert name == "upsert_pc_product" and args["p_source"] == "obf" and args["p_barcode"] == "3337875597180"


async def test_obf_route_junk_ingredients_count_as_missing(monkeypatch, db):
    async def fake(barcode, client=None):
        return {"barcode": barcode, "name": "Colgate", "brand": "Colgate",
                "category": "oral_paste", "ingredients_text": "Toothpaste"}
    monkeypatch.setattr(obf_client, "lookup", fake)
    async with await _client() as c:
        body = (await c.get("/api/personal-care/obf/6281001112013", headers=H)).json()
    assert body == {"found": True, "has_ingredients": False, "attribution": "Open Beauty Facts",
                    "product": {"barcode": "6281001112013", "name": "Colgate", "brand": "Colgate",
                                "category": "oral_paste"}}
    db.rpc.assert_not_called()


async def test_obf_route_write_failure_does_not_fail_scan(monkeypatch, db):
    async def fake(barcode, client=None):
        return {"barcode": barcode, "name": "x", "brand": None, "category": "other",
                "ingredients_text": "Water, Glycerin, Niacinamide"}
    monkeypatch.setattr(obf_client, "lookup", fake)
    db.rpc.side_effect = RuntimeError("db down")
    async with await _client() as c:
        r = await c.get("/api/personal-care/obf/12345678", headers=H)
    assert r.status_code == 200 and r.json()["has_ingredients"] is True


async def test_obf_route_validation_auth_and_outage(monkeypatch, db):
    async def down(barcode, client=None):
        raise obf_client.ObfUnavailable("503")
    monkeypatch.setattr(obf_client, "lookup", down)
    async with await _client() as c:
        assert (await c.get("/api/personal-care/obf/abc", headers=H)).status_code == 422
        assert (await c.get("/api/personal-care/obf/12345678")).status_code == 401
        assert (await c.get("/api/personal-care/obf/12345678", headers=H)).status_code == 503


# ── pc_extract ──────────────────────────────────────────────────────────────

def test_clean_coerces_contract():
    out = pc_extract._clean({
        "domain": "cosmetic", "panel": "ingredients", "category": "serum",
        "ingredients_raw": "  ", "barcode_digits": "0 12345-67890 5", "legible": None,
        "verdict": "great", "score": 9,
    })
    assert out["domain"] == "other"           # not in the enum
    assert out["category"] == "other"
    assert out["panel"] == "none"             # claimed a panel but sent no list
    assert out["barcode_digits"] == "012345678905"
    assert out["legible"] is True             # only an explicit false means illegible
    assert "verdict" not in out and "score" not in out


def _fake_gemini(monkeypatch, *responses):
    calls = iter(responses)

    async def generate_content(**_):
        r = next(calls)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(text=r)

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    monkeypatch.setattr(pc_extract, "get_client", lambda: client)
    monkeypatch.setattr(pc_extract.asyncio, "sleep", AsyncMock())


async def test_extract_retries_throttling_then_succeeds(monkeypatch):
    _fake_gemini(monkeypatch, RuntimeError("429 RESOURCE_EXHAUSTED"),
                 '{"domain":"personal_care","panel":"front","product_name":"Cleanser","brand":"CeraVe"}')
    out = await pc_extract.extract(b"img", "image/jpeg")
    assert out["panel"] == "front" and out["brand"] == "CeraVe"


async def test_extract_busy_after_three_throttles(monkeypatch):
    e = RuntimeError("429 RESOURCE_EXHAUSTED")
    _fake_gemini(monkeypatch, e, e, e)
    with pytest.raises(pc_extract.ExtractBusy):
        await pc_extract.extract(b"img", "image/jpeg")


# ── /extract route ──────────────────────────────────────────────────────────

def _stub_extract(monkeypatch, result):
    async def fake(image_bytes, mime):
        return pc_extract._clean(result)
    monkeypatch.setattr(pc_extract, "extract", fake)


async def _post(barcode=None):
    files = {"image": ("p.jpg", b"jpegbytes", "image/jpeg")}
    data = {"barcode": barcode} if barcode else {}
    async with await _client() as c:
        return await c.post("/api/personal-care/extract", files=files, data=data, headers=H)


async def test_extract_panel_saves_when_barcode_known_and_legible(monkeypatch, db):
    _stub_extract(monkeypatch, {"domain": "personal_care", "panel": "ingredients", "category": "face_leave_on",
                                "product_name": "Serum", "brand": "X", "legible": True,
                                "ingredients_raw": "Water, Niacinamide 10%, Zinc PCA, Phenoxyethanol"})
    body = (await _post(barcode="0123456789012")).json()
    assert body["status"] == "ok" and body["saved"] is True
    assert body["ingredients"] == ["Water", "Niacinamide 10%", "Zinc PCA", "Phenoxyethanol"]
    assert db.rpc.call_args.args[1]["p_source"] == "gemini"


async def test_extract_partial_read_is_not_cached(monkeypatch, db):
    _stub_extract(monkeypatch, {"domain": "personal_care", "panel": "ingredients", "legible": False,
                                "ingredients_raw": "Water, Glycerin, Niacinamide"})
    body = (await _post(barcode="0123456789012")).json()
    assert body["saved"] is False and body["ingredients"]
    db.rpc.assert_not_called()


async def test_extract_food_photo_reports_domain_only(monkeypatch, db):
    _stub_extract(monkeypatch, {"domain": "food", "panel": "ingredients", "ingredients_raw": "Sugar, Salt, Oats"})
    body = (await _post()).json()
    assert body["domain"] == "food" and body["ingredients"] == [] and body["saved"] is False


async def test_extract_front_of_pack_looks_up_by_name(monkeypatch, db):
    _stub_extract(monkeypatch, {"domain": "personal_care", "panel": "front",
                                "product_name": "Hydrating Cleanser", "brand": "CeraVe"})
    db.rpc.return_value.execute.return_value.data = [{"barcode": "3337875597180", "similarity": 0.8}]
    body = (await _post()).json()
    assert body["match"]["barcode"] == "3337875597180"
    assert db.rpc.call_args.args == ("find_pc_product_by_name", {"p_name": "Hydrating Cleanser", "p_brand": "CeraVe"})


async def test_extract_busy_and_unreadable(monkeypatch, db):
    async def busy(*_):
        raise pc_extract.ExtractBusy("429")
    monkeypatch.setattr(pc_extract, "extract", busy)
    assert (await _post()).json() == {"status": "error", "reason": "busy"}

    async def bad(*_):
        raise pc_extract.ExtractFailed("junk")
    monkeypatch.setattr(pc_extract, "extract", bad)
    assert (await _post()).json() == {"status": "error", "reason": "unreadable"}
