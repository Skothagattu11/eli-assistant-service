"""Gemini: photo of a personal care product → its printed ingredient list.

Transcription only. Gemini never scores, rates or judges here — the app scores
on-device from the ruleset, so a verdict means the same thing whether the
ingredients came from Open Beauty Facts or from this photo (spec §1, §9.1).

The one thing Gemini must never do is RECALL a product's ingredients from its
name. A recalled list looks plausible and is often wrong, and the app would
then score it with full confidence. So a front-of-pack photo returns the name
and brand only (panel="front"), and the app either finds the product in the
cache or asks the user to flip the pack over.
"""
from __future__ import annotations

import asyncio
from typing import Optional

import structlog
from google.genai import types

from app.services.gemini_client import FLASH, extract_json, get_client, make_config

logger = structlog.get_logger(__name__)

CATEGORIES = {
    "face_leave_on", "face_rinse_off", "body_leave_on", "body_rinse_off",
    "hair_leave_on", "hair_rinse_off", "oral_paste", "oral_rinse",
    "lip", "sunscreen", "deodorant", "other",
}
DOMAINS = {"food", "personal_care", "other"}
PANELS = {"ingredients", "front", "none"}

PROMPT = """You are an OCR and data-extraction step for skincare, hair care and oral
care products. You transcribe; you do not judge.

Return ONLY valid JSON, no markdown:
{
  "domain": "personal_care" | "food" | "other",
  "panel": "ingredients" | "front" | "none",
  "product_name": "string or null",
  "brand": "string or null",
  "category": one of ["face_leave_on","face_rinse_off","body_leave_on","body_rinse_off",
               "hair_leave_on","hair_rinse_off","oral_paste","oral_rinse","lip",
               "sunscreen","deodorant","other"],
  "barcode_digits": "UPC/EAN digits if a barcode is legible, else null",
  "ingredients_raw": "the ingredient list exactly as printed, or null",
  "legible": true or false,
  "language": "ISO 639-1 code of the ingredient list, or null"
}

Rules:
- domain: "personal_care" for anything applied to skin, hair, nails, teeth or
  mouth (cosmetics, toiletries, toothpaste, mouthwash, sunscreen, deodorant).
  "food" for anything eaten or drunk, including supplements. "other" otherwise.
- panel: "ingredients" if an ingredient list (INCI, or a Drug Facts panel with
  active and inactive ingredients) is visible. "front" if only the front of
  the pack is visible. "none" if no product is visible or nothing is readable.
- ingredients_raw: transcribe EVERY visible ingredient in printed order,
  separated by commas. Keep percentages, parentheses, "May contain" / "[+/-]"
  sections, and the words "Active ingredients:" / "Inactive ingredients:" on
  Drug Facts panels. If the pack prints the list in several languages, return
  the INCI (Latin/English) list only.
- NEVER add an ingredient that is not visible in the photo. NEVER fill in a
  list from what you know about the product. If the panel is not visible,
  ingredients_raw is null.
- legible: false if the list is cut off, blurred or partly hidden. Still return
  whatever is visible.
- category: choose from how the product is used. Cleansers and shampoos are
  rinse-off; creams, serums, oils and sprays left on are leave-on.
- Do NOT return a rating, score, verdict, safety opinion or health claim.
"""


class ExtractBusy(Exception):
    """Vertex throttled us. The photo is fine; the user should retry."""


class ExtractFailed(Exception):
    """The model answered but nothing usable came back."""


def _clean(parsed: dict) -> dict:
    """Coerce the model's JSON into the contract, whatever it actually sent."""
    def s(key: str) -> Optional[str]:
        v = parsed.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    domain = parsed.get("domain") if parsed.get("domain") in DOMAINS else "other"
    panel = parsed.get("panel") if parsed.get("panel") in PANELS else "none"
    category = parsed.get("category") if parsed.get("category") in CATEGORIES else "other"
    ingredients = s("ingredients_raw") if panel == "ingredients" else None
    if panel == "ingredients" and not ingredients:
        panel = "none"
    digits = "".join(ch for ch in (s("barcode_digits") or "") if ch.isdigit())
    return {
        "domain": domain,
        "panel": panel,
        "name": s("product_name"),
        "brand": s("brand"),
        "category": category,
        "barcode_digits": digits if 8 <= len(digits) <= 14 else None,
        "ingredients_raw": ingredients,
        "legible": parsed.get("legible") is not False,
        "language": s("language"),
    }


async def extract(image_bytes: bytes, mime_type: str) -> dict:
    """Run the extraction. Raises ExtractBusy or ExtractFailed."""
    client = get_client()
    # thinking_budget=0: strict-JSON transcription gains nothing from thinking,
    # and thinking tokens come out of max_output_tokens (truncated JSON on the
    # food path). 2048: a 60-ingredient INCI list is ~600 tokens of JSON.
    config = make_config(json_mode=True, temperature=0, max_tokens=2048, thinking_budget=0)
    contents = [PROMPT, types.Part.from_bytes(data=image_bytes, mime_type=mime_type)]

    last_error: Optional[Exception] = None
    # Same backoff as /extract-label: Vertex 429s under load.
    for attempt, delay in enumerate((1.0, 3.0, 0.0)):
        try:
            response = await client.aio.models.generate_content(model=FLASH, contents=contents, config=config)
            parsed = extract_json(response.text)
            if not isinstance(parsed, dict):
                raise ExtractFailed("model returned non-object JSON")
            return _clean(parsed)
        except ExtractFailed:
            raise
        except Exception as e:  # noqa: BLE001
            last_error = e
            throttled = "RESOURCE_EXHAUSTED" in str(e) or "429" in str(e)
            if not throttled:
                break
            if delay:
                logger.info("pc_extract.throttled", attempt=attempt + 1, delay=delay)
                await asyncio.sleep(delay)

    if last_error is not None and ("RESOURCE_EXHAUSTED" in str(last_error) or "429" in str(last_error)):
        raise ExtractBusy(str(last_error))
    raise ExtractFailed(str(last_error))
