"""/api/media/extract-workout: one Gemini call per screenshot, converted and
checked here, never written anywhere.

The model is mocked with recorded responses in tests/fixtures/workout/.
"""
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import media_routes
from app.core import auth
from app.core.config import settings
from app.main import app
from app.services import workout_extract as wx

FIX = Path(__file__).parent / "fixtures" / "workout"
TODAY = date(2026, 11, 27)
ME = "11111111-1111-4111-8111-111111111111"
BEARER = {"Authorization": "Bearer good"}


def fixture(name: str) -> dict:
    return json.loads((FIX / name).read_text())


@pytest.fixture
def gemini(monkeypatch):
    state = {"payload": {}, "calls": [], "error": None}

    async def generate_content(**kw):
        state["calls"].append(kw)
        if state["error"]:
            raise state["error"]
        return SimpleNamespace(text=json.dumps(state["payload"]))

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    monkeypatch.setattr(media_routes, "get_client", lambda: client)
    monkeypatch.setattr(auth, "_user_from_bearer", lambda t: ME if t == "good" else None)
    return state


async def _post(headers=BEARER, data=None, files="default"):
    files = {"image": ("w.png", b"\x89PNG", "image/png")} if files == "default" else files
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.post("/api/media/extract-workout", headers=headers,
                            data={"local_date": "2026-11-27", **(data or {})}, files=files)


# ── validate: pure, no model ─────────────────────────────────────────────────

def test_strava_run_is_read_in_si_units():
    out = wx.validate(fixture("strava_run.json"), TODAY)
    w, c = out["workout"], out["confidence"]
    assert out["status"] == "ok"
    assert w["sport"] == "Running" and w["sport_label"] == "Morning Run"
    assert w["start_local"] == "2026-11-27T07:02"
    assert w["duration_s"] == 1560 and w["distance_m"] == 5000.0 and w["pace_s_per_km"] == 312
    assert (w["avg_hr"], w["max_hr"], w["calories"], w["elevation_gain_m"]) == (152, 171, 389, 42.0)
    assert w["source_app"] == "Strava"
    assert c["distance_m"] == 0.97 and all(0 <= v <= 1 for v in c.values())
    assert out["dropped"] == [] and out["derived"] == []


def test_imperial_ride_is_converted_and_yesterday_resolves():
    out = wx.validate(fixture("apple_ride_imperial.json"), TODAY)
    w = out["workout"]
    assert w["sport"] == "Cycling" and w["source_app"] == "Apple Fitness"
    assert w["start_local"] == "2026-11-26T17:30"
    assert w["duration_s"] == 3753
    assert w["distance_m"] == pytest.approx(29612.0, abs=1)
    assert w["pace_s_per_km"] == round(3600 / (17.6 * 1.609344))  # from speed, not invented
    assert w["calories"] == 1045 and w["elevation_gain_m"] == pytest.approx(249.9, abs=0.1)
    assert out["workout_confidence"] == 0.92  # percent normalised


def test_impossible_values_are_dropped_not_clamped():
    out = wx.validate(fixture("treadmill_misread.json"), TODAY)
    w, c = out["workout"], out["confidence"]
    assert w["avg_hr"] is None and c["avg_hr"] == 0 and "avg_hr" in out["dropped"]
    assert w["max_hr"] == 120  # alone it is plausible
    assert w["start_local"] is None  # a future date is a misread
    assert w["source_app"] is None
    # 4.8 km in 30:00 is 6:15 /km, not the 9:30 read: the trio is flagged, not guessed.
    assert max(c["distance_m"], c["duration_s"], c["pace_s_per_km"]) <= 0.4


def test_non_workout_is_refused():
    out = wx.validate(fixture("food_log.json"), TODAY)
    assert out == {"status": "error", "reason": "not_workout", "saw": "a calorie and macro log"}
    assert wx.validate({"is_workout": True, "workout_confidence": 0.3}, TODAY)["reason"] == "not_workout"


