import json

import httpx
import pytest

from app.services import january_client
from app.services.january_client import (
    JanuaryUnavailable, analyze_image, predict_glucose, search_foods,
    nutrients_to_macros, analysis_to_meal,
)


def test_nutrients_to_macros_maps_january_vocabulary():
    nutrients = {
        "calories": {"value": 320, "unit": "kcal"},
        "protein": {"value": 12.5, "unit": "g"},
        "carbohydrates": {"value": 40.0, "unit": "g"},
        "total_fat": {"value": 11.0, "unit": "g"},
        "fiber": {"value": 5.0, "unit": "g"},
    }
    m = nutrients_to_macros(nutrients)
    assert m == {"calories": 320, "protein_g": 12.5, "carbs_g": 40.0,
                 "fat_g": 11.0, "fiber_g": 5.0}


def test_nutrients_to_macros_handles_missing_keys_and_mg():
    m = nutrients_to_macros({"protein": {"value": 500, "unit": "mg"}})
    assert m["protein_g"] == 0.5
    assert m["calories"] == 0
    assert m["carbs_g"] == 0.0


def test_analysis_to_meal_builds_meal_dict_and_january_foods():
    result = {
        "meal_name": "Breakfast Bowl",
        "total_nutrients": {
            "calories": {"value": 450, "unit": "kcal"},
            "protein": {"value": 20.0, "unit": "g"},
            "carbohydrates": {"value": 55.0, "unit": "g"},
            "total_fat": {"value": 15.0, "unit": "g"},
            "fiber": {"value": 7.0, "unit": "g"},
        },
        "detections": [
            {
                "confidence": "high",
                "food": {
                    "id": "70379835",
                    "name": "Oatmeal",
                    "brand_name": None,
                    "nutrients": {
                        "calories": {"value": 300, "unit": "kcal"},
                        "protein": {"value": 10.0, "unit": "g"},
                        "carbohydrates": {"value": 50.0, "unit": "g"},
                        "total_fat": {"value": 5.0, "unit": "g"},
                        "fiber": {"value": 6.0, "unit": "g"},
                    },
                    "servings": [
                        {"id": "34237662", "quantity": 1, "unit": "cup",
                         "selected_quantity": None}
                    ],
                },
            },
            {   # detection with no catalog id — must be excluded from january_foods
                "confidence": "low",
                "food": {
                    "id": None, "name": "Berries", "brand_name": None,
                    "nutrients": {"calories": {"value": 150, "unit": "kcal"}},
                    "servings": [{"id": None, "quantity": 1, "unit": "cup",
                                  "selected_quantity": None}],
                },
            },
        ],
    }
    meal = analysis_to_meal(result, meal_type="breakfast")
    assert meal["meal_type"] == "breakfast"
    assert meal["estimated_calories"] == 450
    assert meal["protein_g"] == 20.0
    assert len(meal["items"]) == 2
    assert meal["items"][0] == {"name": "Oatmeal", "calories": 300,
                                "protein_g": 10.0, "carbs_g": 50.0,
                                "fat_g": 5.0, "fiber_g": 6.0,
                                "serving_description": "cup"}
    assert meal["notes"] == "Breakfast Bowl"
    # only detections with both food id AND serving id are predictable
    assert meal["january_foods"] == [
        {"food_id": "70379835", "serving_id": "34237662", "quantity": 1}
    ]


def test_analysis_to_meal_carries_serving_description_and_grams():
    """The item the app renders now gets what the serving object already
    told us — previously discarded, so the UI had only a bare x1 multiplier
    with nothing to say what "1" actually was."""
    result = {
        "total_nutrients": {},
        "detections": [
            {
                "food": {
                    "id": "1", "name": "Grilled Chicken",
                    "nutrients": {"calories": {"value": 280, "unit": "kcal"}},
                    "servings": [
                        {"id": "s1", "quantity": 2, "unit": "oz",
                         "weight_grams": 170},
                    ],
                },
            },
            {  # no unit at all — no serving_description, not "None"
                "food": {
                    "id": "2", "name": "Mystery Item",
                    "nutrients": {"calories": {"value": 100, "unit": "kcal"}},
                    "servings": [{"id": "s2", "quantity": 1}],
                },
            },
        ],
    }
    meal = analysis_to_meal(result, meal_type="lunch")
    assert meal["items"][0]["serving_description"] == "2 oz"
    assert meal["items"][0]["serving_grams"] == 170
    assert "serving_description" not in meal["items"][1]
    assert "serving_grams" not in meal["items"][1]


