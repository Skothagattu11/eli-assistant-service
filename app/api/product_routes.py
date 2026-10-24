import httpx
from typing import Optional

from fastapi import APIRouter, Header

router = APIRouter()

OFF_FIELDS = "product_name,brands,nutriments,nutriscore_grade,image_front_url"
OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{barcode}?fields=" + OFF_FIELDS
HEADERS = {"User-Agent": "HolisticOS-ShoppingAssistant/1.0 (owner@example.com)"}


def _score(n: dict) -> int:
    """0-100 quality score via simplified Nutri-Score algorithm."""
    kcal = n.get("energy-kcal_100g") or (n.get("energy_100g", 0) / 4.184)
    sugar = n.get("sugars_100g") or 0
    sat = n.get("saturated-fat_100g") or 0
    na_mg = (n.get("sodium_100g") or 0) * 1000
    fiber = n.get("fiber_100g") or 0
    prot = n.get("proteins_100g") or 0

    neg = min(10, kcal / 80) + min(10, sat / 1.0) + min(10, sugar / 4.5) + min(10, na_mg / 90)
    pos = min(5, fiber / 0.9) + min(5, prot / 1.6)
    net = neg - pos
    return round(max(5, min(95, 88 - net * 2.2)))


def _goal_analysis(n: dict, goal: str) -> dict:
    prot = n.get("proteins_100g") or 0
    sugar = n.get("sugars_100g") or 0
    kcal = n.get("energy-kcal_100g") or (n.get("energy_100g", 0) / 4.184)
    sat = n.get("saturated-fat_100g") or 0
    na_mg = (n.get("sodium_100g") or 0) * 1000
    fiber = n.get("fiber_100g") or 0

    delta = 0
    flags = []
    positives = []

    if goal == "muscleGain":
        if prot >= 15:
            delta += 8
            positives.append({"text": "High protein content", "detail": f"{prot:.1f}g per 100g"})
        elif prot >= 8:
            delta += 3
        elif prot < 4:
            delta -= 5
            flags.append({"severity": "soft", "ingredient": f"Low Protein ({prot:.1f}g/100g)",
                          "reason": "Poor muscle-building value — look for 15g+/100g", "category": "protein"})
        if sugar > 25:
            delta -= 10
            flags.append({"severity": "hard", "ingredient": f"High Sugar ({sugar:.0f}g/100g)",
                          "reason": "Empty calories displace protein in your macro budget", "category": "sugar"})
        elif sugar > 12:
            delta -= 4
            flags.append({"severity": "soft", "ingredient": f"Moderate Sugar ({sugar:.0f}g/100g)",
                          "reason": "Manageable — watch total daily sugar", "category": "sugar"})

    elif goal == "weightLoss":
        if kcal > 450:
            delta -= 10
            flags.append({"severity": "hard", "ingredient": f"High Calorie Density ({kcal:.0f} kcal/100g)",
                          "reason": "Dense foods require very small portions to maintain a deficit", "category": "calories"})
        elif kcal > 280:
            delta -= 5
            flags.append({"severity": "soft", "ingredient": f"Moderate Calorie Density ({kcal:.0f} kcal/100g)",
                          "reason": "Portion control needed", "category": "calories"})
        else:
            delta += 4
        if sugar > 15:
            delta -= 6
            flags.append({"severity": "soft", "ingredient": f"High Sugar ({sugar:.0f}g/100g)",
                          "reason": "Spikes insulin and drives hunger", "category": "sugar"})
        if fiber >= 5:
            delta += 6
            positives.append({"text": "High fibre increases satiety", "detail": f"{fiber:.1f}g per 100g"})
        elif fiber >= 2.5:
            delta += 3
        if prot >= 15:
            delta += 5
            positives.append({"text": "High protein supports satiety", "detail": f"{prot:.1f}g per 100g"})

    elif goal == "cleanEating":
        if sugar < 5 and sat < 3 and na_mg < 200:
            delta += 6
            positives.append({"text": "Clean nutritional profile", "detail": "Low sugar, sat-fat, and sodium"})
        if sugar > 20:
            delta -= 8
            flags.append({"severity": "hard", "ingredient": f"High Sugar ({sugar:.0f}g/100g)",
                          "reason": "Likely contains added sugars", "category": "sugar"})
        if na_mg > 600:
            delta -= 5
            flags.append({"severity": "soft", "ingredient": f"High Sodium ({na_mg:.0f}mg/100g)",
                          "reason": "Elevated sodium often signals preservatives and processing", "category": "sodium"})

    elif goal == "antiInflammatory":
        if sat > 5:
            delta -= 5
            flags.append({"severity": "soft", "ingredient": f"Saturated Fat ({sat:.1f}g/100g)",
                          "reason": "High sat-fat linked to pro-inflammatory cytokines", "category": "fat"})
        if sugar > 20:
            delta -= 8
            flags.append({"severity": "hard", "ingredient": f"High Sugar ({sugar:.0f}g/100g)",
                          "reason": "Sugar drives AGE production and systemic inflammation", "category": "sugar"})
        if fiber >= 5:
            delta += 5
            positives.append({"text": "High fibre reduces CRP markers", "detail": f"{fiber:.1f}g per 100g"})
        if prot >= 12:
            delta += 3

    elif goal == "heartHealth":
        if na_mg > 600:
            delta -= 10
            flags.append({"severity": "hard", "ingredient": f"High Sodium ({na_mg:.0f}mg/100g)",
                          "reason": "Elevates blood pressure — WHO limit is 2000mg/day total", "category": "sodium"})
        elif na_mg > 300:
            delta -= 5
            flags.append({"severity": "soft", "ingredient": f"Moderate Sodium ({na_mg:.0f}mg/100g)",
                          "reason": "Worth monitoring your daily total", "category": "sodium"})
        else:
            delta += 3
        if sat > 5:
            delta -= 6
            flags.append({"severity": "soft", "ingredient": f"Saturated Fat ({sat:.1f}g/100g)",
                          "reason": "Raises LDL cholesterol at sustained intake", "category": "fat"})
        if fiber >= 3:
            delta += 5
            positives.append({"text": "Fibre supports healthy cholesterol", "detail": f"{fiber:.1f}g per 100g"})

    elif goal == "gutHealth":
        if fiber >= 5:
            delta += 12
            positives.append({"text": "Excellent prebiotic fibre", "detail": f"{fiber:.1f}g per 100g — feeds Bifidobacteria and Lactobacillus"})
        elif fiber >= 2.5:
            delta += 6
            positives.append({"text": "Good fibre content", "detail": f"{fiber:.1f}g per 100g"})
        elif fiber < 1:
            delta -= 5
            flags.append({"severity": "soft", "ingredient": f"Very Low Fibre ({fiber:.1f}g/100g)",
                          "reason": "Little prebiotic value for gut microbiome", "category": "fibre"})
        if sugar > 20:
            delta -= 6
            flags.append({"severity": "soft", "ingredient": f"High Sugar ({sugar:.0f}g/100g)",
                          "reason": "Feeds pathogenic bacteria, crowds out Bifidobacteria", "category": "sugar"})

    elif goal == "energyBalance":
        if sugar > 20:
            delta -= 8
            flags.append({"severity": "soft", "ingredient": f"High Sugar ({sugar:.0f}g/100g)",
                          "reason": "Rapid glycaemic spike causes energy crash 1-2 hours later", "category": "sugar"})
        elif sugar < 5 and fiber >= 2:
            delta += 6
            positives.append({"text": "Low-GI nutritional profile", "detail": "Low sugar + fibre = steady glucose release"})
        if prot >= 12:
            delta += 3
            positives.append({"text": "Protein buffers glycaemic response", "detail": f"{prot:.1f}g per 100g slows glucose absorption"})
        if kcal > 400 and fiber < 2 and sugar > 15:
            delta -= 5
            flags.append({"severity": "soft", "ingredient": "Dense low-fibre carbs",
                          "reason": "Fast-digesting — energy spike risk", "category": "calories"})

    return {"delta": delta, "flags": flags, "positives": positives}


