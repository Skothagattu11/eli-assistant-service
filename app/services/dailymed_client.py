"""NIH DailyMed: a barcode on an over-the-counter product → its official label
ingredients (active and inactive).

US OTC products regulated as drugs (sunscreen, fluoride toothpaste,
antiperspirant, dandruff and acne products) carry their National Drug Code in
the UPC: a UPC-A starting with 3 holds the 10-digit NDC in digits 2-11. The
NDC's hyphens are not printed, so each of the three NDC shapes (4-4-2, 5-3-2,
5-4-1) is tried against DailyMed until one matches. Public API, no key:
https://dailymed.nlm.nih.gov/dailymed/app-support-web-services.cfm
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Optional

import httpx
import structlog

logger = structlog.get_logger(__name__)

BASE = "https://dailymed.nlm.nih.gov/dailymed/services/v2"
TIMEOUT = 8.0
_NS = {"v3": "urn:hl7-org:v3"}
_ACTIVE = {"ACTIB", "ACTIM", "ACTIR"}


def ndc_candidates(barcode: str) -> list[str]:
    """The hyphenated NDCs a scanned code could hold; empty when it can't be one."""
    digits = re.sub(r"\D", "", barcode or "")
    if len(digits) == 13 and digits.startswith("0"):
        digits = digits[1:]  # EAN-13 form of a UPC-A
    if len(digits) != 12 or not digits.startswith("3"):
        return []
    n = digits[1:11]
    return [f"{n[:4]}-{n[4:8]}-{n[8:]}", f"{n[:5]}-{n[5:8]}-{n[8:]}", f"{n[:5]}-{n[5:9]}-{n[9:]}"]


def parse_spl(xml_text: str) -> Optional[dict]:
    """Name, active and inactive ingredients from an SPL document, in label order."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    product = root.find(".//v3:manufacturedProduct/v3:manufacturedProduct", _NS)
    if product is None:
        product = root.find(".//v3:manufacturedProduct", _NS)
    if product is None:
        return None
    name = (product.findtext("v3:name", default="", namespaces=_NS) or "").strip()
    active: list[str] = []
    inactive: list[str] = []
    for ing in product.findall("v3:ingredient", _NS):
        sub = (ing.findtext("v3:ingredientSubstance/v3:name", default="", namespaces=_NS) or "").strip()
        if not sub:
            continue
        (active if ing.get("classCode") in _ACTIVE else inactive).append(sub)
    if not active and not inactive:
        return None
    return {"name": name or None, "active": active, "inactive": inactive}


async def lookup(barcode: str, *, client: Optional[httpx.AsyncClient] = None) -> Optional[dict]:
    """{name, brand, ingredients_raw, source_url} for an OTC barcode, or None."""
    candidates = ndc_candidates(barcode)
    if not candidates:
        return None
    own = client is None
    c = client or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        for ndc in candidates:
            try:
                r = await c.get(f"{BASE}/spls.json", params={"ndc": ndc})
                rows = (r.json() or {}).get("data") or [] if r.status_code == 200 else []
            except Exception as e:  # noqa: BLE001
                logger.info("dailymed.search_failed", ndc=ndc, error=str(e))
                continue
            if not rows:
                continue
            setid = rows[0].get("setid")
            if not setid:
                continue
            try:
                doc = await c.get(f"{BASE}/spls/{setid}.xml")
            except Exception as e:  # noqa: BLE001
                logger.info("dailymed.spl_failed", setid=setid, error=str(e))
                return None
            spl = parse_spl(doc.text) if doc.status_code == 200 else None
            if not spl:
                return None
            # Actives first, as a Drug Facts panel lists them; then the rest.
            items = spl["active"] + spl["inactive"]
            return {
                "name": spl["name"] or rows[0].get("title"),
                "brand": None,
                "ingredients_raw": ", ".join(items),
                "source_url": f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={setid}",
            }
        return None
    finally:
        if own:
            await c.aclose()
