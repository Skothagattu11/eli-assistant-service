from app.services.january_client import nutrients_to_macros, analysis_to_meal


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
                                "fat_g": 5.0, "fiber_g": 6.0}
    assert meal["notes"] == "Breakfast Bowl"
    # only detections with both food id AND serving id are predictable
    assert meal["january_foods"] == [
        {"food_id": "70379835", "serving_id": "34237662", "quantity": 1}
    ]
