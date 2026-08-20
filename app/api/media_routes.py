"""
Media analysis routes — camera input for ingredient/label scanning.
Uses Gemini's multimodal capabilities: image Part for photos.
"""
import asyncio
from datetime import datetime, timezone
from typing import Optional

import structlog
from fastapi import APIRouter, BackgroundTasks, File, Form, UploadFile
from google.genai import types

from app.services.gemini_client import get_client, make_config, extract_json, FLASH
from app.core.database import get_supabase
from app.crud.sessions import append_exchange

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/media")


def _save_history(user_id: str, user_text: str, reply_text: str) -> None:
    """Sync helper — runs in BackgroundTasks after the response is sent."""
    try:
        db = get_supabase()
        append_exchange(user_id, user_text, reply_text, db)
    except Exception as e:
        logger.warning("media_routes: history save failed (background)",
                       user_id=user_id, error=str(e))


_INGREDIENT_PROMPT = """Analyze the ingredients or nutrition label in this photo.
Return ONLY valid JSON — no markdown:
{
  "product_name": "string or null",
  "serving_size": "string or null",
  "calories_per_serving": int,
  "protein_g": int,
  "carbs_g": int,
  "fat_g": int,
  "fiber_g": int,
  "ingredients_of_concern": [{"name": "string", "reason": "string"}],
  "overall_rating": "good",
  "verdict": "one sentence summary",
  "notes": "optional brief coaching insight"
}"""


_LABEL_EXTRACT_PROMPT = """You are an OCR and data-extraction step, not a nutritionist.
Read the packaging in this photo and return ONLY what is printed on it.

Return ONLY valid JSON - no markdown:
{
  "product_name": "string or null",
  "brand": "string or null",
  "barcode_digits": "the UPC/EAN digits if a barcode is legible, else null",
  "serving_grams": number or null,
  "serving_description": "string or null",
  "calories": number or null,
  "protein_g": number or null,
  "carbs_g": number or null,
  "fat_g": number or null,
  "saturated_fat_g": number or null,
  "fiber_g": number or null,
  "sugars_g": number or null,
  "sodium_mg": number or null,
  "ingredients_text": "the ingredient list verbatim, or null",
  "additives_e_numbers": ["E471", "E330"],
  "organic": true or false,
  "nova_group": 1-4 or null
}

Rules:
- Transcribe, do not infer. If a value is not printed, return null. Never estimate.
- All nutrient values are PER SERVING exactly as printed, with serving_grams as
  the serving weight in grams. Do not convert to per-100g.
- additives_e_numbers: only E-numbers actually printed, or the E-number for a
  named additive you are certain of (e.g. "sodium nitrite" -> E250). Empty list
  if none. Never guess.
- organic: true only if a certification mark is visible (USDA Organic, EU leaf).
- barcode_digits: digits only, no spaces or dashes. This field matters - it lets
  the result be reused for every future scan of this product.
- Do NOT return a rating, score, verdict, or any judgement about healthiness.
  That is computed downstream from these numbers by a deterministic rule engine.
  A judgement here would be unverifiable and is not wanted.
"""


def _format_nutrition_reply(parsed: dict, transcription: str | None = None) -> str:
    raw_items = parsed.get("items", [])
    cal = parsed.get("estimated_calories", 0) or parsed.get("calories_per_serving", 0)
    protein = parsed.get("protein_g", 0)
    carbs = parsed.get("carbs_g", 0)
    fat = parsed.get("fat_g", 0)
    meal_type = parsed.get("meal_type", "snack")
    notes = parsed.get("notes") or parsed.get("verdict") or ""
    concerns = parsed.get("ingredients_of_concern", [])

    lines = []
    if transcription:
        lines.append(f'"{transcription}"')

    # Per-item breakdown if items are structured dicts
    if raw_items and isinstance(raw_items[0], dict):
        lines.append(f"Analyzed ({meal_type}):")
        for i in raw_items:
            name = i.get("name", "")
            i_cal = i.get("calories", 0)
            i_pro = i.get("protein_g", 0)
            i_carb = i.get("carbs_g", 0)
            i_fat = i.get("fat_g", 0)
            lines.append(f"  {name}: {i_cal}cal · {i_pro}g P · {i_carb}g C · {i_fat}g F")
    elif raw_items:
        items_str = ", ".join(str(i) for i in raw_items)
        lines.append(f"Analyzed: {items_str}")

    if cal:
        lines.append(f"\nTotal: ~{cal} cal · {protein}g protein · {carbs}g carbs · {fat}g fat")
    if concerns:
        concern_labels = [
            c if isinstance(c, str) else f"{c.get('name', '')} ({c.get('reason', '')})"
            for c in concerns[:3]
        ]
        lines.append(f"Watch: {', '.join(concern_labels)}")
    if notes:
        lines.append(notes)
    lines.append("\nentropy://log/meal")
    return "\n".join(lines)


_MEAL_PHOTO_PROMPT = """You are analyzing a photo of food to estimate its nutritional content.
Identify every visible food item and estimate macros for the full plate/meal shown.
Return ONLY valid JSON — no markdown:
{
  "items": [{"name": "string", "calories": int, "protein_g": int, "carbs_g": int, "fat_g": int}],
  "estimated_calories": int,
  "protein_g": int,
  "carbs_g": int,
  "fat_g": int,
  "fiber_g": int,
  "meal_type": "breakfast" | "lunch" | "dinner" | "snack",
  "notes": "one brief coaching observation or null",
  "ingredients_of_concern": []
}

Rules:
- Estimate for the full serving shown in the photo, not per 100g.
- If portion size is ambiguous, assume a typical single serving.
- meal_type: infer from food composition (e.g. eggs + toast → breakfast).
- Do NOT rate or judge the meal. Notes should be factual and brief.
- If you cannot identify food in the image, return estimated_calories: 0 and items: [].
"""


