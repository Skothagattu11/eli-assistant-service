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
from fastapi import APIRouter, BackgroundTasks, Depends, Header
from pydantic import BaseModel

from app.core.auth import assert_own, member_or_service, subject_for
from app.core.config import settings, get_p_headers
from app.services import ai_consent, ai_gateway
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
    {{"name": "food name with portion", "portion": "the amount as eaten, with grams where you can, e.g. '1 cup cooked (185 g)'", "calories": int, "protein_g": float, "carbs_g": float, "fat_g": float, "fiber_g": float}}
  ],
  "estimated_calories": int,
  "protein_g": float,
  "carbs_g": float,
  "fat_g": float,
  "fiber_g": float,
  "notes": "one-sentence nutritional insight",
  "portion_eaten": float,
  "assumptions": ["each guess you made about an amount, short, e.g. 'medium onion ≈ 110 g'"],
  "questions": ["at most 2 questions, only when a missing amount would change the calories by roughly 100 kcal or more"]
}}

Rules:
- Infer meal_type from hour and content (hour<11→breakfast, 11-14→lunch, 14-17→snack, 17+→dinner)
- Each item gets its own macro breakdown using USDA averages
- estimated_calories / protein_g / carbs_g / fat_g / fiber_g must equal the sum of all items
- Never return zero macros for real food
- portion_eaten: when the message describes a whole recipe or batch and says they ate part of it ("I had 1/3 of it", "half the pan", "one of four servings"), list every ingredient at its FULL recipe quantity and set portion_eaten to that fraction (0.333, 0.5, 0.25). Otherwise 1.0. Never apply the fraction to the items yourself.
- Every item states its portion. When an amount was not given, assume a typical one, say so in assumptions, and ask in questions only if it matters (oil, rice, meat and cheese usually do; a garlic clove does not)
- Return a single JSON object, not an array"""


_MACROS = ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g")


def apply_portion(parsed: dict) -> dict:
    """Scale a whole-recipe parse to the part that was eaten.

    A member listed everything in a pan of fried rice and said they had a third.
    The parser priced every ingredient at full quantity and the sum was logged:
    the whole pan. The parser now returns the recipe as written plus
    portion_eaten, and this does the arithmetic — once, here, rather than
    trusting a model to divide each line correctly.
    """
    try:
        k = float(parsed.get("portion_eaten") or 1.0)
    except (TypeError, ValueError):
        k = 1.0
    if not 0.05 <= k < 0.999:
        parsed["portion_eaten"] = 1.0
        return parsed
    for item in parsed.get("items") or []:
        for m in _MACROS:
            if item.get(m) is not None:
                item[m] = round(float(item[m]) * k, 1)
    if parsed.get("estimated_calories") is not None:
        parsed["estimated_calories"] = round(float(parsed["estimated_calories"]) * k)
    for m in _MACROS[1:]:
        if parsed.get(m) is not None:
            parsed[m] = round(float(parsed[m]) * k, 1)
    parsed["portion_eaten"] = round(k, 3)
    return parsed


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


def _p_headers_for(auth_token: Optional[str]) -> dict:
    """Credentials for a personalization call made on a member's behalf.

    The member's own bearer when we have one — that is what lets the
    personalization API check the token against the user_id in the path and 403
    a mismatch. The service key is NOT added alongside it: `require_user_or_service`
    checks the key first and returns None for it, which skips
    `verify_user_authorization` entirely. Sending both would quietly downgrade an
    authenticated member request to a trusted-service one.

    The service key is for the case where there is no member session at all —
    the vitals page, which authenticates with a link code against the
    personalization API and then reaches these routes through its proxy.
    """
    if auth_token:
        return {"Authorization": f"Bearer {auth_token}"}
    return get_p_headers()


async def _fetch_existing_meals(user_id: str, date_str: str,
                                 auth_token: Optional[str] = None) -> list:
    base = settings.PERSONALIZATION_API_URL
    headers = _p_headers_for(auth_token)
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
    headers = _p_headers_for(auth_token)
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
    """Remove a meal, on the replace path.

    Carries the service key underneath the member's bearer (get_p_headers adds
    both). The bearer alone was not enough: this runs inside a background task
    whose except only logs, so an app request that arrived without a usable
    token would fail here silently — leaving the old meal in place while the new
    one is added, and double-counting the day.
    """
    base = settings.PERSONALIZATION_API_URL
    headers = _p_headers_for(auth_token)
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
async def analyze_meal(req: AnalyzeRequest, authorization: Optional[str] = Header(None),
                       caller: Optional[str] = Depends(member_or_service)):
    """Step 1: Parse food description with Gemini, check for conflicts."""
    req.user_id = subject_for(caller, req.user_id)
    ai_consent.refuse_if_declined(req.user_id)
    ai_gateway.bind_subject(req.user_id)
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

    parsed = apply_portion(parsed)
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

_CONCERNS_PROMPT = """Review this recipe's ingredient list two ways: (1) flag
which of a closed set of concern categories apply, and (2) estimate the
TOTAL sodium, saturated fat, and sugar across the whole list given, using
USDA-average nutrition knowledge for each ingredient at the quantity shown.

