"""Personal care scanning — ruleset distribution and product sources.

Spec: hos-energy-app/docs/specs/personal_care_scoring_spec.md §6.1, §8.4, §9

Routes:
  GET  /api/personal-care/ruleset?have={version}   member or service
  POST /api/personal-care/ruleset/publish          service only
  GET  /api/personal-care/obf/{barcode}            member or service
  POST /api/personal-care/extract                  member or service
  POST /api/personal-care/unknowns                 member or service
  POST /api/personal-care/pipeline/run             service only

The app downloads the snapshot and scores on-device, so this endpoint is the
only way rules reach a phone. It answers 304 when the caller already holds the
latest version (via ?have= or If-None-Match), which is what nearly every call
gets: the snapshot only changes when a rule is published.
"""
from __future__ import annotations

import asyncio
import re
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.auth import member_or_service, service_only
from app.core import database
import hashlib

from app.services import obf_client, pc_extract, pc_rule_pipeline, pc_ruleset
from app.services.pc_normalizer import RulesetIndex, parse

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


# ── Product sources ─────────────────────────────────────────────────────────

_BARCODE = re.compile(r"^\d{8,14}$")

# Fewer parsed ingredients than this is not a list, it is junk. Live OBF data
# has entries whose "ingredients" are just "Toothpaste". Treat those as missing
# so the app asks for a photo instead of scoring nonsense.
MIN_INGREDIENTS = 3

MAX_IMAGE_BYTES = 8 * 1024 * 1024
ATTRIBUTION_OBF = "Open Beauty Facts"


def _tokens(text: Optional[str]) -> list[str]:
    return [p.raw for p in parse(text)] if text else []


def _write_back(barcode: str, name, brand, category: str, text: str, tokens: list[str], source: str) -> bool:
    """Cache the product so the next scan of this barcode is a Supabase hit.
    Best-effort: a failed write must not fail the scan that triggered it."""
    try:
        database.get_supabase().rpc("upsert_pc_product", {
            "p_barcode": barcode, "p_name": name, "p_brand": brand, "p_category": category,
            "p_ingredients_raw": text, "p_ingredients": tokens, "p_source": source,
        }).execute()
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("pc_products.write_back_failed", barcode=barcode, source=source, error=str(e))
        return False


def _find_by_name(name: str, brand: Optional[str]) -> Optional[dict]:
    try:
        res = database.get_supabase().rpc("find_pc_product_by_name", {"p_name": name, "p_brand": brand}).execute()
        rows = res.data or []
        return rows[0] if rows else None
    except Exception as e:  # noqa: BLE001
        logger.warning("pc_products.name_lookup_failed", error=str(e))
        return None


@router.get("/obf/{barcode}")
async def obf_lookup(barcode: str, _caller: Optional[str] = Depends(member_or_service)):
    """Barcode → Open Beauty Facts, cached into pc_products on a usable hit.

    found=false            → OBF does not know it: app asks for a photo.
    has_ingredients=false  → OBF knows the product but not its ingredients:
                             app asks for a photo with name/brand prefilled.
    503                    → OBF is down: app may retry; not the same as a miss.
    """
    if not _BARCODE.match(barcode):
        raise HTTPException(status_code=422, detail="Barcode must be 8-14 digits")
    try:
        product = await obf_client.lookup(barcode)
    except obf_client.ObfUnavailable as e:
        logger.warning("obf.unavailable", barcode=barcode, error=str(e))
        raise HTTPException(status_code=503, detail="Open Beauty Facts unavailable")

    if product is None:
        return {"found": False}

    text = product["ingredients_text"]
    tokens = _tokens(text)
    summary = {k: product[k] for k in ("barcode", "name", "brand", "category")}
    if len(tokens) < MIN_INGREDIENTS:
        return {"found": True, "has_ingredients": False, "product": summary, "attribution": ATTRIBUTION_OBF}

    await asyncio.to_thread(_write_back, barcode, product["name"], product["brand"],
                            product["category"], text, tokens, "obf")
    return {
        "found": True,
        "has_ingredients": True,
        "product": {**summary, "ingredients_raw": text, "ingredients": tokens, "source": "obf"},
        "attribution": ATTRIBUTION_OBF,
    }


