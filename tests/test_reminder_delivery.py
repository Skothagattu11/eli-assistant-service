"""Proactive reminders actually leaving the building, via Sendblue.

The bug these guard against: every send in `_run_reminders` was wrapped in
`if sunshine:` — and `sunshine = get_sinch_client() if settings.SINCH_APP_ID
else None`, with SINCH_APP_ID unset in production — while `save_session` and
`update_last_reminder_sent` ran unconditionally. So the scheduler recorded
morning briefs, evening check-ins and task reminders it had never sent.

Bookkeeping must now be unreachable unless a send succeeded.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.crud.activations import get_active_activations
from app.services.reminder_scheduler import (
    _WAKING_END,
    _WAKING_START,
    _already_sent,
    _send_text,
)


class TestSendReportsTruthfully:
    @pytest.mark.asyncio
    async def test_a_successful_send_returns_true(self):
        client = MagicMock()
        client.send_message = AsyncMock(return_value={"status": "QUEUED"})
        with patch("app.services.reminder_scheduler.get_sendblue_client",
                   return_value=client):
            assert await _send_text("+15550100", {"text": "morning"}) is True
        # Plain text, not the Sunshine rich dict — Sendblue has no actions.
        assert client.send_message.await_args.args == ("+15550100", "morning")

    @pytest.mark.asyncio
    async def test_an_empty_response_is_a_failure(self):
        """send_message returns {} when Sendblue rejects the number or the
        payload. That is not a send, and must not be recorded as one."""
        client = MagicMock()
        client.send_message = AsyncMock(return_value={})
        with patch("app.services.reminder_scheduler.get_sendblue_client",
                   return_value=client):
            assert await _send_text("+15550100", {"text": "morning"}) is False

    @pytest.mark.asyncio
    async def test_an_exception_is_a_failure_not_a_crash(self):
        """One member's bad number must not abort the loop for everyone else."""
        client = MagicMock()
        client.send_message = AsyncMock(side_effect=Exception("502"))
        with patch("app.services.reminder_scheduler.get_sendblue_client",
                   return_value=client):
            assert await _send_text("+15550100", {"text": "morning"}) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("content", [None, {}, {"text": ""}, {"actions": []}])
    async def test_contentless_messages_are_never_sent(self, content):
        client = MagicMock()
        client.send_message = AsyncMock(return_value={"status": "QUEUED"})
        with patch("app.services.reminder_scheduler.get_sendblue_client",
                   return_value=client):
            assert await _send_text("+15550100", content) is False
        client.send_message.assert_not_awaited()


class TestIdempotency:
    """The 5-minute loop can overlap itself across Cloud Run revisions —
    max_instances=1 holds within one instance, not between two."""

    def test_the_same_message_today_is_not_sent_twice(self):
        session = {"last_context": {"type": "morning_brief", "date": "2026-10-02"}}
        assert _already_sent(session, "morning_brief", "2026-10-02")

    def test_a_new_day_sends_again(self):
        session = {"last_context": {"type": "morning_brief", "date": "2026-10-01"}}
        assert not _already_sent(session, "morning_brief", "2026-10-02")

    def test_a_different_message_the_same_day_still_sends(self):
        session = {"last_context": {"type": "morning_brief", "date": "2026-10-02"}}
        assert not _already_sent(session, "evening_checkin", "2026-10-02")

    @pytest.mark.parametrize("session", [None, {}, {"last_context": None}])
    def test_no_session_means_nothing_sent_yet(self, session):
        assert not _already_sent(session, "morning_brief", "2026-10-02")


class TestWakingWindow:
    def test_the_window_matches_the_push_side(self):
        """06:00-23:00 local, the same hours notification_policy enforces, so a
        member cannot be woken by one channel after being protected on the
        other."""
        assert (_WAKING_START, _WAKING_END) == (6, 23)


