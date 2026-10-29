"""pc_products cache helpers shared by every endpoint that resolves a personal
care product (OBF proxy, /api/personal-care/extract, /api/media/extract-label).

One place decides what counts as a usable ingredient list and how a read is
written back, so a product cached from a barcode lookup and one cached from a
photo are indistinguishable to the next scan.
"""
from __future__ import annotations

import re
from typing import Optional

import structlog

from app.core import database
from app.services.pc_normalizer import parse

logger = structlog.get_logger(__name__)

# Fewer parsed ingredients than this is junk, not a list (live OBF has entries
# whose "ingredients" are just "Toothpaste").
MIN_INGREDIENTS = 3

CATEGORIES = {
    "face_leave_on", "face_rinse_off", "body_leave_on", "body_rinse_off",
    "hair_leave_on", "hair_rinse_off", "oral_paste", "oral_rinse",
    "lip", "sunscreen", "deodorant", "other",
}

_BARCODE = re.compile(r"^\d{8,14}$")


def tokens(text: Optional[str]) -> list[str]:
    return [p.raw for p in parse(text)] if text else []


def valid_barcode(value: Optional[str]) -> Optional[str]:
    digits = "".join(ch for ch in (value or "") if ch.isdigit())
    return digits if _BARCODE.match(digits) else None


def write_back(barcode: str, name, brand, category: str, text: str, toks: list[str], source: str,
               source_url: Optional[str] = None) -> bool:
    """Cache the product so the next scan of this barcode is a Supabase hit.
    Best-effort: a failed write must not fail the scan that triggered it."""
    try:
        database.get_supabase().rpc("upsert_pc_product", {
            "p_barcode": barcode, "p_name": name, "p_brand": brand,
            "p_category": category if category in CATEGORIES else "other",
            "p_ingredients_raw": text, "p_ingredients": toks, "p_source": source,
            "p_source_url": source_url,
        }).execute()
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("pc_products.write_back_failed", barcode=barcode, source=source, error=str(e))
        return False


def find_by_name(name: str, brand: Optional[str]) -> Optional[dict]:
    try:
        res = database.get_supabase().rpc("find_pc_product_by_name", {"p_name": name, "p_brand": brand}).execute()
        rows = res.data or []
        return rows[0] if rows else None
    except Exception as e:  # noqa: BLE001
        logger.warning("pc_products.name_lookup_failed", error=str(e))
        return None
