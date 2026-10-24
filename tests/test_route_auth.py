"""Who may call the meal, media, glucose, scan and food-log routes.

These took a `user_id` from the body and acted on it. A plain curl on
2026-10-24 ran /api/meal/analyze for a member with no credentials at all. Now:

  - a member's token decides whose data it is, and a body naming anyone else
    is refused (403) rather than quietly overridden;
  - a token that is sent but invalid is refused (401), never a fallback;
  - photo-meal, voice-meal, scan-ingredients, analyze, confirm,
    ingredient-concerns, today and food-log (when it writes) require a token
    or service key;
  - extract-label, estimate-item, glucose-estimate and scan/event still accept
    no credentials — shipped app builds send none — logged, until
    REQUIRE_MEMBER_AUTH=1 (app/core/auth.py).
"""
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import january_routes, meal_routes, media_routes, product_routes, scan_routes
from app.core import auth
from app.core.config import settings
from app.services import ai_consent

KEY = "svc-key-for-tests"
ME, THEM = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
JPEG = ("x.jpg", b"\xff\xd8\xff", "image/jpeg")


class Reached(Exception):
    """Raised by the consent check: auth let the request through to the route."""


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "PERSONALIZATION_SERVICE_KEY", KEY)
    monkeypatch.setattr(auth, "_user_from_bearer", lambda t: ME if t == "good" else None)
    monkeypatch.delenv("REQUIRE_MEMBER_AUTH", raising=False)
    seen = []

    def reached(user_id):
        seen.append(user_id)
        raise HTTPException(status_code=418, detail="reached")
    monkeypatch.setattr(ai_consent, "refuse_if_declined", reached)

    app = FastAPI()
    for r in (meal_routes.router, media_routes.router, january_routes.router,
              scan_routes.router, product_routes.router):
        app.include_router(r)
    c = TestClient(app)
    c.seen = seen
    return c


BEARER = {"Authorization": "Bearer good"}
BAD = {"Authorization": "Bearer expired"}
SERVICE = {"x-service-key": KEY}


# ── required ────────────────────────────────────────────────────────────────

REQUIRED = [
    ("post", "/api/meal/analyze", {"json": {"user_id": ME, "text": "2 eggs"}}),
    ("post", "/api/media/photo-meal", {"data": {"user_id": ME}, "files": {"image": JPEG}}),
    ("post", "/api/media/voice-meal", {"data": {"user_id": ME}, "files": {"audio": ("a.m4a", b"x", "audio/m4a")}}),
    ("post", "/api/media/scan-ingredients", {"data": {"user_id": ME}, "files": {"image": JPEG}}),
]


@pytest.mark.parametrize("verb,path,kw", REQUIRED)
def test_no_credentials_is_401(client, verb, path, kw):
    assert getattr(client, verb)(path, **kw).status_code == 401
    assert client.seen == []


@pytest.mark.parametrize("verb,path,kw", REQUIRED)
def test_an_invalid_token_is_401_not_a_fallback(client, verb, path, kw):
    assert getattr(client, verb)(path, headers=BAD, **kw).status_code == 401


@pytest.mark.parametrize("verb,path,kw", REQUIRED)
def test_a_member_reaches_the_route_as_themselves(client, verb, path, kw):
    assert getattr(client, verb)(path, headers=BEARER, **kw).status_code == 418
    assert client.seen == [ME]


@pytest.mark.parametrize("verb,path,kw", REQUIRED)
def test_naming_someone_else_is_403(client, verb, path, kw):
    kw = {k: ({**v, "user_id": THEM} if isinstance(v, dict) and "user_id" in v else v)
          for k, v in kw.items()}
    assert getattr(client, verb)(path, headers=BEARER, **kw).status_code == 403
    assert client.seen == []


def test_a_service_may_name_the_member(client):
    r = client.post("/api/meal/analyze", headers=SERVICE, json={"user_id": THEM, "text": "2 eggs"})
    assert r.status_code == 418 and client.seen == [THEM]


def test_ingredient_concerns_needs_sign_in(client):
    r = client.post("/api/meal/ingredient-concerns", json={"ingredients": ["sugar"]})
    assert r.status_code == 401


