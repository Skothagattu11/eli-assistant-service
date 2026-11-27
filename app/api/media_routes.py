"""
Media analysis routes — voice and camera input for meal/ingredient analysis.
Uses Gemini's multimodal capabilities: audio Part for voice, image Part for photos.

Voice and photo routes return { status: "analyzed", meal: {...}, meal_type, conflict: null }
so the chat UI can show action buttons (Log / Replace / Discard) before writing to the DB.
"""
import asyncio
import json as _json
import os
from datetime import datetime, timezone
from typing import Optional

import httpx
import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, UploadFile
from google.genai import types

from app.services.gemini_client import get_client, make_config, extract_json, FLASH
from app.services import ai_consent, ai_gateway, january_client as jan
from app.core.database import get_supabase, get_user_local_date
from app.core.auth import member_or_service, member_service_or_legacy, subject_for
from app.core.config import settings
from app.crud.sessions import append_exchange

logger = structlog.get_logger(__name__)

# Whose meal or label this is: the caller's token decides (app/core/auth.py).
# photo-meal, voice-meal and scan-ingredients require one — every app build
# since May 2026 sends it. extract-label and estimate-item are called by shipped
# builds without one, so they take member_service_or_legacy until
# REQUIRE_MEMBER_AUTH=1.

router = APIRouter(prefix="/api/media")

# Meal types where only one entry per day is expected (conflicts matter)
_SINGULAR_TYPES = {"breakfast", "lunch", "dinner"}


def _today(user_id: str = "") -> str:
    if user_id:
        date_str, _ = get_user_local_date(user_id)
        return date_str
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _meal_type_from_hour(user_id: str) -> str:
    """January analysis has no meal_type; infer from user-local hour."""
    try:
        from zoneinfo import ZoneInfo
        _, tz_name = get_user_local_date(user_id)
        hour = datetime.now(ZoneInfo(tz_name)).hour
    except Exception:
        hour = datetime.now(timezone.utc).hour
    if hour < 11:
        return "breakfast"
    if hour < 14:
        return "lunch"
    if hour < 17:
        return "snack"
    return "dinner"


def _save_history(user_id: str, user_text: str, reply_text: str) -> None:
    """Sync helper — runs in BackgroundTasks after the response is sent."""
    try:
        db = get_supabase()
        append_exchange(user_id, user_text, reply_text, db)
    except Exception as e:
        logger.warning("media_routes: history save failed (background)",
                       user_id=user_id, error=str(e))


async def _fetch_existing_meals(user_id: str, date_str: str,
                                 auth_token: Optional[str] = None) -> list:
    """Fetch already-logged meals from personalization API checkin."""
    base = settings.PERSONALIZATION_API_URL
    headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
    try:
        async with httpx.AsyncClient(timeout=6.0, headers=headers) as client:
            r = await client.get(f"{base}/api/v1/checkins/{user_id}/{date_str}")
            if r.status_code == 200:
                data = r.json()
                nutrition_log = data.get("nutrition_log") or {}
                return nutrition_log.get("meals") or []
    except Exception as e:
        logger.warning("media_routes: failed to fetch existing meals", error=str(e))
    return []


async def _fetch_meals_safe(user_id: str, date_str: str,
                             auth_token: Optional[str]) -> list:
    """Fetch today's logged meals without raising — returns [] on any error."""
    try:
        return await _fetch_existing_meals(user_id, date_str, auth_token)
    except Exception:
        return []


def _conflict_from_meals(existing_meals: list, meal_type: str) -> Optional[dict]:
    """Return an existing meal that conflicts with meal_type, or None."""
    if meal_type not in _SINGULAR_TYPES:
        return None
    for m in existing_meals:
        if (m.get("type") or m.get("meal_type", "")).lower() == meal_type:
            return m
    return None


_VOICE_MEAL_PROMPT = """The user recorded a voice message describing food they ate or a meal.
Transcribe the audio, then analyze the meal.
Return ONLY valid JSON — no markdown:
{
  "transcription": "what they said",
  "meal_type": "breakfast|lunch|dinner|snack",
  "items": [
    {"name": "food name with portion", "calories": int, "protein_g": float, "carbs_g": float, "fat_g": float, "fiber_g": float}
  ],
  "estimated_calories": int,
  "protein_g": float,
  "carbs_g": float,
  "fat_g": float,
  "fiber_g": float,
  "notes": "brief nutritional insight"
}
Rules:
- Each item gets its own macro breakdown using USDA averages
- estimated_calories / protein_g / carbs_g / fat_g / fiber_g must equal the sum of all items
- Never return zero macros for real food
- Infer meal_type from content (oatmeal/eggs → breakfast, salad/sandwich → lunch, etc.)"""

