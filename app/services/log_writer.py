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
from typing import Any, Dict, Optional

import uuid

import httpx
import structlog

from app.core.config import settings, get_p_headers
from app.core.database import get_supabase
from app.crud import meal_drafts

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


#: Timezone per member, cached for the process. get_user_local_date hits
#: user_profiles, and this is called on every read and every write — but a
#: member's timezone does not change between two texts, so paying for that query
#: each time buys nothing. Cleared on restart, which is the right staleness for
#: something that changes when someone moves house.
_TZ_CACHE: Dict[str, str] = {}


def _member_today(user_id: str | None) -> date:
    """TODAY WHERE THE MEMBER IS, not where the server is.

    This is the whole bug. Cloud Run runs in UTC, so `date.today()` rolls over at
    19:00 or 20:00 Eastern — which means a member logging dinner at 8pm had it
    written to TOMORROW. The row existed, the number was right, and it was on a
    day that had not happened yet: invisible on today's log, silently inflating
    tomorrow's, and impossible to explain without knowing the server's clock.
    That is why specifying the date by hand was the only way to log properly.

    Falls back to the server's date only when there is no user_id at all, which
    no caller in this module does.
    """
    if not user_id:
        return date.today()

    tz_name = _TZ_CACHE.get(user_id)
    if tz_name is None:
        try:
            from app.core.database import get_user_local_date  # noqa: PLC0415

            today_str, tz_name = get_user_local_date(user_id, get_supabase())
            _TZ_CACHE[user_id] = tz_name
            return date.fromisoformat(today_str)
        except Exception as exc:  # noqa: BLE001
            logger.warning("log_writer.tz_lookup_failed", error=str(exc)[:160])
            return date.today()

    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        return datetime.now(ZoneInfo(tz_name)).date()
    except Exception:  # noqa: BLE001
        return date.today()


def _day(day: str | None, user_id: str | None = None) -> str:
    """Resolve a day reference against the MEMBER's calendar.

    "today" and "yesterday" are the member's, not the server's. An explicit
    YYYY-MM-DD is taken as given — they said it, so it is theirs.
    """
    today = _member_today(user_id)
    if not day or day == "today":
        return today.isoformat()
    if day == "yesterday":
        return (today - timedelta(days=1)).isoformat()
    try:
        datetime.strptime(day, "%Y-%m-%d")
        return day
    except ValueError:
        return today.isoformat()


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
    log_date = _day(day, user_id)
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
    log_date = _day(day, user_id)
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
    log_date = _day(day, user_id)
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

async def _parse_meal(user_id: str, description: str) -> Dict[str, Any]:
    """The food parser on a description, scaled to the share eaten. Raises
    ValueError when it cannot work the meal out."""
    try:
        from app.api.meal_routes import _PARSE_PROMPT, _current_hour, apply_portion  # noqa: PLC0415
        from app.services.gemini_client import FLASH_LITE, extract_json, get_client, make_config  # noqa: PLC0415

        resp = await get_client().aio.models.generate_content(
            model=FLASH_LITE,
            contents=_PARSE_PROMPT.format(text=description, hour=_current_hour(user_id)),
            config=make_config(json_mode=True, temperature=0),
        )
        parsed = extract_json(resp.text) or {}
        if isinstance(parsed, list):
            parsed = {"items": parsed}
        return apply_portion(parsed)
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.meal_parse_failed", error=str(exc)[:160])
        raise ValueError("could not work out the macros for that") from exc


def _build_meal(parsed: Dict[str, Any], description: str, meal_type: str | None) -> Dict[str, Any]:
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
        # Seconds alone collided: two meals in one turn shared an id, and
        # remove_meal then took both.
        "id": f"asst-{int(datetime.now(timezone.utc).timestamp())}-{uuid.uuid4().hex[:6]}",
        "type": kind,
        "title": description[:120],
        "items": items,
        "totals": totals,
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }

    return meal


