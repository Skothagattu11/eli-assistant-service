import hashlib
import httpx
import structlog
from supabase import Client
from datetime import datetime, timezone

from app.core.config import settings
from app.services.gemini_client import get_client, make_config, extract_json, FLASH

logger = structlog.get_logger(__name__)

_PARSE_PROMPT = """Parse this meal description and break down EACH ingredient separately.
Return ONLY valid JSON — no markdown, no extra text.

Message: "{text}"

Return:
{{
  "items": [
    {{
      "name": "ingredient name",
      "quantity": "e.g. 1 cup, 4oz",
      "calories": int,
      "protein_g": int,
      "carbs_g": int,
      "fat_g": int,
      "fiber_g": int
    }}
  ],
  "notes": "optional brief nutritional note about the overall meal"
}}

Use USDA data for each ingredient. Estimate a realistic serving size if not specified.
Never return zero macros for real food. Every item must have all macro fields filled."""


async def handle_meal_log(user_id: str, text: str, db: Client) -> str:
    client = get_client()
    config = make_config(temperature=0, max_tokens=2048)

    response = await client.aio.models.generate_content(
        model=FLASH,
        contents=_PARSE_PROMPT.format(text=text),
        config=config,
    )

    try:
        parsed = extract_json(response.text)
    except (ValueError, Exception):
        parsed = {"items": [{"name": text, "calories": 0, "protein_g": 0,
                             "carbs_g": 0, "fat_g": 0, "fiber_g": 0}], "notes": ""}

    now = datetime.now(timezone.utc).isoformat()
    today = now[:10]
    raw_items = parsed.get("items") or []
    notes = parsed.get("notes", "")

    # Compute totals from per-item breakdown
    total_cal = sum(i.get("calories") or 0 for i in raw_items)
    total_protein = sum(i.get("protein_g") or 0 for i in raw_items)
    total_carbs = sum(i.get("carbs_g") or 0 for i in raw_items)
    total_fat = sum(i.get("fat_g") or 0 for i in raw_items)
    total_fiber = sum(i.get("fiber_g") or 0 for i in raw_items)

    # Write to messaging service's meal_logs table (keep raw item names for simplicity)
    db.table("meal_logs").insert({
        "user_id": user_id,
        "logged_at": now,
        "raw_text": text,
        "items": [i.get("name") for i in raw_items],
        "estimated_calories": total_cal,
        "protein_g": total_protein,
        "date": today,
    }).execute()

    # Infer meal type from time of day (UTC)
    hour = datetime.now(timezone.utc).hour
    if hour < 10:
        meal_type = "breakfast"
    elif hour < 14:
        meal_type = "lunch"
    elif hour < 17:
        meal_type = "snack"
    else:
        meal_type = "dinner"

    # Build per-item payload for personalization API (includes individual macros)
    # Note: MealItem.quantity is Optional[float] — include serving size in name instead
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

    # Deterministic ID: same user + date + meal_type always overwrites the same entry.
    # Snacks get a sub-type based on order (snack1 → first snack of day, snack2 → second).
    # For simplicity, snack uses "snack" — if user logs snack again it replaces.
    meal_id = hashlib.md5(f"{user_id}:{today}:{meal_type}".encode()).hexdigest()

    meal_payload = {
        "id": meal_id,
        "type": meal_type,
        "time": now[11:16],  # HH:MM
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

    # Build reply showing per-item breakdown
    item_lines = []
    for i in raw_items:
        qty = f" ({i['quantity']})" if i.get("quantity") else ""
        item_lines.append(
            f"  {i.get('name')}{qty}: {i.get('calories')}cal · "
            f"{i.get('protein_g')}g P · {i.get('carbs_g')}g C · {i.get('fat_g')}g F"
        )

    msg = "Logged:\n" + "\n".join(item_lines)
    msg += f"\n\nTotal: ~{total_cal} cal · {total_protein}g protein · {total_carbs}g carbs · {total_fat}g fat"
    if notes:
        msg += f"\n{notes}"
    msg += "\n\nentropy://log/meal"
    return msg