_PHOTO_MEAL_PROMPT = """Analyze this food photo.
Identify all visible food items and estimate nutritional content using USDA data.
Return ONLY valid JSON — no markdown:
{
  "title": "short name for the whole plate, 2-6 words",
  "meal_type": "breakfast|lunch|dinner|snack",
  "items": [
    {"name": "food name, no portion or quantity words", "serving_description": "estimated portion, e.g. '1 cup (240g)' or '6 oz'", "calories": int, "protein_g": float, "carbs_g": float, "fat_g": float, "fiber_g": float}
  ],
  "estimated_calories": int,
  "protein_g": float,
  "carbs_g": float,
  "fat_g": float,
  "fiber_g": float,
  "ingredients_of_concern": ["high sodium", "processed sugar"],
  "notes": "brief nutritional insight"
}
Rules:
- Each item gets its own macro breakdown using USDA averages
- estimated_calories / protein_g / carbs_g / fat_g / fiber_g must equal the sum of all items
- Never return zero macros for visible food
- serving_description carries the portion size — a gram weight if you can estimate
  one, otherwise a household measure (cup, slice, piece). name never repeats it.
- Infer meal_type from the food content (oatmeal → breakfast, burger → lunch/dinner, etc.)
- title names the dish as a person would ("Grilled chicken bowl with quinoa"), not a list of items"""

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
  "domain": "food" | "personal_care" | "other",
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
  "ingredients_legible": true or false,
  "pc_category": "only when domain is personal_care: face_leave_on | face_rinse_off | body_leave_on | body_rinse_off | hair_leave_on | hair_rinse_off | oral_paste | oral_rinse | lip | sunscreen | deodorant | other; else null",
  "additives_e_numbers": ["E471", "E330"],
  "organic": true or false,
  "nova_group": 1-4 or null
}

Rules:
- domain: "food" for anything eaten or drunk (including supplements);
  "personal_care" for products applied to skin, hair, teeth or mouth
  (cosmetics, toiletries, toothpaste, mouthwash, sunscreen, deodorant);
  "other" if neither. Always set it, even when nothing else is readable.
- For a personal_care product the nutrition fields are null. ingredients_text
  is its INCI / Drug Facts list exactly as printed, in order, keeping
  percentages, "Active ingredients:" / "Inactive ingredients:" and any
  "May contain" / "[+/-]" section. If only the front of the pack is visible,
  ingredients_text is null. Never fill a list in from what you know about
  the product.
- ingredients_legible: false if the list is cut off, blurred or partly hidden.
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


