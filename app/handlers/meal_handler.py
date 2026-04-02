import structlog
from supabase import Client
from datetime import datetime, timezone

from app.services.gemini_client import get_client, make_config, extract_json, FLASH

logger = structlog.get_logger(__name__)

_PARSE_PROMPT = """Parse this meal description. Return ONLY valid JSON — no markdown, no extra text.

Message: "{text}"

Return:
{{
  "items": ["item1", "item2"],
  "estimated_calories": int,
  "protein_g": int,
  "carbs_g": int,
  "fat_g": int,
  "fiber_g": int,
  "notes": "optional brief nutritional note"
}}

Use USDA data for estimates. Never return zero macros for real food."""


async def handle_meal_log(user_id: str, text: str, db: Client) -> str:
    client = get_client()
    config = make_config(json_mode=True, temperature=0)

    response = await client.aio.models.generate_content(
        model=FLASH,
        contents=_PARSE_PROMPT.format(text=text),
        config=config,
    )

    try:
        parsed = extract_json(response.text)
    except (ValueError, Exception):
        parsed = {"items": [text], "estimated_calories": 0, "protein_g": 0,
                  "carbs_g": 0, "fat_g": 0, "fiber_g": 0}

    now = datetime.now(timezone.utc).isoformat()
    db.table("meal_logs").insert({
        "user_id": user_id,
        "logged_at": now,
        "raw_text": text,
        "items": parsed.get("items", []),
        "estimated_calories": parsed.get("estimated_calories", 0),
        "protein_g": parsed.get("protein_g", 0),
        "date": now[:10],
    }).execute()

    items_str = ", ".join(parsed.get("items", [text]))
    cal = parsed.get("estimated_calories", 0)
    protein = parsed.get("protein_g", 0)
    carbs = parsed.get("carbs_g", 0)
    fat = parsed.get("fat_g", 0)
    notes = parsed.get("notes", "")

    msg = f"Logged: {items_str}"
    if cal:
        msg += f"\n~{cal} cal · {protein}g protein · {carbs}g carbs · {fat}g fat"
    if notes:
        msg += f"\n{notes}"
    msg += "\n\nentropy://log/meal"
    return msg
