"""A product's ingredients from the web: Gemini with Google Search grounding.

Recall from the model's memory stays forbidden (pc_extract.py): a remembered
list looks right and is often wrong. Here the model searches, and an answer is
kept only when the site it quotes is one of the pages Google returned for
that search (the response's grounding metadata). No grounding, no answer.

Personal care: the full INCI list. Food: the ingredient statement and, when
the page has it, nutrition per 100 g. Vertex only, through the privacy
gateway like every other Gemini call here.
"""
from __future__ import annotations

import asyncio
import re
from typing import Optional

import structlog
from google.genai import types

from app.services.gemini_client import FLASH, extract_json, get_client, make_config

logger = structlog.get_logger(__name__)

MIN_ITEMS = 3

PROMPT = """Find the full ingredient list of this exact product using Google Search.

Product: {query}
Kind: {kind}

Rules:
- Use only what a page you found says. Never fill in from memory.
- It must be this exact product and variant (scent, SPF, flavour, size don't change the list unless the page says so).
- Prefer the brand's own site, then large retailers, then ingredient databases.
- Copy the list in the page's order, comma-separated, without "Ingredients:".
{food_rule}
Answer with JSON only:
{{"found": true|false, "name": "...", "brand": "...", "category": "...",
  "ingredients": "...", "source_domain": "example.com", "source_url": "https://...",
  "same_product": true|false{food_fields}}}
"found" is false when no page gives the full list for this product."""

FOOD_RULE = '- Also copy nutrition per 100 g if the page gives it (kcal, protein, carbs, fat, fiber, sugar, sodium mg).'
FOOD_FIELDS = ',\n  "per_100g": {"calories": n, "protein": n, "carbs": n, "fat": n, "fiber": n, "sugar": n, "sodium_mg": n} | null'

PC_CATEGORIES = (
    "face_leave_on, face_rinse_off, body_leave_on, body_rinse_off, hair_leave_on, hair_rinse_off, "
    "oral_paste, oral_rinse, lip, sunscreen, deodorant, other"
)


class SearchBusy(Exception):
    """Vertex throttled; the caller may retry."""


def _domain(value: Optional[str]) -> str:
    v = (value or "").strip().lower()
    v = re.sub(r"^https?://", "", v).split("/")[0]
    return v[4:] if v.startswith("www.") else v


def grounded_domains(response) -> set[str]:
    """The sites Google returned for this answer (grounding chunk titles are domains)."""
    out: set[str] = set()
    try:
        for cand in response.candidates or []:
            meta = getattr(cand, "grounding_metadata", None)
            for chunk in getattr(meta, "grounding_chunks", None) or []:
                web = getattr(chunk, "web", None)
                if web is None:
                    continue
                for v in (getattr(web, "title", None), getattr(web, "domain", None)):
                    d = _domain(v)
                    if d:
                        out.add(d)
    except Exception:  # noqa: BLE001
        pass
    return out


def accept(parsed: dict, domains: set[str]) -> Optional[dict]:
    """The answer if it is grounded and complete, else None."""
    if not isinstance(parsed, dict) or not parsed.get("found") or parsed.get("same_product") is False:
        return None
    text = (parsed.get("ingredients") or "").strip()
    text = re.sub(r"^\s*ingredients\s*:\s*", "", text, flags=re.I)
    if len([p for p in re.split(r"[,;]", text) if p.strip()]) < MIN_ITEMS:
        return None
    d = _domain(parsed.get("source_domain") or parsed.get("source_url"))
    # The cited site must be one Google actually returned; a subdomain counts.
    if not d or not any(d == g or d.endswith("." + g) or g.endswith("." + d) for g in domains):
        logger.info("web_search.ungrounded", cited=d, grounded=sorted(domains)[:6])
        return None
    url = (parsed.get("source_url") or "").strip()
    return {
        "name": (parsed.get("name") or "").strip() or None,
        "brand": (parsed.get("brand") or "").strip() or None,
        "category": (parsed.get("category") or "").strip() or None,
        "ingredients_raw": text,
        "source_domain": d,
        # The page itself when it is on the cited site, else the site.
        "source_url": url if url.startswith("http") and (_domain(url) == d or _domain(url).endswith("." + d)) else f"https://{d}",
        "per_100g": parsed.get("per_100g") if isinstance(parsed.get("per_100g"), dict) else None,
    }


async def find(query: str, *, domain: str) -> Optional[dict]:
    """Search the web for `query`'s ingredients. None when nothing grounded was found.
    Raises SearchBusy when Vertex is throttled."""
    food = domain == "food"
    prompt = PROMPT.format(
        query=query.strip()[:200],
        kind=("packaged food or drink" if food else f"personal care product (category one of: {PC_CATEGORIES})"),
        food_rule=FOOD_RULE if food else "",
        food_fields=FOOD_FIELDS if food else "",
    )
    config = make_config(
        temperature=0, max_tokens=2048,
        tools=[types.Tool(google_search=types.GoogleSearch())],
    )
    client = get_client()
    last: Optional[Exception] = None
    for delay in (1.0, 3.0, 0.0):
        try:
            response = await client.aio.models.generate_content(model=FLASH, contents=[prompt], config=config)
            parsed = extract_json(response.text or "")
            return accept(parsed, grounded_domains(response))
        except Exception as e:  # noqa: BLE001
            last = e
            if "RESOURCE_EXHAUSTED" not in str(e) and "429" not in str(e):
                logger.warning("web_search.failed", error=str(e))
                return None
            if delay:
                await asyncio.sleep(delay)
    raise SearchBusy(str(last))
