"""
Edamam Food Database API client — text search, barcode lookup, vision analysis.
All three modes use the same app_id/app_key (Food Database API, Vision tier).

Nutrient values are returned per 100g by Edamam; we scale to the default
serving weight before returning so callers get ready-to-display numbers.
"""
import base64
from typing import Optional

import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)

# Edamam nutrient codes (all values are per 100g in the API response)
_KCAL    = "ENERC_KCAL"
_PROTEIN = "PROCNT"
_FAT     = "FAT"
_CARBS   = "CHOCDF"
_FIBER   = "FIBTG"


def _scale_nutrients(food: dict, weight_g: float) -> dict:
    n = food.get("nutrients", {})
    f = weight_g / 100.0
    return {
        "calories":  round((n.get(_KCAL,    0) or 0) * f),
        "protein_g": round((n.get(_PROTEIN, 0) or 0) * f, 1),
        "fat_g":     round((n.get(_FAT,     0) or 0) * f, 1),
        "carbs_g":   round((n.get(_CARBS,   0) or 0) * f, 1),
        "fiber_g":   round((n.get(_FIBER,   0) or 0) * f, 1),
    }


def _normalize_hint(hint: dict) -> dict:
    """Convert a single 'hints[]' entry to our standard food result shape."""
    food     = hint.get("food", {})
    measures = hint.get("measures", [])
    # Use first measure weight for serving; fall back to 100g
    default_weight = 100.0
    if measures:
        default_weight = float(measures[0].get("weight") or 100.0)
    macros = _scale_nutrients(food, default_weight)
    return {
        "food_id":          food.get("foodId", ""),
        "label":            food.get("label", ""),
        "brand":            food.get("brand"),
        "category":         food.get("category", ""),
        "image":            food.get("image"),
        "serving_weight_g": default_weight,
        "measures": [
            {"label": m.get("label", ""), "weight_g": m.get("weight")}
            for m in measures[:6]
        ],
        **macros,
    }


class EdamamClient:
    def __init__(self) -> None:
        self._app_id  = settings.EDAMAM_APP_ID
        self._app_key = settings.EDAMAM_APP_KEY
        self._base    = settings.EDAMAM_BASE_URL.rstrip("/")
        self._auth    = {"app_id": self._app_id, "app_key": self._app_key}

    def _assert_configured(self) -> None:
        if not (self._app_id and self._app_key):
            raise RuntimeError(
                "EDAMAM_APP_ID and EDAMAM_APP_KEY must be set in .env"
            )

    async def search(self, query: str, limit: int = 10) -> dict:
        """Free-text / NLP food search. Returns up to `limit` matching foods."""
        self._assert_configured()
        params = {**self._auth, "ingr": query}
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{self._base}/parser", params=params)
            r.raise_for_status()
            data = r.json()
        hints = data.get("hints", [])[:limit]
        return {
            "query":  query,
            "parsed": [_normalize_hint(h) for h in hints],
            "_raw":   data,
        }

    async def lookup_barcode(self, upc: str) -> dict:
        """UPC / EAN barcode lookup — returns the exact branded product."""
        self._assert_configured()
        params = {**self._auth, "upc": upc}
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{self._base}/parser", params=params)
            r.raise_for_status()
            data = r.json()
        hints = data.get("hints", [])
        if not hints:
            return {"upc": upc, "found": False, "_raw": data}
        return {"upc": upc, "found": True, "food": _normalize_hint(hints[0]), "_raw": data}

    async def analyze_image(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> dict:
        """
        Vision tier — identify food items in a photo.
        Requires Food Database API with Vision tier enabled on the Edamam dashboard.
        """
        self._assert_configured()
        image_b64 = base64.b64encode(image_bytes).decode("utf-8")
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{self._base}/food-image",
                params=self._auth,
                json={"image": image_b64},
            )
            r.raise_for_status()
            data = r.json()
        hints = data.get("hints", [])
        return {
            "found": bool(hints),
            "items": [_normalize_hint(h) for h in hints],
            "_raw":  data,
        }


_client: Optional[EdamamClient] = None


def get_edamam_client() -> EdamamClient:
    global _client
    if _client is None:
        _client = EdamamClient()
    return _client
