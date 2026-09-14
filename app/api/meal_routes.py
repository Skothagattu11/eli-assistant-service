"""
Meal logging routes — two-step analyze → confirm flow for the chat UI.

Flow:
  1. POST /api/meal/analyze   — Gemini parses food text/description, checks for conflicts
  2. POST /api/meal/confirm   — User confirms action (log / replace / discard), forwarded to personalization API
  3. GET  /api/meal/today/{user_id} — Today's logged meals from personalization API

Twilio SMS uses the old handle_meal_log() directly (no buttons on SMS).
This flow is only for the chat UI where buttons are possible.
"""
import uuid
from datetime import datetime, timezone
from typing import Optional
import httpx
import structlog
from fastapi import APIRouter, BackgroundTasks, Header
from pydantic import BaseModel

from app.core.config import settings
from app.services.gemini_client import get_client, make_config, extract_json, FLASH, FLASH_LITE

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/meal")

_SINGULAR_TYPES = {"breakfast", "lunch", "dinner"}

_PARSE_PROMPT = """Analyze this food description. Return ONLY a valid JSON object — no markdown, no extra text.

Current hour (24h): {hour}
Message: "{text}"

Return exactly this structure:
{{
  "meal_type": "breakfast|lunch|dinner|snack|post_workout",
  "items": [
    {{"name": "food name with portion", "calories": int, "protein_g": float, "carbs_g": float, "fat_g": float, "fiber_g": float}}
  ],
  "estimated_calories": int,
  "protein_g": float,
  "carbs_g": float,
  "fat_g": float,
  "fiber_g": float,
  "notes": "one-sentence nutritional insight"
}}

Rules:
- Infer meal_type from hour and content (hour<11→breakfast, 11-14→lunch, 14-17→snack, 17+→dinner)
- Each item gets its own macro breakdown using USDA averages
- estimated_calories / protein_g / carbs_g / fat_g / fiber_g must equal the sum of all items
- Never return zero macros for real food
- Return a single JSON object, not an array"""


class AnalyzeRequest(BaseModel):
    user_id: str
    text: str
    date: Optional[str] = None


class IngredientConcernsRequest(BaseModel):
    ingredients: list[str]
    recipe_name: Optional[str] = None


class ConfirmRequest(BaseModel):
    user_id: str
    date: Optional[str] = None
    action: str                          # "log" | "replace" | "discard"
    meal: dict
    meal_type: str
    replace_id: Optional[str] = None


def _today(user_id: str = "") -> str:
    if user_id:
        from app.core.database import get_user_local_date
        date_str, _ = get_user_local_date(user_id)
        return date_str
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _current_hour(user_id: str = "") -> int:
    if user_id:
        from app.core.database import get_user_local_date
        from zoneinfo import ZoneInfo
        _, tz_name = get_user_local_date(user_id)
        return datetime.now(ZoneInfo(tz_name)).hour
    return datetime.now(timezone.utc).hour


async def _fetch_existing_meals(user_id: str, date_str: str,
                                 auth_token: Optional[str] = None) -> list:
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
        logger.warning("meal_routes: failed to fetch existing meals", error=str(e))
    return []


async def _post_meal_to_api(user_id: str, date_str: str, meal_payload: dict,
                             auth_token: Optional[str] = None) -> dict:
    base = settings.PERSONALIZATION_API_URL
    headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
    async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
        r = await client.post(
            f"{base}/api/v1/checkins/{user_id}/{date_str}/nutrition/meal",
            json=meal_payload,
        )
        if r.status_code in (200, 201):
            return r.json()
        raise RuntimeError(f"Personalization API returned {r.status_code}: {r.text[:200]}")


async def _delete_meal_from_api(user_id: str, date_str: str, meal_id: str,
                                 auth_token: Optional[str] = None) -> None:
    base = settings.PERSONALIZATION_API_URL
    headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
    try:
        async with httpx.AsyncClient(timeout=6.0, headers=headers) as client:
            await client.delete(
                f"{base}/api/v1/checkins/{user_id}/{date_str}/nutrition/meal/{meal_id}",
            )
    except Exception as e:
        logger.warning("meal_routes: delete existing meal failed", meal_id=meal_id, error=str(e))


def _parse_macros(meal: dict) -> dict:
    return {
        "calories": meal.get("estimated_calories") or meal.get("totals", {}).get("calories") or 0,
        "protein_g": meal.get("protein_g") or meal.get("totals", {}).get("protein_g") or 0,
        "carbs_g": meal.get("carbs_g") or meal.get("totals", {}).get("carbs_g") or 0,
        "fat_g": meal.get("fat_g") or meal.get("totals", {}).get("fat_g") or 0,
        "fiber_g": meal.get("fiber_g") or meal.get("totals", {}).get("fiber_g") or 0,
    }


