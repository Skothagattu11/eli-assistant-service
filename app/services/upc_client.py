"""UPCitemdb: a barcode → the product's name and brand (no ingredients).

Used when no product database has a barcode: knowing it is "CeraVe Hydrating
Facial Cleanser" lets the web search look for its ingredients without the
member typing a word. Trial endpoint, no key, ~100 lookups a day per IP;
UPCITEMDB_KEY switches to the paid endpoint.
"""
from __future__ import annotations

import os
import re
from typing import Optional

import httpx
import structlog

logger = structlog.get_logger(__name__)

TRIAL = "https://api.upcitemdb.com/prod/trial/lookup"
PAID = "https://api.upcitemdb.com/prod/v1/lookup"
TIMEOUT = 6.0


async def name_for(barcode: str, *, client: Optional[httpx.AsyncClient] = None) -> Optional[dict]:
    """{name, brand} for a barcode, or None (unknown, rate-limited or down)."""
    digits = re.sub(r"\D", "", barcode or "")
    if not 8 <= len(digits) <= 14:
        return None
    key = os.getenv("UPCITEMDB_KEY")
    headers = {"user_key": key, "key_type": "3scale"} if key else {}
    own = client is None
    c = client or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        r = await c.get(PAID if key else TRIAL, params={"upc": digits}, headers=headers)
        if r.status_code != 200:
            logger.info("upcitemdb.miss", status=r.status_code)
            return None
        items = (r.json() or {}).get("items") or []
        if not items:
            return None
        it = items[0]
        title = (it.get("title") or "").strip()
        if not title:
            return None
        return {"name": title, "brand": (it.get("brand") or "").strip() or None}
    except Exception as e:  # noqa: BLE001
        logger.info("upcitemdb.failed", error=str(e))
        return None
    finally:
        if own:
            await c.aclose()