@router.get("/api/product/{barcode}")
async def lookup_product(barcode: str, goal: str = None):
    url = OFF_URL.format(barcode=barcode)
    async with httpx.AsyncClient(timeout=8.0) as client:
        try:
            resp = await client.get(url, headers=HEADERS)
            data = resp.json()
        except Exception:
            return {"found": False, "barcode": barcode, "error": "lookup_failed"}

    if data.get("status") != 1:
        return {"found": False, "barcode": barcode}

    p = data["product"]
    n = p.get("nutriments", {})
    name = (p.get("product_name") or p.get("product_name_en") or "").strip() or "Unknown Product"
    brand = (p.get("brands") or "").split(",")[0].strip() or "Unknown Brand"
    base_score = _score(n)
    ga = _goal_analysis(n, goal) if goal else {"delta": 0, "flags": [], "positives": []}
    raw_score = max(0, min(100, base_score + ga["delta"]))

    nutrients = {
        "calories": round(n.get("energy-kcal_100g") or (n.get("energy_100g", 0) / 4.184)),
        "protein": round(n.get("proteins_100g") or 0, 1),
        "carbs": round(n.get("carbohydrates_100g") or 0, 1),
        "fat": round(n.get("fat_100g") or 0, 1),
        "fiber": round(n.get("fiber_100g") or 0, 1),
        "sugar": round(n.get("sugars_100g") or 0, 1),
        "satFat": round(n.get("saturated-fat_100g") or 0, 1),
        "sodium": round((n.get("sodium_100g") or 0) * 1000),
    }

    return {
        "found": True,
        "barcode": barcode,
        "name": name,
        "brand": brand,
        "image": p.get("image_front_url"),
        "nutriscore": (p.get("nutriscore_grade") or "").upper(),
        "baseScore": base_score,
        "rawScore": raw_score,
        "nutrients": nutrients,
        "flags": ga["flags"],
        "positives": ga["positives"],
        "baseNegatives": [],
    }


