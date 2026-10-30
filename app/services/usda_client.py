"""USDA FoodData Central, Branded Foods: a barcode (or brand + name) → the
label's ingredient statement and nutrition per 100 g.

Branded Foods is the US label database manufacturers submit to, public
domain, so the app may cache it like Open Food Facts. GTINs are stored as 14
digits ("00016000275287"), so a scanned UPC is zero-padded before searching
and a hit is kept only when its GTIN is the scanned code. Needs
USDA_FDC_API_KEY (free, api.data.gov); without it, DEMO_KEY (~30 calls/hour).
https://fdc.nal.usda.gov/api-guide
"""
from __future__ import annotations

import os
import re
from typing import Optional

import httpx
import structlog

logger = structlog.get_logger(__name__)

SEARCH = "https://api.nal.usda.gov/fdc/v1/foods/search"
TIMEOUT = 8.0

# FDC nutrient numbers; Branded foodNutrients values are per 100 g.
_NUTRIENTS = {
    "208": "calories", "203": "protein", "205": "carbs", "204": "fat",
    "291": "fiber", "269": "sugar", "606": "sat_fat", "307": "sodium_mg",
}


def _key() -> str:
    return os.getenv("USDA_FDC_API_KEY") or "DEMO_KEY"


def _digits(code: Optional[str]) -> str:
    return re.sub(r"\D", "", code or "")


def per_100g(food: dict) -> dict:
    out: dict = {}
    for n in food.get("foodNutrients") or []:
        num = str(n.get("nutrientNumber") or "")
        key = _NUTRIENTS.get(num)
        # First value wins: a record can list a nutrient again for "as
        # prepared" or a serving (Cheerios: 359 kcal per 100 g, then 117).
        if key and key not in out and isinstance(n.get("value"), (int, float)):
            out[key] = round(float(n["value"]), 2)
    return out


def to_product(food: dict, code: Optional[str]) -> Optional[dict]:
    text = (food.get("ingredients") or "").strip()
    nutrition = per_100g(food)
    if not text and "calories" not in nutrition:
        return None
    fdc = food.get("fdcId")
    return {
        "barcode": code,
        "name": (food.get("description") or "").strip().title() or None,
        "brand": (food.get("brandName") or food.get("brandOwner") or "").strip().title() or None,
        "ingredients_raw": text or None,
        "per_100g": nutrition or None,
        "source": "usda",
        "source_label": "USDA FoodData Central",
        "source_url": f"https://fdc.nal.usda.gov/food-details/{fdc}/nutrients" if fdc else "https://fdc.nal.usda.gov",
    }


async def _search(params: dict, client: Optional[httpx.AsyncClient]) -> list[dict]:
    own = client is None
    c = client or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        r = await c.get(SEARCH, params={**params, "dataType": "Branded", "api_key": _key()})
        if r.status_code != 200:
            logger.info("usda.http", status=r.status_code)
            return []
        return (r.json() or {}).get("foods") or []
    except Exception as e:  # noqa: BLE001
        logger.info("usda.failed", error=str(e))
        return []
    finally:
        if own:
            await c.aclose()


async def by_barcode(barcode: str, *, client: Optional[httpx.AsyncClient] = None) -> Optional[dict]:
    code = _digits(barcode)
    if not 8 <= len(code) <= 14:
        return None
    foods = await _search({"query": code.zfill(14), "pageSize": 5}, client)
    for f in foods:
        if _digits(f.get("gtinUpc")).lstrip("0") == code.lstrip("0"):
            return to_product(f, code)
    return None


async def by_name(name: str, brand: Optional[str] = None, *,
                  client: Optional[httpx.AsyncClient] = None) -> Optional[dict]:
    """The best Branded match for a brand + name, only when the brand agrees."""
    query = f"{brand} {name}" if brand and brand.lower() not in name.lower() else name
    foods = await _search({"query": query, "pageSize": 5}, client)
    want = (brand or "").lower().strip()
    for f in foods:
        owner = f"{f.get('brandOwner') or ''} {f.get('brandName') or ''}".lower()
        if want and want not in owner:
            continue
        p = to_product(f, _digits(f.get("gtinUpc")).lstrip("0") or None)
        if p and p.get("per_100g") and "calories" in p["per_100g"]:
            return p
    return None