async def _post_meal(user_id: str, log_date: str, meal: Dict[str, Any]) -> Dict[str, Any]:
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    kind, items, totals = meal["type"], meal["items"], meal["totals"]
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
        # The endpoint returns the whole NutritionLog with daily_totals already
        # recomputed, so the running total costs nothing extra — and "you're at
        # 1,240 for the day" is the half of the answer the member actually
        # steers by. The meal's own macros alone leave them doing the addition.
        saved = r.json() if r.content else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.meal_post_error", error=str(exc)[:160])
        return {"error": "could not save the meal"}

    day_totals = (saved or {}).get("daily_totals") or {}

    def _n(v: Any) -> float | None:
        try:
            return round(float(v), 1) if v is not None else None
        except (TypeError, ValueError):
            return None

    logger.info("log_writer.meal", meal_type=kind, kcal=totals["calories"])
    # Nested, not flat. A flat shape put `carbs_g` (this meal) and
    # `day_total_carbs_g` (everything today) side by side, and asked "what were
    # the carbs on that lunch" the model answered with the day's 135g — which is
    # 540 kcal on its own, against a 352 kcal meal. Two keys one word apart is a
    # trap; two objects with names that say what they cover is not.
    return {
        "logged": True,
        "meal_type": kind,
        "name": meal["title"],
        "this_meal": {
            "calories": totals["calories"],
            "protein_g": totals["protein_g"],
            "carbs_g": totals["carbs_g"],
            "fat_g": totals["fat_g"],
            "fiber_g": totals["fiber_g"],
            # What each item contributed, so "was it the salad or the dressing?"
            # has an answer without a second round trip.
            "items": [
                {"name": i.get("name"), "calories": _n(i.get("calories")),
                 "protein_g": _n(i.get("protein_g"))}
                for i in items
            ][:8],
        },
        "day_so_far": {
            "calories": _n(day_totals.get("calories")),
            "protein_g": _n(day_totals.get("protein_g")),
            "carbs_g": _n(day_totals.get("carbs_g")),
            "fat_g": _n(day_totals.get("fat_g")),
            "note": "everything logged today INCLUDING this meal, not this meal alone",
        },
        "day": log_date,
        "estimated": True,
    }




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
    log_date = _day(day, user_id)
    try:
        parsed = await _parse_meal(user_id, description)
    except ValueError as exc:
        return {"error": str(exc)}
    return await _post_meal(user_id, log_date, _build_meal(parsed, description, meal_type))


# ── estimate, confirm, then log ──────────────────────────────────────────────
#
# A member wants to see the breakdown before it lands: each item with its
# portion, the total, and a chance to fix it. So a meal is estimated first and
# held in the session; "yes" logs exactly what was shown — no second parse, so
# the numbers cannot drift between the preview and the log — and any change
# re-estimates the whole meal. A correction to something already logged carries
# replace_id, and confirming swaps the old entry for the new one.

def _draft_view(meal: Dict[str, Any], parsed: Dict[str, Any], day: str) -> Dict[str, Any]:
    def n(v: Any) -> float | None:
        try:
            return round(float(v)) if v is not None else None
        except (TypeError, ValueError):
            return None
    return {
        "pending": True,
        "not_logged_yet": "show this breakdown and ask: Good to log?",
        "meal_type": meal["type"],
        "day": day,
        "items": [
            {"name": i.get("name"), "portion": i.get("portion"),
             "calories": n(i.get("calories")), "protein_g": n(i.get("protein_g"))}
            for i in meal["items"]
        ][:12],
        "total": {k: n(v) for k, v in meal["totals"].items()},
        "share_of_recipe": parsed.get("portion_eaten") if parsed.get("portion_eaten", 1.0) != 1.0 else None,
        "assumptions": (parsed.get("assumptions") or [])[:4],
        "questions": (parsed.get("questions") or [])[:2],
    }


