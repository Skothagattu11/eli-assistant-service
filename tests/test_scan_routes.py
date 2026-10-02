import pytest
from httpx import AsyncClient, ASGITransport
from unittest.mock import patch
from app.main import app
from app.api.scan_routes import _rate_counts
from app.services import bq_client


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


def _captured_row(**overrides):
    """The row that would actually reach BigQuery.

    WHY THE PATCH POINT MOVED

    This test used to patch `insert_scan_event` itself and assert on the kwargs
    it received — which is before any stripping happens, so it could only ever
    fail. The consent rule lives inside that function, where the row is built
    (`barcode if tracking_consented else None`), so the only place the rule is
    observable is the row handed to BigQuery. Patch the client, not the function
    under test.
    """
    rows = []

    class _Client:
        @staticmethod
        def insert_rows_json(_table, batch):
            rows.extend(batch)
            return []

    payload = dict(
        user_id="user-456", scan_method="barcode", scan_purpose="shop",
        session_scan_index=3, tracking_consented=False,
        barcode="0123456789012", food_name="Secret Food", brand_name="Secret Brand",
        verdict="GO", app_version="2.1.0",
    )
    payload.update(overrides)

    with patch("app.services.bq_client._get_client", return_value=_Client()):
        assert bq_client.insert_scan_event(**payload) is True
    return rows[0]


def test_consent_false_strips_every_personal_field():
    row = _captured_row(tracking_consented=False)
    assert row["barcode"] is None
    assert row["food_name"] is None
    assert row["brand_name"] is None
    assert row["tracking_consented"] is False


def test_consent_false_keeps_the_non_personal_analytics():
    """Stripping has to be surgical: withdrawing consent must not silently
    destroy the counts the feature is measured by."""
    row = _captured_row(tracking_consented=False)
    assert row["verdict"] == "GO"
    assert row["app_version"] == "2.1.0"
    assert row["scan_method"] == "barcode"
    assert row["session_scan_index"] == 3


def test_consent_true_records_the_personal_fields():
    row = _captured_row(tracking_consented=True)
    assert row["barcode"] == "0123456789012"
    assert row["food_name"] == "Secret Food"
    assert row["brand_name"] == "Secret Brand"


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
