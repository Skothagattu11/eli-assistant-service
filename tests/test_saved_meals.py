"""Saved meals: "daily lunch" logs the lunch they already approved.

Storage is faked; the matching (normalize, resolve, scaled, summary) is the
real module, so these test the rules production uses.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.crud import saved_meals as real
from app.services import assistant, assistant_tools, log_writer
from tests.fake_drafts import FakeDrafts

BOWL = {"meal_type": "lunch", "items": [
    {"name": "chicken rice bowl", "portion": "1 bowl", "calories": 540, "protein_g": 38}]}


class FakeSaved:
    def __init__(self):
        self.rows: list[dict] = []

    def active(self, user_id, db=None):
        return [r for r in self.rows if r["user_id"] == user_id and r["status"] == "active"]

    def declined(self, user_id, db=None):
        return [r for r in self.rows if r["user_id"] == user_id and r["status"] == "declined"]

    def add(self, user_id, db, name, meal, source_draft_id=None):
        row = {"id": uuid.uuid4().hex, "user_id": user_id, "name": name, "aliases": [],
               "meal_type": meal.get("type"), "meal": meal, "status": "active", "use_count": 0}
        self.rows.append(row)
        return row

    def decline(self, user_id, db, name, meal):
        self.rows.append({"id": uuid.uuid4().hex, "user_id": user_id, "name": name,
                          "aliases": [], "meal": meal, "status": "declined"})

    def update(self, user_id, db, row, patch):
        row.update(patch)
        return True

    def add_alias(self, user_id, db, row, alias):
        row["aliases"] = [*row["aliases"], alias]
        return True

    def touch(self, user_id, db, row):
        row["use_count"] = row.get("use_count", 0) + 1

    def module(self):
        return SimpleNamespace(
            active=self.active, declined=self.declined, add=self.add, decline=self.decline,
            update=self.update, add_alias=self.add_alias, touch=self.touch,
            normalize=real.normalize, resolve=real.resolve, scaled=real.scaled,
            summary=real.summary, item_lines=real.item_lines, PROMPT_CAP=real.PROMPT_CAP,
        )


@pytest.fixture
def kitchen(monkeypatch):
    drafts, saved, posted = FakeDrafts(), FakeSaved(), []
    monkeypatch.setattr(log_writer, "get_supabase", lambda: MagicMock())
    monkeypatch.setattr(log_writer, "meal_drafts", drafts.module())
    monkeypatch.setattr(log_writer, "saved_meals", saved.module())
    monkeypatch.setattr(log_writer, "_day", lambda day, uid=None: "2026-10-23")
    monkeypatch.setattr(log_writer, "_parse_meal", AsyncMock(return_value=dict(BOWL)))

    async def post(uid, day, meal):
        posted.append(meal)
        return {"logged": True, "name": meal["title"], "this_meal": meal["totals"],
                "day_so_far": {"calories": sum(m["totals"]["calories"] for m in posted)},
                "day": day}
    monkeypatch.setattr(log_writer, "_post_meal", post)
    return drafts, saved, posted


async def _approved_lunch():
    await log_writer.estimate_meal("u-1", "chicken rice bowl", "lunch")
    return await log_writer.confirm_meal("u-1")


# ── names ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("said", ["daily lunch", "My Daily Lunch", "the daily lunch again",
                                  "dialy lunch"])
def test_the_ways_members_say_a_name_all_match(said):
    rows = [{"name": "daily lunch", "aliases": []}, {"name": "usual breakfast", "aliases": []}]
    assert real.resolve(rows, said)["match"]["name"] == "daily lunch"


def test_a_vague_name_is_asked_about_not_guessed():
    rows = [{"name": "work lunch", "aliases": []}, {"name": "gym lunch", "aliases": []}]
    out = real.resolve(rows, "lunch")
    assert "match" not in out and set(out["candidates"]) == {"work lunch", "gym lunch"}


def test_the_usual_is_a_name_on_its_own():
    assert real.normalize("the usual") == real.normalize("my usual") == "usual"


def test_half_scales_items_and_totals():
    meal = {"items": [{"name": "x", "calories": 540, "protein_g": 38}],
            "totals": {"calories": 540, "protein_g": 38}}
    half = real.scaled(meal, 0.5)
    assert half["totals"]["calories"] == 270 and half["items"][0]["protein_g"] == 19
    assert meal["totals"]["calories"] == 540  # the saved one is untouched


# ── saving ───────────────────────────────────────────────────────────────────

async def test_save_that_after_logging_saves_the_logged_meal(kitchen):
    _, saved, _ = kitchen
    await _approved_lunch()
    out = log_writer.save_meal("u-1", "daily lunch")
    assert out["saved"] and out["calories"] == 540
    assert saved.rows[0]["meal"]["items"][0]["name"] == "chicken rice bowl"


async def test_saving_an_open_draft_does_not_log_it(kitchen):
    drafts, _, posted = kitchen
    await log_writer.estimate_meal("u-1", "chicken rice bowl", "lunch")
    out = log_writer.save_meal("u-1", "daily lunch")
    assert out["saved"] and "NOT logged" in out["note"]
    assert posted == [] and len(drafts.open_drafts("u-1")) == 1


async def test_a_taken_name_is_refused_not_overwritten(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    out = log_writer.save_meal("u-1", "Daily Lunch")
    assert "already saved" in out["error"]


async def test_nothing_to_save_says_so(kitchen):
    assert "no meal" in log_writer.save_meal("u-1", "daily lunch")["error"]


# ── using ────────────────────────────────────────────────────────────────────

async def test_the_name_logs_the_saved_numbers_without_reparsing(kitchen):
    _, saved, posted = kitchen
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    log_writer._parse_meal.reset_mock()

    out = await log_writer.log_saved_meal("u-1", "my daily lunch")
    assert out["logged"] and out["from_saved_meal"] == "daily lunch"
    assert posted[-1]["totals"]["calories"] == 540
    log_writer._parse_meal.assert_not_called()
    assert saved.rows[0]["use_count"] == 1


async def test_each_use_is_its_own_entry(kitchen):
    _, _, posted = kitchen
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    a = await log_writer.log_saved_meal("u-1", "daily lunch")
    b = await log_writer.log_saved_meal("u-1", "daily lunch")
    assert a["meal_id"] != b["meal_id"] and posted[-1]["id"] == b["meal_id"]


async def test_half_logs_half(kitchen):
    _, _, posted = kitchen
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    await log_writer.log_saved_meal("u-1", "daily lunch", servings=0.5)
    assert posted[-1]["totals"]["calories"] == 270


async def test_the_reply_lists_what_is_in_it(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    whole = await log_writer.log_saved_meal("u-1", "daily lunch")
    half = await log_writer.log_saved_meal("u-1", "daily lunch", servings=0.5)
    assert whole["items"] == ["Chicken rice bowl, 1 bowl"]
    # portions are the saved serving's words: shown at one serving only
    assert half["items"] == ["Chicken rice bowl"]


def test_item_lines_reads_portions_and_skips_blanks():
    meal = {"items": [{"name": "oatmeal", "portion": "1 cup (234g)"},
                      {"name": "Mixed nuts", "serving_description": "0.25 cup (30g)"},
                      {"name": ""}, {"name": "Cocoa powder"}]}
    assert real.item_lines(meal) == ["Oatmeal, 1 cup (234g)", "Mixed nuts, 0.25 cup (30g)", "Cocoa powder"]
    assert real.item_lines(meal, with_portions=False) == ["Oatmeal", "Mixed nuts", "Cocoa powder"]


async def test_a_confirmed_near_miss_is_remembered(kitchen):
    _, saved, _ = kitchen
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    await log_writer.log_saved_meal("u-1", "daily lunch", remember_as="the bowl")
    assert "the bowl" in saved.rows[0]["aliases"]


async def test_rename_keeps_the_old_name_working(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    log_writer.edit_saved_meal("u-1", "daily lunch", new_name="work lunch")
    out = await log_writer.log_saved_meal("u-1", "daily lunch")
    assert out["from_saved_meal"] == "work lunch"


async def test_deleted_shortcuts_stop_matching(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    log_writer.edit_saved_meal("u-1", "daily lunch", delete=True)
    assert "error" in await log_writer.log_saved_meal("u-1", "daily lunch")


# ── the offer ────────────────────────────────────────────────────────────────

async def test_offer_follows_should_offer_save(kitchen, monkeypatch):
    monkeypatch.setattr(log_writer, "should_offer_save", lambda *a: True)
    out = await _approved_lunch()
    assert out["offer_to_save"]["suggested_name"] == "chicken rice bowl"
    assert "'chicken rice bowl'" in out["offer_to_save"]["text"]


async def test_suggested_name_does_not_collide(kitchen, monkeypatch):
    monkeypatch.setattr(log_writer, "should_offer_save", lambda *a: True)
    await _approved_lunch()
    log_writer.save_meal("u-1", "chicken rice bowl")
    # "Is this your chicken rice bowl?" → no, it's another lunch.
    await log_writer.estimate_meal("u-1", "chicken rice bowl", "lunch", not_saved=True)
    out = await log_writer.confirm_meal("u-1")
    assert out["offer_to_save"]["suggested_name"] == "chicken rice bowl lunch"


def _items(*pairs):
    return [{"name": n, "calories": c} for n, c in pairs]


@pytest.mark.parametrize("kind, items, want", [
    # the member's real saved lunches, which came out as daily lunch / 2 / 3
    ("lunch", _items(("Quinoa", 292), ("Bell peppers", 24), ("Chicken breast", 198)), "quinoa lunch"),
    ("lunch", _items(("Chicken and rice with bell peppers", 450), ("Hard-boiled eggs", 234)), "chicken and rice"),
    ("lunch", _items(("Fried Rice", 684), ("Hard-Boiled Eggs", 234)), "fried rice"),
    ("breakfast", _items(("Oatmeal", 158), ("Cocoa powder", 23), ("Mixed nuts", 170)), "oatmeal breakfast"),
    ("snack", _items(("Grilled chicken", 200),), "chicken snack"),
])
def test_names_come_from_the_food(kind, items, want):
    assert log_writer.suggest_name({"type": kind, "items": items}, set()) == want


def test_names_fall_back_when_the_food_names_are_taken():
    meal = {"type": "lunch", "items": _items(("Fried Rice", 684), ("Eggs", 234))}
    taken = {real.normalize(n) for n in ("fried rice", "fried rice lunch", "fried rice and eggs")}
    assert log_writer.suggest_name(meal, taken) == "daily lunch"
    assert log_writer.suggest_name({"type": "lunch", "items": []}, set()) == "daily lunch"


async def test_a_broken_offer_never_costs_the_log(kitchen, monkeypatch):
    def boom(*a):
        raise RuntimeError("db down")
    monkeypatch.setattr(log_writer, "should_offer_save", boom)
    out = await _approved_lunch()
    assert out["logged"] and "offer_to_save" not in out


# ── wiring ───────────────────────────────────────────────────────────────────

async def test_saved_meal_tools_need_an_identity():
    for name in ("save_meal", "log_saved_meal", "list_saved_meals",
                 "edit_saved_meal", "decline_save"):
        out = await assistant_tools.execute(name, {"name": "x"}, "u-1", can_write=False)
        assert "error" in out, name
    read_only = {d.name for d in assistant_tools.tools_for(False)[0].function_declarations}
    assert not read_only & {"save_meal", "log_saved_meal", "list_saved_meals"}


def test_saved_meals_are_in_the_prompt():
    rows = [{"name": "daily lunch", "aliases": ["the bowl"], "meal_type": "lunch",
             "meal": BOWL | {"totals": {"calories": 540}}, "use_count": 3}]
    prompt = assistant._system_for(None, saved=rows)
    assert "SAVED MEALS (their shortcuts" in prompt
    assert "• daily lunch (also: the bowl) — chicken rice bowl, 540 kcal" in prompt


# ── the offer arrives as its own message ─────────────────────────────────────

OFFER = {"suggested_name": "daily lunch",
         "text": "You've had this before. Want me to save it as 'daily lunch'? ..."}


def test_the_offer_is_appended_as_a_separate_bubble():
    from app.services import plain_text
    reply = assistant._with_save_offer(
        "Logged — 540 kcal.", [("confirm_meal", {"logged": True, "offer_to_save": OFFER})], [])
    assert plain_text.bubbles(reply) == ["Logged — 540 kcal.", OFFER["text"]]


def test_the_offer_is_made_once_per_conversation():
    history = [{"role": "assistant", "content": "Logged.\n\n⁣\n\n" + OFFER["text"]}]
    reply = assistant._with_save_offer(
        "Logged — 540 kcal.", [("confirm_meal", {"offer_to_save": OFFER})], history)
    assert reply == "Logged — 540 kcal."


def test_no_offer_no_extra_bubble():
    from app.services import plain_text
    reply = assistant._with_save_offer("Logged.", [("confirm_meal", {"logged": True})], [])
    assert plain_text.bubbles(reply) == ["Logged."]


async def test_sendblue_sends_each_bubble_separately_after_a_pause(monkeypatch):
    from app.api import sendblue_webhook
    from app.services.plain_text import BUBBLE_BREAK
    sent, slept = [], []
    client = SimpleNamespace(send_message=AsyncMock(side_effect=lambda n, t: sent.append(t)))
    monkeypatch.setattr(sendblue_webhook.asyncio, "sleep", AsyncMock(side_effect=slept.append))

    await sendblue_webhook.send_bubbles(client, "+1555", "Logged — 540 kcal." + BUBBLE_BREAK + "Save it?")
    assert sent == ["Logged — 540 kcal.", "Save it?"]
    assert slept == [sendblue_webhook.BUBBLE_PAUSE_S]


# ── when to offer ────────────────────────────────────────────────────────────

LUNCH = {"title": "chicken rice bowl", "items": [{"name": "chicken"}, {"name": "rice"}]}


def test_offered_the_second_time_the_same_meal_is_logged():
    again = {"title": "rice bowl with chicken", "items": [{"name": "rice"}, {"name": "chicken"}]}
    assert log_writer.should_offer_save(LUNCH, [again], [], [])


def test_not_offered_the_first_time():
    assert not log_writer.should_offer_save(LUNCH, [{"title": "oatmeal with berries"}], [], [])


def test_not_offered_when_already_saved_or_declined():
    assert not log_writer.should_offer_save(LUNCH, [LUNCH], [LUNCH], [])
    assert not log_writer.should_offer_save(LUNCH, [LUNCH], [], [{"title": "chicken rice bowl"}])


def test_a_different_meal_sharing_one_word_is_not_a_repeat():
    salad = {"title": "chicken salad", "items": [{"name": "chicken"}, {"name": "lettuce"}]}
    assert not log_writer.should_offer_save(LUNCH, [salad], [], [])


async def test_a_missing_table_is_a_message_not_a_crash(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('relation "saved_meals" does not exist')
    monkeypatch.setattr(log_writer, "list_saved_meals", boom)
    out = await assistant_tools.execute("list_saved_meals", {}, "u-1", can_write=True)
    assert "isn't available" in out["error"] or "aren't available" in out["error"]


# ── habit words are interchangeable ──────────────────────────────────────────

@pytest.mark.parametrize("said", ["my regular lunch", "usual lunch", "normal lunch", "lunch"])
def test_regular_usual_daily_all_mean_the_same_saved_meal(said):
    rows = [{"name": "daily lunch", "aliases": []}, {"name": "usual breakfast", "aliases": []}]
    assert real.resolve(rows, said)["match"]["name"] == "daily lunch"


def test_the_usual_alone_is_still_its_own_name():
    rows = [{"name": "the usual", "aliases": []}, {"name": "daily lunch", "aliases": []}]
    assert real.resolve(rows, "my usual")["match"]["name"] == "the usual"


async def test_regular_lunch_is_a_duplicate_of_daily_lunch(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    assert "already saved" in log_writer.save_meal("u-1", "regular lunch")["error"]


async def test_a_phrase_that_already_matches_is_not_stored_as_an_alias(kitchen):
    _, saved, _ = kitchen
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    await log_writer.log_saved_meal("u-1", "daily lunch", servings=0.5,
                                    remember_as="half my daily lunch")
    assert saved.rows[0]["aliases"] == []


# ── described by what's in it ────────────────────────────────────────────────

async def test_describing_a_saved_meal_asks_before_estimating(kitchen):
    drafts, _, _ = kitchen
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    log_writer._parse_meal.reset_mock()

    out = await log_writer.estimate_meal("u-1", "rice chicken")
    assert out["looks_like_saved_meal"]["name"] == "daily lunch"
    assert "540 kcal" in out["ask"]
    log_writer._parse_meal.assert_not_called()
    assert drafts.open_drafts("u-1") == []


async def test_no_means_a_fresh_estimate(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    out = await log_writer.estimate_meal("u-1", "rice chicken", not_saved=True)
    assert out.get("pending") and "looks_like_saved_meal" not in out


async def test_one_shared_word_is_not_a_saved_meal(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    out = await log_writer.estimate_meal("u-1", "chicken salad")
    assert "looks_like_saved_meal" not in out


async def test_an_unknown_shortcut_does_not_offer_a_different_meal(kitchen):
    await _approved_lunch()
    log_writer.save_meal("u-1", "daily lunch")
    out = await log_writer.log_saved_meal("u-1", "usual breakfast")
    assert "Do NOT offer a different" in out["say"]
    assert "maybe" not in out


def test_same_dish_name_is_a_repeat_even_when_the_items_drift():
    """Live: the same pilaf parsed into different ingredient names each time."""
    then = {"title": "Chicken and Vegetable Rice Pilaf", "items": [
        {"name": "Rice Pilaf"}, {"name": "Chicken Breast"}, {"name": "Bell Peppers (mixed)"}]}
    now = {"title": "chicken and vegetable rice pilaf", "items": [
        {"name": "chicken breast"}, {"name": "white rice, cooked"},
        {"name": "mixed vegetables (carrots, peas, corn, green beans)"}, {"name": "olive oil"}]}
    assert log_writer.should_offer_save(now, [then], [], [])


def test_an_offer_the_model_wrote_itself_is_not_sent_twice():
    """Live: Gemini copied the offer into its reply despite being told not to."""
    from app.services import plain_text
    offer = {"suggested_name": "usual dinner",
             "text": "You've had this before. Want me to save it as 'usual dinner'? ..."}
    model = ("Logged chicken pilaf — 570 kcal. You're at 1,084.\n"
             "You've had this before. Want me to save it as 'usual dinner'? Then just text it.\n"
             "See it on your day: https://entropylifestyle.com/m#x/food")
    reply = assistant._with_save_offer(model, [("confirm_meal", {"offer_to_save": offer})], [])
    parts = plain_text.bubbles(reply)
    assert len(parts) == 2 and parts[1] == offer["text"]
    assert "save it as" not in parts[0] and "See it on your day" in parts[0]


# ── yes / no to the offer is handled in code ─────────────────────────────────

OFFERED = [{"role": "assistant", "content": "Logged.\n\n⁣\n\nYou've had this before. "
            "Want me to save it as 'usual dinner'? Then just text 'usual dinner'."}]


async def test_yes_to_the_offer_really_saves(kitchen, monkeypatch):
    _, saved, _ = kitchen
    monkeypatch.setattr(assistant, "_open_drafts", lambda uid: [])
    await _approved_lunch()
    reply = assistant._answer_to_offer("u-1", "yes", OFFERED)
    assert reply == "Saved. Next time just text 'usual dinner'."
    assert saved.rows[0]["name"] == "usual dinner"


async def test_no_to_the_offer_records_the_decline(kitchen, monkeypatch):
    _, saved, _ = kitchen
    monkeypatch.setattr(assistant, "_open_drafts", lambda uid: [])
    await _approved_lunch()
    assert assistant._answer_to_offer("u-1", "no thanks", OFFERED) == "No problem."
    assert saved.rows[0]["status"] == "declined"


def test_anything_else_goes_to_the_model(monkeypatch):
    monkeypatch.setattr(assistant, "_open_drafts", lambda uid: [])
    assert assistant._answer_to_offer("u-1", "call it pilaf night", OFFERED) is None
    assert assistant._answer_to_offer("u-1", "yes", [{"role": "assistant", "content": "Good to log?"}]) is None


def test_an_open_draft_keeps_its_yes(monkeypatch):
    monkeypatch.setattr(assistant, "_open_drafts", lambda uid: [{"id": "d1"}])
    assert assistant._answer_to_offer("u-1", "yes", OFFERED) is None


def test_a_lost_reply_after_a_shortcut_log_still_reports_it():
    """Live: a 429 after log_saved_meal told the member it had failed."""
    done = [("log_saved_meal", {"logged": True, "name": "usual dinner",
                                "this_meal": {"calories": 570, "protein_g": 38},
                                "day_so_far": {"calories": 1654}})]
    text = assistant._done_so_far(done)
    assert "Logged usual dinner — 570 kcal, 38g protein." in text
    assert "1,654" in text
