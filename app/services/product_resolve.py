"""One path from whatever the member has to an ingredient list the app scores.

    barcode ─▶ our cache ─▶ Open Beauty Facts ─▶ DailyMed (OTC) ─▶ UPCitemdb name ─┐
    name / brand (typed, or read off the front of the pack) ──────────────────────┴▶ cache by name ─▶ web search
    nothing found ─▶ next_step: snap the ingredient list (or type the name)

Every answer has one shape (see `Resolved`), whichever source gave it, and
every list found is cached (under the barcode, or 'name:<md5>' when there is
none) so the next scan of the same product is instant. A label photo is a
separate endpoint (/api/personal-care/extract) because it is a file upload;
its result is cached into the same table, so this path finds it next time.

The app scores on the phone from the published ruleset, whatever the source;
`source` and `source_url` only tell the member where the list came from.
"""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import asdict, dataclass, field
from typing import Optional

import structlog

from app.services import dailymed_client, obf_client, pc_products, upc_client, usda_client, web_product_search

logger = structlog.get_logger(__name__)

SOURCE_LABEL = {
    "obf": "Open Beauty Facts",
    "dailymed": "DailyMed (NIH)",
    "gemini": "your photo of the label",
    "web": None,  # the site's own domain
}

MSG_SNAP = "We couldn't find this one. Snap the ingredient list on the back of the pack (no need to include the barcode)."
MSG_NAME = "We couldn't find this one. Type the brand and product name, or snap the front of the pack, and we'll look it up."
MSG_BOTH = "We couldn't find this one yet. Snap the ingredient list, or tell us the brand and product name and we'll look it up."


@dataclass
class Resolved:
    status: str                       # "found" | "need_input"
    domain: str = "personal_care"
    product: Optional[dict] = None    # barcode, name, brand, category, ingredients_raw, ingredients, source, source_label, source_url
    # What we know without ingredients: {name, brand, from}. `from` says who
    # named it: "obf" means a personal care catalogue knows the product;
    # "upcitemdb" is any barcode's name and may well be a food.
    hint: Optional[dict] = None
    next_step: Optional[str] = None   # None | "snap_label" | "find_by_name"
    message: Optional[str] = None
    tried: list[str] = field(default_factory=list)

    def json(self) -> dict:
        return asdict(self)


def name_key(name: Optional[str], brand: Optional[str]) -> str:
    """Cache key for a product known only by name."""
    raw = f"{(brand or '').strip().lower()}|{(name or '').strip().lower()}"
    return "name:" + hashlib.md5(raw.encode()).hexdigest()


def _product(code: Optional[str], name, brand, category, text: str, toks: list[str], source: str,
             source_url: Optional[str], source_domain: Optional[str] = None) -> dict:
    return {
        "barcode": code if code and not code.startswith("name:") else None,
        "name": name, "brand": brand, "category": category or "other",
        "ingredients_raw": text, "ingredients": toks,
        "source": source,
        "source_label": SOURCE_LABEL.get(source) or source_domain or source,
        "source_url": source_url,
    }


def _from_cache_row(row: dict) -> Optional[dict]:
    toks = row.get("ingredients") or []
    if len(toks) < pc_products.MIN_INGREDIENTS:
        return None
    url = row.get("source_url")
    domain = web_product_search._domain(url) if url else None
    return _product(row.get("barcode"), row.get("name"), row.get("brand"), row.get("category"),
                    row.get("ingredients_raw") or "", toks, row.get("source") or "obf", url, domain)


def _cached_by_barcode(code: str) -> Optional[dict]:
    try:
        from app.core import database  # noqa: PLC0415
        res = database.get_supabase().table("pc_products").select("*").eq("barcode", code).limit(1).execute()
        rows = res.data or []
        return _from_cache_row(rows[0]) if rows else None
    except Exception as e:  # noqa: BLE001
        logger.warning("resolve.cache_failed", error=str(e))
        return None


async def _save(code: str, p: dict) -> None:
    await asyncio.to_thread(pc_products.write_back, code, p["name"], p["brand"], p["category"],
                            p["ingredients_raw"], p["ingredients"], p["source"], p.get("source_url"))


async def _by_name(name: str, brand: Optional[str], tried: list[str], barcode: Optional[str],
                   allow_web: bool = True) -> Optional[dict]:
    """Our cache by name, then the web. Cached under the barcode when there is one."""
    tried.append("cache_name")
    row = await asyncio.to_thread(pc_products.find_by_name, name, brand)
    if row:
        p = _from_cache_row(row)
        if p:
            return p
    if not allow_web:
        return None
    tried.append("web")
    query = f"{brand} {name}" if brand and brand.lower() not in name.lower() else name
    found = await web_product_search.find(query, domain="personal_care")
    if not found:
        return None
    toks = pc_products.tokens(found["ingredients_raw"])
    if len(toks) < pc_products.MIN_INGREDIENTS:
        return None
    category = found["category"] if found["category"] in pc_products.CATEGORIES else "other"
    p = _product(barcode, found["name"] or name, found["brand"] or brand, category,
                 found["ingredients_raw"], toks, "web", found["source_url"], found["source_domain"])
    await _save(barcode or name_key(p["name"], p["brand"]), p)
    return p


