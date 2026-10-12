"""Meals shown and never confirmed: the list, the reminder, the router window.

THE BUG THIS EXISTS FOR

Members text a meal, get "Good to log?", text something else, and believe the
meal was logged. With one pending slot the second estimate overwrote the first
without a word. Each test below is one way that used to lose a meal.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import assistant, log_writer, message_dispatch
from tests.fake_drafts import FakeDrafts

EGGS = {"meal_type": "breakfast", "items": [
    {"name": "eggs", "portion": "2 large", "calories": 140, "protein_g": 12},
    {"name": "toast", "portion": "1 slice", "calories": 80, "protein_g": 3}]}
WRAP = {"meal_type": "lunch", "items": [
    {"name": "chicken wrap", "portion": "1", "calories": 520, "protein_g": 34}]}


@pytest.fixture
def kitchen(monkeypatch):
    fake, posted = FakeDrafts(), []
    monkeypatch.setattr(log_writer, "get_supabase", lambda: MagicMock())
    monkeypatch.setattr(log_writer, "meal_drafts", fake.module())
    monkeypatch.setattr(log_writer, "_day", lambda day, uid=None: "2026-10-12")

    async def parse(uid, desc):
        return dict(WRAP if "wrap" in desc else EGGS)
    monkeypatch.setattr(log_writer, "_parse_meal", AsyncMock(side_effect=parse))

    async def post(uid, day, meal):
        posted.append(meal)
        total = sum(m["totals"]["calories"] for m in posted)
        return {"logged": True, "name": meal["title"], "this_meal": meal["totals"],
                "day_so_far": {"calories": total}, "day": day}
    monkeypatch.setattr(log_writer, "_post_meal", post)
    return fake, posted


async def test_a_second_meal_does_not_overwrite_the_first(kitchen):
    fake, posted = kitchen
    await log_writer.estimate_meal("u-1", "eggs and toast")
    view = await log_writer.estimate_meal("u-1", "chicken wrap for lunch", draft_id="new")
    assert len(fake.open_drafts("u-1")) == 2 and posted == []
    # The reply is told about the older one, so it can ask.
    assert [o["title"] for o in view["other_open_drafts"]] == ["eggs and toast"]


async def test_an_estimate_must_say_new_or_correction_when_one_is_open(kitchen):
    fake, _ = kitchen
    await log_writer.estimate_meal("u-1", "eggs and toast")
    out = await log_writer.estimate_meal("u-1", "chicken wrap")
    assert "error" in out and out["open_drafts"][0]["title"] == "eggs and toast"
    assert len(fake.open_drafts("u-1")) == 1       # nothing silently replaced


async def test_a_correction_revises_that_draft_in_place(kitchen):
    fake, _ = kitchen
    first = await log_writer.estimate_meal("u-1", "eggs and toast")
    view = await log_writer.estimate_meal("u-1", "three eggs and toast", draft_id=first["ref"])
    drafts = fake.open_drafts("u-1")
    assert len(drafts) == 1 and view["revised"] is True
    assert drafts[0]["meal"]["title"] == "three eggs and toast"


async def test_log_both_logs_both_and_reports_the_day(kitchen):
    fake, posted = kitchen
    await log_writer.estimate_meal("u-1", "eggs and toast")
    await log_writer.estimate_meal("u-1", "chicken wrap", draft_id="new")
    out = await log_writer.confirm_meal("u-1", all_open=True)
    assert len(posted) == 2 and len(out["logged_meals"]) == 2
    assert out["day_so_far"]["calories"] == 740
    assert fake.open_drafts("u-1") == []


async def test_yes_alone_logs_the_newest_and_says_what_is_still_open(kitchen):
    fake, posted = kitchen
    await log_writer.estimate_meal("u-1", "eggs and toast")
    await log_writer.estimate_meal("u-1", "chicken wrap", draft_id="new")
    out = await log_writer.confirm_meal("u-1")
    assert [m["title"] for m in posted] == ["chicken wrap"]
    assert [o["title"] for o in out["still_not_logged"]] == ["eggs and toast"]


async def test_skip_one_by_ref(kitchen):
    fake, posted = kitchen
    eggs = await log_writer.estimate_meal("u-1", "eggs and toast")
    await log_writer.estimate_meal("u-1", "chicken wrap", draft_id="new")
    out = log_writer.discard_meal("u-1", eggs["ref"])
    assert out["discarded"] == 1 and posted == []
    assert [d["meal"]["title"] for d in fake.open_drafts("u-1")] == ["chicken wrap"]


async def test_an_unknown_ref_touches_nothing(kitchen):
    fake, posted = kitchen
    await log_writer.estimate_meal("u-1", "eggs and toast")
    out = await log_writer.confirm_meal("u-1", "zzzzzz")
    assert "error" in out and posted == [] and len(fake.open_drafts("u-1")) == 1


async def test_another_members_draft_is_invisible(kitchen):
    fake, posted = kitchen
    await log_writer.estimate_meal("u-1", "eggs and toast")
    out = await log_writer.confirm_meal("u-2")
    assert "error" in out and posted == []


# ── the guard: the line a reply must not drop ───────────────────────────────


@pytest.fixture
def guard(monkeypatch):
    fake = FakeDrafts()
    monkeypatch.setitem(sys.modules, "app.crud.meal_drafts", fake.module())
    import app.crud as crud_pkg
    monkeypatch.setattr(crud_pkg, "meal_drafts", fake.module(), raising=False)
    monkeypatch.setattr("app.core.database.get_supabase", lambda: MagicMock())
    return fake


def _meal(title, kcal=420):
    return {"type": "breakfast", "title": title, "items": [], "totals": {"calories": kcal}}


def test_reply_that_forgets_an_older_draft_gets_the_line(guard):
    guard.add("u-1", None, _meal("eggs and toast"), "2026-10-12", age_minutes=20)
    out = assistant._with_draft_reminder("Logged 500 ml, you're at 1.7 L.", "u-1",
                                         datetime.now(timezone.utc))
    assert out.endswith("Still not logged from earlier: eggs and toast. Want me to log it too?")


def test_reply_that_already_mentions_it_is_left_alone(guard):
    guard.add("u-1", None, _meal("eggs and toast"), "2026-10-12", age_minutes=20)
    reply = "Logged the wrap. Your eggs and toast from earlier isn't logged yet, log it too?"
    assert assistant._with_draft_reminder(reply, "u-1", datetime.now(timezone.utc)) == reply


def test_log_both_counts_as_the_reminder(guard):
    guard.add("u-1", None, _meal("eggs and toast"), "2026-10-12", age_minutes=20)
    reply = "Chicken wrap, 520 kcal. Good to log? Log both?"
    assert assistant._with_draft_reminder(reply, "u-1", datetime.now(timezone.utc)) == reply


def test_reminded_once_then_quiet(guard):
    guard.add("u-1", None, _meal("eggs and toast"), "2026-10-12", age_minutes=20)
    now = datetime.now(timezone.utc)
    first = assistant._with_draft_reminder("Sure.", "u-1", now)
    second = assistant._with_draft_reminder("Sure.", "u-1", now)
    assert first != "Sure." and second == "Sure."


def test_a_draft_made_this_turn_is_not_reminded_about(guard):
    started = datetime.now(timezone.utc) - timedelta(seconds=5)
    guard.add("u-1", None, _meal("chicken wrap"), "2026-10-12")
    assert assistant._with_draft_reminder("Good to log?", "u-1", started) == "Good to log?"


def test_the_prompt_lists_open_drafts():
    fake = FakeDrafts()
    fake.add("u-1", None, _meal("eggs and toast"), "2026-10-12", age_minutes=130)
    block = assistant._drafts_block(fake.open_drafts("u-1"))
    assert "UNLOGGED MEALS" in block and "eggs and toast" in block and "2h ago" in block


# ── the router window ───────────────────────────────────────────────────────


def test_a_fresh_draft_claims_done(monkeypatch):
    fake = FakeDrafts()
    fake.add("u-1", None, _meal("eggs"), "2026-10-12", age_minutes=5)
    monkeypatch.setattr("app.crud.meal_drafts.open_drafts", fake.open_drafts)
    assert message_dispatch._fresh_draft("u-1", MagicMock()) is True


def test_a_stale_draft_lets_done_be_a_task_again(monkeypatch):
    fake = FakeDrafts()
    fake.add("u-1", None, _meal("eggs"), "2026-10-12", age_minutes=45)
    monkeypatch.setattr("app.crud.meal_drafts.open_drafts", fake.open_drafts)
    assert message_dispatch._fresh_draft("u-1", MagicMock()) is False


# ── the sun estimate no longer shares the meal's key ─────────────────────────


def test_sun_estimate_has_its_own_key():
    from app.crud.sessions import PENDING_MEAL
    from app.services.assistant_tools import PENDING_SUN
    assert PENDING_SUN != PENDING_MEAL


# ── a breakdown never claims to be logged ───────────────────────────────────


def test_an_estimate_that_says_logged_is_corrected():
    reply = "Logged scrambled eggs and sourdough toast — 223 kcal, 16g protein.\nGood to log?"
    assert assistant._no_false_logged(reply) == (
        "Scrambled eggs and sourdough toast — 223 kcal, 16g protein.\nGood to log?")


def test_ive_logged_on_a_later_line_is_corrected_too():
    reply = "Here it is.\nI've logged the wrap — 550 kcal.\nGood to log?"
    assert "logged" not in assistant._no_false_logged(reply).split("Good")[0].lower()


def test_good_to_log_itself_is_untouched():
    assert assistant._no_false_logged("Good to log?") == "Good to log?"


def test_the_members_words_read_as_a_name():
    assert assistant._meal_name("i ate a bowl of oatmeal with blueberries") == "bowl of oatmeal with blueberries"
    assert assistant._meal_name("had 2 scrambled eggs for breakfast") == "2 scrambled eggs"
    assert assistant._meal_name("chicken wrap") == "chicken wrap"


# ── the model fails after the tools ran ─────────────────────────────────────


def test_a_logged_meal_is_still_reported_when_the_model_fails():
    done = [("confirm_meal", {"logged": True, "name": "salmon dinner",
                              "this_meal": {"calories": 451.2, "protein_g": 32},
                              "day_so_far": {"calories": 1240}}),
            ("discard_meal", {"discarded": 1, "meals": [{"title": "protein bar"}]})]
    assert assistant._done_so_far(done) == (
        "Logged salmon dinner — 451 kcal, 32g protein.\n"
        "You're at 1,240 kcal for the day.\n"
        "Skipped protein bar.")


def test_a_held_estimate_is_still_shown_when_the_model_fails():
    done = [("estimate_meal", {"pending": True, "items": [{"name": "salmon"}, {"name": "potatoes"}],
                               "total": {"calories": 451, "protein_g": 32}})]
    assert assistant._done_so_far(done) == "Salmon, potatoes — 451 kcal, 32g protein. Good to log?"


def test_nothing_done_means_no_fallback():
    assert assistant._done_so_far([]) is None