# ── HTTP tests ───────────────────────────────────────────────────────────────


def _mock_client(handler):
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url=january_client.BASE,
    )


@pytest.fixture(autouse=True)
def _fake_key(monkeypatch):
    monkeypatch.setattr(
        "app.services.january_client.settings.JANUARY_API_KEY", "sk-test"
    )


@pytest.mark.asyncio
async def test_analyze_image_posts_base64_data_uri():
    captured = {}

    def handler(request):
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "meal_name": "Lunch", "total_nutrients": {}, "detections": []})

    async with _mock_client(handler) as c:
        result = await analyze_image(b"\xff\xd8fake", "image/jpeg", client=c)

    assert captured["path"] == "/v1.2/food-analysis/image"
    assert captured["body"]["image"].startswith("data:image/jpeg;base64,")
    assert captured["auth"] == "Bearer sk-test"
    assert result["meal_name"] == "Lunch"


@pytest.mark.asyncio
async def test_analyze_image_raises_on_credit_exhaustion():
    def handler(request):
        return httpx.Response(429, json={
            "code": "credit_limit_exceeded", "message": "spent"})

    async with _mock_client(handler) as c:
        with pytest.raises(JanuaryUnavailable):
            await analyze_image(b"x", "image/jpeg", client=c)


@pytest.mark.asyncio
async def test_search_foods_returns_items():
    def handler(request):
        assert request.url.path == "/v1.2/foods"
        assert request.url.params["query"] == "banana"
        return httpx.Response(200, json={"items": [
            {"id": "1", "name": "Banana", "glycemic_index": 51}]})

    async with _mock_client(handler) as c:
        items = await search_foods("banana", client=c)
    assert items[0]["glycemic_index"] == 51


@pytest.mark.asyncio
async def test_predict_glucose_sends_full_request():
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "points": [{"minutes": 0, "value": 95}],
            "impact_score": "low",
            "chart": {"min": 70, "max": 140}})

    profile = {"age": 42, "sex": "female",
               "height": {"value": 168, "unit": "cm"},
               "weight": {"value": 68, "unit": "kg"},
               "activity_level": "moderately_active"}
    foods = [{"food_id": "1", "serving_id": "2", "quantity": 1}]

    async with _mock_client(handler) as c:
        pred = await predict_glucose(
            profile, foods, "2026-09-08T12:00:00Z", "America/New_York", client=c)

    assert captured["body"]["user_profile"]["age"] == 42
    assert captured["body"]["timezone"] == "America/New_York"
    assert captured["body"]["foods"] == foods
    assert pred["impact_score"] == "low"


# ── Photo gating ─────────────────────────────────────────────────────────────
#
# The key alone used to enable every January call including the image upload,
# so switching on food search silently started sending user meal photos to a
# third party. These pin the two switches apart.

def test_search_is_enabled_by_the_key_alone(monkeypatch):
    monkeypatch.setattr(january_client.settings, "JANUARY_API_KEY", "sk-test")
    monkeypatch.setattr(january_client.settings, "JANUARY_PHOTO_ENABLED", False)
    assert january_client.is_configured() is True


def test_photo_stays_off_when_only_the_key_is_set(monkeypatch):
    monkeypatch.setattr(january_client.settings, "JANUARY_API_KEY", "sk-test")
    monkeypatch.setattr(january_client.settings, "JANUARY_PHOTO_ENABLED", False)
    assert january_client.photo_enabled() is False


def test_photo_needs_both_the_key_and_the_flag(monkeypatch):
    monkeypatch.setattr(january_client.settings, "JANUARY_API_KEY", "sk-test")
    monkeypatch.setattr(january_client.settings, "JANUARY_PHOTO_ENABLED", True)
    assert january_client.photo_enabled() is True


def test_photo_flag_alone_does_nothing_without_a_key(monkeypatch):
    monkeypatch.setattr(january_client.settings, "JANUARY_API_KEY", "")
    monkeypatch.setattr(january_client.settings, "JANUARY_PHOTO_ENABLED", True)
    assert january_client.photo_enabled() is False
    assert january_client.is_configured() is False