async def resolve_personal_care(*, barcode: Optional[str] = None, name: Optional[str] = None,
                                brand: Optional[str] = None, allow_web: bool = True) -> Resolved:
    tried: list[str] = []
    code = pc_products.valid_barcode(barcode)
    hint: Optional[dict] = None

    if code:
        tried.append("cache")
        hit = await asyncio.to_thread(_cached_by_barcode, code)
        if hit:
            return Resolved("found", product=hit, tried=tried)

        tried.append("obf")
        try:
            obf = await obf_client.lookup(code)
        except obf_client.ObfUnavailable:
            obf = None
        if obf:
            toks = pc_products.tokens(obf.get("ingredients_text"))
            hint = {"name": obf.get("name"), "brand": obf.get("brand"), "from": "obf"}
            if len(toks) >= pc_products.MIN_INGREDIENTS:
                p = _product(code, obf["name"], obf["brand"], obf["category"], obf["ingredients_text"], toks,
                             "obf", f"https://world.openbeautyfacts.org/product/{code}")
                await _save(code, p)
                return Resolved("found", product=p, tried=tried)

        tried.append("dailymed")
        dm = await dailymed_client.lookup(code)
        if dm:
            toks = pc_products.tokens(dm["ingredients_raw"])
            if len(toks) >= pc_products.MIN_INGREDIENTS:
                p = _product(code, (hint or {}).get("name") or dm["name"], (hint or {}).get("brand"), "other",
                             dm["ingredients_raw"], toks, "dailymed", dm["source_url"])
                await _save(code, p)
                return Resolved("found", product=p, tried=tried)

        if not (name or (hint and hint.get("name"))):
            tried.append("upcitemdb")
            named = await upc_client.name_for(code)
            if named:
                hint = {**(hint or {}), **{k: v for k, v in named.items() if v}, "from": "upcitemdb"}

    name = (name or (hint or {}).get("name") or "").strip() or None
    brand = (brand or (hint or {}).get("brand") or "").strip() or None
    if name:
        try:
            p = await _by_name(name, brand, tried, code, allow_web)
        except web_product_search.SearchBusy:
            p = None
            tried.append("web_busy")
        if p:
            return Resolved("found", product=p, hint=hint, tried=tried)
        # We know what it is but nobody publishes its list: the label is the way.
        return Resolved("need_input", hint={"name": name, "brand": brand, "from": (hint or {}).get("from") or "member"},
                        next_step="snap_label",
                        message=MSG_SNAP, tried=tried)

    return Resolved("need_input", hint=hint, next_step="find_by_name" if not code else "snap_label",
                    message=MSG_NAME if not code else MSG_BOTH, tried=tried)


# ── Food ────────────────────────────────────────────────────────────────────
#
#     barcode ─▶ USDA Branded Foods ─▶ UPCitemdb name ─┐
#     name / brand ─────────────────────────────────────┴▶ USDA by name ─▶ web search
#
# The app asks its own food sources first (our foods table, Open Food Facts,
# FatSecret) and comes here when they miss. The app scores and caches a food
# itself, so nothing is written here. A food needs nutrition to be scored:
# a web page without it is not an answer.

FOOD_MSG_SNAP = "We couldn't find this one. Snap the Nutrition Facts panel (no need to include the barcode)."


async def resolve_food(*, barcode: Optional[str] = None, name: Optional[str] = None,
                       brand: Optional[str] = None, allow_web: bool = True) -> Resolved:
    tried: list[str] = []
    code = pc_products.valid_barcode(barcode)
    hint: Optional[dict] = None

    if code:
        tried.append("usda")
        p = await usda_client.by_barcode(code)
        if p:
            return Resolved("found", domain="food", product=p, tried=tried)
        if not name:
            tried.append("upcitemdb")
            named = await upc_client.name_for(code)
            if named:
                hint = {**{k: v for k, v in named.items() if v}, "from": "upcitemdb"}

    name = (name or (hint or {}).get("name") or "").strip() or None
    brand = (brand or (hint or {}).get("brand") or "").strip() or None
    if name and allow_web:
        tried.append("usda_name")
        p = await usda_client.by_name(name, brand)
        if p:
            return Resolved("found", domain="food", product={**p, "barcode": code or p.get("barcode")}, tried=tried)
        tried.append("web")
        query = f"{brand} {name}" if brand and brand.lower() not in name.lower() else name
        try:
            found = await web_product_search.find(query, domain="food")
        except web_product_search.SearchBusy:
            found = None
            tried.append("web_busy")
        if found and (found.get("per_100g") or {}).get("calories") is not None:
            return Resolved("found", domain="food", product={
                "barcode": code, "name": found["name"] or name, "brand": found["brand"] or brand,
                "ingredients_raw": found["ingredients_raw"], "per_100g": found["per_100g"],
                "source": "web", "source_label": found["source_domain"], "source_url": found["source_url"],
            }, tried=tried)

    return Resolved("need_input", domain="food",
                    hint={"name": name, "brand": brand, "from": (hint or {}).get("from") or ("member" if name else None)} if name else hint,
                    next_step="snap_label", message=FOOD_MSG_SNAP, tried=tried)

