"""Open Beauty Facts client — barcode → name, brand, category, ingredient text.

Open Beauty Facts is Open Food Facts' sister database for cosmetics, with the
same API shape and no key. It is the only product source for the personal
care scan besides Gemini reading the pack (spec §2).

LICENSE: OBF data is ODbL. Rows written from it carry source='obf', and the app
shows "Data: Open Beauty Facts" on cards built from them.

ETIQUETTE: OFF/OBF ask every client to send a User-Agent naming the app and a
contact address, so they can reach us before rate-limiting us.
"""
from __future__ import annotations

from typing import Optional

import httpx
import structlog

logger = structlog.get_logger(__name__)

USER_AGENT = "EntropyLifestyle-PersonalCare/1.0 (contact@example.com)"
_FIELDS = "code,product_name,product_name_en,brands,categories_tags,ingredients_text,ingredients_text_en"
_URL = "https://world.openbeautyfacts.org/api/v2/product/{barcode}?fields=" + _FIELDS
TIMEOUT_S = 8.0


class ObfUnavailable(Exception):
    """OBF could not be reached or answered with a server error. Distinct from
    "not found": a miss means "ask the user to snap the label", an outage means
    "try again"."""


# Ordered: the first matching rule wins, so specific patterns come before the
# general ones they would otherwise lose to ("lip-balms" before "balms",
# "face-cleansers" before "face-care"). Matched against OBF category tags with
# the "en:" prefix stripped.
_CATEGORY_RULES: list[tuple[tuple[str, ...], str]] = [
    (("toothpaste", "dentifrice"), "oral_paste"),
    (("mouthwash", "mouth-rinse", "mouth-wash"), "oral_rinse"),
    (("sunscreen", "sun-protection", "sun-cream", "sun-care", "spf"), "sunscreen"),
    (("deodorant", "antiperspirant"), "deodorant"),
    (("lip-balm", "lipstick", "lip-care", "lip-gloss", "lips"), "lip"),
    (("shampoo", "conditioner", "hair-mask", "hair-wash"), "hair_rinse_off"),
    (("hair-oil", "hair-serum", "leave-in", "hair-spray", "hair-styling", "hair-gel",
      "hair-cream", "hair-care"), "hair_leave_on"),
    # Body before the generic "cleanser" so "Body Cleanser" is not a face product.
    (("shower-gel", "body-wash", "body-cleanser", "hand-wash", "soap", "bath", "shower"), "body_rinse_off"),
    (("face-cleanser", "facial-cleanser", "face-wash", "cleansing-gel", "cleansing-foam",
      "micellar", "make-up-remover", "makeup-remover", "facial-scrub", "cleanser", "cleansing"),
     "face_rinse_off"),
    (("face-cream", "facial-cream", "serum", "moisturi", "eye-cream", "face-care",
      "facial-care", "day-cream", "night-cream", "face-mask", "toner"), "face_leave_on"),
    (("body-lotion", "body-cream", "hand-cream", "body-milk", "body-butter", "body-oil",
      "body-care", "hand-care", "foot-care"), "body_leave_on"),
]


def map_category(tags: list[str] | None, product_name: Optional[str] = None) -> str:
    """OBF categories_tags → pc_products.category, falling back to the product
    name. 'other' when nothing fits: the app then asks the user (leave on /
    rinse off / oral) rather than guess.

    The name fallback matters: live OBF data often carries only generic tags
    ("nl:Beauty", "en:open-beauty-facts") while the name says "Hydrating
    Cleanser" or "Triple action mint toothpaste".
    """
    def match(names: list[str]) -> Optional[str]:
        for needles, category in _CATEGORY_RULES:
            for name in names:
                if any(n in name for n in needles):
                    return category
        return None

    from_tags = match([t.split(":", 1)[-1].lower() for t in (tags or [])])
    if from_tags:
        return from_tags
    if product_name:
        from_name = match(["-".join(product_name.lower().split())])
        if from_name:
            return from_name
    return "other"


def _first(*values: Optional[str]) -> Optional[str]:
    for v in values:
        if v and v.strip():
            return v.strip()
    return None


async def lookup(barcode: str, *, client: Optional[httpx.AsyncClient] = None) -> Optional[dict]:
    """The product, or None if OBF does not know the barcode.

    Returns {barcode, name, brand, category, ingredients_text} — ingredients_text
    may be None (OBF has the product but nobody entered its ingredients).
    Raises ObfUnavailable on network errors and 5xx.
    """
    url = _URL.format(barcode=barcode)
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT}) as c:
                resp = await c.get(url)
        else:
            resp = await client.get(url, headers={"User-Agent": USER_AGENT})
    except httpx.HTTPError as e:
        raise ObfUnavailable(str(e)) from e

    if resp.status_code == 404:
        return None
    if resp.status_code >= 500 or resp.status_code == 429:
        raise ObfUnavailable(f"status {resp.status_code}")
    if resp.status_code != 200:
        return None

    body = resp.json()
    if body.get("status") != 1 or not isinstance(body.get("product"), dict):
        return None
    p = body["product"]
    brands = _first(p.get("brands"))
    name = _first(p.get("product_name_en"), p.get("product_name"))
    return {
        "barcode": barcode,
        "name": name,
        # OBF stores brands comma-separated, owner first.
        "brand": brands.split(",")[0].strip() if brands else None,
        "category": map_category(p.get("categories_tags"), name),
        "ingredients_text": _first(p.get("ingredients_text_en"), p.get("ingredients_text")),
    }
