"""
Writes the assistant performs on the member's behalf.

WHY THIS IS ALLOWED WHEN THE ACTION-LINK LAYER REFUSES

`action_routes.perform` will not write without a bearer token belonging to the
token's own user, and that is correct *for a link*: a link travels. It arrives
in iMessage, where forwarding a thread is one tap and screenshotting it is one
button, so possession of a link can never be proof of identity.

An inbound message is not a link. By the time dispatch runs, the member has
already been identified by the channel itself:

    the Sendblue webhook resolves from_number against imessage_activations
    (active, channel='sendblue') and DROPS anything it does not recognise;
    that row exists only because the member, signed in on the web, was shown a
    pairing code and chose to text it from that handset.

So identity here rests on possession of a paired handset plus a pairing
ceremony performed while authenticated — which is strictly stronger than
holding a URL somebody forwarded. The in-app chat path is authenticated the
same way, by the app session that supplied the user_id.

That is the whole argument, and it is why `can_write` is passed in explicitly
rather than assumed: any future caller that cannot establish identity from its
channel must pass False and get the link tools instead.

WHAT IT WRITES, AND WHERE

`user_daily_logs`, upserted on (user_id, log_date) — the same table and the
same conflict target the app uses in user_daily_logs_service.dart. Writing
anywhere else would produce a number the app cannot see, which is worse than
not writing at all.

Water is ADDITIVE because that is how people speak: "I had two glasses" means
two more, not a total of two. Weight is a SET, because a weight is a reading.
Getting that backwards silently corrupts a day.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict

import httpx
import structlog

from app.core.config import settings, get_p_headers
from app.core.database import get_supabase

logger = structlog.get_logger(__name__)

TABLE = "user_daily_logs"

# A glass is 250 ml, as the app's quick-add buttons use.
GLASS_ML = 250

# Nobody drinks 40 litres, and nobody weighs 8 kg. These are not validation so
# much as a guard against a model mis-parsing "8" as kilos or "2" as litres and
# writing something the member then has to find and undo.
WATER_MAX_ML = 10_000
WEIGHT_MIN_KG, WEIGHT_MAX_KG = 25.0, 350.0

LB_PER_KG = 2.20462


def _day(day: str | None) -> str:
    if not day or day == "today":
        return date.today().isoformat()
    if day == "yesterday":
        return (date.today() - timedelta(days=1)).isoformat()
    try:
        datetime.strptime(day, "%Y-%m-%d")
        return day
    except ValueError:
        return date.today().isoformat()


def _row(user_id: str, log_date: str) -> Dict[str, Any] | None:
    db = get_supabase()
    try:
        res = (
            db.table(TABLE)
            .select("water_ml, weight_kg")
            .eq("user_id", user_id)
            .eq("log_date", log_date)
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        return rows[0] if rows else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.read_failed", error=str(exc))
        return None


def _upsert(user_id: str, log_date: str, patch: Dict[str, Any]) -> bool:
    db = get_supabase()
    try:
        db.table(TABLE).upsert(
            {
                "user_id": user_id,
                "log_date": log_date,
                **patch,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="user_id,log_date",
        ).execute()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("log_writer.upsert_failed", error=str(exc)[:200])
        return False


# ── water ─────────────────────────────────────────────────────────────────────

def add_water(user_id: str, ml: int | None = None, glasses: float | None = None,
              day: str | None = None) -> Dict[str, Any]:
    """Add to the day's water. Returns the new total so the reply can state it."""
    log_date = _day(day)
    amount = int(ml or 0) + int(round((glasses or 0) * GLASS_ML))
    if amount <= 0:
        return {"error": "nothing to add — say how much, in ml or glasses"}
    if amount > WATER_MAX_ML:
        return {"error": f"{amount} ml is implausible for one entry; confirm the amount"}

    current = int((_row(user_id, log_date) or {}).get("water_ml") or 0)
    total = min(current + amount, WATER_MAX_ML * 3)
    if not _upsert(user_id, log_date, {"water_ml": total}):
        return {"error": "could not save it"}

    logger.info("log_writer.water", added_ml=amount, total_ml=total)
    return {
        "logged": True, "added_ml": amount, "total_ml": total,
        "total_litres": round(total / 1000, 2), "day": log_date,
    }


def set_water(user_id: str, ml: int, day: str | None = None) -> Dict[str, Any]:
    """Replace the day's water — for a correction, not an addition."""
    log_date = _day(day)
    ml = max(0, int(ml))
    if ml > WATER_MAX_ML:
        return {"error": f"{ml} ml is implausible; confirm the amount"}
    if not _upsert(user_id, log_date, {"water_ml": ml}):
        return {"error": "could not save it"}
    logger.info("log_writer.water_set", total_ml=ml)
    return {"logged": True, "total_ml": ml, "total_litres": round(ml / 1000, 2), "day": log_date}


# ── weight ────────────────────────────────────────────────────────────────────