_ITEM_ESTIMATE_PROMPT = """You are a food identification and reference-nutrition step.

The item in this photo has NO nutrition label — it is loose produce, a butcher
or fish counter item, a bulk bin, or an unpackaged whole food. Identify it and
report standard reference nutrition for it.

Return ONLY valid JSON - no markdown:
{
  "is_food": true or false,
  "item_kind": "whole_food" | "prepared_dish" | "packaged_product",
  "product_name": "the specific food, e.g. 'raw shrimp', 'hass avocado'",
  "brand": null,
  "barcode_digits": null,
  "serving_grams": 100,
  "calories": number or null,
  "protein_g": number or null,
  "carbs_g": number or null,
  "fat_g": number or null,
  "saturated_fat_g": number or null,
  "fiber_g": number or null,
  "sugars_g": number or null,
  "sodium_mg": number or null,
  "ingredients_text": null,
  "additives_e_numbers": [],
  "organic": true or false,
  "nova_group": 1-4 or null,
  "confidence": 0.0-1.0
}

Rules:
- ALL nutrient values are PER 100 GRAMS of the food as shown. serving_grams is
  always 100. This differs from the label reader, which transcribes per serving.
- is_food is about EDIBILITY ONLY. A cooked curry, a plated meal and a bowl
  of soup are all food. Set is_food false only when the photo contains no
  edible food at all - furniture, a person, a landscape, a blurred surface.
  Never set it false merely because you cannot produce reference values; that
  is what item_kind is for.
- item_kind routes the result, so it matters as much as the numbers:
    "whole_food"       a single unprocessed or minimally processed ingredient
                       - raw shrimp, an avocado, loose spinach, a plain fillet
    "prepared_dish"    anything cooked, composed, sauced or plated - a curry
                       in a pan, a stir fry, a sandwich, a bowl of stew
    "packaged_product" a manufactured item that would normally carry a label
- Return nutrient values ONLY when item_kind is "whole_food". A prepared dish
  has no standard published composition - portion, oil and sauce dominate it -
  so return nulls there and let the meal pipeline estimate it instead.
  Guessing numbers for a dish would be invention, not recall.
- Use standard published composition data (USDA-style reference values) for
  whole foods. That is recall of known values for a known food.
- confidence: how sure you are of the identification. Below 0.6 the result is
  discarded downstream, so be honest rather than generous.
- nova_group: 1 for unprocessed or minimally processed whole foods (raw, fresh,
  frozen, plain-cooked). 3 if cured, smoked, canned in brine, or bread-like.
  4 if it is a manufactured composite. null if unsure.
- ingredients_text stays null: a whole food has no ingredient list. Do not
  synthesise one.
- Do NOT return a rating, score, verdict, or any judgement about healthiness.
  That is computed downstream from these numbers by a deterministic rule
  engine. A judgement here would be unverifiable and is not wanted.
"""


def _finish_reason(response) -> str | None:
    """Why the model stopped. MAX_TOKENS here means the JSON was cut off."""
    try:
        return str(response.candidates[0].finish_reason)
    except Exception:
        return None


def _hit_token_ceiling(response) -> bool:
    return "MAX_TOKENS" in (_finish_reason(response) or "")


def _debug_dump(kind: str, outcome: str, image_bytes: bytes, payload: dict) -> None:
    """Write a capture and its parsed response to disk, for local debugging.

    No-op unless SCAN_DEBUG_DIR is set, which it is not on Cloud Run: in
    production these photos are processed in memory and discarded. This exists
    so that on a developer machine a failing capture can be looked at rather
    than guessed about - the filename carries the outcome, so the failures
    sort themselves to the eye.

    Never raises. A diagnostic that can break the request it is diagnosing is
    worse than no diagnostic.
    """
    directory = getattr(settings, "SCAN_DEBUG_DIR", "") or ""
    if not directory:
        return
    try:
        os.makedirs(directory, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        base = os.path.join(directory, f"{stamp}_{kind}_{outcome}")
        with open(f"{base}.jpg", "wb") as fh:
            fh.write(image_bytes)
        with open(f"{base}.json", "w") as fh:
            _json.dump(payload, fh, indent=2, default=str)
    except Exception as e:  # diagnostics must never break the request
        logger.debug("scan debug dump failed", error=str(e))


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


@router.post("/voice-meal")
async def voice_meal_log(
    user_id: str = Form(...),
    audio: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    caller: Optional[str] = Depends(member_or_service),
):
    """
    Accepts a recorded audio file, transcribes + analyzes as a meal.
    Returns analyzed meal data with conflict info — does NOT log directly.
    Chat UI renders action buttons; user must confirm via POST /api/meal/confirm.

    Optimizations:
    - Gemini call + existing meals fetch run in parallel (saves ~400ms)
    - History save is fire-and-forget via BackgroundTasks (saves ~150ms)
    """
    user_id = subject_for(caller, user_id)
    # Declined in the app is honoured here too (ai_consent.py).
    ai_consent.refuse_if_declined(user_id)
    ai_gateway.bind_subject(user_id)
    audio_bytes = await audio.read()
    mime_type = audio.content_type or "audio/webm"
    date_str = _today(user_id)
    auth_token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None

    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=4096)

    try:
        response, existing_meals = await asyncio.wait_for(
            asyncio.gather(
                client.aio.models.generate_content(
                    model=FLASH,
                    contents=[
                        _VOICE_MEAL_PROMPT,
                        types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                    ],
                    config=config,
                ),
                _fetch_meals_safe(user_id, date_str, auth_token),
            ),
            timeout=25.0,
        )
        parsed = extract_json(response.text)
    except asyncio.TimeoutError:
        logger.warning("Voice meal timeout", user_id=user_id)
        background_tasks.add_task(_save_history, user_id, "[voice meal]", "[analysis timed out]")
        return {"status": "error", "reply": "Audio analysis took too long — try again in a moment."}
    except Exception as e:
        logger.warning("Voice meal parse failed", user_id=user_id, error=str(e))
        background_tasks.add_task(_save_history, user_id, "[voice meal]", "[analysis failed]")
        return {"status": "error", "reply": "Couldn't parse the audio. Try typing your meal instead."}

    if isinstance(parsed, list):
        parsed = {"meal_type": "snack", "items": parsed, "estimated_calories": 0,
                  "protein_g": 0, "carbs_g": 0, "fat_g": 0}
    meal_type = (parsed.get("meal_type") or "snack").lower()
    parsed["meal_type"] = meal_type

    conflict = _conflict_from_meals(existing_meals, meal_type)

    logger.info("Voice meal analyzed", user_id=user_id, meal_type=meal_type,
                items=parsed.get("items"), has_conflict=bool(conflict))

    reply_text = _format_nutrition_reply(parsed, transcription=parsed.get("transcription"))
    user_text = parsed.get("transcription") or "[voice meal]"
    background_tasks.add_task(_save_history, user_id, user_text, reply_text)

    return {
        "status": "analyzed",
        "meal": parsed,
        "meal_type": meal_type,
        "conflict": conflict,
        "transcription": parsed.get("transcription", ""),
    }


