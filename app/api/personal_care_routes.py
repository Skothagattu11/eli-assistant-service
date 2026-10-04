"""Personal care scanning — ruleset distribution.

Spec: hos-energy-app/docs/specs/personal_care_scoring_spec.md §6.1, §8.4, §9

Routes:
  GET  /api/personal-care/ruleset?have={version}   member or service
  POST /api/personal-care/ruleset/publish          service only

The app downloads the snapshot and scores on-device, so this endpoint is the
only way rules reach a phone. It answers 304 when the caller already holds the
latest version (via ?have= or If-None-Match), which is what nearly every call
gets: the snapshot only changes when a rule is published.
"""
from __future__ import annotations

import asyncio
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.auth import member_or_service, service_only
from app.services import pc_ruleset

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/personal-care", tags=["personal-care"])


def _etag(version: int) -> str:
    return f'"pc-v{version}"'


@router.get("/ruleset")
async def get_ruleset(
    request: Request,
    have: Optional[int] = Query(None, description="Version the caller already holds"),
    _caller: Optional[str] = Depends(member_or_service),
):
    try:
        snapshot = await asyncio.to_thread(pc_ruleset.latest)
    except Exception as e:  # noqa: BLE001 — a DB blip must not look like "no rules"
        logger.warning("pc_ruleset.read_failed", error=str(e))
        raise HTTPException(status_code=503, detail="Ruleset temporarily unavailable")

    if snapshot is None:
        raise HTTPException(status_code=503, detail="No ruleset published yet")

    version = int(snapshot["version"])
    etag = _etag(version)
    headers = {"ETag": etag, "Cache-Control": "private, max-age=300"}

    if have == version or request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)

    return JSONResponse(content=snapshot, headers=headers)


class PublishRequest(BaseModel):
    notes: Optional[str] = Field(None, max_length=500)


@router.post("/ruleset/publish")
async def publish_ruleset(body: PublishRequest = PublishRequest(), _: None = Depends(service_only)):
    try:
        return await asyncio.to_thread(pc_ruleset.publish, body.notes)
    except Exception as e:  # noqa: BLE001
        logger.error("pc_ruleset.publish_failed", error=str(e))
        raise HTTPException(status_code=500, detail="Publish failed")