@router.post("/extract")
async def extract_ingredients(
    image: UploadFile = File(...),
    barcode: Optional[str] = Form(None),
    user_id: Optional[str] = Form(None),  # accepted for parity with /api/media/*; identity comes from auth
    _caller: Optional[str] = Depends(member_or_service),
):
    """Photo → printed ingredient list (Gemini transcription, never a judgement).

    status=error, reason=busy        → Vertex throttled; retry the same photo.
    status=error, reason=unreadable  → ask for a clearer photo.
    domain != personal_care          → app shows "This looks like food. Switch?".
    panel=ingredients                → ingredients_raw to score; cached if a
                                       barcode is known and the read was legible.
    panel=front                      → name/brand; `match` is a cached product
                                       with that name, or null ("flip it over").
    """
    image_bytes = await image.read()
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Image too large")
    try:
        r = await pc_extract.extract(image_bytes, image.content_type or "image/jpeg")
    except pc_extract.ExtractBusy:
        return {"status": "error", "reason": "busy"}
    except pc_extract.ExtractFailed as e:
        logger.info("pc_extract.unreadable", error=str(e))
        return {"status": "error", "reason": "unreadable"}

    out = {"status": "ok", **r, "ingredients": [], "match": None, "saved": False}
    if r["domain"] != "personal_care":
        return out

    if r["panel"] == "ingredients":
        tokens = _tokens(r["ingredients_raw"])
        if len(tokens) < MIN_INGREDIENTS:
            out.update(panel="none", ingredients_raw=None)
            return out
        out["ingredients"] = tokens
        form_digits = "".join(ch for ch in (barcode or "") if ch.isdigit())
        code = form_digits if _BARCODE.match(form_digits) else r["barcode_digits"]
        # Only a complete read is worth caching: a cut-off list stored against
        # a barcode would be served to every later scan of that product.
        if code and r["legible"]:
            out["saved"] = await asyncio.to_thread(
                _write_back, code, r["name"], r["brand"], r["category"],
                r["ingredients_raw"], tokens, "gemini")
    elif r["panel"] == "front" and r["name"]:
        out["match"] = await asyncio.to_thread(_find_by_name, r["name"], r["brand"])
    return out


# ── Unknown ingredients (spec §8.1) ─────────────────────────────────────────

class UnknownItem(BaseModel):
    normalized: str = Field(..., min_length=1, max_length=80)
    raw: Optional[str] = Field(None, max_length=200)
    position: Optional[int] = Field(None, ge=1, le=500)
    category: Optional[str] = Field(None, max_length=40)
    product_name: Optional[str] = Field(None, max_length=200)
    brand: Optional[str] = Field(None, max_length=120)


class UnknownReport(BaseModel):
    items: list[UnknownItem] = Field(..., max_length=80)
    user_id: Optional[str] = None  # services only; a member is identified by their token
    tracking_consented: bool = True


_index_cache: Optional[tuple[int, RulesetIndex]] = None


def _current_index() -> Optional[RulesetIndex]:
    global _index_cache
    snap = pc_ruleset.latest()
    if not snap:
        return None
    if _index_cache is None or _index_cache[0] != snap["version"]:
        _index_cache = (snap["version"], RulesetIndex(snap))
    return _index_cache[1]


def _user_hash(user_id: str) -> str:
    # Never store the raw id in the unknowns table; the hash only needs to tell
    # "same person again" from "a new person".
    return hashlib.sha256(f"pc-unknowns:{user_id}".encode()).hexdigest()


@router.post("/unknowns", status_code=202)
async def report_unknowns(body: UnknownReport, caller: Optional[str] = Depends(member_or_service)):
    """The app reports ingredients its ruleset could not rate. Fire-and-forget
    from the client's side: 202 even when nothing new was recorded."""
    user_id = caller or body.user_id
    if not user_id:
        raise HTTPException(status_code=422, detail="user_id required for service calls")

    index = await asyncio.to_thread(_current_index)
    items = []
    for it in body.items:
        # The phone may hold an older ruleset than the server: skip names the
        # current version already knows, or they would queue forever.
        parsed = parse(it.normalized)
        if index and parsed and index.resolve_one(parsed[0]).known:
            continue
        item = {"normalized": parsed[0].normalized if parsed else it.normalized,
                "position": it.position, "category": it.category}
        if body.tracking_consented:
            item.update(product_name=it.product_name, brand=it.brand)
        items.append(item)

    if not items:
        return {"accepted": True, "recorded": 0}
    try:
        res = await asyncio.to_thread(lambda: database.get_supabase().rpc(
            "report_pc_unknowns", {"p_user_hash": _user_hash(user_id), "p_items": items}).execute())
        return {"accepted": True, "recorded": res.data if isinstance(res.data, int) else len(items)}
    except Exception as e:  # noqa: BLE001 — the scan already succeeded; never fail it over this
        logger.warning("pc_unknowns.record_failed", error=str(e))
        return {"accepted": True, "recorded": 0}


@router.post("/pipeline/run")
async def run_pipeline(_: None = Depends(service_only)):
    """Run the unknown-ingredient pipeline now (it also runs every 6 hours)."""
    return await pc_rule_pipeline.run_once()