The quantities given are already scaled to ONE SERVING — estimate totals for
exactly the list as given, not a larger batch.

ALLOWED CONCERN PHRASES (use these exact strings, nothing else):
- "high sodium"
- "added sugar"
- "saturated fat"
- "trans fat"
- "refined carbohydrate"
- "processed ingredient"
- "artificial color"
- "artificial preservative"

Recipe: {recipe_name}
Ingredients (per serving):
{ingredients}

Return ONLY valid JSON — no markdown:
{{
  "ingredients_of_concern": ["high sodium", ...],
  "sodium_mg": number,
  "saturated_fat_g": number,
  "sugar_g": number
}}

Rules for ingredients_of_concern:
- Every entry must be copied verbatim from the ALLOWED PHRASES list above.
  Never output an ingredient's name (e.g. "feta cheese", "fried eggs") —
  map it to the category it falls under instead ("saturated fat"), or omit
  it if none of the categories genuinely apply.
- List each applicable category ONCE, even if several ingredients contribute
  to it — this is a set of concerns for the recipe, not a per-ingredient tally.
- Only flag genuine concerns backed by what's actually in the list — never
  invent problems. An empty list is a valid, common answer for a clean recipe.
- Judge each ingredient by what it typically is, at typical recipe
  quantities.

Rules for the numeric estimates:
- sodium_mg, saturated_fat_g, sugar_g are TOTALS for the whole ingredient
  list given (one serving), not per-ingredient breakdowns.
- Use realistic USDA-average values per ingredient at the stated quantity —
  e.g. 1 tbsp soy sauce ≈ 900mg sodium, 1 tsp salt ≈ 2300mg sodium, 20g
  cheddar ≈ 4g saturated fat, 1 tbsp honey ≈ 17g sugar.
- If an ingredient has no meaningful sodium/sat-fat/sugar contribution
  (herbs, spices, water), treat its contribution as 0 for that nutrient.
- Round to the nearest whole number for sodium_mg, nearest 0.1 for the
  gram values. Never omit these fields or return null — estimate your best
  number even for a clean recipe (small nonzero values are fine and expected).

