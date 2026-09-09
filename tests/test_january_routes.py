from app.api.january_routes import _build_profile


def test_build_profile_maps_complete_row():
    row = {"age": 42, "gender": "female", "height_cm": 168,
           "weight_kg": 68.5, "activity_level": "moderate"}
    p = _build_profile(row)
    assert p == {
        "age": 42, "sex": "female",
        "height": {"value": 168, "unit": "cm"},
        "weight": {"value": 68.5, "unit": "kg"},
        "activity_level": "moderately_active",
    }


def test_build_profile_returns_none_when_incomplete():
    assert _build_profile({"age": 42, "gender": "male"}) is None
    assert _build_profile(None) is None
    # sex must map to male/female — anything else is unusable
    assert _build_profile({"age": 30, "gender": "other", "height_cm": 170,
                           "weight_kg": 70}) is None


def test_build_profile_defaults_activity_when_missing():
    row = {"age": 30, "gender": "male", "height_cm": 180, "weight_kg": 80,
           "activity_level": None}
    assert _build_profile(row)["activity_level"] == "moderately_active"


from app.api.january_routes import _profile_from_onboarding


def test_profile_from_onboarding_maps_imperial_units():
    data = {"age": "27", "gender": "male", "height": 70.0,
            "height_unit": "ft/in", "weight": 167.0, "weight_unit": "lbs"}
    p = _profile_from_onboarding(data)
    assert p == {
        "age": 27, "sex": "male",
        "height": {"value": 70.0, "unit": "in"},
        "weight": {"value": 167.0, "unit": "lb"},
        "activity_level": "moderately_active",
    }


def test_profile_from_onboarding_maps_metric_units():
    data = {"age": 30, "gender": "female", "height": 168,
            "height_unit": "cm", "weight": 62, "weight_unit": "kg"}
    p = _profile_from_onboarding(data)
    assert p["height"] == {"value": 168.0, "unit": "cm"}
    assert p["weight"] == {"value": 62.0, "unit": "kg"}


def test_profile_from_onboarding_rejects_missing_gender_or_data():
    assert _profile_from_onboarding(None) is None
    assert _profile_from_onboarding({"age": 27, "gender": None, "height": 70.0,
                                     "height_unit": "ft/in", "weight": 167.0,
                                     "weight_unit": "lbs"}) is None
    assert _profile_from_onboarding({"age": "x", "gender": "male"}) is None


# ── Health conditions ────────────────────────────────────────────────────────
#
# January validates this set strictly: an unrecognised value is a 400, not an
# ignored field, so one stale entry in a stored profile would break every
# prediction for that user.

from app.api.january_routes import (  # noqa: E402
    _clean_conditions, _is_complete, _profile_from_onboarding,
)


def test_clean_conditions_keeps_only_what_january_accepts():
    assert _clean_conditions(["type_2_diabetes", "prediabetes"]) == [
        "type_2_diabetes", "prediabetes"]
    assert _clean_conditions(["type_1_diabetes", "pcos"]) == []
    assert _clean_conditions("type_2_diabetes") == []
    assert _clean_conditions(None) == []


def test_onboarding_profile_carries_conditions_through():
    data = {"age": 40, "gender": "male", "height": 70, "height_unit": "ft/in",
            "weight": 180, "weight_unit": "lbs",
            "health_conditions": ["prediabetes"]}
    p = _profile_from_onboarding(data)
    assert p["health_conditions"] == ["prediabetes"]


def test_onboarding_profile_omits_the_key_when_nothing_survives():
    """Absent, not empty: January should see no conditions rather than a list
    saying the user has none, which is a different claim."""
    data = {"age": 40, "gender": "male", "height": 70, "height_unit": "ft/in",
            "weight": 180, "weight_unit": "lbs",
            "health_conditions": ["not_a_real_condition"]}
    p = _profile_from_onboarding(data)
    assert "health_conditions" not in p


# ── Completeness of a merged profile ─────────────────────────────────────────

_COMPLETE = {
    "age": 35, "sex": "male",
    "height": {"value": 70, "unit": "in"},
    "weight": {"value": 170, "unit": "lb"},
}


def test_is_complete_accepts_a_usable_profile():
    assert _is_complete(_COMPLETE) is True


def test_is_complete_rejects_a_non_binary_or_missing_sex():
    assert _is_complete({**_COMPLETE, "sex": "other"}) is False
    assert _is_complete({k: v for k, v in _COMPLETE.items() if k != "sex"}) is False


def test_is_complete_rejects_a_height_without_a_value():
    assert _is_complete({**_COMPLETE, "height": {"unit": "in"}}) is False