class TestOnlySendblueIsAddressable:
    """Sendblue is the only outbound channel, and it addresses by number."""

    def _db(self, rows):
        db = MagicMock()
        (db.table.return_value.select.return_value.eq.return_value
         .eq.return_value.execute.return_value) = MagicMock(data=rows)
        return db

    def test_the_query_filters_active_and_sendblue(self):
        db = self._db([])
        get_active_activations(db)
        sel = db.table.return_value.select
        assert sel.call_args.args[0].count("phone_number") == 1, \
            "phone_number must be selected — it is how Sendblue addresses a send"
        first = sel.return_value.eq
        assert first.call_args.args == ("active", True)
        assert first.return_value.eq.call_args.args == ("channel", "sendblue")

    def test_a_row_without_a_number_is_dropped(self):
        """It could not be addressed, and passing it on would only produce a
        rejected send the loop then has to interpret."""
        db = self._db([
            {"user_id": "u1", "phone_number": "+15550100", "channel": "sendblue"},
            {"user_id": "u2", "phone_number": None, "channel": "sendblue"},
        ])
        out = get_active_activations(db)
        assert [r["user_id"] for r in out] == ["u1"]


class TestEveryReminderIsDeliveredExactlyOnce:
    """The partition between batched and standalone must be total.

    `reminders_for_window` only claims a reminder within
    BATCHED_WITHIN_MINUTES of a digest, and `send_separately` takes the rest.
    If the two disagree, a reminder is either sent twice or — the failure that
    actually happened — classified as standalone, excluded from every digest,
    and then sent by nobody.
    """

    WINDOWS = {"morning": 7 * 60, "afternoon": 12 * 60 + 45, "evening": 21 * 60 + 30}

    REMINDERS = [
        {"what": "Vit D", "at": "06:45"},    # 15m before morning
        {"what": "Zinc", "at": "21:00"},     # 30m before evening
        {"what": "Stretch", "at": "10:00"},  # 165m from the nearest
        {"what": "Airport", "at": "14:20"},  # far from everything
        {"what": "Creatine", "at": "06:45"}, # same minute as Vit D
    ]

    def _batched(self):
        from app.services.digest import reminders_for_window

        out = []
        for minute in self.WINDOWS.values():
            out += [r["what"] for r in
                    reminders_for_window(self.REMINDERS, minute, self.WINDOWS)]
        return out

    def test_nothing_is_delivered_twice(self):
        assert len(self._batched()) == len(set(self._batched()))

    def test_nothing_is_dropped(self):
        from app.services.digest import send_separately

        covered = set(self._batched()) | {
            r["what"] for r in send_separately(self.REMINDERS, self.WINDOWS)
        }
        assert covered == {r["what"] for r in self.REMINDERS}

    def test_batched_and_standalone_never_overlap(self):
        from app.services.digest import send_separately

        alone = {r["what"] for r in send_separately(self.REMINDERS, self.WINDOWS)}
        assert alone.isdisjoint(set(self._batched()))

    def test_two_at_the_same_time_share_one_line(self):
        """Six supplements at 07:30 used to be six lines. The whole premise is
        that a seventh costs words, not a line."""
        from app.services.digest import _reminder_lines

        lines = _reminder_lines([{"what": "Vit D", "at": "07:30"},
                                 {"what": "Creatine", "at": "07:30"},
                                 {"what": "Zinc", "at": "21:00"}])
        assert len(lines) == 2
        assert any("Vit D and Creatine (07:30)" in ln for ln in lines)


class TestPushFirstHandover:
    """Push owns a reminder until two pushes go unanswered (2026-10-29); only
    then is it texted. _due_reminders lists every reminder with its stage."""

    def test_stage_travels_with_each_reminder(self):
        from unittest.mock import MagicMock

        from app.services.reminder_scheduler import _due_reminders

        rows = [{"id": "a", "task_name": "Vitamin D", "remind_at_time": "12:45",
                 "current_task_id": "CPT_1", "apply_to_recurring": True,
                 "fires_today": 2, "updated_at": None, "stage": "imessage"},
                {"id": "b", "task_name": "Stretch", "remind_at_time": "15:00",
                 "current_task_id": "custom_stretch", "apply_to_recurring": False,
                 "fires_today": 0, "updated_at": None, "stage": None}]
        db = MagicMock()
        q = db.table.return_value.select.return_value.eq.return_value.eq.return_value
        q.execute.return_value = MagicMock(data=rows)
        got = {r["id"]: r["stage"] for r in _due_reminders("u1", db)}
        assert got == {"a": "imessage", "b": None}