WORKED EXAMPLE
Ingredients (per serving):
- 0.5 cup heavy cream
- 1 chicken breast
- 1 tsp cinnamon
- 2 tbsp soy sauce
- 0.5 tbsp brown sugar
Correct output: {{"ingredients_of_concern": ["saturated fat", "high sodium", "added sugar"], "sodium_mg": 1160, "saturated_fat_g": 11.4, "sugar_g": 6.5}}
(heavy cream -> saturated fat; soy sauce -> high sodium; brown sugar -> added
sugar; chicken breast and cinnamon are not flagged — nothing here maps to a
category for them. Each concern category appears once even though multiple
ingredients could touch it.)
INCORRECT output: {{"ingredients_of_concern": ["heavy cream", "soy sauce", "brown sugar", "saturated fat", "saturated fat"], "sodium_mg": null, ...}}
(ingredient names instead of categories, duplicate categories, and a missing
numeric estimate — never do any of this.)"""


@router.post("/ingredient-concerns")
async def ingredient_concerns(
    req: IngredientConcernsRequest,
    authorization: Optional[str] = Header(None),
    # No member data in this one, but it is a model call: signed-in only.
    _caller: Optional[str] = Depends(member_or_service),
):
    """
    Reviews a recipe's ingredient list (no photo, no macro estimation — the
    caller already has those) and returns both a category-flag list AND real
    per-serving sodium/saturated-fat/sugar estimates.

    The category list alone used to drive the Flutter verdict by raw string
    count, which meant any recipe with 2+ flagged ingredients (extremely
    common — a slice of cheese plus a spoon of mayo both map to "processed
    ingredient") always landed on "avoid" regardless of actual severity. The
    numeric fields let the client score against real per-portion thresholds
    (UK FSA-style bands) instead of a category tally.
    """
    if not req.ingredients:
        return {"ingredients_of_concern": [], "sodium_mg": 0, "saturated_fat_g": 0, "sugar_g": 0}

    client = get_client()
    # thinking_budget=0: gemini-2.5-flash thinks by default, and those tokens
    # draw from the SAME max_output_tokens budget as the visible JSON — a
    # short 2-3 ingredient list stayed under budget, but longer recipes
    # (15-20+ ingredients) silently burned through it on thinking and came
    # back truncated/empty, which is why this endpoint started returning
    # empty concerns and null nutrients for anything but the smallest
    # recipes right after the FLASH_LITE -> FLASH switch. This task is
    # estimation against a fixed schema, not reasoning that benefits from
    # thinking. max_tokens raised from the 1024 default since even the
    # visible JSON for a 20-ingredient recipe can run long.
    config = make_config(json_mode=True, temperature=0, thinking_budget=0, max_tokens=2048)
    ingredients_text = "\n".join(f"- {i}" for i in req.ingredients)

    def _num(v) -> float:
        try:
            return round(float(v), 2)
        except (TypeError, ValueError):
            return 0.0

    try:
        # FLASH, not FLASH_LITE: this call does real quantitative reasoning
        # (estimating sodium/sat-fat/sugar mg/g from ingredient quantities),
        # not just classification. Flash Lite was producing implausibly high,
        # suspiciously clustered sodium estimates (2500-2800mg for very
        # different dishes) — a production spot-check found it invented a
        # large absolute number even for ingredients with no stated quantity
        # ("Salt" with nothing to anchor to), and was still off even when
        # given real quantities (0.25 tsp salt read as ~2500mg vs a realistic
        # ~800-1500mg). Flash's stronger reasoning is worth the small
        # cost/latency increase for a number that directly drives the
        # AVOID/CAUTION verdict split.
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=_CONCERNS_PROMPT.format(
                recipe_name=req.recipe_name or "Recipe",
                ingredients=ingredients_text,
            ),
            config=config,
        )
        parsed = extract_json(response.text)
        parsed = parsed if isinstance(parsed, dict) else {}
        concerns = parsed.get("ingredients_of_concern", [])
        # Belt-and-suspenders: drop anything not in the allowed set rather
        # than trust prompt adherence alone — Flash Lite occasionally still
        # returns an ingredient's own name instead of mapping it to a
        # category, and a raw ingredient name here silently fails to move
        # the client's verdict (RecipeService matches on these phrases).
        # Deduped and order-preserved — each category should describe the
        # recipe once, not once per ingredient that touches it.
        seen = set()
        clean_concerns = []
        for c in concerns:
            c = str(c).strip()
            if c in _ALLOWED_CONCERN_PHRASES and c not in seen:
                seen.add(c)
                clean_concerns.append(c)
        concerns = clean_concerns
        sodium_mg = _num(parsed.get("sodium_mg"))
        saturated_fat_g = _num(parsed.get("saturated_fat_g"))
        sugar_g = _num(parsed.get("sugar_g"))
    except Exception as e:
        logger.warning("meal_routes: ingredient_concerns failed", error=str(e))
        concerns = []
        sodium_mg = saturated_fat_g = sugar_g = None

    return {
        "ingredients_of_concern": concerns,
        "sodium_mg": sodium_mg,
        "saturated_fat_g": saturated_fat_g,
        "sugar_g": sugar_g,
    }


@router.post("/confirm")
async def confirm_meal(
    req: ConfirmRequest,
    authorization: Optional[str] = Header(None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    caller: Optional[str] = Depends(member_or_service),
):
    """
    Step 2: User confirms their action after seeing the analysis.
    Responds immediately with local macros; DB write happens in background.
    """
    req.user_id = subject_for(caller, req.user_id)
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
        # Carried through so a photographed meal comes back with its name and
        # picture; both are optional and absent for text-logged meals.
        "title": req.meal.get("title") or None,
        "image_path": req.meal.get("image_path") or None,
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
                           authorization: Optional[str] = Header(None),
                           caller: Optional[str] = Depends(member_or_service)):
    """Fetch today's logged meals from personalization API."""
    assert_own(caller, user_id)
    date_str = date or _today(user_id)
    auth_token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None

    base = settings.PERSONALIZATION_API_URL
    headers = _p_headers_for(auth_token)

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
