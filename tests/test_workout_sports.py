"""A typed workout is recorded under the sport its challenges count.

2026-11-14: "pickle ball" logged through Eli missed the member's pickleball
challenge (Rally Strong, pattern \\m(pickleball)); it was saved as typed.
"""
import re

import pytest

from app.services import workout_sports as ws

# The challenge patterns live in club_goals on 2026-11-14 (Postgres \m = word start).
LIVE_PATTERNS = {
    "Strength training": r"\m(strength|weight|lifting|crossfit|functional|hiit)",
    "Running": r"\m(run|jog|treadmill|sprint|track|5k|10k|marathon)",
    "Yoga": r"\m(yoga)",
    "Pickleball": r"\m(pickleball)",
    "HIIT": r"\m(strength|weight|lifting|crossfit|functional|hiit)",
}


def _pg(pattern: str) -> re.Pattern:
    return re.compile(pattern.replace(r"\m", r"\b"), re.IGNORECASE)


@pytest.mark.parametrize("typed, sport", [
    ("pickle ball", "Pickleball"),
    ("Pickle-ball", "Pickleball"),
    ("pickle ball doubles", "Pickleball"),
    ("2 hrs pickleball", "Pickleball"),
    ("strength training", "Strength training"),
    ("leg day", "Strength training"),
    ("45 min run", "Running"),
    ("jogging", "Running"),
    ("hot yoga", "Yoga"),
])
def test_canonical_sport_by_meaning_of_the_words(typed, sport):
    assert ws.canonical_sport(typed) == sport


def test_unknown_words_name_no_sport():
    assert ws.canonical_sport("laundry") is None
    assert ws.recorded_name(None, "laundry") == "laundry"


def test_the_models_choice_wins_and_other_keeps_their_words():
    assert ws.recorded_name("Pickleball", "dinks at the club") == "Pickleball"
    assert ws.recorded_name("pickleball", "x") == "Pickleball"          # casing
    assert ws.recorded_name("Other", "pickle ball") == "Pickleball"     # still found
    assert ws.recorded_name("Other", "rock climbing") == "rock climbing"
    assert ws.recorded_name("Curling", "pickle ball") == "Pickleball"   # not a SPORT


@pytest.mark.parametrize("sport, pattern", LIVE_PATTERNS.items())
def test_recorded_names_match_the_live_challenge_patterns(sport, pattern):
    assert _pg(pattern).search(sport), (sport, pattern)


def test_the_pickle_ball_that_missed_now_matches():
    name = ws.recorded_name(None, "pickle ball")
    assert _pg(LIVE_PATTERNS["Pickleball"]).search(name)
    assert not _pg(LIVE_PATTERNS["Pickleball"]).search("pickle ball")  # the old failure


def test_workout_rules_from_a_routine_target():
    rally_strong = {"metric_type": "routine", "pillars": [
        {"label": "Play", "object": "workout", "metric_type": "workout_sessions",
         "min_session": 20, "category_pattern": r"\m(pickleball)"},
        {"label": "Water", "object": "water", "metric_type": "water"},
    ]}
    rules = ws.workout_rules(rally_strong)
    assert rules == [{"label": "Play", "sports": ["pickleball"], "min_minutes": 20}]
    assert ws.describe_rules(rules) == "Play = pickleball, 20+ min"


def test_any_workout_pattern_and_no_workout_target():
    assert ws.workout_rules({"pillars": [{"label": "Move", "object": "workout",
                                          "category_pattern": "."}]})[0]["sports"] is None
    assert ws.describe_rules([{"label": "Move", "sports": None, "min_minutes": None}]) == "Move = any workout"
    assert ws.workout_rules({"pillars": [{"label": "Sleep", "object": "sleep"}]}) == []