@router.post("/api/food-log")
async def log_food(payload: dict,
                   authorization: Optional[str] = Header(None),
                   x_service_key: Optional[str] = Header(None, alias="x-service-key")):
    """Log a scanned food item to meal_logs. user_id is optional for demo use.

    Without user_id nothing is written (the demo page). With one, this writes
    to that member's log, so it needs their token or a service key — it used to
    write to whichever account the body named."""
    if payload.get("user_id"):
        from app.core.auth import member_or_service, subject_for  # noqa: PLC0415

        payload["user_id"] = subject_for(member_or_service(authorization, x_service_key),
                                         payload["user_id"])
    from datetime import datetime, timezone
    from app.core.database import get_supabase

    user_id = payload.get("user_id")
    meal_type = payload.get("meal_type", "snack")
    product_name = payload.get("product_name", "Unknown")
    brand = payload.get("brand", "")
    serving_g = payload.get("serving_g", 100)
    nut = payload.get("nutrients", {})
    factor = serving_g / 100

    kcal = round((nut.get("calories") or 0) * factor)
    protein_g = round((nut.get("protein") or 0) * factor, 1)
    carbs_g = round((nut.get("carbs") or 0) * factor, 1)
    fat_g = round((nut.get("fat") or 0) * factor, 1)
    fiber_g = round((nut.get("fiber") or 0) * factor, 1)

    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    raw_text = f"{serving_g}g {product_name}" + (f" ({brand})" if brand else "")

    if not user_id:
        # Demo mode — no DB write, just echo back computed macros
        return {
            "logged": True,
            "demo": True,
            "meal_type": meal_type,
            "product_name": product_name,
            "serving_g": serving_g,
            "kcal": kcal,
            "protein_g": protein_g,
            "carbs_g": carbs_g,
            "fat_g": fat_g,
            "fiber_g": fiber_g,
        }

    try:
        db = get_supabase()
        db.table("meal_logs").insert({
            "user_id": user_id,
            "date": today,
            "logged_at": now.isoformat(),
            "raw_text": raw_text,
            "meal_type": meal_type,
            "items": [product_name],
            "estimated_calories": kcal,
            "protein_g": protein_g,
        }).execute()
        return {"logged": True, "meal_type": meal_type, "kcal": kcal, "protein_g": protein_g}
    except Exception as e:
        return {"logged": False, "error": str(e)}