@router.post("/photo-meal")
async def photo_meal_log(
    user_id: str = Form(...),
    image: UploadFile = File(...),
    caption: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    caller: Optional[str] = Depends(member_or_service),
):
    """
    Accepts a food photo + optional caption, identifies items and estimates nutrition.
    Returns analyzed meal data with conflict info — does NOT log directly.
    Chat UI renders action buttons; user must confirm via POST /api/meal/confirm.

    Optimizations:
    - Gemini call + existing meals fetch run in parallel (saves ~400ms)
    - History save is fire-and-forget via BackgroundTasks (saves ~150ms)
    """
    user_id = subject_for(caller, user_id)
    # Declined in the app is honoured here too (ai_consent.py).
    ai_consent.refuse_if_declined(user_id)
    ai_gateway.bind_subject(user_id)
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"
    date_str = _today(user_id)
    auth_token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None

    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=4096)

    prompt = _PHOTO_MEAL_PROMPT
    if caption:
        prompt += f"\n\nUser also said: \"{caption}\""

    user_text = f"[photo meal]{' — ' + caption if caption else ''}"

    # January AI first when the photo path is enabled — it returns catalog food
    # ids that enable glucose prediction. Any failure (credits, timeout, 5xx)
    # falls through to the Gemini path below, which is byte-for-byte the old
    # code. Budget: 10s January + 30s Gemini fallback fits the app's 40s
    # receive timeout.
    #
    # photo_enabled(), not is_configured(): this is the one January call that
    # sends user images, so it waits on JANUARY_PHOTO_ENABLED rather than
    # riding along with the key that turns on text search.
    if jan.photo_enabled():
        try:
            analysis, existing_meals = await asyncio.wait_for(
                asyncio.gather(
                    jan.analyze_image(image_bytes, mime_type),
                    _fetch_meals_safe(user_id, date_str, auth_token),
                ),
                timeout=10.0,
            )
            if analysis.get("detections"):
                parsed = jan.analysis_to_meal(
                    analysis, meal_type=_meal_type_from_hour(user_id))
                meal_type = parsed["meal_type"]
                conflict = _conflict_from_meals(existing_meals, meal_type)
                logger.info("Photo meal analyzed (january)", user_id=user_id,
                            meal_type=meal_type, items=len(parsed["items"]),
                            has_conflict=bool(conflict))
                reply_text = _format_nutrition_reply(parsed)
                background_tasks.add_task(_save_history, user_id, user_text,
                                          reply_text)
                return {
                    "status": "analyzed",
                    "meal": parsed,
                    "meal_type": meal_type,
                    "conflict": conflict,
                    "caption": caption,
                    "source": "january_ai",
                }
            logger.info("january returned no detections — falling back to gemini",
                        user_id=user_id)
        except (jan.JanuaryUnavailable, asyncio.TimeoutError) as e:
            logger.warning("january photo analysis unavailable, using gemini",
                           user_id=user_id, error=str(e))
        except Exception as e:
            logger.warning("january photo analysis failed, using gemini",
                           user_id=user_id, error=str(e))

    try:
        response, existing_meals = await asyncio.wait_for(
            asyncio.gather(
                client.aio.models.generate_content(
                    model=FLASH,
                    contents=[
                        prompt,
                        types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                    ],
                    config=config,
                ),
                _fetch_meals_safe(user_id, date_str, auth_token),
            ),
            timeout=30.0,
        )
        parsed = extract_json(response.text)
    except asyncio.TimeoutError:
        logger.warning("Photo meal timeout", user_id=user_id)
        background_tasks.add_task(_save_history, user_id, user_text, "[analysis timed out]")
        return {"status": "error", "reply": "Analysis took too long — try again in a moment."}
    except Exception as e:
        logger.warning("Photo meal parse failed", user_id=user_id, error=str(e))
        background_tasks.add_task(_save_history, user_id, user_text, "[analysis failed]")
        return {"status": "error", "reply": "Couldn't analyze the photo. Make sure the food is visible."}

    if isinstance(parsed, list):
        parsed = {"meal_type": "snack", "items": parsed, "estimated_calories": 0,
                  "protein_g": 0, "carbs_g": 0, "fat_g": 0}
    meal_type = (parsed.get("meal_type") or "snack").lower()
    parsed["meal_type"] = meal_type

    conflict = _conflict_from_meals(existing_meals, meal_type)

    logger.info("Photo meal analyzed", user_id=user_id, meal_type=meal_type,
                items=parsed.get("items"), has_conflict=bool(conflict))

    reply_text = _format_nutrition_reply(parsed)
    background_tasks.add_task(_save_history, user_id, user_text, reply_text)

    return {
        "status": "analyzed",
        "meal": parsed,
        "meal_type": meal_type,
        "conflict": conflict,
        "caption": caption,
        "source": "gemini",
    }