async def _write_meal_background(
    user_id: str,
    date_str: str,
    meal_payload: dict,
    action: str,
    replace_id: Optional[str],
    auth_token: Optional[str],
) -> None:
    try:
        if action == "replace" and replace_id:
            await _delete_meal_from_api(user_id, date_str, replace_id, auth_token)
        await _post_meal_to_api(user_id, date_str, meal_payload, auth_token)
        logger.info("meal_routes: background write complete",
                    user_id=user_id, action=action, meal_id=meal_payload.get("id"))
    except Exception as e:
        logger.error("meal_routes: background meal write failed",
                     user_id=user_id, action=action, error=str(e))


@router.post("/analyze")
async def analyze_meal(req: AnalyzeRequest, authorization: Optional[str] = Header(None)):
    """Step 1: Parse food description with Gemini, check for conflicts."""
    date_str = req.date or _today(req.user_id)
    auth_token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None

    client = get_client()
    config = make_config(json_mode=True, temperature=0)
    hour = _current_hour(req.user_id)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH_LITE,
            contents=_PARSE_PROMPT.format(text=req.text, hour=hour),
            config=config,
        )
        parsed = extract_json(response.text)
        if isinstance(parsed, list):
            parsed = {"meal_type": "snack", "items": parsed, "estimated_calories": 0,
                      "protein_g": 0, "carbs_g": 0, "fat_g": 0, "fiber_g": 0, "notes": ""}
    except Exception as e:
        logger.warning("meal_routes: Gemini parse failed", error=str(e))
        parsed = {"meal_type": "snack",
                  "items": [{"name": req.text, "calories": 0, "protein_g": 0,
                              "carbs_g": 0, "fat_g": 0, "fiber_g": 0}],
                  "estimated_calories": 0, "protein_g": 0, "carbs_g": 0,
                  "fat_g": 0, "fiber_g": 0, "notes": ""}

    meal_type = parsed.get("meal_type", "snack").lower()
    parsed["meal_type"] = meal_type

    existing = await _fetch_existing_meals(req.user_id, date_str, auth_token)
    existing_by_type = {}
    for m in existing:
        mt = (m.get("type") or m.get("meal_type", "")).lower()
        if mt in _SINGULAR_TYPES and mt not in existing_by_type:
            existing_by_type[mt] = m

    conflict = existing_by_type.get(meal_type)

    logger.info("meal_routes: analyzed", user_id=req.user_id, meal_type=meal_type,
                items=parsed.get("items"), has_conflict=bool(conflict))

    return {"status": "analyzed", "meal": parsed, "meal_type": meal_type,
            "conflict": conflict, "existing_by_type": existing_by_type}


_ALLOWED_CONCERN_PHRASES = {
    "high sodium",
    "added sugar",
    "saturated fat",
    "trans fat",
    "refined carbohydrate",
    "processed ingredient",
    "artificial color",
    "artificial preservative",
}

_CONCERNS_PROMPT = """Review this recipe's ingredient list and flag which of the
following EXACT categories apply. This is a closed set — do not invent new
phrases and do not output an ingredient's own name.

ALLOWED PHRASES (use these exact strings, nothing else):
- "high sodium"
- "added sugar"
- "saturated fat"
- "trans fat"
- "refined carbohydrate"
- "processed ingredient"
- "artificial color"
- "artificial preservative"

Recipe: {recipe_name}
Ingredients:
{ingredients}

Return ONLY valid JSON — no markdown:
{{"ingredients_of_concern": ["high sodium", ...]}}

Rules:
- Every entry must be copied verbatim from the ALLOWED PHRASES list above.
  Never output an ingredient's name (e.g. "feta cheese", "fried eggs") —
  map it to the category it falls under instead ("saturated fat"), or omit
  it if none of the categories genuinely apply.
- A phrase may appear more than once if it's worth attributing to more than
  one ingredient — that's fine, duplicates are not deduplicated here.
- Only flag genuine concerns backed by what's actually in the list — never
  invent problems. An empty list is a valid, common answer for a clean recipe.
- Judge each ingredient by what it typically is, at typical recipe
  quantities.

WORKED EXAMPLE
Ingredients:
- 1 cup heavy cream
- 2 chicken breasts
- 1 tsp cinnamon
- 1/4 cup soy sauce
- 1 tbsp brown sugar
Correct output: {{"ingredients_of_concern": ["saturated fat", "high sodium", "added sugar"]}}
(heavy cream -> saturated fat; soy sauce -> high sodium; brown sugar -> added
sugar; chicken breast and cinnamon are not flagged — nothing here maps to a
category for them.)
INCORRECT output: {{"ingredients_of_concern": ["heavy cream", "soy sauce", "brown sugar"]}}
(these are ingredient names, not categories from the allowed list — never do
this.)"""


