"""
Eli's reminder tools: weekly days, cancel that sticks, and "X done".

From a live thread (2026-11-02): "every friday 2 pm to submit time approvals"
was set as every day before Eli asked, and Eli then said weekly was
impossible and left the daily one running. In the same week "vitamind done"
got "I can't log Vitamind as done directly" while a Vitamind reminder was
nagging until done.
"""
from unittest.mock import AsyncMock, patch

import pytest

from app.services import assistant_tools as t

UID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def _no_resting(monkeypatch):
    # Nothing resting unless a test says so; never reach a real database.
    monkeypatch.setattr(t, "_resting_reminders", lambda _uid: [])


# ── days ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, want", [
    (None, None),
    ([], None),
    (["fri"], [5]),
    (["Friday"], [5]),
    (["mon", "tue", "wed", "thu", "fri"], [1, 2, 3, 4, 5]),
    ("mon, thu", [1, 4]),
    (["mon", "tue", "wed", "thu", "fri", "sat", "sun"], None),  # that is daily
])
def test_parse_days(raw, want):
    assert t._parse_days(raw) == (want, [])


def test_parse_days_reports_unknown_words():
    assert t._parse_days(["fri", "payday"]) == (None, ["payday"])


@pytest.mark.parametrize("recurring, days, words", [
    (False, None, "once"),
    (True, None, "every day"),
    (True, [5], "every Fri"),
    (True, [1, 4], "every Mon, Thu"),
    (True, [1, 2, 3, 4, 5], "every weekday"),
    (True, [6, 7], "every weekend"),
])
def test_repeats_words(recurring, days, words):
    assert t._repeats_words(recurring, days) == words


# ── matching their words to what is set ─────────────────────────────────


ROWS = [
    {"task_name": "Vitamind", "current_task_id": "CPT_abc"},
    {"task_name": "Zinc supplement", "current_task_id": "custom_zinc_supplement"},
]


@pytest.mark.parametrize("said, name", [
    ("vitamind", "Vitamind"),
    # Spaces and case are ignored, so "Vitamin D" finds the stored "Vitamind".
    ("Vitamin D", "Vitamind"),
    ("zinc", "Zinc supplement"),
    ("ZINC SUPPLEMENT", "Zinc supplement"),
])
def test_match_reminder(said, name):
    assert t._match_reminder(ROWS, said)["task_name"] == name


def test_match_reminder_nothing():
    assert t._match_reminder(ROWS, "laundry") is None


# ── create_reminder ─────────────────────────────────────────────────────


async def test_every_friday_sends_repeat_days():
    post = AsyncMock(return_value={"status": "set", "repeat_days": [5]})
    with patch.object(t, "_api_post", post):
        out = await t.execute("create_reminder",
                              {"what": "submit time approvals", "at_time": "14:00",
                               "days": ["fri"]}, UID, can_write=True)
    body = post.call_args.args[1]
    assert body["repeat_days"] == [5]
    assert body["apply_to_recurring"] is True
    assert out["repeats"] == "every Fri"


async def test_old_api_dropping_days_is_undone_not_left_daily():
    post = AsyncMock(return_value={"status": "set"})  # no repeat_days echoed
    delete = AsyncMock(return_value={"status": "cancelled"})
    with patch.object(t, "_api_post", post), patch.object(t, "_api_delete", delete):
        out = await t.execute("create_reminder",
                              {"what": "submit time approvals", "at_time": "14:00",
                               "days": ["fri"]}, UID, can_write=True)
    assert "error" in out
    params = delete.call_args.args[1]
    assert params["stop_repeating"] == "true"
    assert params["task_id"] == "custom_submit_time_approvals"


async def test_daily_reminder_unchanged():
    post = AsyncMock(return_value={"status": "set"})
    with patch.object(t, "_api_post", post):
        out = await t.execute("create_reminder",
                              {"what": "Zinc", "at_time": "08:00", "repeat": True},
                              UID, can_write=True)
    assert "repeat_days" not in post.call_args.args[1]
    assert out["repeats"] == "every day"


async def test_bad_day_word_sets_nothing():
    post = AsyncMock()
    with patch.object(t, "_api_post", post):
        out = await t.execute("create_reminder",
                              {"what": "x", "at_time": "08:00", "days": ["payday"]},
                              UID, can_write=True)
    assert "error" in out
    post.assert_not_called()


# ── cancel sticks ───────────────────────────────────────────────────────


async def test_cancel_stops_repeating():
    get = AsyncMock(return_value={"reminders": ROWS})
    delete = AsyncMock(return_value={"status": "cancelled"})
    with patch.object(t, "_api_get", get), patch.object(t, "_api_delete", delete):
        out = await t.execute("cancel_reminder", {"what": "zinc"}, UID, can_write=True)
    assert out == {"cancelled": "Zinc supplement"}
    assert delete.call_args.args[1]["stop_repeating"] == "true"


# ── mark_reminder_done ──────────────────────────────────────────────────


