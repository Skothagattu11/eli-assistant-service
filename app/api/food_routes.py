"""
Edamam Food Database API endpoints — isolated from the existing Gemini media_routes.

Three modes:
  POST /api/food/photo    — Vision API (primary) + Gemini fallback
  POST /api/food/search   — text/NLP search → list of matching foods
  POST /api/food/barcode  — UPC/EAN lookup → exact branded product

All responses include a 'source' field so the caller knows where the
data came from ('edamam_vision', 'gemini_fallback', 'edamam').
_raw is included for food-lab debugging; Flutter clients can ignore it.
"""
from typing import Optional

import structlog
from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import JSONResponse
from google.genai import types as genai_types

from app.services.edamam_client import get_edamam_client
from app.services.gemini_client import FLASH, extract_json, get_client as get_gemini, make_config

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/food", tags=["food-lab"])

_PHOTO_FALLBACK_PROMPT = """Analyze this food photo.
Identify all visible food items and estimate nutritional content using USDA data.
Return ONLY valid JSON — no markdown:
{
  "meal_type": "breakfast|lunch|dinner|snack",
  "items": [
    {"name": "food name with estimated portion", "calories": int, "protein_g": float,
     "carbs_g": float, "fat_g": float, "fiber_g": float}
  ],
  "estimated_calories": int,
  "protein_g": float,
  "carbs_g": float,
  "fat_g": float,
  "fiber_g": float,
  "notes": "brief nutritional insight"
}
Rules:
- Each item gets its own macro breakdown using USDA averages
- Totals must equal the sum of all items
- Never return zero macros for visible food"""


def _items_to_meal(items: list, meal_type: str = "snack") -> dict:
    """Collapse a list of Edamam normalized food items into the standard meal shape."""
    meal_items = [
        {
            "name":      i["label"],
            "calories":  i["calories"],
            "protein_g": i["protein_g"],
            "carbs_g":   i["carbs_g"],
            "fat_g":     i["fat_g"],
            "fiber_g":   i["fiber_g"],
        }
        for i in items
    ]
    return {
        "meal_type":          meal_type,
        "items":              meal_items,
        "estimated_calories": sum(i["calories"]  for i in items),
        "protein_g":          round(sum(i["protein_g"] for i in items), 1),
        "carbs_g":            round(sum(i["carbs_g"]   for i in items), 1),
        "fat_g":              round(sum(i["fat_g"]     for i in items), 1),
        "fiber_g":            round(sum(i["fiber_g"]   for i in items), 1),
    }


@router.post("/photo")
async def food_photo_analyze(
    user_id: str = Form(...),
    image: UploadFile = File(...),
    meal_type: Optional[str] = Form(None),
):
    """
    Analyze a food photo.
    1. Tries Edamam Vision API — returns verified nutrition from the food database.
    2. Falls back to Gemini Flash vision if Edamam fails or returns no results.
    """
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"
    resolved_meal_type = (meal_type or "snack").lower()

    # ── Edamam Vision (primary) ────────────────────────────────────────────────
    edamam = get_edamam_client()
    try:
        vision = await edamam.analyze_image(image_bytes, mime_type)
        if vision.get("found") and vision.get("items"):
            items = vision["items"]
            meal  = _items_to_meal(items, resolved_meal_type)
            logger.info("food/photo: Edamam Vision", user_id=user_id, items=len(items))
            return {
                "status": "analyzed",
                "source": "edamam_vision",
                "meal":   meal,
                "items":  items,
                "_raw":   vision.get("_raw"),
            }
        logger.info("food/photo: Edamam Vision returned no items, falling back",
                    user_id=user_id)
    except Exception as e:
        logger.warning("food/photo: Edamam Vision error", user_id=user_id, error=str(e))

    # ── Gemini fallback ───────────────────────────────────────────────────────
    try:
        client = get_gemini()
        config = make_config(json_mode=True, temperature=0, max_tokens=4096)
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=[
                _PHOTO_FALLBACK_PROMPT,
                genai_types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            ],
            config=config,
        )
        parsed = extract_json(response.text)
        if isinstance(parsed, list):
            parsed = {"meal_type": resolved_meal_type, "items": parsed,
                      "estimated_calories": 0, "protein_g": 0,
                      "carbs_g": 0, "fat_g": 0, "fiber_g": 0}
        parsed["meal_type"] = resolved_meal_type
        logger.info("food/photo: Gemini fallback", user_id=user_id)
        return {"status": "analyzed", "source": "gemini_fallback", "meal": parsed}
    except Exception as e:
        logger.error("food/photo: both Edamam and Gemini failed", user_id=user_id, error=str(e))
        return JSONResponse(status_code=500, content={
            "status": "error",
            "reply":  "Couldn't analyze the photo. Make sure the food is clearly visible.",
        })


@router.post("/search")
async def food_search(
    query: str = Form(...),
    user_id: str = Form(...),
    limit: int = Form(10),
):
    """
    Text/NLP food search against the Edamam database.
    Returns branded products, restaurant items, and basic ingredients.
    """
    edamam = get_edamam_client()
    try:
        result = await edamam.search(query, limit=min(limit, 20))
        logger.info("food/search", user_id=user_id, query=query,
                    count=len(result.get("parsed", [])))
        return {
            "status":  "ok",
            "source":  "edamam",
            "query":   query,
            "results": result["parsed"],
            "_raw":    result.get("_raw"),
        }
    except Exception as e:
        logger.error("food/search failed", user_id=user_id, query=query, error=str(e))
        return JSONResponse(status_code=500, content={
            "status": "error",
            "reply":  f"Search failed: {e}",
        })


@router.post("/barcode")
async def food_barcode_lookup(
    upc: str = Form(...),
    user_id: str = Form(...),
):
    """
    UPC / EAN barcode lookup.
    Returns the exact branded product with label-accurate macros, or found=false.
    Pairs with ML Kit on-device barcode scanning in the Flutter app.
    """
    edamam = get_edamam_client()
    try:
        result = await edamam.lookup_barcode(upc)
        logger.info("food/barcode", user_id=user_id, upc=upc, found=result.get("found"))
        return {"status": "ok", "source": "edamam", **result}
    except Exception as e:
        logger.error("food/barcode failed", user_id=user_id, upc=upc, error=str(e))
        return JSONResponse(status_code=500, content={
            "status": "error",
            "reply":  f"Barcode lookup failed: {e}",
        })
