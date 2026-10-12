"""draft_nudges: one nudge, one last call, never at night, never logs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.services import draft_nudges
from tests.fake_drafts import FakeDrafts

NOW = datetime(2026, 10, 12, 18, 0, tzinfo=timezone.utc)
ACT = [{"user_id": "u-1", "phone_number": "+15550001"}]


def _meal(title, kcal=420):
    return {"type": "breakfast", "title": title, "items": [], "totals": {"calories": kcal}}


@pytest.fixture
def world(monkeypatch):
    fake = FakeDrafts()
    monkeypatch.setattr(draft_nudges, "meal_drafts", fake.module())
    monkeypatch.setattr(draft_nudges, "_recently_active", lambda uid, db, now: False)
    sent = []

    async def send(number, content):
        sent.append(content["text"])
        return True
    return fake, sent, send


def _add(fake, title, minutes_before_now, day="2026-10-12", **cols):
    row = fake.add("u-1", None, _meal(title), day)
    row["created_at"] = (NOW - timedelta(minutes=minutes_before_now)).isoformat()
    row.update(cols)
    return row


def _at(hour, minute=0):
    return lambda uid: datetime(2026, 10, 12, hour, minute)


async def test_one_nudge_after_45_minutes_then_never_again(world):
    fake, sent, send = world
    _add(fake, "eggs and toast", 50)
    assert await draft_nudges.run(ACT, MagicMock(), send, _at(14), now=NOW) == 1
    assert sent == ["Still not logged from earlier: eggs and toast (420 kcal). Want me to log it?"]
    assert await draft_nudges.run(ACT, MagicMock(), send, _at(14), now=NOW) == 0


async def test_too_soon_to_nudge(world):
    fake, sent, send = world
    _add(fake, "eggs and toast", 20)
    assert await draft_nudges.run(ACT, MagicMock(), send, _at(14), now=NOW) == 0


async def test_an_inline_reminder_holds_the_nudge_back(world):
    fake, sent, send = world
    _add(fake, "eggs and toast", 60, reminded_at=(NOW - timedelta(minutes=10)).isoformat())
    assert await draft_nudges.run(ACT, MagicMock(), send, _at(14), now=NOW) == 0


async def test_two_drafts_are_one_text(world):
    fake, sent, send = world
    _add(fake, "eggs and toast", 120)
    _add(fake, "chicken wrap", 60)
    await draft_nudges.run(ACT, MagicMock(), send, _at(14), now=NOW)
    assert len(sent) == 1 and sent[0].startswith("2 meals from earlier")


async def test_last_call_is_one_text_for_everything_open(world):
    fake, sent, send = world
    _add(fake, "eggs and toast", 600, nudged_at="x")
    _add(fake, "chicken wrap", 300)
    await draft_nudges.run(ACT, MagicMock(), send, _at(21, 40), now=NOW)
    assert len(sent) == 1 and "Before the day closes, 2 meals" in sent[0]
    await draft_nudges.run(ACT, MagicMock(), send, _at(22, 0), now=NOW)
    assert len(sent) == 1


async def test_nothing_at_night(world):
    fake, sent, send = world
    _add(fake, "eggs and toast", 120)
    assert await draft_nudges.run(ACT, MagicMock(), send, _at(23, 30), now=NOW) == 0
    assert await draft_nudges.run(ACT, MagicMock(), send, _at(5, 0), now=NOW) == 0


async def test_yesterdays_draft_expires_and_is_never_logged(world):
    fake, sent, send = world
    row = _add(fake, "late pizza", 900, day="2026-10-11")
    await draft_nudges.run(ACT, MagicMock(), send, _at(8), now=NOW)
    assert row["status"] == "expired" and sent == []


async def test_not_while_they_are_mid_conversation(world, monkeypatch):
    fake, sent, send = world
    _add(fake, "eggs and toast", 120)
    monkeypatch.setattr(draft_nudges, "_recently_active", lambda uid, db, now: True)
    assert await draft_nudges.run(ACT, MagicMock(), send, _at(14), now=NOW) == 0


async def test_a_failed_send_is_not_counted(world):
    fake, sent, _ = world
    _add(fake, "eggs and toast", 120)

    async def down(number, content):
        return False
    assert await draft_nudges.run(ACT, MagicMock(), down, _at(14), now=NOW) == 0
