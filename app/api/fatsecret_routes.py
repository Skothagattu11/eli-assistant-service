"""
FatSecret proxy routes.

Mobile clients call these endpoints; this service proxies to FatSecret.
Credentials and IP allowlisting are handled server-side only — the app
never touches FatSecret directly.

Routes:
  GET /api/food/fatsecret/barcode/{barcode}
  GET /api/food/fatsecret/search
  GET /api/food/fatsecret/food/{food_id}
  GET /api/food/fatsecret/autocomplete
  GET /api/food/fatsecret/categories
  GET /api/food/fatsecret/subcategories/{category_id}
  GET /api/food/fatsecret/brands
"""
from typing import Optional

import structlog
from fastapi import APIRouter, HTTPException, Query

from app.services import fatsecret_client as fs

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/food/fatsecret", tags=["fatsecret"])


def _unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="FatSecret not configured on this server")


@router.get("/barcode/{barcode}")
async def barcode_lookup(barcode: str):
    if not fs.is_configured():
        raise _unavailable()
    try:
        food = await fs.lookup_barcode(barcode)
        if food is None:
            return {"found": False}
        return {"found": True, "food": food}
    except fs.FatSecretUnavailable as e:
        logger.error("fatsecret barcode unavailable", barcode=barcode, error=str(e))
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret barcode error", barcode=barcode, error=str(e))
        raise HTTPException(status_code=500, detail="Barcode lookup failed")


@router.get("/search")
async def search_foods(
    q: str = Query(..., min_length=2),
    page: int = Query(0, ge=0),
    max_results: int = Query(20, ge=1, le=50),
    food_type: Optional[str] = Query(None),
    include_attributes: bool = Query(False),
    include_sub_categories: bool = Query(False),
    region: str = Query("US"),
):
    if not fs.is_configured():
        raise _unavailable()
    if food_type and food_type not in ("generic", "brand"):
        raise HTTPException(status_code=422, detail="food_type must be 'generic' or 'brand'")
    try:
        result = await fs.search_foods(
            q,
            page=page,
            max_results=max_results,
            food_type=food_type,
            include_food_attributes=include_attributes,
            include_sub_categories=include_sub_categories,
            region=region,
        )
        return {"status": "ok", "result": result}
    except fs.FatSecretUnavailable as e:
        logger.error("fatsecret search unavailable", q=q, error=str(e))
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret search error", q=q, error=str(e))
        raise HTTPException(status_code=500, detail="Search failed")


@router.get("/food/{food_id}")
async def food_detail(food_id: str):
    """Full nutrient panel (fiber included) and every listed serving for one
    food — the step between a search result and logging a real quantity."""
    if not fs.is_configured():
        raise _unavailable()
    try:
        food = await fs.get_food_detail(food_id)
        if food is None:
            return {"found": False}
        return {"found": True, "food": food}
    except fs.FatSecretUnavailable as e:
        logger.error("fatsecret food detail unavailable", food_id=food_id, error=str(e))
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret food detail error", food_id=food_id, error=str(e))
        raise HTTPException(status_code=500, detail="Food detail lookup failed")


@router.get("/autocomplete")
async def autocomplete(
    q: str = Query(..., min_length=1),
    max_results: int = Query(6, ge=1, le=10),
):
    if not fs.is_configured():
        return {"suggestions": []}
    try:
        suggestions = await fs.autocomplete(q, max_results=max_results)
        return {"suggestions": suggestions}
    except Exception as e:
        logger.warning("fatsecret autocomplete error", q=q, error=str(e))
        return {"suggestions": []}  # always degrade gracefully for autocomplete


@router.get("/categories")
async def get_categories(region: str = Query("US")):
    if not fs.is_configured():
        raise _unavailable()
    try:
        cats = await fs.get_categories(region=region)
        return {"categories": cats}
    except fs.FatSecretUnavailable as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret categories error", error=str(e))
        raise HTTPException(status_code=500, detail="Categories fetch failed")


@router.get("/subcategories/{category_id}")
async def get_subcategories(category_id: int, region: str = Query("US")):
    if not fs.is_configured():
        raise _unavailable()
    try:
        subs = await fs.get_subcategories(category_id, region=region)
        return {"subcategories": subs}
    except fs.FatSecretUnavailable as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret subcategories error", category_id=category_id, error=str(e))
        raise HTTPException(status_code=500, detail="Subcategories fetch failed")


@router.get("/recipes/search")
async def search_recipes(
    q: str = Query(..., min_length=2),
    page: int = Query(0, ge=0),
    max_results: int = Query(20, ge=1, le=50),
):
    if not fs.is_configured():
        raise _unavailable()
    try:
        result = await fs.search_recipes(q, page=page, max_results=max_results)
        return {"status": "ok", "result": result}
    except fs.FatSecretUnavailable as e:
        logger.error("fatsecret recipe search unavailable", q=q, error=str(e))
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret recipe search error", q=q, error=str(e))
        raise HTTPException(status_code=500, detail="Recipe search failed")


@router.get("/recipe/{recipe_id}")
async def get_recipe(recipe_id: str):
    if not fs.is_configured():
        raise _unavailable()
    try:
        recipe = await fs.get_recipe(recipe_id)
        if recipe is None:
            return {"found": False}
        return {"found": True, "recipe": recipe}
    except fs.FatSecretUnavailable as e:
        logger.error("fatsecret recipe unavailable", recipe_id=recipe_id, error=str(e))
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret recipe error", recipe_id=recipe_id, error=str(e))
        raise HTTPException(status_code=500, detail="Recipe fetch failed")


@router.get("/brands")
async def get_brands(
    starts_with: str = Query(..., min_length=1, max_length=1),
    brand_type: str = Query("manufacturer"),
    region: str = Query("US"),
):
    if not fs.is_configured():
        raise _unavailable()
    if brand_type not in ("manufacturer", "restaurant", "supermarket"):
        raise HTTPException(
            status_code=422,
            detail="brand_type must be manufacturer, restaurant, or supermarket",
        )
    try:
        brands = await fs.get_brands(starts_with, brand_type=brand_type, region=region)
        return {"brands": brands}
    except fs.FatSecretUnavailable as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("fatsecret brands error", starts_with=starts_with, error=str(e))
        raise HTTPException(status_code=500, detail="Brands fetch failed")