@router.post("/photo-meal")
async def photo_meal(
    user_id: str = Form(...),
    image: UploadFile = File(...),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """Identifies food in a meal photo and estimates calories/macros."""
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=2048)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=[
                _MEAL_PHOTO_PROMPT,
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            ],
            config=config,
        )
        parsed = extract_json(response.text)
    except Exception as e:
        logger.warning("photo_meal: analysis failed", user_id=user_id, error=str(e))
        background_tasks.add_task(_save_history, user_id, "[photo meal]", "[analysis failed]")
        return {"status": "error", "reply": "Couldn't identify the meal. Try a clearer photo."}

    if not isinstance(parsed, dict) or not parsed.get("estimated_calories"):
        background_tasks.add_task(_save_history, user_id, "[photo meal]", "[no food detected]")
        return {"status": "error", "reply": "No food detected. Try a photo with better lighting."}

    reply = _format_nutrition_reply(parsed)
    background_tasks.add_task(_save_history, user_id, "[photo meal]", reply)

    return {"status": "ok", "reply": reply, "intent": "meal_log", "data": parsed}


@router.post("/scan-ingredients")
async def scan_ingredients(
    user_id: str = Form(...),
    image: UploadFile = File(...),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """Scans a nutrition label or ingredient list from a photo."""
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=4096)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=[
                _INGREDIENT_PROMPT,
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            ],
            config=config,
        )
        parsed = extract_json(response.text)
    except Exception as e:
        logger.warning("Ingredient scan failed", user_id=user_id, error=str(e))
        background_tasks.add_task(_save_history, user_id, "[scan ingredients]", "[scan failed]")
        return {"status": "error", "reply": "Couldn't read the label. Try a clearer photo."}

    reply = _format_nutrition_reply(parsed)

    # Save scan result in background
    background_tasks.add_task(_save_history, user_id, "[scan ingredients]", reply)

    return {"status": "ok", "reply": reply, "intent": "cart_check", "data": parsed}


@router.post("/extract-label")
async def extract_label(
    user_id: str = Form(...),
    image: UploadFile = File(...),
):
    """Extract printed facts from a product label. No judgement, no verdict.

    Distinct from /scan-ingredients, which returns a conversational reply for
    the SMS surface. This one returns strict, machine-readable extraction for
    the app's barcode-scan fallback: the client normalises it into
    ProductFacts and scores it with the same deterministic engine that scores
    Open Food Facts data, so a verdict means the same thing either way.

    Any rating produced here would be an unverifiable model opinion about a
    named brand - see the closing rule in _LABEL_EXTRACT_PROMPT.
    """
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=2048)

    started = datetime.now(timezone.utc)
    contents = [
        _LABEL_EXTRACT_PROMPT,
        types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
    ]

    # Vertex AI returns 429 RESOURCE_EXHAUSTED under load. Measured live, this
    # hit roughly two calls in three — a user standing in an aisle would see
    # the label button simply fail. Retry with backoff turns a shared-capacity
    # blip into a slightly slower answer.
    #
    # Delays total ~4s across three attempts, which fits inside the client's
    # 20s timeout with room for the calls themselves. A quota increase is still
    # the real fix; this stops the feature depending on getting lucky.
    parsed = None
    last_error: Exception | None = None
    for attempt, delay in enumerate((1.0, 3.0, 0.0)):
        try:
            response = await client.aio.models.generate_content(
                model=FLASH, contents=contents, config=config
            )
            parsed = extract_json(response.text)
            break
        except Exception as e:
            last_error = e
            # Only capacity errors are worth retrying. A malformed request or
            # an unreadable photo will fail identically every time, and
            # retrying it just makes the user wait longer for the same answer.
            if "RESOURCE_EXHAUSTED" not in str(e) and "429" not in str(e):
                break
            if delay:
                logger.info(
                    "label extraction throttled, retrying",
                    user_id=user_id, attempt=attempt + 1, delay=delay,
                )
                await asyncio.sleep(delay)

    if parsed is None:
        throttled = last_error is not None and (
            "RESOURCE_EXHAUSTED" in str(last_error) or "429" in str(last_error)
        )
        logger.warning(
            "label extraction failed",
            user_id=user_id, error=str(last_error), throttled=throttled,
        )
        # Distinguish the two so the app can say "busy, try again" rather than
        # "we couldn't read that" — the second wrongly blames the user's photo.
        return {
            "status": "error",
            "reason": "busy" if throttled else "unreadable",
        }

    if not isinstance(parsed, dict):
        return {"status": "error", "reason": "unparseable"}

    latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)

    # Strip any judgement the model volunteered despite instructions. Cheaper to
    # enforce here than to trust every future prompt edit.
    for banned in ("overall_rating", "verdict", "rating", "score", "healthiness"):
        parsed.pop(banned, None)

    return {
        "status": "ok",
        "facts": parsed,
        "model": FLASH,
        "latency_ms": latency_ms,
    }
