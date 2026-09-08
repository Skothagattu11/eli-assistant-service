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
