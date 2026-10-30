"""POST /api/product/resolve — one path from a barcode or a name to an
ingredient list, for every scanner in the app (see services/product_resolve).

Body: {"domain": "personal_care" | "food", "barcode"?: "...", "name"?: "...", "brand"?: "...", "web"?: bool}
At least one of barcode / name. The answer always has the same shape:
status "found" with a product, or "need_input" with next_step and the
message to show ("snap_label" or "find_by_name").
"""
from __future__ import annotations

from typing import Literal, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.auth import member_or_service
from app.services import ai_consent, ai_gateway, product_resolve

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/product", tags=["product"])


class ResolveRequest(BaseModel):
    domain: Literal["personal_care", "food"] = "personal_care"
    barcode: Optional[str] = Field(None, max_length=20)
    name: Optional[str] = Field(None, max_length=160)
    brand: Optional[str] = Field(None, max_length=80)
    # False: databases only (cache, OBF, DailyMed, the barcode's name). The
    # scanner sends this on every barcode, in parallel with the food chain, so
    # a food barcode never costs a web search; the member's "Find it online"
    # sends true.
    web: bool = True
    user_id: Optional[str] = None  # services only; a member is identified by their token


@router.post("/resolve")
async def resolve(body: ResolveRequest, _caller: Optional[str] = Depends(member_or_service)) -> dict:
    if not (body.barcode or (body.name and body.name.strip())):
        raise HTTPException(status_code=422, detail="Send a barcode or a product name")
    who = _caller or body.user_id
    # The web step asks Gemini; a member who declined AI still gets the
    # databases, and is told to snap the label instead of a web search.
    try:
        ai_consent.refuse_if_declined(who)
        ai_ok = True
    except HTTPException:
        ai_ok = False
    if ai_ok:
        ai_gateway.bind_subject(who)
    resolve = product_resolve.resolve_food if body.domain == "food" else product_resolve.resolve_personal_care
    r = await resolve(barcode=body.barcode, name=body.name, brand=body.brand, allow_web=ai_ok and body.web)
    logger.info("product_resolve", domain=body.domain, status=r.status,
                source=(r.product or {}).get("source"), tried=r.tried)
    return r.json()
