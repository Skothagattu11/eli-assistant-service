"""Companion C: the people in a member's challenges."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from app.services import assistant, challenge_moments, contacts

NOW = datetime(2026, 10, 12, 18, 0, tzinfo=timezone.utc)


def _p(username, nickname=None, relationship=None, other=None, declined=False, asked=None, uid=None):
    return {"user_id": uid or f"id-{username}", "username": username, "nickname": nickname,
            "relationship": relationship, "relationship_other": other,
            "declined": declined, "asked_at": asked, "done_today": False}


def _ch(title, members, *ppl):
    return {"id": f"g-{title}", "title": title, "members": members, "people": list(ppl)}


SMALL = _ch("Step Stampede", 3, _p("sam_k"), _p("maya_q"))
BIG = _ch("October Show-Up", 21, _p("theo_k"), _p("sam_k"))


def test_people_are_listed_once_with_every_challenge_they_share():
    ppl = contacts.people([SMALL, BIG])
    sam = next(p for p in ppl if p["username"] == "sam_k")
    assert sam["challenges"] == ["Step Stampede", "October Show-Up"] and len(ppl) == 3


def test_resolve_by_username_name_or_relationship_and_nobody_else():
    ppl = contacts.people([_ch("X", 3, _p("sam_k", nickname="Sammy", relationship="wife"),
                               _p("maya_q"))])
    assert [p["username"] for p in contacts.resolve(ppl, "@sam_k")] == ["sam_k"]
    assert [p["username"] for p in contacts.resolve(ppl, "sammy")] == ["sam_k"]
    assert [p["username"] for p in contacts.resolve(ppl, "my wife")] == ["sam_k"]
    assert [p["username"] for p in contacts.resolve(ppl, "sa")] == ["sam_k"]
    assert contacts.resolve(ppl, "zara_m") == []        # not in their challenges


def test_ask_only_in_small_challenges():
    assert contacts.ask_candidate([BIG], NOW) is None
    assert contacts.ask_candidate([SMALL], NOW)["username"] in ("sam_k", "maya_q")


def test_never_ask_about_someone_named_labelled_or_declined():
    chs = [_ch("S", 4, _p("a", nickname="Al"), _p("b", relationship="partner"), _p("c", declined=True))]
    assert contacts.ask_candidate(chs, NOW) is None


def test_one_ask_a_day_and_no_reask_for_a_month():
    today = (NOW - timedelta(hours=3)).isoformat()
    assert contacts.ask_candidate([_ch("S", 3, _p("a", asked=today), _p("b"))], NOW) is None
    last_week = (NOW - timedelta(days=7)).isoformat()
    assert contacts.ask_candidate([_ch("S", 3, _p("a", asked=last_week))], NOW) is None
    long_ago = (NOW - timedelta(days=40)).isoformat()
    assert contacts.ask_candidate([_ch("S", 3, _p("a", asked=long_ago))], NOW)["username"] == "a"


def test_the_ask_lists_the_options_and_skip():
    text = contacts.ask_text({"username": "sam_k", "challenges": ["Step Stampede"]})
    for w in ("@sam_k", "Step Stampede", "wife", "husband", "partner", "girlfriend",
              "boyfriend", "something else", "skip"):
        assert w in text


def test_the_block_names_people_and_flags_an_open_question():
    asked = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    chs = [_ch("S", 3, _p("sam_k", nickname="Sammy", relationship="wife"),
               _p("tee_b", relationship="other", other="gym buddy"),
               _p("maya_q", asked=asked), _p("quiet_one"))]
    block = contacts.block(chs)
    assert "@sam_k — you call them Sammy — your wife" in block
    assert "your gym buddy" in block
    assert "@maya_q" in block and "YOU ASKED" in block
    assert "quiet_one" not in block                     # unnamed, unasked: not listed


def test_set_contact_validates_the_relationship(monkeypatch):
    db = MagicMock()
    monkeypatch.setattr(contacts, "challenges", lambda uid, db: [SMALL])
    out = contacts.set_contact("me", db, "sam_k", relationship="other")
    assert "error" in out                               # 'other' needs words
    out = contacts.set_contact("me", db, "sam_k", relationship="sister")
    assert out["saved"] and out["who_they_are_to_you"] == "sister"
    out = contacts.set_contact("me", db, "sam_k", nickname="x" * 41)
    assert "error" in out
    out = contacts.set_contact("me", db, "stranger", nickname="Bob")
    assert "error" in out                               # cannot label outside challenges


def test_progress_carries_only_the_board_and_says_so(monkeypatch):
    db = MagicMock()
    db.rpc.return_value.execute.return_value.data = [
        {"challenge": "Step Stampede", "done_today": True, "days_counted": 5, "rank": 1, "members": 3}]
    monkeypatch.setattr(contacts, "challenges",
                        lambda uid, d: [_ch("Step Stampede", 3, _p("sam_k", nickname="Sammy", relationship="wife"))])
    out = contacts.progress("me", db, "my wife")
    assert out["shared_challenges"][0]["done_today"] is True
    assert set(out) == {"username", "your_name_for_them", "who_they_are_to_you", "challenges",
                        "done_today", "shared_challenges", "only_this"}


# ── the turn ────────────────────────────────────────────────────────────────


def test_an_ask_is_never_added_to_a_question_or_a_meal_turn(monkeypatch):
    monkeypatch.setattr(contacts, "mark_asked", lambda *a: None)
    monkeypatch.setattr("app.core.database.get_supabase", lambda: MagicMock())
    assert assistant._with_people_ask("Good to log?", "me", [SMALL], []) == "Good to log?"
    assert assistant._with_people_ask("Noted.", "me", [SMALL], [("estimate_meal", {})]) == "Noted."
    out = assistant._with_people_ask("You're 2nd in Step Stampede.", "me", [SMALL], [])
    assert "Want to tell me who" in out


def test_the_leader_is_named_as_the_member_names_them():
    ctx = type("C", (), {"challenges": [{
        "title": "Step Stampede", "metric": "steps", "requirement": {}, "today": {},
        "standing": {"rank": 2, "members": 3, "leaderName": "sam_k", "gap": 1, "unit": "days"}}]})()
    block = assistant._challenges_block(ctx, {"sam_k": "Sammy"})
    assert "Sammy leads by 1 day" in block


def test_a_teammate_moment_says_who_they_are():
    row = {"extra_data": {"title": "Sammy hit today's goal in Steps", "body": "2 of 4 done today.",
                          "source_name": "Sammy", "relationship": "wife"}}
    assert challenge_moments.format_moment(row) == "Your wife Sammy hit today's goal in Steps\n2 of 4 done today."
    row["extra_data"]["relationship"] = None
    assert challenge_moments.format_moment(row).startswith("Sammy hit")


# ── poking ──────────────────────────────────────────────────────────────────


def _db_poke(result=None, exc=None):
    db = MagicMock()
    if exc:
        db.rpc.return_value.execute.side_effect = exc
    else:
        db.rpc.return_value.execute.return_value.data = result
    return db


ONE = [_ch("Couples Step Week", 3, _p("theo_k", nickname="T", relationship="husband"), _p("ruth_a"))]
TWO = ONE + [_ch("Water Works", 2, _p("theo_k", nickname="T", relationship="husband"))]


async def test_a_poke_goes_through_the_rpc_then_the_push(monkeypatch):
    monkeypatch.setattr(contacts, "challenges", lambda uid, db: ONE)
    pushed = []

    async def push(*a):
        pushed.append(a)
        return True
    monkeypatch.setattr(contacts, "_push", push)
    db = _db_poke({"poked": [{"user_id": "id-theo_k", "poker_name": "Your wife Z"}], "club_id": None})
    out = await contacts.poke("me", db, "my husband")
    assert out["poked"] and out["who"] == "T" and out["challenge"] == "Couples Step Week"
    db.rpc.assert_called_with("fn_challenge_poke_as", {"p_poker": "me", "p_goal": "g-Couples Step Week",
                                                        "p_user_ids": ["id-theo_k"]})
    assert pushed and pushed[0][2] == "Your wife Z"     # their name for the poker, in the push


async def test_two_shared_challenges_asks_which(monkeypatch):
    monkeypatch.setattr(contacts, "challenges", lambda uid, db: TWO)
    out = await contacts.poke("me", _db_poke({}), "T")
    assert out["ask_which"] and set(out["challenges"]) == {"Couples Step Week", "Water Works"}
    monkeypatch.setattr(contacts, "_push", lambda *a: _async_true())
    out = await contacts.poke("me", _db_poke({"poked": [{"user_id": "id-theo_k", "poker_name": "Z"}]}),
                              "T", challenge="water")
    assert out["challenge"] == "Water Works"


async def _async_true():
    return True


async def test_already_done_today_is_said_not_poked(monkeypatch):
    done = [_ch("Couples Step Week", 3, {**_p("theo_k"), "done_today": True})]
    monkeypatch.setattr(contacts, "challenges", lambda uid, db: done)
    db = _db_poke({})
    out = await contacts.poke("me", db, "theo_k")
    assert out["already_done"] and not db.rpc.called


async def test_a_recent_poke_is_not_repeated(monkeypatch):
    monkeypatch.setattr(contacts, "challenges", lambda uid, db: ONE)
    out = await contacts.poke("me", _db_poke({"poked": [], "skipped_recent": ["id-theo_k"]}), "T")
    assert out["already_poked"]


async def test_nobody_outside_their_challenges(monkeypatch):
    monkeypatch.setattr(contacts, "challenges", lambda uid, db: ONE)
    db = _db_poke({})
    out = await contacts.poke("me", db, "kai_t")
    assert "error" in out and not db.rpc.called


# xc55: people in runs (expert / Mix / template groups).

def _runs():
    return [
        {"id": "pub", "title": "Posture Reset", "kind": "run", "group": "public", "members": 13,
         "people": [{"user_id": "u-big", "username": "maya"}]},
        {"id": "priv", "title": "Posture Reset", "kind": "run", "group": "private", "members": 1, "people": []},
        {"id": "neck", "title": "Neck Posture Reset", "kind": "run", "group": "private", "members": 3,
         "people": [{"user_id": "u-sam", "username": "sam_k"}]},
    ]


def test_only_the_small_group_prompts_an_ask_even_when_titles_collide():
    from app.services import contacts
    p = contacts.ask_candidate(_runs())
    assert p["username"] == "sam_k"


def test_the_ask_names_the_private_group():
    from app.services import contacts
    p = contacts.ask_candidate(_runs())
    small = {"neck", "priv"}
    assert "your private Neck Posture Reset group" in contacts.ask_text(p, small)


def test_poke_stays_out_of_runs():
    from app.services import contacts
    p = contacts.people(_runs())[0]
    ch, choices = contacts._which_challenge(p, None)
    assert ch is None and choices == []
