"""Scan analytics endpoint — receives scan events from the Flutter app
and writes them to BigQuery.

Rate limit: 60 events per user per hour enforced in-process.
Tracking consent is enforced server-side: when tracking_consented=false,
personal fields are nulled regardless of what the client sends.
"""
from __future__ import annotations

import time
from collections import defaultdict
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.auth import member_service_or_legacy, subject_for
from app.services import bq_client

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/scan", tags=["scan"])

# ── In-process rate limiter ────────────────────────────────────────────────
# Resets on service restart; good enough for abuse throttling without Redis.
_RATE_WINDOW = 3600       # 1 hour in seconds
_RATE_MAX    = 60         # max events per user per window

_rate_counts: dict[str, list[float]] = defaultdict(list)  # user_id -> [timestamps]


def _is_rate_limited(user_id: str) -> bool:
    now = time.time()
    window_start = now - _RATE_WINDOW
    timestamps = _rate_counts[user_id]
    # Evict old timestamps
    timestamps[:] = [t for t in timestamps if t > window_start]
    if len(timestamps) >= _RATE_MAX:
        return True
    timestamps.append(now)
    return False


# ── Request model ──────────────────────────────────────────────────────────

class ScanEventRequest(BaseModel):
    user_id: str                    = Field(..., min_length=1, max_length=64)
    scan_method: str                = Field(..., pattern="^(barcode|image_label|image_food|name_search)$")
    scan_purpose: str               = Field(..., pattern="^(log|shop)$")
    session_scan_index: int         = Field(..., ge=1)
    tracking_consented: bool        = True

    barcode: Optional[str]          = Field(None, max_length=32)
    food_name: Optional[str]        = Field(None, max_length=200)
    brand_name: Optional[str]       = Field(None, max_length=100)
    result_source: Optional[str]    = Field(None, max_length=32)
    # Accepted loosely and normalised below. The strict pattern this replaced
    # (GO|CAUTION|STOP|unknown|not_found) rejected every successful food scan:
    # the app sends ProductVerdict names (buy/okay/caution/avoid) and a 0-100
    # score, so only misses ever reached BigQuery (0 buy/okay/avoid rows in the
    # 60 days to 2026-10-04). Normalising here fixes builds already installed.
    verdict: Optional[str]          = Field(None, max_length=16)
    personalized_score: Optional[float] = Field(None, ge=0.0, le=100.0)
    action_taken: Optional[str]     = Field(None, pattern="^(logged|added_to_list|dismissed|snap_label|switched_domain)$")
    app_version: Optional[str]      = Field(None, max_length=20)

    # Personal care (spec §11). All optional: older builds omit them.
    domain: Optional[str]           = Field(None, pattern="^(food|personal_care)$")
    ruleset_version: Optional[int]  = Field(None, ge=1)
    coverage: Optional[float]       = Field(None, ge=0.0, le=1.0)
    unknown_count: Optional[int]    = Field(None, ge=0, le=500)
    pc_category: Optional[str]      = Field(None, max_length=24)


# Every verdict vocabulary the app has sent → the one BigQuery documents.
_VERDICTS = {
    "go": "GO", "buy": "GO", "okay": "GO",
    "caution": "CAUTION",
    "stop": "STOP", "avoid": "STOP",
    "unknown": "unknown", "not_found": "not_found",
}


def normalize_verdict(v: Optional[str]) -> Optional[str]:
    """Canonical verdict, or None for anything unrecognised (logged, not rejected)."""
    if v is None:
        return None
    out = _VERDICTS.get(v.strip().lower())
    if out is None:
        logger.warning("scan_event_unknown_verdict", verdict=v)
    return out


def normalize_score(s: Optional[float]) -> Optional[float]:
    """0-1. The food scorer reports 0-100; anything above 1 is read as a percentage."""
    if s is None:
        return None
    return round(s / 100.0, 4) if s > 1.0 else s


# ── Endpoint ───────────────────────────────────────────────────────────────

@router.post("/event", status_code=202)
async def record_scan_event(body: ScanEventRequest,
                            caller: Optional[str] = Depends(member_service_or_legacy)):
    """Accepts a scan event, checks rate limit, writes to BigQuery.

    Returns 202 Accepted immediately — BQ write is best-effort and the
    mobile client never waits for it. A token decides whose scan it is; shipped
    builds send none yet, hence the legacy path (app/core/auth.py).
    """
    body.user_id = subject_for(caller, body.user_id)
    if _is_rate_limited(body.user_id):
        logger.warning("scan_rate_limited", user_id=body.user_id)
        raise HTTPException(status_code=429, detail="Too many scan events")

    ok = bq_client.insert_scan_event(
        user_id=body.user_id,
        scan_method=body.scan_method,
        scan_purpose=body.scan_purpose,
        session_scan_index=body.session_scan_index,
        tracking_consented=body.tracking_consented,
        barcode=body.barcode,
        food_name=body.food_name,
        brand_name=body.brand_name,
        result_source=body.result_source,
        verdict=normalize_verdict(body.verdict),
        personalized_score=normalize_score(body.personalized_score),
        action_taken=body.action_taken,
        app_version=body.app_version,
        domain=body.domain or "food",
        ruleset_version=body.ruleset_version,
        coverage=body.coverage,
        unknown_count=body.unknown_count,
        pc_category=body.pc_category,
    )

    if not ok:
        # Still return 202 — the insert is analytics-only; a BQ blip must
        # never surface as an error to the mobile user.
        logger.warning("scan_event_bq_write_failed", user_id=body.user_id)

    return {"accepted": True}
