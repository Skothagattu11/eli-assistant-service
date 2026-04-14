import hashlib
import re
import uuid
import httpx
import structlog
from supabase import Client
from datetime import datetime, timezone

from app.core.config import settings
from app.core.database import get_user_local_date
from app.services.gemini_client import get_client, make_config, extract_json, FLASH

logger = structlog.get_logger(__name__)

# Use string concat (not .format()) to avoid conflicts with curly braces in JSON template
_PARSE_PROMPT_PREFIX = """Parse this meal description and break down EACH ingredient separately.
Return ONLY valid JSON — no markdown, no extra text.

Message: \""""

_PARSE_PROMPT_SUFFIX = """\"

Return:
{
  "items": [
    {
      "name": "ingredient name",
      "quantity": "e.g. 1 cup, 4oz",
      "calories": int,
      "protein_g": int,
      "carbs_g": int,
      "fat_g": int,
      "fiber_g": int
    }
  ],
  "notes": "optional brief nutritional note about the overall meal"
}

Use USDA data for each ingredient. Estimate a realistic serving size if not specified.
Never return zero macros for real food. Every item must have all macro fields filled."""


def _detect_meal_type(text: str, user_tz: str = "America/New_York") -> str:
    """
    Extract meal type from message text first (most reliable).
    Falls back to user's local hour if no explicit mention.

    Handles: 'for breakfast', 'had lunch', 'ate dinner', 'as a snack',
    'pre-workout', 'post-workout', 'at breakfast', 'my lunch', etc.
    """
    lower = text.lower()
    # Explicit mentions take priority
    if re.search(r'\b(breakfast|morning meal|brekkie)\b', lower):
        return "breakfast"
    if re.search(r'\b(lunch|midday|noon meal)\b', lower):
        return "lunch"
    if re.search(r'\b(dinner|supper|evening meal)\b', lower):
        return "dinner"
    if re.search(r'\b(pre.?workout|pre workout|before (gym|workout|training))\b', lower):
        return "pre_workout"
    if re.search(r'\b(post.?workout|post workout|after (gym|workout|training))\b', lower):
        return "post_workout"
    if re.search(r'\b(snack|munch|bite)\b', lower):
        return "snack"
    # Fall back to user's local hour
    from zoneinfo import ZoneInfo
    try:
        hour = datetime.now(ZoneInfo(user_tz)).hour
    except Exception:
        hour = datetime.now(ZoneInfo("America/New_York")).hour
    if hour < 10:
        return "breakfast"
    elif hour < 13:
        return "lunch"
    elif hour < 17:
        return "snack"
    else:
        return "dinner"


async def handle_meal_log(user_id: str, text: str, db: Client) -> str:
    client = get_client()
    config = make_config(temperature=0, max_tokens=2048)

    # Build prompt with string concat to avoid .format() brace conflicts
    prompt = _PARSE_PROMPT_PREFIX + text + _PARSE_PROMPT_SUFFIX

    response = await client.aio.models.generate_content(
        model=FLASH,
        contents=prompt,
        config=config,
    )

    try:
        parsed = extract_json(response.text)
    except (ValueError, Exception) as e:
        logger.warning("Meal parse failed, retrying with json_mode", user_id=user_id,
                       error=str(e), raw=response.text[:300])
        # Retry with explicit JSON mode
        try:
            config2 = make_config(json_mode=True, temperature=0, max_tokens=2048)
            response2 = await client.aio.models.generate_content(
                model=FLASH, contents=prompt, config=config2,
            )
            parsed = extract_json(response2.text)
        except Exception as e2:
            logger.error("Meal parse retry also failed", user_id=user_id,
                         error=str(e2), raw=getattr(response2, 'text', '')[:300])
            parsed = {"items": [{"name": text, "calories": 0, "protein_g": 0,
                                 "carbs_g": 0, "fat_g": 0, "fiber_g": 0}], "notes": ""}

    now = datetime.now(timezone.utc).isoformat()
    # Use user's timezone for the date — not UTC (avoids splitting evening meals to next day)
    today, _tz = get_user_local_date(user_id, db)
    raw_items = parsed.get("items") or []
    notes = parsed.get("notes", "")

    # Compute totals from per-item breakdown
    total_cal = sum(i.get("calories") or 0 for i in raw_items)
    total_protein = sum(i.get("protein_g") or 0 for i in raw_items)
    total_carbs = sum(i.get("carbs_g") or 0 for i in raw_items)
    total_fat = sum(i.get("fat_g") or 0 for i in raw_items)
    total_fiber = sum(i.get("fiber_g") or 0 for i in raw_items)

    # Write to messaging service's meal_logs table
    db.table("meal_logs").insert({
        "user_id": user_id,
        "logged_at": now,
        "raw_text": text,
        "items": [i.get("name") for i in raw_items],
        "estimated_calories": total_cal,
        "protein_g": total_protein,
        "date": today,
    }).execute()

    # Detect meal type from message text (falls back to user's local hour)
    meal_type = _detect_meal_type(text, user_tz=_tz)

    # Per-item payload — include serving size in name (MealItem.quantity is Optional[float])
    checkin_items = [
        {
            "name": f"{i.get('name', '')} ({i['quantity']})" if i.get("quantity") else i.get("name", ""),
            "calories": i.get("calories"),
            "protein_g": i.get("protein_g"),
            "carbs_g": i.get("carbs_g"),
            "fat_g": i.get("fat_g"),
            "fiber_g": i.get("fiber_g"),
        }
        for i in raw_items
    ]

    # Unique ID per meal — allows multiple meals of the same type per day
    meal_id = uuid.uuid4().hex

    meal_payload = {
        "id": meal_id,
        "type": meal_type,
        "time": now[11:16],
        "logged_at": now,
        "notes": f"{text}{' — ' + notes if notes else ''}",
        "items": checkin_items,
        "totals": {
            "calories": total_cal,
            "protein_g": total_protein,
            "carbs_g": total_carbs,
            "fat_g": total_fat,
            "fiber_g": total_fiber,
        },
    }

    try:
        async with httpx.AsyncClient(timeout=5.0) as http_client:
            r = await http_client.post(
                f"{settings.PERSONALIZATION_API_URL}/api/v1/checkins/{user_id}/{today}/nutrition/meal",
                json=meal_payload,
            )
            if r.status_code not in (200, 201):
                logger.warning("Nutrition checkin sync failed", user_id=user_id,
                               status=r.status_code, body=r.text[:200])
            else:
                logger.info("Nutrition synced to checkin", user_id=user_id,
                            meal_type=meal_type, items=len(checkin_items))
    except Exception as e:
        logger.warning("Nutrition checkin sync error", user_id=user_id, error=str(e))

    # Reply: per-item breakdown
    item_lines = []
    for i in raw_items:
        qty = f" ({i['quantity']})" if i.get("quantity") else ""
        item_lines.append(
            f"  {i.get('name')}{qty}: {i.get('calories')}cal · "
            f"{i.get('protein_g')}g P · {i.get('carbs_g')}g C · {i.get('fat_g')}g F"
        )

    msg = f"Logged ({meal_type}):\n" + "\n".join(item_lines)
    msg += f"\n\nTotal: ~{total_cal} cal · {total_protein}g protein · {total_carbs}g carbs · {total_fat}g fat"
    if notes:
        msg += f"\n{notes}"
    msg += "\n\nentropy://log/meal"
    return msg