@router.post("/scan-ingredients")
async def scan_ingredients(
    user_id: str = Form(...),
    image: UploadFile = File(...),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    caller: Optional[str] = Depends(member_or_service),
):
    """Scans a nutrition label or ingredient list from a photo."""
    user_id = subject_for(caller, user_id)
    ai_consent.refuse_if_declined(user_id)
    ai_gateway.bind_subject(user_id)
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
    background_tasks.add_task(_save_history, user_id, "[scan ingredients]", reply)

    return {"status": "ok", "reply": reply, "intent": "cart_check", "data": parsed}


@router.post("/extract-label")
async def extract_label(
    user_id: str = Form(...),
    image: UploadFile = File(...),
    # The barcode the user scanned just before (a miss everywhere). Lets a
    # cosmetic read be cached against it even when the photo shows no code.
    barcode: Optional[str] = Form(None),
    caller: Optional[str] = Depends(member_service_or_legacy),
):
    """Extract printed facts from a product label. No judgement, no verdict.

    Distinct from /scan-ingredients, which returns a conversational reply for
    the SMS surface. This one returns strict, machine-readable extraction for
    the app's barcode-scan fallback: the client normalises it into
    ProductFacts and scores it with the same deterministic engine that scores
    Open Food Facts data, so a verdict means the same thing either way.
    """
    user_id = subject_for(caller, user_id)
    ai_consent.refuse_if_declined(user_id)
    ai_gateway.bind_subject(user_id)
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    client = get_client()
    # thinking_budget=0: these are strict-JSON extractions, and thinking
    # tokens come out of max_output_tokens - a photo that provoked a long
    # deliberation truncated the JSON mid-object and the parse failed.
    # max_tokens=512: the label JSON is ~200-300 tokens; 4096 reserved headroom
    # that Vertex held open and never used.
    # 1536, not 512: a cosmetic's full INCI list rides in this same call
    # (one Gemini call per photo, whatever the product turns out to be), and
    # 60 ingredients is ~600 tokens on its own.
    config = make_config(
        json_mode=True, temperature=0, max_tokens=1536, thinking_budget=0
    )

    started = datetime.now(timezone.utc)
    contents = [
        _LABEL_EXTRACT_PROMPT,
        types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
    ]

    # Vertex AI returns 429 RESOURCE_EXHAUSTED under load — retry with backoff.
    # Delays total ~4s across three attempts, fits inside the client's 20s timeout.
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
        return {
            "status": "error",
            "reason": "busy" if throttled else "unreadable",
        }

    if not isinstance(parsed, dict):
        return {"status": "error", "reason": "unparseable"}

    latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)

    for banned in ("overall_rating", "verdict", "rating", "score", "healthiness"):
        parsed.pop(banned, None)

    # Top-level, not inside facts: it describes the photo, not the product's
    # nutrition. Lets the app say "This looks like a personal care product.
    # Switch?" instead of a dead-end "not food" (spec §3.2).
    domain = parsed.pop("domain", None)
    domain = domain if domain in ("food", "personal_care", "other") else "food"
    legible = parsed.pop("ingredients_legible", None) is not False
    pc_category = parsed.pop("pc_category", None)

    out = {
        "status": "ok",
        "facts": parsed,
        "domain": domain,
        "model": FLASH,
        "latency_ms": latency_ms,
    }
    if domain == "personal_care":
        # Same call, so a cosmetic photographed from the food scanner costs
        # nothing extra: the app scores it as personal care from this block.
        out["personal_care"] = await _personal_care_block(parsed, pc_category, legible, barcode)
    return out


