"""January AI Nutrition Intelligence API client — server-side proxy.

All calls made here because the sk- partner API key is backend-only
(January's docs forbid shipping it to devices). Same pattern as
fatsecret_client.py.

Endpoints used (base https://partners.january.ai):
  - POST /v1.2/food-analysis/image  — photo → detections with catalog ids
  - GET  /v1.2/foods                — text search, results carry glycemic_index
  - GET  /v1.2/foods/barcode/{code} — exact barcode → one Food
  - POST /v1.2/glucose/predictions  — catalog food ids → 2h glucose curve

Glucose predictions are stateless on January's side (nothing stored).
Meal photos DO transit January's servers — key stays unset in production
until image-retention terms are verified for our tier.
"""
import base64
from typing import Any, Optional

import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)

BASE = "https://partners.january.ai"


class JanuaryUnavailable(Exception):
    """Reachable but refused — bad key, out of credits, or rate limited."""


def is_configured() -> bool:
    """Whether January can be called at all — search, glucose estimate."""
    return bool(settings.JANUARY_API_KEY)


def photo_enabled() -> bool:
    """Whether a user's meal photo may be sent to January.

    Deliberately stricter than [is_configured]. The key alone used to gate the
    image path too, so enabling food search silently started uploading photos
    to a third party — a decision that belongs to whoever verified the
    retention terms, not to whoever wanted search.
    """
    return is_configured() and settings.JANUARY_PHOTO_ENABLED


def _headers() -> dict:
    return {"Authorization": f"Bearer {settings.JANUARY_API_KEY}"}


# ── Pure mappers ─────────────────────────────────────────────────────────────

# January nutrient key → our macro key. Values arrive as {value, unit} with
# canonical units (g, mg, kcal); mg is converted to g defensively.
_NUTRIENT_MAP = {
    "calories": "calories",
    "protein": "protein_g",
    "carbohydrates": "carbs_g",
    "total_fat": "fat_g",
    "fiber": "fiber_g",
}


def _amount(nutrients: dict, key: str) -> float:
    entry = nutrients.get(key) or {}
    value = entry.get("value")
    if not isinstance(value, (int, float)):
        return 0.0
    if entry.get("unit") == "mg":
        return value / 1000.0
    return float(value)


def nutrients_to_macros(nutrients: dict) -> dict:
    """January Nutrients object → our flat macro dict."""
    out: dict[str, Any] = {}
    for src, dst in _NUTRIENT_MAP.items():
        out[dst] = _amount(nutrients or {}, src)
    out["calories"] = int(round(out["calories"]))
    return out


def analysis_to_meal(result: dict, meal_type: str) -> dict:
    """FoodAnalysisResult → the meal dict shape /api/media/photo-meal returns.

    Adds `january_foods`: the {food_id, serving_id, quantity} selections the
    glucose endpoint needs, for detections that matched the catalog. The app
    passes them back verbatim on a GI-button tap.
    """
    items = []
    january_foods = []
    for det in result.get("detections") or []:
        food = det.get("food") or {}
        macros = nutrients_to_macros(food.get("nutrients") or {})
        servings = food.get("servings") or []
        serving = servings[0] if servings else {}
        # January already tells us the serving size here (it's what
        # `serving_id`/`quantity` below are keyed off) — it just never made it
        # into the item the app renders, so "1 cup (240g)" only ever existed
        # server-side and the UI had nothing but a bare x1/x1.5 multiplier
        # to show.
        item = {"name": food.get("name") or "Unknown item", **macros}
        quantity = serving.get("quantity") or 1
        unit = serving.get("unit")
        grams = serving.get("weight_grams")
        if unit:
            item["serving_description"] = (
                f"{quantity} {unit}" if quantity != 1 else str(unit)
            )
        if isinstance(grams, (int, float)) and grams > 0:
            item["serving_grams"] = grams
        items.append(item)
        if food.get("id") and serving.get("id"):
            january_foods.append({
                "food_id": food["id"],
                "serving_id": serving["id"],
                "quantity": serving.get("quantity") or 1,
            })

    totals = nutrients_to_macros(result.get("total_nutrients") or {})
    return {
        "meal_type": meal_type,
        "items": items,
        "estimated_calories": totals["calories"],
        "protein_g": totals["protein_g"],
        "carbs_g": totals["carbs_g"],
        "fat_g": totals["fat_g"],
        "fiber_g": totals["fiber_g"],
        "notes": result.get("meal_name") or "",
        "january_foods": january_foods,
    }


# ── HTTP calls ───────────────────────────────────────────────────────────────

def _raise_if_refused(resp: httpx.Response) -> None:
    if resp.status_code in (401, 403, 429):
        try:
            code = resp.json().get("code", "")
        except Exception:
            code = ""
        raise JanuaryUnavailable(f"January refused ({resp.status_code} {code})")
    resp.raise_for_status()


async def _request(method: str, path: str, *,
                   client: Optional[httpx.AsyncClient] = None,
                   timeout: float = 10.0, **kwargs) -> httpx.Response:
    if client is not None:
        return await client.request(method, path, **kwargs)
    async with httpx.AsyncClient(
        base_url=BASE, headers=_headers(), timeout=timeout
    ) as c:
        return await c.request(method, path, **kwargs)


async def analyze_image(image_bytes: bytes, mime_type: str,
                        client: Optional[httpx.AsyncClient] = None) -> dict:
    """POST a food photo; returns the raw FoodAnalysisResult."""
    b64 = base64.b64encode(image_bytes).decode()
    resp = await _request(
        "POST", "/v1.2/food-analysis/image",
        json={"image": f"data:{mime_type};base64,{b64}"},
        client=client, timeout=15.0,
        headers=_headers() if client is not None else None,
    )
    _raise_if_refused(resp)
    return resp.json()


async def search_foods(query: str, limit: int = 15,
                       client: Optional[httpx.AsyncClient] = None) -> list:
    resp = await _request(
        "GET", "/v1.2/foods",
        params={"query": query, "limit": limit},
        client=client,
        headers=_headers() if client is not None else None,
    )
    _raise_if_refused(resp)
    return resp.json().get("items") or []


async def predict_glucose(user_profile: dict, foods: list, start_time: str,
                          timezone_name: str,
                          client: Optional[httpx.AsyncClient] = None) -> dict:
    """Predict the 2-hour glucose curve for a meal of catalog foods."""
    resp = await _request(
        "POST", "/v1.2/glucose/predictions",
        json={
            "user_profile": user_profile,
            "foods": foods,
            "start_time": start_time,
            "timezone": timezone_name,
        },
        client=client, timeout=20.0,
        headers=_headers() if client is not None else None,
    )
    _raise_if_refused(resp)
    return resp.json()
