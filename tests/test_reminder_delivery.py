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
