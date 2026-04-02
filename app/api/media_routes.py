"""
Media analysis routes — voice and camera input for meal/ingredient analysis.
Uses Gemini's multimodal capabilities: audio Part for voice, image Part for photos.
"""
from datetime import datetime, timezone

import structlog
from fastapi import APIRouter, File, Form, UploadFile
from google.genai import types

from app.core.database import get_supabase
from app.services.gemini_client import get_client, make_config, extract_json, FLASH

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/media")

_VOICE_MEAL_PROMPT = """The user recorded a voice message describing food they ate or a meal.
Transcribe the audio, then analyze the meal.
Return ONLY valid JSON — no markdown:
{
  "transcription": "what they said",
  "items": ["item1", "item2"],
  "estimated_calories": int,
  "protein_g": int,
  "carbs_g": int,
  "fat_g": int,
  "fiber_g": int,
  "notes": "brief nutritional insight"
}
Use USDA data for estimates. Never return zero macros for real food."""

_PHOTO_MEAL_PROMPT = """Analyze this food photo.
Identify all visible food items and estimate nutritional content using USDA data.
Return ONLY valid JSON — no markdown:
{
  "items": ["item1", "item2"],
  "estimated_calories": int,
  "protein_g": int,
  "carbs_g": int,
  "fat_g": int,
  "fiber_g": int,
  "ingredients_of_concern": ["high sodium", "processed sugar"],
  "notes": "brief nutritional insight"
}
Never return zero macros for visible food."""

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
    items_str = ", ".join(parsed.get("items", []))
    cal = parsed.get("estimated_calories", 0) or parsed.get("calories_per_serving", 0)
    protein = parsed.get("protein_g", 0)
    carbs = parsed.get("carbs_g", 0)
    fat = parsed.get("fat_g", 0)
    notes = parsed.get("notes") or parsed.get("verdict") or ""
    concerns = parsed.get("ingredients_of_concern", [])

    lines = []
    if transcription:
        lines.append(f'"{transcription}"')
    if items_str:
        lines.append(f"Logged: {items_str}")
    if cal:
        lines.append(f"~{cal} cal · {protein}g protein · {carbs}g carbs · {fat}g fat")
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
):
    """Accepts a recorded audio file, transcribes + analyzes as a meal log."""
    db = get_supabase()
    audio_bytes = await audio.read()
    mime_type = audio.content_type or "audio/webm"

    client = get_client()
    config = make_config(json_mode=True, temperature=0)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=[
                _VOICE_MEAL_PROMPT,
                types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
            ],
            config=config,
        )
        parsed = extract_json(response.text)
    except Exception as e:
        logger.warning("Voice meal parse failed", user_id=user_id, error=str(e))
        return {"status": "error", "reply": "Couldn't parse the audio. Try typing your meal instead."}

    now = datetime.now(timezone.utc).isoformat()
    db.table("meal_logs").insert({
        "user_id": user_id,
        "logged_at": now,
        "raw_text": parsed.get("transcription", "voice input"),
        "items": parsed.get("items", []),
        "estimated_calories": parsed.get("estimated_calories", 0),
        "protein_g": parsed.get("protein_g", 0),
        "date": now[:10],
    }).execute()

    reply = _format_nutrition_reply(parsed, transcription=parsed.get("transcription"))
    return {"status": "ok", "reply": reply, "intent": "meal_log", "data": parsed}


@router.post("/photo-meal")
async def photo_meal_log(
    user_id: str = Form(...),
    image: UploadFile = File(...),
):
    """Accepts a food photo, identifies items and estimates nutrition."""
    db = get_supabase()
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    client = get_client()
    config = make_config(json_mode=True, temperature=0)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=[
                _PHOTO_MEAL_PROMPT,
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            ],
            config=config,
        )
        parsed = extract_json(response.text)
    except Exception as e:
        logger.warning("Photo meal parse failed", user_id=user_id, error=str(e))
        return {"status": "error", "reply": "Couldn't analyze the photo. Make sure the food is visible."}

    now = datetime.now(timezone.utc).isoformat()
    db.table("meal_logs").insert({
        "user_id": user_id,
        "logged_at": now,
        "raw_text": "photo",
        "items": parsed.get("items", []),
        "estimated_calories": parsed.get("estimated_calories", 0),
        "protein_g": parsed.get("protein_g", 0),
        "date": now[:10],
    }).execute()

    reply = _format_nutrition_reply(parsed)
    return {"status": "ok", "reply": reply, "intent": "meal_log", "data": parsed}


@router.post("/scan-ingredients")
async def scan_ingredients(
    user_id: str = Form(...),
    image: UploadFile = File(...),
):
    """Scans a nutrition label or ingredient list from a photo."""
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    client = get_client()
    config = make_config(json_mode=True, temperature=0)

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
        return {"status": "error", "reply": "Couldn't read the label. Try a clearer photo."}

    reply = _format_nutrition_reply(parsed)
    return {"status": "ok", "reply": reply, "intent": "cart_check", "data": parsed}