@router.post("/ingredient-concerns")
async def ingredient_concerns(
    req: IngredientConcernsRequest,
    authorization: Optional[str] = Header(None),
):
    """
    Reviews a recipe's ingredient list (no photo, no macro estimation — the
    caller already has those) and flags anything a health-conscious eater
    should know about, in the same ingredients_of_concern shape
    _PHOTO_MEAL_PROMPT already produces — so MealScoreService.score() on the
    Flutter side consumes this identically to a photographed meal's concerns,
    no client-side scoring logic duplicated for recipes.
    """
    if not req.ingredients:
        return {"ingredients_of_concern": []}

    client = get_client()
    config = make_config(json_mode=True, temperature=0)
    ingredients_text = "\n".join(f"- {i}" for i in req.ingredients)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH_LITE,
            contents=_CONCERNS_PROMPT.format(
                recipe_name=req.recipe_name or "Recipe",
                ingredients=ingredients_text,
            ),
            config=config,
        )
        parsed = extract_json(response.text)
        concerns = parsed.get("ingredients_of_concern", []) if isinstance(parsed, dict) else []
        # Belt-and-suspenders: drop anything not in the allowed set rather
        # than trust prompt adherence alone — Flash Lite occasionally still
        # returns an ingredient's own name instead of mapping it to a
        # category, and a raw ingredient name here silently fails to move
        # the client's verdict (MealScoreService matches on these phrases).
        concerns = [str(c).strip() for c in concerns if str(c).strip() in _ALLOWED_CONCERN_PHRASES]
    except Exception as e:
        logger.warning("meal_routes: ingredient_concerns failed", error=str(e))
        concerns = []

    return {"ingredients_of_concern": concerns}


@router.post("/confirm")
async def confirm_meal(
    req: ConfirmRequest,
    authorization: Optional[str] = Header(None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Step 2: User confirms their action after seeing the analysis.
    Responds immediately with local macros; DB write happens in background.
    """
    date_str = req.date or _today(req.user_id)
    auth_token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None

    if req.action == "discard":
        return {"status": "discarded", "message": "Meal not logged."}

    macros = _parse_macros(req.meal)
    meal_id = req.meal.get("id") or str(uuid.uuid4())
    now_time = datetime.now(timezone.utc).strftime("%H:%M")

    meal_payload = {
        "id": meal_id,
        "type": req.meal_type,
        "time": req.meal.get("time") or now_time,
        "items": req.meal.get("items") or [],
        "totals": macros,
        "notes": req.meal.get("notes") or "",
    }

    background_tasks.add_task(
        _write_meal_background,
        req.user_id, date_str, meal_payload,
        req.action, req.replace_id, auth_token,
    )

    logger.info("meal_routes: confirm accepted (write enqueued)",
                user_id=req.user_id, action=req.action,
                meal_type=req.meal_type, calories=macros["calories"])

    raw_items = req.meal.get("items") or [req.meal_type]
    items_str = ", ".join(
        i.get("name", str(i)) if isinstance(i, dict) else str(i)
        for i in raw_items
    )
    note = req.meal.get("notes") or ""
    action_label = "Replaced" if req.action == "replace" else "Logged"
    reply = (
        f"{action_label}: {items_str}\n"
        f"~{macros['calories']} cal · {macros['protein_g']}g protein · "
        f"{macros['carbs_g']}g carbs · {macros['fat_g']}g fat"
    )
    if note:
        reply += f"\n{note}"

    return {
        "status": "logged",
        "meal_id": meal_id,
        "meal_type": req.meal_type,
        "macros": macros,
        "daily_totals": macros,
        "gaps": {},
        "reply": reply,
    }


@router.get("/today/{user_id}")
async def get_today_meals(user_id: str, date: Optional[str] = None,
                           authorization: Optional[str] = Header(None)):
    """Fetch today's logged meals from personalization API."""
    date_str = date or _today(user_id)
    auth_token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None

    base = settings.PERSONALIZATION_API_URL
    headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}

    try:
        async with httpx.AsyncClient(timeout=6.0, headers=headers) as client:
            r = await client.get(f"{base}/api/v1/checkins/{user_id}/{date_str}")
            if r.status_code == 200:
                data = r.json()
                nutrition_log = data.get("nutrition_log") or {}
                meals = nutrition_log.get("meals") or []
                return {
                    "date": date_str,
                    "meals": meals,
                    "daily_totals": nutrition_log.get("daily_totals") or {},
                    "targets": nutrition_log.get("targets") or {},
                    "gaps": nutrition_log.get("gaps") or {},
                    "meal_count": len(meals),
                }
            elif r.status_code == 404:
                return {"date": date_str, "meals": [], "daily_totals": {},
                        "targets": {}, "gaps": {}, "meal_count": 0}
    except Exception as e:
        logger.warning("meal_routes: fetch today meals failed", user_id=user_id, error=str(e))

    return {"date": date_str, "meals": [], "daily_totals": {}, "targets": {}, "gaps": {}, "meal_count": 0}
