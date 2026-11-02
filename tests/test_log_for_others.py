"""Log a meal for other people through Eli (log_for_others.py).

The database is faked at the rpc boundary; the matching (contacts.resolve),
the portions and the Plus gate are the real module.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import assistant_tools, log_for_others
from tests.fake_drafts import FakeDrafts

ME = "11111111-1111-1111-1111-111111111111"
PRIYA, SAM, SAMIR, KID = ("22222222-0000-0000-0000-000000000001", "22222222-0000-0000-0000-000000000002",
                          "22222222-0000-0000-0000-000000000003", "22222222-0000-0000-0000-000000000004")
HOME, GYM = "33333333-0000-0000-0000-000000000001", "33333333-0000-0000-0000-000000000002"

DAL = {"type": "dinner", "title": "I had dal and rice with everyone",
       "items": [{"name": "dal", "calories": 250, "protein_g": 12},
                 {"name": "rice", "calories": 200, "protein_g": 4}],
       "totals": {"calories": 450, "protein_g": 16, "carbs_g": 70, "fat_g": 9, "fiber_g": 6}}

PEOPLE = [
    # Priya is their wife, saved as "Pri".
    {"user_id": PRIYA, "username": "priya_k", "nickname": "Pri", "relationship": "wife",
     "relationship_other": None, "club_id": HOME, "club_name": "Home", "can_log": True},
    {"user_id": SAM, "username": "sam", "nickname": None, "relationship": None,
     "relationship_other": None, "club_id": GYM, "club_name": "Gym", "can_log": True},
    # Samir shares two clubs; logging is allowed in the second one only.
    {"user_id": SAMIR, "username": "samir", "nickname": None, "relationship": None,
     "relationship_other": None, "club_id": HOME, "club_name": "Home", "can_log": False},
    {"user_id": SAMIR, "username": "samir", "nickname": None, "relationship": None,
     "relationship_other": None, "club_id": GYM, "club_name": "Gym", "can_log": True},
    # Has log-for-me off (or blocked us; Eli cannot tell and must not say).
    {"user_id": KID, "username": "ari", "nickname": "Ari", "relationship": "other",
     "relationship_other": "son", "club_id": HOME, "club_name": "Home", "can_log": False},
]


class FakeDB:
    def __init__(self, plus=True, fail=None):
        self.plus, self.fail, self.calls = plus, fail, []

    def rpc(self, name, params):
        self.calls.append((name, params))

        def execute():
            if name == "fn_can_create_club_for":
                return SimpleNamespace(data=self.plus)
            if name == "fn_eli_log_people":
                return SimpleNamespace(data=PEOPLE)
            if name == "fn_club_log_food_as":
                if self.fail:
                    raise RuntimeError(self.fail)
                return SimpleNamespace(data="batch")
            raise AssertionError(name)
        return SimpleNamespace(execute=execute)

    def writes(self):
        return [p for n, p in self.calls if n == "fn_club_log_food_as"]


@pytest.fixture
def world(monkeypatch):
    drafts = FakeDrafts()
    monkeypatch.setattr(log_for_others, "meal_drafts", drafts.module())
    db = FakeDB()
    monkeypatch.setattr(log_for_others, "get_supabase", lambda: db)
    return SimpleNamespace(drafts=drafts, db=db)


async def test_free_member_gets_the_plus_pitch_and_link_and_nothing_is_logged(world):
    world.db.plus = False
    world.drafts.add(ME, None, DAL, "2026-10-28")
    out = await log_for_others.log_meal_for(ME, [{"who": "Pri"}])
    assert out["plus_required"] is True
    assert out["url"] == "https://entropylifestyle.com/club"
    assert "Plus" in out["say"] and out["say"].endswith("?")
    assert out["if_they_want_to_know_more"]["price"].startswith("$9.99")
    assert world.db.writes() == []
    assert [n for n, _ in world.db.calls] == ["fn_can_create_club_for"]


async def test_names_saved_names_relationships_and_usernames_all_resolve(world):
    world.drafts.add(ME, None, DAL, "2026-10-28")
    out = await log_for_others.log_meal_for(
        ME, [{"who": "my wife"}, {"who": "@sam"}, {"who": "samir", "servings": 0.5}], check_only=True)
    assert out["logged"] is False and world.db.writes() == []
    assert [(p["name"], p["calories"]) for p in out["will_log_for"]] == [
        ("Pri", 450), ("@sam", 450), ("@samir", 225)]


async def test_several_people_are_logged_at_once_each_in_a_club_that_allows_it(world):
    world.drafts.add(ME, None, DAL, "2026-10-28")
    out = await log_for_others.log_meal_for(
        ME, [{"who": "Pri", "servings": 2}, {"who": "sam"}, {"who": "samir"}])
    assert out["logged"] is True
    assert {p["name"] for p in out["logged_for"]} == {"Pri", "@sam", "@samir"}
    writes = {w["p_club"]: w for w in world.db.writes()}
    # One call per club, Samir in Gym where he allows it, never Home.
    assert set(writes) == {HOME, GYM}
    assert [i["user_id"] for i in writes[HOME]["p_items"]] == [PRIYA]
    assert sorted(i["user_id"] for i in writes[GYM]["p_items"]) == sorted([SAM, SAMIR])
    pri = writes[HOME]["p_items"][0]["entry"]
    assert (pri["calories"], pri["protein_grams"], pri["meal_type"]) == (900, 32.0, "dinner")
    assert pri["name"] == "Dal, rice"
    assert pri["date"] == "2026-10-28T00:00:00.000"
    assert all(w["p_logger"] == ME and w["p_log_date"] == "2026-10-28" for w in writes.values())
    # Their own portion is confirm_meal's job: the draft stays open.
    assert len(world.drafts.open_drafts(ME)) == 1


async def test_people_who_have_not_allowed_it_or_are_unknown_are_named_not_logged(world):
    world.drafts.add(ME, None, DAL, "2026-10-28")
    out = await log_for_others.log_meal_for(ME, [{"who": "my son"}, {"who": "zed"}, {"who": "sam"}])
    assert [p["name"] for p in out["logged_for"]] == ["@sam"]
    whys = {c["who"]: c["why"] for c in out["could_not"]}
    assert whys["Ari"] == log_for_others.NOT_ALLOWED
    assert "block" not in whys["Ari"]
    assert whys["zed"] == log_for_others.NOT_FOUND


async def test_an_ambiguous_name_is_asked_about_not_guessed(world):
    world.drafts.add(ME, None, DAL, "2026-10-28")
    out = await log_for_others.log_meal_for(ME, [{"who": "sa"}])
    assert "error" in out and world.db.writes() == []
    assert set(out["matches"][0]["which_one"]) == {"@sam", "@samir"}


async def test_the_meal_they_just_logged_for_themselves_can_be_shared(world):
    row = world.drafts.add(ME, None, DAL, "2026-10-28")
    world.drafts.close(ME, None, row, "logged")
    row["closed_at"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    out = await log_for_others.log_meal_for(ME, [{"who": "sam"}])
    assert out["logged"] is True

    row["closed_at"] = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    out = await log_for_others.log_meal_for(ME, [{"who": "sam"}])
    assert "error" in out


async def test_a_lapsed_plus_at_write_time_still_gets_the_pitch(world):
    world.drafts.add(ME, None, DAL, "2026-10-28")
    world.db.fail = "plus_required"
    out = await log_for_others.log_meal_for(ME, [{"who": "sam"}])
    assert out["plus_required"] is True and out["url"] == log_for_others.PLUS_URL


async def test_the_tool_is_a_write_and_is_refused_without_a_verified_member():
    assert "log_meal_for" in assistant_tools._WRITE_TOOLS
    assert "log_meal_for" not in {d.name for d in assistant_tools.tools_for(False)[0].function_declarations}
    assert "log_meal_for" in {d.name for d in assistant_tools.tools_for(True)[0].function_declarations}
    out = await assistant_tools.execute("log_meal_for", {"people": [{"who": "sam"}]}, ME, can_write=False)
    assert "error" in out


# ── names said as a phrase (live, 2026-10-31) ──────────────────────────
#
# "Yes for me and maya for dinner" and "Maya (quiet_meadow)" both
# reached the tool whole, matched nobody, and the member was told their wife
# "is not in a club with you" while they shared Home Team.

_PHRASE_PEOPLE = [
    {"user_id": "a", "username": "quiet_meadow", "nickname": "Maya",
     "relationship": None, "relationship_other": None,
     "clubs": [{"id": "c", "name": "Home Team", "can_log": True}]},
    {"user_id": "b", "username": "sam_r", "nickname": None,
     "relationship": None, "relationship_other": None,
     "clubs": [{"id": "c", "name": "Home Team", "can_log": True}]},
]


@pytest.mark.parametrize("who, want", [
    ("me and maya", ["quiet_meadow"]),
    ("Maya (quiet_meadow)", ["quiet_meadow"]),
    ("maya, sam_r", ["quiet_meadow", "sam_r"]),
    ("me & @quiet_meadow", ["quiet_meadow"]),
])
def test_phrase_names_resolve(who, want):
    p = log_for_others.plan(_PHRASE_PEOPLE, [{"who": who}])
    assert [person["username"] for person, _c, _s in p["ok"]] == want
    assert p["could_not"] == []


def test_unmatched_name_is_not_called_no_shared_club():
    assert "never say they share no club" in log_for_others.NOT_FOUND
