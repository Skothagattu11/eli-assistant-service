"""FatSecret's food.get.v4 response parsing.

foods.search only ever returns one text description per food — no fiber
field, no other servings. _normalise_servings is what turns food.get.v4's
raw serving list into the structured, fiber-included shape the nutrition
evaluation engine needs, plus a multiplier relative to the food's default
serving so a portion suggestion can snap to something real.
"""
from app.services.fatsecret_client import _normalise_servings, _num

ONE_SERVING = {
    "serving_id": "1001",
    "serving_description": "1 cup",
    "is_default": "1",
    "calories": "210",
    "protein": "6.2",
    "carbohydrate": "45.0",
    "fat": "3.1",
    "fiber": "7.0",
    "sugar": "8.0",
    "sodium": "150",
}

BIGGER_SERVING = {
    "serving_id": "1002",
    "serving_description": "1.5 cups",
    "is_default": "0",
    "calories": "315",
    "protein": "9.3",
    "carbohydrate": "67.5",
    "fat": "4.65",
    "fiber": "10.5",
    "sugar": "12.0",
    "sodium": "225",
}


def test_num_parses_numeric_strings():
    assert _num({"fiber": "7.0"}, "fiber") == 7.0


def test_num_treats_missing_and_empty_as_none():
    assert _num({}, "fiber") is None
    assert _num({"fiber": ""}, "fiber") is None


def test_single_serving_dict_is_wrapped_into_a_list():
    """FatSecret returns a bare dict, not a list, when a food has one serving."""
    result = _normalise_servings(ONE_SERVING)
    assert len(result) == 1
    assert result[0]["fiber_g"] == 7.0


def test_fiber_and_full_macro_panel_are_extracted():
    result = _normalise_servings([ONE_SERVING])
    s = result[0]
    assert s["calories"] == 210.0
    assert s["protein_g"] == 6.2
    assert s["carbs_g"] == 45.0
    assert s["fat_g"] == 3.1
    assert s["fiber_g"] == 7.0
    assert s["sugar_g"] == 8.0
    assert s["sodium_mg"] == 150.0


def test_default_serving_gets_multiplier_one():
    result = _normalise_servings([ONE_SERVING, BIGGER_SERVING])
    default = next(s for s in result if s["is_default"])
    assert default["multiplier"] == 1.0


def test_other_servings_get_a_multiplier_relative_to_the_default():
    result = _normalise_servings([ONE_SERVING, BIGGER_SERVING])
    bigger = next(s for s in result if s["serving_id"] == "1002")
    assert bigger["multiplier"] == 1.5


def test_no_default_flagged_falls_back_to_the_first_serving():
    no_default = {**ONE_SERVING, "is_default": "0"}
    result = _normalise_servings([no_default, BIGGER_SERVING])
    assert result[0]["multiplier"] == 1.0


def test_empty_or_malformed_input_returns_no_servings():
    assert _normalise_servings(None) == []
    assert _normalise_servings("not a serving") == []
    assert _normalise_servings([]) == []
