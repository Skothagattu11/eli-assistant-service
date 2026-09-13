"""FatSecret Platform API client — server-side proxy.

All calls are made here because FatSecret:
  1. IP-allowlists callers — mobile devices cannot satisfy this.
  2. Forbids shipping credentials in app bundles.

Endpoints (premium free tier, unlimited calls):
  - food.find_id_for_barcode  (scope: barcode)  — barcode lookup
  - foods.search v5            (scope: premier)  — text search with macros
  - foods.autocomplete v2      (scope: premier)  — type-ahead suggestions
  - food_categories.get v2     (scope: premier)  — browse categories
  - food_sub_categories.get v2 (scope: premier)  — subcategories per category
  - food_brands.get v2         (scope: premier)  — brand list by starting letter

Image recognition and NLP are separate paid add-ons not included in this plan.
Photos are handled by Gemini via /api/media/extract-label instead.

DEPLOY REQUIREMENT: this service's outbound IP must be registered under
"Manage API Keys → IP Restrictions" in the FatSecret console. On Cloud Run
that means a VPC connector with Cloud NAT and a reserved static address —
default Cloud Run egress is dynamic and will fail intermittently.

Storable-data policy (FatSecret ToS):
  - food_id, serving_id — may be stored indefinitely
  - All nutrition values, names, brands — must not be cached beyond 24 h
  FatSecret data therefore never feeds public.foods.
"""
import base64
import time
from typing import Any, Optional

import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)

TOKEN_URL         = "https://oauth.fatsecret.com/connect/token"
BARCODE_URL       = "https://platform.fatsecret.com/rest/food/barcode/find-by-id/v2"
SEARCH_URL        = "https://platform.fatsecret.com/rest/foods/search/v5"
FOOD_URL          = "https://platform.fatsecret.com/rest/food/v4"
AUTOCOMPLETE_URL  = "https://platform.fatsecret.com/rest/food/autocomplete/v2"
CATEGORIES_URL    = "https://platform.fatsecret.com/rest/food-categories/v2"
SUBCATEGORIES_URL = "https://platform.fatsecret.com/rest/food-sub-categories/v2"
BRANDS_URL        = "https://platform.fatsecret.com/rest/brands/v2"
RECIPE_SEARCH_URL = "https://platform.fatsecret.com/rest/recipes/search/v3"
RECIPE_URL        = "https://platform.fatsecret.com/rest/recipe/get/v2"

# Single combined scope covers all available endpoints.
_SCOPE = "premier barcode"

# Static reference data (categories, subcategories, brands) changes rarely.
_STATIC_TTL = 24 * 60 * 60  # 24 h

# ── Token cache ──────────────────────────────────────────────────────────────
_token: Optional[str] = None
_token_expiry: float = 0.0

# ── Static-data cache ────────────────────────────────────────────────────────
_cache: dict[str, tuple[Any, float]] = {}


class FatSecretUnavailable(Exception):
    """Reachable but refused — bad key, quota, or unregistered egress IP (error 21)."""


def is_configured() -> bool:
    return bool(settings.FATSECRET_CLIENT_ID and settings.FATSECRET_CLIENT_SECRET)


async def _get_token(client: httpx.AsyncClient) -> str:
    global _token, _token_expiry
    if _token and time.time() < _token_expiry:
        return _token

    if not is_configured():
        raise FatSecretUnavailable("FatSecret credentials not configured")

    basic = base64.b64encode(
        f"{settings.FATSECRET_CLIENT_ID}:{settings.FATSECRET_CLIENT_SECRET}".encode()
    ).decode()

    resp = await client.post(
        TOKEN_URL,
        headers={"Authorization": f"Basic {basic}"},
        data={"grant_type": "client_credentials", "scope": _SCOPE},
        timeout=10.0,
    )
    payload = resp.json()
    token = payload.get("access_token")
    if not token:
        raise FatSecretUnavailable(f"Token request failed: {payload}")

    _token = token
    _token_expiry = time.time() + int(payload.get("expires_in", 86400)) - 60
    logger.info("fatsecret: token refreshed")
    return token


def _check_error(payload: dict[str, Any]) -> None:
    err = payload.get("error")
    if not err:
        return
    code = err.get("code")
    msg = err.get("message", "")
    if code == 21:
        raise FatSecretUnavailable(
            f"IP not registered with FatSecret ({msg}). "
            "Add this service's egress IP under Manage API Keys → IP Restrictions."
        )
    raise FatSecretUnavailable(f"FatSecret error {code}: {msg}")