async def _personal_care_block(facts: dict, category: Optional[str], legible: bool,
                               scanned_barcode: Optional[str] = None) -> dict:
    """Shape a label read of a cosmetic like /api/personal-care/extract does,
    and cache it in pc_products (never in foods)."""
    from app.services import pc_products  # local: keeps media_routes import-light

    text = facts.get("ingredients_text") if isinstance(facts.get("ingredients_text"), str) else None
    toks = pc_products.tokens(text)
    usable = len(toks) >= pc_products.MIN_INGREDIENTS
    category = category if category in pc_products.CATEGORIES else "other"
    name, brand = facts.get("product_name"), facts.get("brand")
    block = {
        "panel": "ingredients" if usable else ("front" if name else "none"),
        "category": category,
        "ingredients_raw": text if usable else None,
        "ingredients": toks if usable else [],
        "legible": legible,
        "match": None,
        "saved": False,
    }
    barcode = pc_products.valid_barcode(facts.get("barcode_digits")) or pc_products.valid_barcode(scanned_barcode)
    if usable and barcode and legible:
        block["saved"] = await asyncio.to_thread(
            pc_products.write_back, barcode, name, brand, category, text, toks, "gemini")
    elif not usable and name:
        block["match"] = await asyncio.to_thread(pc_products.find_by_name, name, brand)
    return block