def _others(user_id: str, db: Any, keep_id: Optional[str]) -> list:
    """The member's OTHER open drafts, oldest first — what the reply must not
    let them walk away from."""
    try:
        return [meal_drafts.summary(d) for d in meal_drafts.open_drafts(user_id, db)
                if d.get("id") != keep_id]
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.open_drafts_failed", error=str(exc)[:160])
        return []


async def estimate_meal(user_id: str, description: str, meal_type: str | None = None,
                        day: str | None = None, replace_id: str | None = None,
                        draft_id: str | None = None) -> Dict[str, Any]:
    """Estimate a meal and hold it as a draft. Logs nothing.

    `draft_id` says what this estimate IS, and it is not optional when there is
    anything open, because guessing is exactly how meals were lost:

        "new"        a different meal — a new draft beside the open ones
        <ref>        a correction to that open draft, revised in place
        omitted      allowed only when nothing is open

    The old single slot read every estimate as a replacement, so "eggs" then
    "lunch was a wrap" left only the wrap. Making the model say which it means
    costs one round trip in the rare case it forgets, and never a meal.
    """
    db = get_supabase()
    try:
        drafts = meal_drafts.open_drafts(user_id, db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.open_drafts_failed", error=str(exc)[:160])
        return {"error": "could not hold that meal for confirmation — try again"}

    want = (draft_id or "").strip().lower()
    target = None
    if want and want != "new":
        target = meal_drafts.resolve(drafts, want)
        if target is None:
            return {"error": f"no open draft '{draft_id}'",
                    "open_drafts": [meal_drafts.summary(d) for d in drafts]}
    elif not want and drafts:
        return {"error": "there are open drafts — pass draft_id='new' if this is a "
                         "different meal, or the ref of the one it corrects",
                "open_drafts": [meal_drafts.summary(d) for d in drafts]}

    log_date = _day(day, user_id)
    try:
        parsed = await _parse_meal(user_id, description)
    except ValueError as exc:
        return {"error": str(exc)}
    meal = _build_meal(parsed, description, meal_type)
    try:
        if target is not None:
            row = meal_drafts.revise(user_id, db, target, meal, log_date, replace_id)
        else:
            row = meal_drafts.add(user_id, db, meal, log_date, replace_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.pending_save_failed", error=str(exc)[:160])
        return {"error": "could not hold that meal for confirmation — try again"}
    logger.info("log_writer.meal_estimated", meal_type=meal["type"], kcal=meal["totals"]["calories"])
    view = _draft_view(meal, parsed, log_date)
    view["ref"] = meal_drafts.ref(row)
    view["revised"] = target is not None
    others = _others(user_id, db, row.get("id"))
    if others:
        view["other_open_drafts"] = others
        view["about_the_others"] = ("These were shown earlier and are NOT logged. After "
                                    "this breakdown, add one short line asking whether "
                                    "to log them too.")
    return view


# ── a photo of a meal ────────────────────────────────────────────────────────
#
# HOW THE APP DOES IT, AND WHY THIS IS NOT IDENTICAL
#
# hos-energy-app runs an on-device ML Kit labeler first (4 MB bundled model, no
# network) purely so the camera screen can route instantly rather than waiting a
# round trip to answer "is this food". Its own docstring is explicit that this is
# a coarse local signal and NOT a replacement for the Gemini call that does the
# real breakdown.
#
# There is no on-device anything here: the photo arrives at a server from
# Sendblue. So the food check moves into the same Gemini call as the breakdown,
# using the `is_food` wording already refined in media_routes' estimate-item
# prompt — edibility only, false only when there is no food in the frame at all.
#
# One call, two answers: is this food, and if so what is in it.
#
# EVERYTHING ELSE IS THE TEXT PATH
#
# A photo produces exactly the same pending draft `estimate_meal` does, so
# confirm_meal, discard_meal, replace_id and the "Good to log?" turn all work
# unchanged. The photo is a different way to describe a meal, not a second
# logging system.

#: Refused above this. Sendblue hands over a URL, and a 40 MB image would be paid
#: for in Gemini tokens and latency before anything checked it.
PHOTO_MAX_BYTES = 8 * 1024 * 1024

_PHOTO_GATE = """FIRST, decide whether this photo contains food at all.

is_food is about EDIBILITY ONLY. A cooked curry, a plated meal, a bowl of soup, a
drink, a snack in its wrapper and a single piece of fruit are all food. Set
is_food false ONLY when the frame contains no edible food: furniture, a person, a
pet, a screenshot, a landscape, a receipt, a blurred surface. Never set it false
because the portion is hard to judge or the lighting is poor — a hard-to-read
meal is still a meal, and the member can correct the numbers.

When is_food is false, return {"is_food": false, "saw": "<3-6 words for what is
actually in the frame>"} and NOTHING else.

When is_food is true, return {"is_food": true} merged with the meal object below.
"""


async def _parse_photo(user_id: str, image: bytes, mime: str,
                       caption: Optional[str] = None) -> Dict[str, Any]:
    """One Gemini call: is this food, and what is in it.

    Raises ValueError when the model cannot be read at all, which the caller
    turns into "I could not read that photo" rather than a guess.
    """
    from app.api.media_routes import _PHOTO_MEAL_PROMPT  # noqa: PLC0415
    from app.services.gemini_client import (  # noqa: PLC0415
        FLASH, extract_json, get_client, make_config,
    )
    from google.genai import types  # noqa: PLC0415

    prompt = f"{_PHOTO_GATE}\n\n{_PHOTO_MEAL_PROMPT}"
    if caption:
        # The caption is a hint, never an override: "my lunch" must not turn a
        # photo of a desk into lunch.
        prompt += f'\n\nThe member also wrote: "{caption}"'

    try:
        resp = await get_client().aio.models.generate_content(
            model=FLASH,
            contents=[types.Content(role="user", parts=[
                types.Part(text=prompt),
                types.Part.from_bytes(data=image, mime_type=mime),
            ])],
            # thinking_budget=0 is not a tuning knob here, it is the fix for a
            # real failure: gemini-2.5-flash thinks by default and those tokens
            # come OUT OF max_output_tokens, so a photo that provokes a long
            # deliberation exhausts the budget part-way through the object and
            # emits JSON cut off mid-string. Nothing can recover that, so the
            # member gets "I could not read that photo" for a photo that was read
            # perfectly well. Observed on a workout screenshot at 4096 tokens with
            # 532 spent on thinking. Transcription gains nothing from thinking.
            config=make_config(json_mode=True, temperature=0, max_tokens=4096,
                               thinking_budget=0),
        )
        parsed = extract_json(resp.text) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.photo_parse_failed", error=str(exc)[:160])
        raise ValueError("could not read that photo") from exc

    if isinstance(parsed, list):
        parsed = {"items": parsed}
    return parsed


def _photo_items(parsed: Dict[str, Any]) -> list:
    """Photo items, in the shape the text path produces.

    The photo prompt returns `serving_description`; the text parser returns
    `portion`, and `_draft_view` reads `portion`. Without this the breakdown
    showed every item with no portion beside it — present in the data, invisible
    in the message.
    """
    out = []
    for i in parsed.get("items") or []:
        item = dict(i)
        if not item.get("portion"):
            item["portion"] = i.get("serving_description")
        out.append(item)
    return out


async def estimate_meal_from_photo(
    user_id: str, image: bytes, mime: str,
    caption: Optional[str] = None, day: Optional[str] = None,
) -> Dict[str, Any]:
    """A photo in, a pending draft out. Logs nothing.

    Returns one of three shapes, and the caller's reply depends on which:
      {"not_food": True, "saw": ...}  — say what it saw, ask for another photo
      {"error": ...}                  — could not read it, ask them to resend
      the same draft `estimate_meal` returns — show it and ask "Good to log?"
    """
    if not image:
        return {"error": "that photo arrived empty — send it again"}
    if len(image) > PHOTO_MAX_BYTES:
        return {"error": "that image is too large to read — send a smaller one"}

    try:
        parsed = await _parse_photo(user_id, image, mime, caption)
    except ValueError as exc:
        return {"error": str(exc)}

    return draft_from_parsed(user_id, parsed, caption=caption, day=day)


def draft_from_parsed(
    user_id: str, parsed: Dict[str, Any],
    caption: Optional[str] = None, day: Optional[str] = None,
) -> Dict[str, Any]:
    """Everything after the model call: gate, itemise, hold for confirmation.

    Split out so a caller that has ALREADY read the photo does not have to read
    it again. `photo_reader` classifies and extracts in one call, and when the
    answer is "meal" the meal object is right there in the same JSON — paying for
    a second vision call to recover what we are already holding would double the
    cost of every food photo.
    """
    log_date = _day(day, user_id)

    # The gate. False is a real answer, not a failure — the member gets told what
    # was in the frame and can send another, which is the whole point of asking.
    if parsed.get("is_food") is False:
        saw = (parsed.get("saw") or "").strip() or "no food"
        logger.info("log_writer.photo_not_food")
        return {
            "not_food": True,
            "saw": saw,
            "note": ("Tell them what you saw and ask for a photo of the food "
                     "itself. Do not guess at a meal, and do not log anything."),
        }

    items = _photo_items(parsed)
    if not items:
        # is_food true with nothing itemised. Refusing beats inventing a plate.
        return {"error": "could not make out the food in that photo — send another, "
                         "or tell me what it was"}

    parsed["items"] = items
    title = (parsed.get("title") or "").strip() or (caption or "").strip() or "meal from a photo"
    meal = _build_meal(parsed, title, parsed.get("meal_type"))

    db = get_supabase()
    try:
        row = meal_drafts.add(user_id, db, meal, log_date, None, source="photo")
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.photo_pending_failed", error=str(exc)[:160])
        return {"error": "could not hold that meal for confirmation — try again"}

    logger.info("log_writer.photo_estimated", kcal=meal["totals"]["calories"],
                items=len(items))
    view = _draft_view(meal, parsed, log_date)
    view["from_photo"] = True
    view["title"] = title
    view["ref"] = meal_drafts.ref(row)
    others = _others(user_id, db, row.get("id"))
    if others:
        # The webhook's breakdown names these, which IS the reminder — stamped so
        # the next reply does not say it again.
        view["other_open_drafts"] = others
        try:
            for d in meal_drafts.open_drafts(user_id, db):
                if d.get("id") != row.get("id"):
                    meal_drafts.mark(db, d, "reminded_at")
        except Exception as exc:  # noqa: BLE001
            logger.info("log_writer.remind_mark_failed", error=str(exc)[:120])
    return view


async def _log_draft(user_id: str, db: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    meal = dict(row["meal"])
    # A fresh timestamp and id: when it was logged, not when it was estimated.
    meal["logged_at"] = datetime.now(timezone.utc).isoformat()
    meal["id"] = f"asst-{int(datetime.now(timezone.utc).timestamp())}-{uuid.uuid4().hex[:6]}"
    replaced = None
    if row.get("replace_id"):
        gone = await remove_meal(user_id, row["replace_id"], row.get("log_date"))
        if "error" in gone:
            return {"error": f"could not replace the old entry: {gone['error']}"}
        replaced = row["replace_id"]
    out = await _post_meal(user_id, str(row["log_date"]), meal)
    if "error" not in out:
        meal_drafts.close(user_id, db, row, "logged")
        if replaced:
            out["replaced"] = replaced
    return out


def _pick(drafts: list, draft_id: Optional[str], all_open: bool) -> list:
    if all_open:
        return list(drafts)
    one = meal_drafts.resolve(drafts, draft_id)
    return [one] if one else []


async def confirm_meal(user_id: str, draft_id: Optional[str] = None,
                       all_open: bool = False) -> Dict[str, Any]:
    """Log one draft (by ref, or the newest) or every open one.

    Several logged at once come back as `logged_meals`, with the day's running
    total from the LAST one — which by then includes all of them.
    """
    db = get_supabase()
    drafts = meal_drafts.open_drafts(user_id, db)
    if not drafts:
        return {"error": "there is no meal waiting — estimate it first"}
    chosen = _pick(drafts, draft_id, all_open)
    if not chosen:
        return {"error": f"no open draft '{draft_id}'",
                "open_drafts": [meal_drafts.summary(d) for d in drafts]}

    results = [await _log_draft(user_id, db, row) for row in chosen]
    chosen_ids = {r["id"] for r in chosen}
    still_open = [meal_drafts.summary(d) for d in drafts if d["id"] not in chosen_ids]
    if len(results) == 1:
        out = results[0]
    else:
        ok = [r for r in results if "error" not in r]
        out = {
            "logged": bool(ok),
            "logged_meals": [{"name": r.get("name"), "this_meal": r.get("this_meal")} for r in ok],
            "failed": [r["error"] for r in results if "error" in r],
            "day_so_far": (ok[-1].get("day_so_far") if ok else None),
            "day": (ok[-1].get("day") if ok else None),
        }
    if still_open and "error" not in out:
        out["still_not_logged"] = still_open
    return out


def discard_meal(user_id: str, draft_id: Optional[str] = None,
                 all_open: bool = False) -> Dict[str, Any]:
    db = get_supabase()
    drafts = meal_drafts.open_drafts(user_id, db)
    if not drafts:
        return {"discarded": 0, "note": "nothing was waiting"}
    chosen = _pick(drafts, draft_id, all_open)
    if not chosen:
        return {"error": f"no open draft '{draft_id}'",
                "open_drafts": [meal_drafts.summary(d) for d in drafts]}
    gone = [meal_drafts.summary(r) for r in chosen if meal_drafts.close(user_id, db, r, "discarded")]
    chosen_ids = {r["id"] for r in chosen}
    left = [meal_drafts.summary(d) for d in drafts if d["id"] not in chosen_ids]
    out: Dict[str, Any] = {"discarded": len(gone), "meals": gone}
    if left:
        out["still_not_logged"] = left
    return out


# ── read-back ─────────────────────────────────────────────────────────────────

def get_day(user_id: str, day: str | None = None) -> Dict[str, Any]:
    """What is on the manual log for a day.

    This is the read the assistant never had. With it, "how much water have I
    had" is answerable from the record instead of refused.
    """
    log_date = _day(day, user_id)
    row = _row(user_id, log_date) or {}
    water = row.get("water_ml")
    kg = row.get("weight_kg")

    # Meals too, with their macros. Only the assistant's REPLY text goes into
    # conversation history, never the tool result — so "what were the carbs on
    # that sandwich" a turn later has nothing to read unless it can look the
    # meal back up. Without this the assistant forgets what it just logged.
    meals: list[Dict[str, Any]] = []
    day_totals: Dict[str, Any] = {}
    try:
        res = (
            get_supabase()
            .table("daily_checkins")
            .select("nutrition_log")
            .eq("user_id", user_id)
            .eq("checkin_date", log_date)
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        log = (rows[0].get("nutrition_log") if rows else None) or {}
        day_totals = log.get("daily_totals") or {}
        for m in (log.get("meals") or [])[:12]:
            t = m.get("totals") or {}
            meals.append({
                # The id is what remove_meal needs. Without it the model has to
                # describe a meal to delete it, and "the salad" is ambiguous the
                # moment there are two.
                "id": m.get("id"),
                "name": m.get("title") or m.get("type"),
                "type": m.get("type"),
                "calories": t.get("calories"),
                "protein_g": t.get("protein_g"),
                "carbs_g": t.get("carbs_g"),
                "fat_g": t.get("fat_g"),
                "fiber_g": t.get("fiber_g"),
                # Per-item, so "the bowl was 1014 — what was the avocado?" is
                # answerable, and so a member can see what drove the number.
                "items": [
                    {"name": i.get("name"), "calories": i.get("calories"),
                     "protein_g": i.get("protein_g"), "carbs_g": i.get("carbs_g"),
                     "fat_g": i.get("fat_g")}
                    for i in (m.get("items") or [])
                ][:10],
            })
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.meals_read_failed", error=str(exc)[:160])

    return {
        "day": log_date,
        "water_ml": int(water) if water is not None else None,
        "water_litres": round(int(water) / 1000, 2) if water is not None else None,
        # Display string first, and deliberately.
        #
        # The model quotes whichever field it sees first, and with weight_kg
        # leading it answered "74.12 kg" to a member who had typed 163.4 lbs —
        # the same number, in a unit they never used, which makes them do
        # arithmetic to check their own weight. The raw pair stays for anything
        # that needs to compute; this is the one to say out loud, formatted the
        # way the vitals page formats it so the two surfaces cannot disagree.
        "weight": f"{round(float(kg) * LB_PER_KG, 1)} lbs" if kg is not None else None,
        "weight_kg": float(kg) if kg is not None else None,
        "weight_lbs": round(float(kg) * LB_PER_KG, 1) if kg is not None else None,
        "meals": meals,
        "day_totals": {
            "calories": day_totals.get("calories"),
            "protein_g": day_totals.get("protein_g"),
            "carbs_g": day_totals.get("carbs_g"),
            "fat_g": day_totals.get("fat_g"),
        },
        "note": "null means nothing logged that day — not zero. Each meal's macros "
                "are its own; day_totals covers everything.",
    }


# ── corrections ───────────────────────────────────────────────────────────────

async def remove_meal(user_id: str, meal_id: str, day: str | None = None) -> Dict[str, Any]:
    """Delete one logged meal.

    By id, never by description: "remove the salad" is ambiguous the moment a
    day has two, and deleting the wrong one is worse than refusing. The caller
    looks the id up with get_day first.

    Through the API rather than the table, so daily_totals is recomputed — a
    raw delete would leave the day's calories counting a meal that is gone.
    """
    log_date = _day(day, user_id)
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=12.0, headers=get_p_headers()) as c:
            r = await c.delete(
                f"{base}/api/v1/checkins/{user_id}/{log_date}/nutrition/meal/{meal_id}"
            )
        if r.status_code not in (200, 204):
            logger.warning("log_writer.meal_delete_failed", status=r.status_code)
            return {"error": "could not remove that meal"}
        saved = r.json() if r.content else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_writer.meal_delete_error", error=str(exc)[:160])
        return {"error": "could not remove that meal"}

    totals = (saved or {}).get("daily_totals") or {}
    logger.info("log_writer.meal_removed", day=log_date)
    return {
        "removed": True,
        "day": log_date,
        "day_so_far": {
            "calories": totals.get("calories"),
            "protein_g": totals.get("protein_g"),
        },
    }


def clear_metric(user_id: str, metric: str, day: str | None = None) -> Dict[str, Any]:
    """Unset water or weight for a day — for something logged by mistake.

    NULL, not zero. Zero is a claim that they drank nothing; null is the
    absence of a record, which is what "I never logged that" actually means,
    and it is what every read here already treats as "not logged".
    """
    log_date = _day(day, user_id)
    column = {"water": "water_ml", "weight": "weight_kg"}.get((metric or "").lower())
    if not column:
        return {"error": "can only clear 'water' or 'weight'"}
    if not _upsert(user_id, log_date, {column: None}):
        return {"error": "could not clear it"}
    logger.info("log_writer.cleared", metric=metric, day=log_date)
    return {"cleared": True, "metric": metric, "day": log_date}