def set_weight(user_id: str, value: float, unit: str = "lbs",
               day: str | None = None) -> Dict[str, Any]:
    """Record a weight. Stored in kg, which is what the column holds."""
    log_date = _day(day)
    unit = (unit or "lbs").lower()
    kg = float(value) / LB_PER_KG if unit in ("lb", "lbs", "pound", "pounds") else float(value)

    if not (WEIGHT_MIN_KG <= kg <= WEIGHT_MAX_KG):
        # Nearly always a unit mix-up rather than a real reading.
        return {"error": f"{value} {unit} does not look right — confirm the number and the unit"}

    if not _upsert(user_id, log_date, {"weight_kg": round(kg, 2)}):
        return {"error": "could not save it"}

    logger.info("log_writer.weight", kg=round(kg, 2))
    return {
        "logged": True, "weight_kg": round(kg, 2),
        "weight_lbs": round(kg * LB_PER_KG, 1), "day": log_date,
    }


# ── meals ─────────────────────────────────────────────────────────────────────

async def log_meal(user_id: str, description: str, meal_type: str | None = None,
                   day: str | None = None) -> Dict[str, Any]:
    """Log a meal from a plain description.

    The macros come from the existing /api/meal/analyze prompt rather than from
    the conversation model. That parser is tuned for food and returns grams; a
    chat model asked for calories mid-conversation will happily invent a
    confident number, which is the exact failure this whole assistant is built
    to avoid. Here the estimate at least comes from the thing designed to make
    it, and the reply says it is an estimate.
    """
    log_date = _day(day)
    base = settings.PERSONALIZATION_API_URL.rstrip("/")

    # Parse with the food-specific prompt.
    try:
        from app.api.meal_routes import _PARSE_PROMPT, _current_hour  # noqa: PLC0415
        from app.services.gemini_client import FLASH_LITE, extract_json, get_client, make_config  # noqa: PLC0415

        resp = await get_client().aio.models.generate_content(
            model=FLASH_LITE,
            contents=_PARSE_PROMPT.format(text=description, hour=_current_hour(user_id)),
            config=make_config(json_mode=True, temperature=0),
        )
        parsed = extract_json(resp.text) or {}
        if isinstance(parsed, list):
            parsed = {"items": parsed}
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.meal_parse_failed", error=str(exc)[:160])
        return {"error": "could not work out the macros for that"}

    kind = (meal_type or parsed.get("meal_type") or "snack").lower()
    if kind not in ("breakfast", "lunch", "dinner", "snack", "pre_workout", "post_workout"):
        kind = "snack"

    items = parsed.get("items") or []

    # Macros go in `totals`, which is the field the Meal model actually has.
    # Sending them as flat keys silently dropped them — the items landed with
    # their own macros but daily_totals came back all null, so a logged
    # breakfast counted as zero calories towards the day.
    #
    # Summed from the items rather than taken from `estimated_calories`: the
    # per-item numbers are what the page renders, and a meal whose total
    # disagrees with its own rows is a bug report waiting to happen.
    def _sum(key: str) -> float:
        return round(sum(float(i.get(key) or 0) for i in items), 1)

    totals = {
        "calories": _sum("calories") or float(parsed.get("estimated_calories") or 0),
        "protein_g": _sum("protein_g") or float(parsed.get("protein_g") or 0),
        "carbs_g": _sum("carbs_g") or float(parsed.get("carbs_g") or 0),
        "fat_g": _sum("fat_g") or float(parsed.get("fat_g") or 0),
        "fiber_g": _sum("fiber_g") or float(parsed.get("fiber_g") or 0),
    }

    meal = {
        "id": f"asst-{int(datetime.now(timezone.utc).timestamp())}",
        "type": kind,
        "title": description[:120],
        "items": items,
        "totals": totals,
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }

    # Through the API, not the table: it recomputes daily_totals, which a raw
    # insert would leave stale.
    try:
        async with httpx.AsyncClient(timeout=12.0, headers=get_p_headers()) as c:
            r = await c.post(
                f"{base}/api/v1/checkins/{user_id}/{log_date}/nutrition/meal", json=meal
            )
        if r.status_code not in (200, 201):
            logger.warning("log_writer.meal_post_failed", status=r.status_code)
            return {"error": "could not save the meal"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.meal_post_error", error=str(exc)[:160])
        return {"error": "could not save the meal"}

    logger.info("log_writer.meal", meal_type=kind, kcal=totals["calories"])
    return {
        "logged": True, "meal_type": kind, "name": meal["title"],
        "calories": totals["calories"], "protein_g": totals["protein_g"],
        "carbs_g": totals["carbs_g"], "fat_g": totals["fat_g"],
        "day": log_date, "estimated": True,
    }


# ── read-back ─────────────────────────────────────────────────────────────────

def get_day(user_id: str, day: str | None = None) -> Dict[str, Any]:
    """What is on the manual log for a day.

    This is the read the assistant never had. With it, "how much water have I
    had" is answerable from the record instead of refused.
    """
    log_date = _day(day)
    row = _row(user_id, log_date) or {}
    water = row.get("water_ml")
    kg = row.get("weight_kg")
    return {
        "day": log_date,
        "water_ml": int(water) if water is not None else None,
        "water_litres": round(int(water) / 1000, 2) if water is not None else None,
        "weight_kg": float(kg) if kg is not None else None,
        "weight_lbs": round(float(kg) * LB_PER_KG, 1) if kg is not None else None,
        "note": "null means nothing logged that day — not zero.",
    }
