"""BigQuery streaming-insert client for scan event analytics.

Uses the Cloud Run service account automatically — no credentials file.
insert_scan_event() is fire-and-forget: it logs errors but never raises,
so a BigQuery outage cannot surface to the mobile client.
"""
from __future__ import annotations

import datetime
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_client = None  # lazy — avoids import cost on cold start when BQ not used yet


def _get_client():
    global _client
    if _client is None:
        from google.cloud import bigquery  # deferred import
        _client = bigquery.Client()
    return _client


def insert_scan_event(
    *,
    user_id: str,
    scan_method: str,
    scan_purpose: str,
    session_scan_index: int,
    tracking_consented: bool,
    barcode: str | None = None,
    food_name: str | None = None,
    brand_name: str | None = None,
    result_source: str | None = None,
    verdict: str | None = None,
    personalized_score: float | None = None,
    action_taken: str | None = None,
    app_version: str | None = None,
    domain: str = "food",
    ruleset_version: int | None = None,
    coverage: float | None = None,
    unknown_count: int | None = None,
    pc_category: str | None = None,
) -> bool:
    """Insert one scan event row via BigQuery streaming insert.

    Returns True on success, False on any error (caller should not raise).
    """
    from app.core.config import settings

    row: dict[str, Any] = {
        "user_id": user_id,
        "created_at": datetime.datetime.utcnow().isoformat() + "Z",
        "scan_method": scan_method,
        "scan_purpose": scan_purpose,
        "session_scan_index": session_scan_index,
        "tracking_consented": tracking_consented,
        # Personal fields — present only when consent given
        "barcode": barcode if tracking_consented else None,
        "food_name": food_name if tracking_consented else None,
        "brand_name": brand_name if tracking_consented else None,
        # Non-personal analytical fields — always recorded
        "result_source": result_source,
        "verdict": verdict,
        "personalized_score": personalized_score,
        "action_taken": action_taken,
        "app_version": app_version,
        # Personal care analytics (spec §11) — non-personal, always recorded.
        "domain": domain,
        "ruleset_version": ruleset_version,
        "coverage": coverage,
        "unknown_count": unknown_count,
        "pc_category": pc_category,
    }

    table_id = f"{settings.GCP_PROJECT}.{settings.BQ_DATASET}.{settings.BQ_TABLE}"
    try:
        client = _get_client()
        errors = client.insert_rows_json(table_id, [row])
        if errors:
            logger.warning("bq_insert_errors", table=table_id, errors=errors)
            return False
        return True
    except Exception as exc:
        logger.error("bq_insert_failed", table=table_id, error=str(exc))
        return False