def test_confirm_needs_sign_in(client):
    body = {"user_id": ME, "action": "discard", "meal": {}, "meal_type": "lunch"}
    assert client.post("/api/meal/confirm", json=body).status_code == 401
    assert client.post("/api/meal/confirm", headers=BEARER,
                       json={**body, "user_id": THEM}).status_code == 403
    assert client.post("/api/meal/confirm", headers=BEARER, json=body).status_code == 200


def test_today_is_your_own_only(client):
    assert client.get(f"/api/meal/today/{ME}").status_code == 401
    assert client.get(f"/api/meal/today/{THEM}", headers=BEARER).status_code == 403


def test_food_log_writes_only_with_credentials(client):
    item = {"product_name": "Oat bar", "serving_g": 40, "nutrients": {"calories": 400}}
    assert client.post("/api/food-log", json=item).status_code == 200        # demo: no write
    assert client.post("/api/food-log", json={**item, "user_id": ME}).status_code == 401
    assert client.post("/api/food-log", headers=BEARER,
                       json={**item, "user_id": THEM}).status_code == 403


# ── legacy: shipped builds send no token ────────────────────────────────────

LEGACY = [
    ("post", "/api/media/extract-label", {"data": {"user_id": ME}, "files": {"image": JPEG}}),
    ("post", "/api/media/estimate-item", {"data": {"user_id": ME}, "files": {"image": JPEG}}),
]


@pytest.mark.parametrize("verb,path,kw", LEGACY)
def test_legacy_without_credentials_still_works_and_is_logged(client, monkeypatch, verb, path, kw):
    logged = []
    monkeypatch.setattr(auth.logger, "warning", lambda event, **k: logged.append((event, k)))
    assert getattr(client, verb)(path, **kw).status_code == 418
    assert client.seen == [ME]
    assert ("auth.legacy_unauthenticated", {"route": path}) in logged


@pytest.mark.parametrize("verb,path,kw", LEGACY)
def test_legacy_still_refuses_a_bad_token_and_someone_else(client, verb, path, kw):
    assert getattr(client, verb)(path, headers=BAD, **kw).status_code == 401
    kw = {**kw, "data": {"user_id": THEM}}
    assert getattr(client, verb)(path, headers=BEARER, **kw).status_code == 403


@pytest.mark.parametrize("verb,path,kw", LEGACY)
def test_the_switch_closes_legacy(client, monkeypatch, verb, path, kw):
    monkeypatch.setenv("REQUIRE_MEMBER_AUTH", "1")
    assert getattr(client, verb)(path, **kw).status_code == 401
    assert getattr(client, verb)(path, headers=BEARER, **kw).status_code == 418


def test_glucose_and_scan_events_take_the_token_when_sent(client, monkeypatch):
    seen = []

    async def predict(user_id, foods, override):
        seen.append(user_id)
        return {"status": "ok"}
    monkeypatch.setattr(january_routes, "_predict", predict)
    foods = {"foods": [{"food_id": "f", "serving_id": "s", "quantity": 1}]}
    assert client.post("/api/meal/glucose-estimate", json={"user_id": ME, **foods}).status_code == 200
    assert client.post("/api/meal/glucose-estimate", headers=BEARER,
                       json={"user_id": THEM, **foods}).status_code == 403
    assert seen == [ME]

    monkeypatch.setenv("REQUIRE_MEMBER_AUTH", "1")
    assert client.post("/api/meal/glucose-estimate", json={"user_id": ME, **foods}).status_code == 401
    assert client.post("/api/scan/event", json={"user_id": ME, "scan_method": "barcode"}).status_code == 401


# ── the helpers ─────────────────────────────────────────────────────────────

def test_subject_for():
    assert auth.subject_for(ME, ME) == ME
    assert auth.subject_for(ME, None) == ME
    assert auth.subject_for(None, THEM) == THEM          # service
    assert auth.subject_for(auth.LEGACY, THEM) == THEM   # legacy call
    with pytest.raises(HTTPException) as e:
        auth.subject_for(ME, THEM)
    assert e.value.status_code == 403
