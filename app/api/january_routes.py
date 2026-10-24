"""January AI-backed routes: glucose prediction + food search proxy.

The glucose curve is lazy — computed only when the user taps "View GI",
one January credit per tap. Prediction needs a user profile (age, sex,
height, weight) which lives in user_nutrition_goals; users without one
get {"status": "unavailable"} and the app hides the button.
"""
import asyncio
from datetime import datetime, timezone
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.core.auth import member_service_or_legacy, subject_for
from app.core.database import get_supabase, get_user_local_date
from app.services import january_client as jan

logger = structlog.get_logger(__name__)
router = APIRouter()

# user_nutrition_goals.activity_level → January's enum
_ACTIVITY_MAP = {
    "sedentary": "sedentary",
    "light": "lightly_active",
    "lightly_active": "lightly_active",
    "moderate": "moderately_active",
    "moderately_active": "moderately_active",
    "active": "very_active",
    "very_active": "very_active",
}


class GlucoseEstimateRequest(BaseModel):
    user_id: str
    foods: list[dict]  # [{food_id, serving_id, quantity}]

    # A one-off "what if" profile, used for this prediction and not stored.
    #
    # The app lets someone adjust weight or add a condition on the curve itself
    # to see what changes, and those edits are deliberately temporary — they
    # only become the saved profile when the user asks for that explicitly. So
    # the override has to travel with the request; there is nowhere else for it
    # to live.
    #
    # Merged over the stored profile rather than replacing it, so the client
    # sends only what it changed and cannot accidentally drop a field January
    # requires.
    profile_override: Optional[dict] = None


# January validates this set strictly — anything else is a hard 400, not a
# silently ignored field. Verified against the API: type_2_diabetes raises a
# banana's predicted peak from 105.6 to 124.6 mg/dL, so these genuinely change
# the curve rather than being decoration.
_ALLOWED_CONDITIONS = {"type_2_diabetes", "prediabetes"}


def _clean_conditions(raw) -> list:
    """Keep only conditions January accepts, so a stale or hand-edited profile
    cannot turn every prediction into a 400."""
    if not isinstance(raw, list):
        return []
    return [c for c in raw
            if isinstance(c, str) and c.lower() in _ALLOWED_CONDITIONS]


_HEIGHT_UNITS = {"ft/in": "in", "in": "in", "cm": "cm"}
_WEIGHT_UNITS = {"lbs": "lb", "lb": "lb", "kg": "kg"}


def _profile_from_onboarding(data: Optional[dict]) -> Optional[dict]:
    """user_profiles.onboarding_data → January profile, or None.

    Onboarding stores height as total inches when height_unit is "ft/in".
    January accepts in/cm and lb/kg natively, so units pass through unconverted.
    """
    if not data:
        return None
    sex = (data.get("gender") or "").lower()
    height_unit = _HEIGHT_UNITS.get((data.get("height_unit") or "").lower())
    weight_unit = _WEIGHT_UNITS.get((data.get("weight_unit") or "").lower())
    try:
        age = int(data.get("age"))
        height = float(data.get("height"))
        weight = float(data.get("weight"))
    except (TypeError, ValueError):
        return None
    if not age or sex not in ("male", "female") or not height or not weight \
            or not height_unit or not weight_unit:
        return None
    conditions = _clean_conditions(data.get("health_conditions"))
    return {
        "age": age,
        "sex": sex,
        "height": {"value": height, "unit": height_unit},
        "weight": {"value": weight, "unit": weight_unit},
        "activity_level": "moderately_active",
        **({"health_conditions": conditions} if conditions else {}),
    }


def _build_profile(row: Optional[dict]) -> Optional[dict]:
    """user_nutrition_goals row → January GlucoseUserProfile, or None."""
    if not row:
        return None
    age = row.get("age")
    sex = (row.get("gender") or "").lower()
    height = row.get("height_cm")
    weight = row.get("weight_kg")
    if not age or sex not in ("male", "female") or not height or not weight:
        return None
    return {
        "age": age,
        "sex": sex,
        "height": {"value": float(height), "unit": "cm"},
        "weight": {"value": float(weight), "unit": "kg"},
        "activity_level": _ACTIVITY_MAP.get(
            (row.get("activity_level") or "").lower(), "moderately_active"
        ),
    }