@router.post("/estimate-item")
async def estimate_item(
    user_id: str = Form(...),
    image: UploadFile = File(...),
    caller: Optional[str] = Depends(member_service_or_legacy),
):
    """Identify an unlabelled food and return reference nutrition for it.

    The last tier of the shopping-assistant chain. /extract-label handles
    packaged goods by transcribing the printed panel; FatSecret handles items
    it has a curated generic entry for. This covers everything else — loose
    produce, the fish counter, bulk bins — where there is no label to read and
    no branded product to match.

    Returns the same facts shape as /extract-label so the client normalises it
    with the same parser, but values are per 100g and the client tags the
    result as an estimate so it is never presented with the authority of a
    label that was actually read.
    """
    user_id = subject_for(caller, user_id)
    ai_consent.refuse_if_declined(user_id)
    ai_gateway.bind_subject(user_id)
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    client = get_client()
    # thinking_budget=0: these are strict-JSON extractions, and thinking
    # tokens come out of max_output_tokens - a photo that provoked a long
    # deliberation truncated the JSON mid-object and the parse failed.
    # max_tokens=512: the item-estimate JSON is ~200-300 tokens; tighter budget
    # avoids Vertex holding 4096-token headroom open.
    config = make_config(
        json_mode=True, temperature=0, max_tokens=512, thinking_budget=0
    )

    started = datetime.now(timezone.utc)
    contents = [
        _ITEM_ESTIMATE_PROMPT,
        types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
    ]

    # Same throttle handling as extract_label above — Vertex returns 429
    # RESOURCE_EXHAUSTED under load and a single attempt loses the capture.
    parsed = None
    last_error: Exception | None = None
    last_response = None
    for attempt, delay in enumerate((1.0, 3.0, 0.0)):
        try:
            response = await client.aio.models.generate_content(
                model=FLASH, contents=contents, config=config
            )
            last_response = response
            parsed = extract_json(response.text)
            break
        except Exception as e:
            last_error = e
            if "RESOURCE_EXHAUSTED" not in str(e) and "429" not in str(e):
                break
            if delay:
                logger.info(
                    "item estimate throttled, retrying",
                    user_id=user_id, attempt=attempt + 1, delay=delay,
                )
                await asyncio.sleep(delay)

    if parsed is None or not isinstance(parsed, dict):
        throttled = last_error is not None and (
            "RESOURCE_EXHAUSTED" in str(last_error) or "429" in str(last_error)
        )
        # Distinguish "the model ran out of room" from "the photo was
        # unreadable". Both used to surface as a parse error, which sent us
        # looking at the image when the real fault was the token budget.
        truncated = _hit_token_ceiling(last_response)
        logger.warning(
            "item estimate failed",
            user_id=user_id,
            outcome="truncated" if truncated else ("busy" if throttled else "unreadable"),
            finish_reason=_finish_reason(last_response),
            error=str(last_error)[:300],
            throttled=throttled,
        )
        _debug_dump("estimate", "truncated" if truncated else "unreadable",
                    image_bytes, {"error": str(last_error)})
        return {
            "status": "error",
            "reason": "busy" if throttled else "unreadable",
        }

    if parsed.get("is_food") is False:
        logger.info("item estimate rejected", user_id=user_id, outcome="not_food")
        _debug_dump("estimate", "not_food", image_bytes, parsed)
        return {"status": "error", "reason": "not_food"}

    # A prepared dish is food, but not a shoppable product: portion, oil and
    # sauce dominate its composition, so there is nothing to look up and a
    # verdict card would be meaningless. Hand it to the meal pipeline, which
    # estimates dishes properly and lets the user log it.
    if parsed.get("item_kind") == "prepared_dish":
        logger.info(
            "item estimate routed to meal", user_id=user_id,
            outcome="prepared_dish", name=parsed.get("product_name"),
        )
        _debug_dump("estimate", "prepared_dish", image_bytes, parsed)
        return {"status": "error", "reason": "prepared_dish"}

    # An unsure identification produces confident-looking numbers for the wrong
    # food, which is worse than admitting we could not tell.
    confidence = parsed.get("confidence")
    if isinstance(confidence, (int, float)) and confidence < 0.6:
        logger.info(
            "item estimate rejected", user_id=user_id, outcome="low_confidence",
            name=parsed.get("product_name"), confidence=confidence,
        )
        _debug_dump("estimate", "low_confidence", image_bytes, parsed)
        return {"status": "error", "reason": "low_confidence"}

    latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)

    for banned in ("overall_rating", "verdict", "rating", "score", "healthiness"):
        parsed.pop(banned, None)

    logger.info(
        "item estimate ok",
        user_id=user_id, outcome="ok",
        name=parsed.get("product_name"),
        nova_group=parsed.get("nova_group"),
        confidence=parsed.get("confidence"),
        latency_ms=latency_ms,
    )
    _debug_dump("estimate", "ok", image_bytes, parsed)

    return {
        "status": "ok",
        "facts": parsed,
        "estimated": True,
        "model": FLASH,
        "latency_ms": latency_ms,
    }


# ── workout screenshots ("Log from a screenshot" in the app) ────────────────

#: Image types worth sending to the model; anything else is refused before it costs tokens.
_WORKOUT_IMAGE_TYPES = ("image/jpeg", "image/jpg", "image/png", "image/heic", "image/heif", "image/webp")


def _storage_url_allowed(url: str) -> bool:
    """Only our own Supabase Storage. Fetching any URL a client names would let
    this service be pointed at internal addresses (SSRF)."""
    base = (settings.SUPABASE_URL or "").rstrip("/")
    return bool(base) and url.startswith(f"{base}/storage/v1/object/")