def _to_gtin13(barcode: str) -> str:
    """FatSecret requires GTIN-13. US UPC-A (12 digits) needs a leading zero."""
    digits = "".join(c for c in barcode if c.isdigit())
    return digits if len(digits) >= 13 else digits.rjust(13, "0")


def _cache_get(key: str) -> Optional[Any]:
    entry = _cache.get(key)
    return entry[0] if entry and time.time() < entry[1] else None


def _cache_set(key: str, data: Any, ttl: int = _STATIC_TTL) -> None:
    _cache[key] = (data, time.time() + ttl)


# ── Barcode ──────────────────────────────────────────────────────────────────

async def lookup_barcode(barcode: str) -> Optional[dict[str, Any]]:
    """Return the FatSecret food object for the barcode, or None if not found."""
    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            BARCODE_URL,
            params={
                "barcode": _to_gtin13(barcode),
                "format": "json",
                "flag_default_serving": "true",
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=8.0,
        )
        payload = resp.json()

    # Error 211 = product not found — not worth raising.
    if isinstance(payload.get("error"), dict) and payload["error"].get("code") == 211:
        return None
    _check_error(payload)
    food = payload.get("food")
    return food if isinstance(food, dict) else None


# ── Text search ──────────────────────────────────────────────────────────────

async def search_foods(
    query: str,
    *,
    page: int = 0,
    max_results: int = 20,
    food_type: Optional[str] = None,         # "generic" | "brand" | None
    include_food_attributes: bool = False,
    include_sub_categories: bool = False,
    region: str = "US",
) -> dict[str, Any]:
    """Full food search via foods.search v5 — returns the foods_search payload."""
    params: dict[str, Any] = {
        "search_expression": query,
        "page_number": page,
        "max_results": min(max_results, 50),
        "format": "json",
        "flag_default_serving": "true",
        "region": region,
    }
    if food_type:
        params["food_type"] = food_type
    if include_food_attributes:
        params["include_food_attributes"] = "true"
    if include_sub_categories:
        params["include_sub_categories"] = "true"

    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            SEARCH_URL,
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        payload = resp.json()

    _check_error(payload)
    return payload.get("foods_search") or payload.get("foods") or {}


# ── Full nutrient detail ─────────────────────────────────────────────────────
#
# foods.search only returns one text description per food (its default
# serving, no fiber field). Evaluating a logged meal against a protocol's
# fiber/calorie target needs the real per-serving nutrient panel and every
# serving FatSecret lists for that food — food.get.v4 is the only call that
# has both.

def _num(serving: dict, key: str) -> Optional[float]:
    raw = serving.get(key)
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _normalise_servings(raw_servings: Any) -> list[dict[str, Any]]:
    if isinstance(raw_servings, dict):
        raw_servings = [raw_servings]
    if not isinstance(raw_servings, list):
        return []

    parsed = [
        {
            "serving_id": s.get("serving_id"),
            "serving_description": s.get("serving_description"),
            "is_default": str(s.get("is_default", "0")) == "1",
            "calories": _num(s, "calories"),
            "protein_g": _num(s, "protein"),
            "carbs_g": _num(s, "carbohydrate"),
            "fat_g": _num(s, "fat"),
            "fiber_g": _num(s, "fiber"),
            "sugar_g": _num(s, "sugar"),
            "sodium_mg": _num(s, "sodium"),
        }
        for s in raw_servings
        if isinstance(s, dict)
    ]

    default = next((s for s in parsed if s["is_default"]), parsed[0] if parsed else None)
    base_calories = (default or {}).get("calories")
    for s in parsed:
        s["multiplier"] = (
            round(s["calories"] / base_calories, 3)
            if s.get("calories") and base_calories
            else (1.0 if s is default else None)
        )
    return parsed