def _is_complete(profile: dict) -> bool:
    """Whether January will accept this profile — the same bar the two
    builders enforce, applied to a merged one they did not produce."""
    return bool(
        profile.get("age")
        and profile.get("sex") in ("male", "female")
        and isinstance(profile.get("height"), dict)
        and profile["height"].get("value")
        and isinstance(profile.get("weight"), dict)
        and profile["weight"].get("value")
    )


def _fetch_profile(user_id: str) -> Optional[dict]:
    try:
        db = get_supabase()
        res = (db.table("user_nutrition_goals")
                 .select("age, gender, height_cm, weight_kg, activity_level")
                 .eq("user_id", user_id)
                 .order("updated_at", desc=True)
                 .limit(1).execute())
        profile = _build_profile(res.data[0] if res.data else None)
        if profile:
            return profile
        ob = (db.table("user_profiles")
                .select("onboarding_data")
                .eq("user_id", user_id)
                .limit(1).execute())
        data = ob.data[0].get("onboarding_data") if ob.data else None
        return _profile_from_onboarding(data)
    except Exception as e:
        logger.warning("glucose: profile fetch failed", user_id=user_id,
                       error=str(e))
        return None


async def _predict(user_id: str, foods: list,
                   override: Optional[dict] = None) -> dict:
    if not jan.is_configured():
        return {"status": "unavailable", "reason": "not_configured"}
    profile, (_, tz_name) = await asyncio.gather(
        asyncio.to_thread(_fetch_profile, user_id),
        asyncio.to_thread(get_user_local_date, user_id),
    )
    if override:
        # An override can complete an otherwise unusable profile — someone
        # whose stored gender is missing can still get a prediction by
        # answering on the sheet — so this merges before the completeness
        # check rather than after.
        merged = dict(profile or {})
        merged.update({k: v for k, v in override.items() if v is not None})
        if "health_conditions" in merged:
            cleaned = _clean_conditions(merged["health_conditions"])
            if cleaned:
                merged["health_conditions"] = cleaned
            else:
                merged.pop("health_conditions")
        profile = merged if _is_complete(merged) else None
    if profile is None:
        return {"status": "unavailable", "reason": "profile_incomplete"}
    start = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        pred = await jan.predict_glucose(profile, foods, start, tz_name)
    except jan.JanuaryUnavailable as e:
        logger.warning("glucose: january refused", user_id=user_id, error=str(e))
        return {"status": "unavailable", "reason": "service_busy"}
    except Exception as e:
        logger.warning("glucose: prediction failed", user_id=user_id, error=str(e))
        return {"status": "unavailable", "reason": "error"}
    return {
        "status": "ok",
        "points": pred.get("points") or [],
        "impact_score": pred.get("impact_score"),
        "chart": pred.get("chart") or {"min": None, "max": None},
    }


@router.post("/api/meal/glucose-estimate")
async def glucose_estimate(req: GlucoseEstimateRequest,
                           caller: Optional[str] = Depends(member_service_or_legacy)):
    """Glucose curve for January catalog foods (from photo analysis or search).

    The member's profile goes to January for this, so the token decides whose
    profile; the food-search screen still calls it without one in shipped
    builds, hence the legacy path (app/core/auth.py)."""
    req.user_id = subject_for(caller, req.user_id)
    if not req.foods:
        return {"status": "unavailable", "reason": "no_foods"}
    return await _predict(req.user_id, req.foods, req.profile_override)


@router.get("/api/food/january/search")
async def january_search(q: str = Query(..., min_length=2),
                         limit: int = Query(15, ge=1, le=40)):
    """Search proxy for the app's manual-search screen. Items carry
    glycemic_index/glycemic_load inline, plus food id + servings so a
    selection can go straight to glucose prediction."""
    if not jan.is_configured():
        return {"status": "unavailable", "items": []}
    try:
        items = await jan.search_foods(q, limit=limit)
    except Exception as e:
        logger.warning("january search failed", q=q, error=str(e))
        return {"status": "error", "items": []}
    return {"status": "ok", "items": items}