def test_a_workout_with_no_stats_is_refused():
    out = wx.validate({"is_workout": True, "workout_confidence": 0.9, "sport": {"text": "Yoga"}}, TODAY)
    assert out["status"] == "error" and out["reason"] == "no_fields"


def test_pace_is_derived_only_when_missing_and_said_so():
    out = wx.validate({"is_workout": True, "workout_confidence": 0.9,
                       "duration": {"text": "50 min", "confidence": 0.9},
                       "distance": {"value": 10, "unit": "km", "confidence": 0.8}}, TODAY)
    assert out["workout"]["pace_s_per_km"] == 300 and out["derived"] == ["pace_s_per_km"]
    assert out["confidence"]["pace_s_per_km"] < 0.8


@pytest.mark.parametrize("text,secs", [("45:12", 2712), ("1:02:33", 3753), ("1h 2m", 3720),
                                       ("45 min", 2700), ("2 hr 5 min 30 sec", 7530), ("", None), ("12:75", None)])
def test_parse_clock(text, secs):
    assert wx.parse_clock(text) == secs


def test_parse_pace_per_mile():
    assert wx.parse_pace("8:22 /mi") == round(502 / 1.609344)
    assert wx.parse_pace("5:12 /km") == 312


# ── the route ────────────────────────────────────────────────────────────────

async def test_route_returns_the_validated_read(gemini):
    gemini["payload"] = fixture("strava_run.json")
    r = await _post()
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ok"
    assert body["workout"]["distance_m"] == 5000.0 and body["model"] == media_routes.FLASH
    assert len(gemini["calls"]) == 1
    assert "2026-11-27" in gemini["calls"][0]["contents"][0]  # today goes in the prompt


async def test_route_refuses_a_non_workout(gemini):
    gemini["payload"] = fixture("food_log.json")
    assert (await _post()).json()["reason"] == "not_workout"


async def test_route_needs_a_member_or_service(gemini):
    assert (await _post(headers={})).status_code == 401
    assert (await _post(headers={"Authorization": "Bearer expired"})).status_code == 401
    assert gemini["calls"] == []


async def test_route_refuses_naming_someone_else(gemini):
    assert (await _post(data={"user_id": "someone-else"})).status_code == 403


async def test_route_needs_an_image(gemini):
    assert (await _post(files=None)).status_code == 400


async def test_route_refuses_non_image_types(gemini):
    r = await _post(files={"image": ("v.mp4", b"x", "video/mp4")})
    assert r.json() == {"status": "error", "reason": "not_image"} and gemini["calls"] == []


async def test_route_only_fetches_our_own_storage(gemini, monkeypatch):
    monkeypatch.setattr(settings, "SUPABASE_URL", "https://proj.supabase.co")
    r = await _post(files=None, data={"image_url": "http://169.254.169.254/latest/meta-data"})
    assert r.status_code == 400 and gemini["calls"] == []


async def test_route_reads_a_storage_url(gemini, monkeypatch):
    monkeypatch.setattr(settings, "SUPABASE_URL", "https://proj.supabase.co")
    seen = {}

    async def fake_fetch(url, authorization):
        seen["url"], seen["auth"] = url, authorization
        return b"\x89PNG", "image/png"
    monkeypatch.setattr(media_routes, "_fetch_storage_image", fake_fetch)
    gemini["payload"] = fixture("strava_run.json")
    url = "https://proj.supabase.co/storage/v1/object/authenticated/shares/me/w.png"
    r = await _post(files=None, data={"image_url": url})
    assert r.json()["status"] == "ok" and seen == {"url": url, "auth": "Bearer good"}
    assert media_routes._storage_url_allowed(url)
    assert not media_routes._storage_url_allowed("https://proj.supabase.co.evil.io/storage/v1/object/x")


async def test_route_reports_busy_when_throttled(gemini, monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(media_routes.asyncio, "sleep", no_sleep)
    gemini["error"] = RuntimeError("429 RESOURCE_EXHAUSTED")
    assert (await _post()).json() == {"status": "error", "reason": "busy"}
    assert len(gemini["calls"]) == 3