async def get_food_detail(food_id: str) -> Optional[dict[str, Any]]:
    """Full nutrient panel + every listed serving for one food, via food.get.v4.

    Returns None for an unknown food_id (error 106). Nutrition values here
    are per-serving already — no scaling math needed by the caller beyond
    picking a serving or applying a multiplier.
    """
    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            FOOD_URL,
            params={"food_id": food_id, "format": "json", "flag_default_serving": "true"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        payload = resp.json()

    if isinstance(payload.get("error"), dict) and payload["error"].get("code") == 106:
        return None
    _check_error(payload)

    food = payload.get("food")
    if not isinstance(food, dict):
        return None

    servings = _normalise_servings((food.get("servings") or {}).get("serving"))
    return {
        "food_id": food.get("food_id"),
        "food_name": food.get("food_name"),
        "food_type": food.get("food_type"),
        "brand_name": food.get("brand_name"),
        "servings": servings,
    }


# ── Autocomplete ─────────────────────────────────────────────────────────────

async def autocomplete(expression: str, max_results: int = 6) -> list[str]:
    """Return up to max_results (≤10) autocomplete suggestions."""
    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            AUTOCOMPLETE_URL,
            params={
                "expression": expression,
                "max_results": min(max_results, 10),
                "format": "json",
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
        payload = resp.json()

    _check_error(payload)
    suggestions = payload.get("suggestions", {}).get("suggestion", [])
    if isinstance(suggestions, str):
        suggestions = [suggestions]
    return suggestions


# ── Static reference data (cached) ───────────────────────────────────────────

async def get_categories(region: str = "US") -> list[dict[str, Any]]:
    """All food categories — cached 24 h."""
    key = f"categories:{region}"
    cached = _cache_get(key)
    if cached is not None:
        return cached

    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            CATEGORIES_URL,
            params={"format": "json", "region": region},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        payload = resp.json()

    _check_error(payload)
    cats = payload.get("food_categories", {}).get("food_category", [])
    if isinstance(cats, dict):
        cats = [cats]
    _cache_set(key, cats)
    return cats


async def get_subcategories(food_category_id: int, region: str = "US") -> list[str]:
    """Subcategory name strings for a given category — cached 24 h."""
    key = f"subcats:{food_category_id}:{region}"
    cached = _cache_get(key)
    if cached is not None:
        return cached

    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            SUBCATEGORIES_URL,
            params={"food_category_id": food_category_id, "format": "json", "region": region},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        payload = resp.json()

    _check_error(payload)
    subs = payload.get("food_sub_categories", {}).get("food_sub_category", [])
    if isinstance(subs, str):
        subs = [subs]
    _cache_set(key, subs)
    return subs


async def search_recipes(
    query: str,
    *,
    page: int = 0,
    max_results: int = 20,
) -> dict[str, Any]:
    """Recipe search via recipes.search.v3 — returns the recipes payload.

    Recipes are always generic (no branded entries), so no region filter is applied.
    Response shape: {"recipe": [...], "page_number": "0", "total_results": "..."}
    Each recipe includes recipe_id, recipe_name, recipe_nutrition (calories/protein/
    carbohydrate/fat), number_of_servings, grams_per_portion, and recipe_image.
    """
    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            RECIPE_SEARCH_URL,
            params={
                "search_expression": query,
                "page_number": page,
                "max_results": min(max_results, 50),
                "format": "json",
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        payload = resp.json()

    _check_error(payload)
    return payload.get("recipes") or {}


async def get_recipe(recipe_id: str) -> Optional[dict[str, Any]]:
    """Full recipe detail via recipe.get.v2 — includes ingredients + nutrition."""
    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            RECIPE_URL,
            params={"recipe_id": recipe_id, "format": "json"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        payload = resp.json()

    if isinstance(payload.get("error"), dict) and payload["error"].get("code") == 211:
        return None
    _check_error(payload)
    recipe = payload.get("recipe")
    return recipe if isinstance(recipe, dict) else None


async def get_brands(
    starts_with: str,
    brand_type: str = "manufacturer",
    region: str = "US",
) -> list[str]:
    """Brand names beginning with starts_with — cached 24 h."""
    key = f"brands:{starts_with}:{brand_type}:{region}"
    cached = _cache_get(key)
    if cached is not None:
        return cached

    async with httpx.AsyncClient() as client:
        token = await _get_token(client)
        resp = await client.get(
            BRANDS_URL,
            params={
                "starts_with": starts_with,
                "brand_type": brand_type,
                "format": "json",
                "region": region,
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        payload = resp.json()

    _check_error(payload)
    brands = payload.get("food_brands", {}).get("food_brand", [])
    if isinstance(brands, str):
        brands = [brands]
    _cache_set(key, brands)
    return brands
