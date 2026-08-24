import pytest
from httpx import AsyncClient, ASGITransport
from unittest.mock import patch
from app.main import app
from app.api.scan_routes import _rate_counts


@pytest.mark.asyncio
async def test_scan_event_accepted():
    with patch("app.services.bq_client.insert_scan_event", return_value=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/api/scan/event", json={
                "user_id": "user-123",
                "scan_method": "barcode",
                "scan_purpose": "log",
                "session_scan_index": 1,
                "tracking_consented": True,
                "barcode": "0123456789012",
                "food_name": "Greek Yogurt",
                "brand_name": "Chobani",
                "result_source": "fatsecret",
                "verdict": "GO",
                "personalized_score": 0.82,
                "action_taken": "logged",
                "app_version": "2.1.0",
            })
    assert resp.status_code == 202
    assert resp.json()["accepted"] is True


@pytest.mark.asyncio
async def test_scan_event_consent_false_strips_personal_fields():
    captured = {}

    def fake_insert(**kwargs):
        captured.update(kwargs)
        return True

    with patch("app.services.bq_client.insert_scan_event", side_effect=fake_insert):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post("/api/scan/event", json={
                "user_id": "user-456",
                "scan_method": "barcode",
                "scan_purpose": "shop",
                "session_scan_index": 3,
                "tracking_consented": False,
                "barcode": "0123456789012",
                "food_name": "Secret Food",
            })

    assert captured["barcode"] is None
    assert captured["food_name"] is None
    assert captured["tracking_consented"] is False


@pytest.mark.asyncio
async def test_scan_event_rate_limited():
    _rate_counts.clear()

    with patch("app.services.bq_client.insert_scan_event", return_value=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            payload = {
                "user_id": "spammer-789",
                "scan_method": "barcode",
                "scan_purpose": "log",
                "session_scan_index": 1,
            }
            for _ in range(60):
                r = await client.post("/api/scan/event", json=payload)
                assert r.status_code == 202
            # 61st should be rate-limited
            r = await client.post("/api/scan/event", json=payload)
            assert r.status_code == 429