async def test_done_on_a_protocol_task_ticks_it_and_stops_today():
    get = AsyncMock(return_value={"reminders": ROWS})
    post = AsyncMock(return_value={"status": "ok"})
    with patch.object(t, "_api_get", get), patch.object(t, "_api_post", post), \
         patch("app.core.database.get_user_local_date", return_value=("2026-11-02", "America/New_York")):
        out = await t.execute("mark_reminder_done", {"what": "vitamind"}, UID, can_write=True)
    paths = [c.args[0] for c in post.call_args_list]
    assert paths == [f"/api/v1/checkins/{UID}/2026-11-02/task", "/api/v2/tasks/reminder/action"]
    assert post.call_args_list[0].args[1] == {"task_id": "CPT_abc", "task_name": "Vitamind",
                                              "completed": True}
    assert post.call_args_list[1].args[1]["action"] == "done"
    assert out["done"] == "Vitamind" and out.get("ticked_on_their_day")


async def test_done_on_a_custom_reminder_only_stops_it():
    get = AsyncMock(return_value={"reminders": ROWS})
    post = AsyncMock(return_value={"status": "done"})
    with patch.object(t, "_api_get", get), patch.object(t, "_api_post", post):
        out = await t.execute("mark_reminder_done", {"what": "zinc"}, UID, can_write=True)
    assert [c.args[0] for c in post.call_args_list] == ["/api/v2/tasks/reminder/action"]
    assert out["done"] == "Zinc supplement"


async def test_done_with_nothing_matching_lists_what_is_set():
    get = AsyncMock(return_value={"reminders": ROWS})
    with patch.object(t, "_api_get", get):
        out = await t.execute("mark_reminder_done", {"what": "laundry"}, UID, can_write=True)
    assert out["currently_set"] == ["Vitamind", "Zinc supplement"]


async def test_done_is_a_write_tool():
    out = await t.execute("mark_reminder_done", {"what": "zinc"}, UID, can_write=False)
    assert "error" in out


# ── done for today is still set ─────────────────────────────────────────
#
# Live thread 2026-11-03: "done" to the submit time approvals reminder, then
# "can you update this reminder to only friday 3 pm?" a minute later. The
# reminder was resting until the rearm pass and Eli said nothing was set.

RESTING = {"task_name": "submit time approvals",
           "current_task_id": "custom_submit_time_approvals",
           "remind_at_time": "14:00", "apply_to_recurring": True,
           "repeat_days": None, "next_fire_at": "2026-11-03T18:45:00+00:00"}


async def test_list_shows_a_reminder_done_for_today(monkeypatch):
    monkeypatch.setattr(t, "_resting_reminders", lambda _uid: [RESTING])
    get = AsyncMock(return_value={"reminders": []})
    with patch.object(t, "_api_get", get):
        out = await t.execute("list_reminders", {}, UID, can_write=True)
    assert out["reminders"] == [{"what": "submit time approvals", "at": "14:00",
                                 "repeats": "every day",
                                 "next": "done for today - back on its next day"}]


async def test_armed_copy_wins_over_resting_one(monkeypatch):
    monkeypatch.setattr(t, "_resting_reminders", lambda _uid: [RESTING])
    armed = dict(RESTING, next_fire_at="2026-11-04T18:45:00+00:00")
    with patch.object(t, "_api_get", AsyncMock(return_value={"reminders": [armed]})):
        out = await t._reminder_rows(UID)
    assert len(out["reminders"]) == 1 and not out["reminders"][0].get("resting")


async def test_cancel_reaches_a_resting_reminder(monkeypatch):
    monkeypatch.setattr(t, "_resting_reminders", lambda _uid: [RESTING])
    delete = AsyncMock(return_value={"status": "cancelled"})
    with patch.object(t, "_api_get", AsyncMock(return_value={"reminders": []})),          patch.object(t, "_api_delete", delete):
        out = await t.execute("cancel_reminder", {"what": "submit time approvals"},
                              UID, can_write=True)
    assert out == {"cancelled": "submit time approvals"}
    assert delete.call_args.args[1]["task_id"] == "custom_submit_time_approvals"


async def test_done_twice_does_not_call_the_api(monkeypatch):
    monkeypatch.setattr(t, "_resting_reminders", lambda _uid: [RESTING])
    post = AsyncMock()
    with patch.object(t, "_api_get", AsyncMock(return_value={"reminders": []})),          patch.object(t, "_api_post", post):
        out = await t.execute("mark_reminder_done", {"what": "submit time approvals"},
                              UID, can_write=True)
    assert out["already"] is True
    post.assert_not_called()


def test_resting_skips_plan_backed_rows(monkeypatch):
    rows = [RESTING, {"task_name": "D3 and K2", "current_task_id": "CPT_5"}]

    class Q:
        def __getattr__(self, _n):
            return lambda *a, **k: self

        def execute(self):
            return type("R", (), {"data": rows})()

    monkeypatch.undo()
    monkeypatch.setattr("app.core.database.get_supabase", lambda: Q())
    assert [r["task_name"] for r in t._resting_reminders(UID)] == ["submit time approvals"]