async def _fetch_storage_image(url: str, authorization: Optional[str]) -> tuple[bytes, str]:
    from fastapi import HTTPException  # noqa: PLC0415
    from app.services.log_writer import PHOTO_MAX_BYTES  # noqa: PLC0415

    if not _storage_url_allowed(url):
        raise HTTPException(status_code=400, detail="image_url must be a Supabase Storage URL")
    headers = {}
    # A private bucket is read as the member, so they can only send their own files.
    if "/object/authenticated/" in url and authorization:
        headers = {"Authorization": authorization, "apikey": settings.SUPABASE_KEY}
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as c:
            r = await c.get(url, headers=headers)
    except Exception as e:  # noqa: BLE001
        logger.warning("extract_workout.fetch_failed", error=str(e)[:160])
        raise HTTPException(status_code=400, detail="Could not fetch image_url")
    if r.status_code != 200:
        raise HTTPException(status_code=400, detail="Could not fetch image_url")
    if len(r.content) > PHOTO_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Image too large")
    mime = (r.headers.get("content-type") or "image/jpeg").split(";")[0].strip().lower()
    return r.content, mime


@router.post("/extract-workout")
async def extract_workout(
    image: Optional[UploadFile] = File(None),
    image_url: Optional[str] = Form(None),
    user_id: Optional[str] = Form(None),
    # The member's local date (YYYY-MM-DD), so "Today" and "Mon" on the screenshot
    # resolve without a profile read. Falls back to their profile timezone.
    local_date: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
    caller: Optional[str] = Depends(member_or_service),
):
    """Read one workout off a screenshot, for the app to confirm and log.

    Never writes anything: the app shows the fields on an editable sheet and
    saves through its own manual-workout path. Values are converted to SI and
    checked for plausibility in app/services/workout_extract.py.
    """
    from datetime import date as _date  # noqa: PLC0415
    from fastapi import HTTPException  # noqa: PLC0415
    from app.services import workout_extract  # noqa: PLC0415
    from app.services.log_writer import PHOTO_MAX_BYTES  # noqa: PLC0415

    user_id = subject_for(caller, user_id)
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required for a service call")
    if image is None and not image_url:
        raise HTTPException(status_code=400, detail="Send image or image_url")
    ai_consent.refuse_if_declined(user_id)
    ai_gateway.bind_subject(user_id)

    if image is not None:
        image_bytes = await image.read(PHOTO_MAX_BYTES + 1)
        if len(image_bytes) > PHOTO_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Image too large")
        mime_type = (image.content_type or "image/jpeg").lower()
    else:
        image_bytes, mime_type = await _fetch_storage_image(image_url, authorization)
    if not image_bytes:
        raise HTTPException(status_code=400, detail="Empty image")
    if mime_type not in _WORKOUT_IMAGE_TYPES:
        return {"status": "error", "reason": "not_image"}

    today = None
    if local_date:
        try:
            today = _date.fromisoformat(local_date[:10])
        except ValueError:
            today = None
    if today is None:
        try:
            today = _date.fromisoformat(_today(user_id))
        except Exception:  # noqa: BLE001
            today = datetime.now(timezone.utc).date()

    client = get_client()
    # thinking_budget=0 for the reason extract_label gives; the JSON is ~400 tokens.
    config = make_config(json_mode=True, temperature=0, max_tokens=1024, thinking_budget=0)
    contents = [workout_extract.prompt(today), types.Part.from_bytes(data=image_bytes, mime_type=mime_type)]

    started = datetime.now(timezone.utc)
    parsed = None
    last_error: Exception | None = None
    for attempt, delay in enumerate((1.0, 3.0, 0.0)):
        try:
            response = await client.aio.models.generate_content(model=FLASH, contents=contents, config=config)
            parsed = extract_json(response.text)
            break
        except Exception as e:  # noqa: BLE001
            last_error = e
            if "RESOURCE_EXHAUSTED" not in str(e) and "429" not in str(e):
                break
            if delay:
                logger.info("workout extraction throttled, retrying", attempt=attempt + 1, delay=delay)
                await asyncio.sleep(delay)

    if parsed is None:
        throttled = last_error is not None and ("RESOURCE_EXHAUSTED" in str(last_error) or "429" in str(last_error))
        logger.warning("workout extraction failed", error=str(last_error)[:300], throttled=throttled)
        return {"status": "error", "reason": "busy" if throttled else "unreadable"}

    out = workout_extract.validate(parsed, today)
    logger.info("workout extraction", outcome=out.get("reason") or "ok",
                sport=(out.get("workout") or {}).get("sport"), dropped=out.get("dropped"))
    out["model"] = FLASH
    out["latency_ms"] = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    return out
