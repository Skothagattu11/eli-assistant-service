"""
Media analysis routes — voice and camera input for meal/ingredient analysis.
Uses Gemini's multimodal capabilities: audio Part for voice, image Part for photos.

Voice and photo routes return { status: "analyzed", meal: {...}, meal_type, conflict: null }
so the chat UI can show action buttons (Log / Replace / Discard) before writing to the DB.
"""
import asyncio
from datetime import datetime, timezone
from typing import Optional

import structlog
from fastapi import APIRouter, BackgroundTasks, File, Form, Header, UploadFile
from google.genai import types

from app.services.gemini_client import get_client, make_config, extract_json, FLASH
from app.api.meal_routes import _fetch_existing_meals, _SINGULAR_TYPES
from app.core.database import get_supabase, get_user_local_date
from app.crud.sessions import append_exchange

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/media")


def _today(user_id: str = "") -> str:
    if user_id:
        date_str, _ = get_user_local_date(user_id)
        return date_str
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _save_history(user_id: str, user_text: str, reply_text: str) -> None:
    """Sync helper — runs in BackgroundTasks after the response is sent."""
    try:
        db = get_supabase()
        append_exchange(user_id, user_text, reply_text, db)
    except Exception as e:
        logger.warning("media_routes: history save failed (background)",
                       user_id=user_id, error=str(e))


async def _fetch_meals_safe(user_id: str, date_str: str,
                             auth_token: Optional[str]) -> list:
    """Fetch today's logged meals without raising — returns [] on any error."""
    try:
        return await _fetch_existing_meals(user_id, date_str, auth_token)
    except Exception:
        return []


def _conflict_from_meals(existing_meals: list, meal_type: str) -> Optional[dict]:
    """Filter pre-fetched meals list for a conflict with meal_type."""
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
  "meal_type": "breakfast|lunch|dinner|snack",
  "items": [
    {"name": "food name with estimated portion", "calories": int, "protein_g": float, "carbs_g": float, "fat_g": float, "fiber_g": float}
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
- Infer meal_type from the food content (oatmeal → breakfast, burger → lunch/dinner, etc.)"""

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


@router.post("/voice-meal")
async def voice_meal_log(
    user_id: str = Form(...),
    audio: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Accepts a recorded audio file, transcribes + analyzes as a meal.
    Returns analyzed meal data with conflict info — does NOT log directly.
    Chat UI renders action buttons; user must confirm via POST /api/meal/confirm.

    Optimizations:
    - Gemini call + existing meals fetch run in parallel (saves ~400ms)
    - History save is fire-and-forget via BackgroundTasks (saves ~150ms)
    """
    audio_bytes = await audio.read()
    mime_type = audio.content_type or "audio/webm"
    date_str = _today(user_id)
    auth_token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None

    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=4096)

    # ── Parallel: Gemini transcription + existing meals fetch ──────────────────
    try:
        response, existing_meals = await asyncio.gather(
            client.aio.models.generate_content(
                model=FLASH,
                contents=[
                    _VOICE_MEAL_PROMPT,
                    types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                ],
                config=config,
            ),
            _fetch_meals_safe(user_id, date_str, auth_token),
        )
        parsed = extract_json(response.text)
    except Exception as e:
        logger.warning("Voice meal parse failed", user_id=user_id, error=str(e))
        background_tasks.add_task(_save_history, user_id, "[voice meal]", "[analysis failed]")
        return {"status": "error", "reply": "Couldn't parse the audio. Try typing your meal instead."}

    if isinstance(parsed, list):
        parsed = {"meal_type": "snack", "items": parsed, "estimated_calories": 0,
                  "protein_g": 0, "carbs_g": 0, "fat_g": 0}
    meal_type = (parsed.get("meal_type") or "snack").lower()
    parsed["meal_type"] = meal_type

    # Filter conflict from the already-fetched meals list (no extra HTTP call)
    conflict = _conflict_from_meals(existing_meals, meal_type)

    logger.info("Voice meal analyzed", user_id=user_id, meal_type=meal_type,
                items=parsed.get("items"), has_conflict=bool(conflict))

    # Save history in background — does not block the response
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
):
    """
    Accepts a food photo + optional caption/question, identifies items and estimates nutrition.
    Returns analyzed meal data with conflict info — does NOT log directly.
    Chat UI renders action buttons; user must confirm via POST /api/meal/confirm.

    Optimizations:
    - Gemini call + existing meals fetch run in parallel (saves ~400ms)
    - History save is fire-and-forget via BackgroundTasks (saves ~150ms)
    """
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

    # ── Parallel: Gemini vision analysis + existing meals fetch ───────────────
    try:
        response, existing_meals = await asyncio.gather(
            client.aio.models.generate_content(
                model=FLASH,
                contents=[
                    prompt,
                    types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                ],
                config=config,
            ),
            _fetch_meals_safe(user_id, date_str, auth_token),
        )
        parsed = extract_json(response.text)
    except Exception as e:
        logger.warning("Photo meal parse failed", user_id=user_id, error=str(e))
        background_tasks.add_task(_save_history, user_id, user_text, "[analysis failed]")
        return {"status": "error", "reply": "Couldn't analyze the photo. Make sure the food is visible."}

    if isinstance(parsed, list):
        parsed = {"meal_type": "snack", "items": parsed, "estimated_calories": 0,
                  "protein_g": 0, "carbs_g": 0, "fat_g": 0}
    meal_type = (parsed.get("meal_type") or "snack").lower()
    parsed["meal_type"] = meal_type

    # Filter conflict from the already-fetched meals list (no extra HTTP call)
    conflict = _conflict_from_meals(existing_meals, meal_type)

    logger.info("Photo meal analyzed", user_id=user_id, meal_type=meal_type,
                items=parsed.get("items"), has_conflict=bool(conflict))

    # Save history in background — does not block the response
    reply_text = _format_nutrition_reply(parsed)
    background_tasks.add_task(_save_history, user_id, user_text, reply_text)

    return {
        "status": "analyzed",
        "meal": parsed,
        "meal_type": meal_type,
        "conflict": conflict,
        "caption": caption,
    }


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
