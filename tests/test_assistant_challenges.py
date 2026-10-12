"""Companion B: the chat knows the member's challenges."""
from __future__ import annotations

from types import SimpleNamespace

from app.services import assistant

STAMPEDE = {
    "title": "Step Stampede", "club": "Riverside Run Club", "metric": "steps",
    "requirement": {"metric": "steps", "dayMinimum": 8000},
    "today": {"value": 3200, "counted": False}, "daysCounted": 5,
    "standing": {"rank": 2, "members": 4, "leaderName": "maya", "gap": 2,
                 "unit": "days", "doneToday": 1},
}
FIBER = {
    "title": "Fiber Maxing", "club": None, "standalone": True, "metric": "nutrition_log",
    "requirement": {"metric": "nutrition_log"}, "today": {"counted": True},
    "daysCounted": 3, "standing": None,
}


def test_a_group_challenge_says_today_and_standing():
    line = assistant._challenge_line(STAMPEDE)
    assert "Step Stampede (Riverside Run Club)" in line
    assert "not done yet" in line and "5 days counted" in line
    assert "2nd of 4, maya leads by 2 days" in line and "1 of 4 done today" in line


def test_a_standalone_food_challenge_is_included_and_flagged():
    line = assistant._challenge_line(FIBER)
    assert line.startswith("• Fiber Maxing") and "today done" in line
    assert "a food log counts toward it" in line
    assert " of " not in line.split("today done")[1].split("a food log")[0]  # no standing


def test_the_block_is_in_the_prompt():
    ctx = SimpleNamespace(challenges=[STAMPEDE, FIBER], timezone="America/New_York")
    prompt = assistant._system_for(None, "", [])  # no ctx: no block
    assert "THEIR CHALLENGES (live" not in prompt
    block = assistant._challenges_block(ctx)
    assert block.startswith("THEIR CHALLENGES (live") and block.count("•") == 2


def test_no_challenges_is_said_out_loud_never_left_silent():
    """Given silence, the model invented two challenges with ranks. So an empty
    list that loaded says "none", and one that failed says "cannot see"."""
    none = assistant._challenges_block(SimpleNamespace(challenges=[], challenges_loaded=True))
    assert none.startswith("THEIR CHALLENGES: none running") and "never invent" in none
    unknown = assistant._challenges_block(SimpleNamespace(challenges=[], challenges_loaded=False))
    assert "could not be read" in unknown and "never guess" in unknown
    assert assistant._challenges_block(None) == ""
