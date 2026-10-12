"""Live challenge moments texted by the assistant (hos-messaging-service#3).

Fresh or not at all, not at night, claim before send, two per run.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services import challenge_moments as cm

NOW = datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc)


def _row(rid, hours_ago=0.1, kind="challenge_teammate_goal", title="maya hit today's goal in Steps",
         body="2 of 4 done today."):
    return {"id": rid, "notification_type": kind, "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
            "extra_data": {"title": title, "body": body}}


class FakeDB:
    """Just enough of the supabase client: the pending read, the conditional
    claim, and the membership RPC."""

    def __init__(self, rows, member=True, stolen=()):
        self.rows = {r["id"]: dict(r, processed=False) for r in rows}
        self.member = member
        self.stolen = set(stolen)  # ids another instance claims first
        self._q = None

    # --- query builder -------------------------------------------------
    def table(self, _name):
        self._q = {"op": "select", "filters": {}}
        return self

    def select(self, *_a):
        return self

    def update(self, values):
        self._q["op"] = "update"
        self._q["values"] = values
        return self

    def eq(self, col, val):
        self._q["filters"][col] = val
        return self

    def in_(self, *_a):
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a):
        return self

    def rpc(self, _fn, _args):
        self._q = {"op": "rpc"}
        return self

    def execute(self):
        q = self._q
        if q["op"] == "rpc":
            return type("R", (), {"data": self.member})()
        if q["op"] == "select":
            data = [r for r in sorted(self.rows.values(), key=lambda r: r["created_at"]) if not r["processed"]]
            return type("R", (), {"data": data})()
        rid = q["filters"]["id"]
        if rid in self.stolen:
            self.rows[rid]["processed"] = True
            self.stolen.discard(rid)
            return type("R", (), {"data": []})()
        row = self.rows[rid]
        if row["processed"]:
            return type("R", (), {"data": []})()
        row["processed"] = True
        return type("R", (), {"data": [row]})()


def _sender():
    sent = []

    async def send(number, content):
        sent.append((number, content["text"]))
        return True

    return sent, send


ACT = [{"user_id": "u1", "phone_number": "+15550001"}]
DAY = lambda _u: datetime(2026, 10, 13, 11, 0)     # 11:00 local
NIGHT = lambda _u: datetime(2026, 10, 13, 23, 30)  # 23:30 local


@pytest.mark.asyncio
async def test_a_fresh_moment_is_texted_once_as_title_then_body():
    db = FakeDB([_row("a")])
    sent, send = _sender()
    n = await cm.run(ACT, db, send, DAY, now=NOW)
    assert n == 1
    assert sent == [("+15550001", "maya hit today's goal in Steps\n2 of 4 done today.")]
    assert db.rows["a"]["processed"]
    # The next tick has nothing left.
    assert await cm.run(ACT, db, send, DAY, now=NOW) == 0


@pytest.mark.asyncio
async def test_stale_moments_are_dropped_not_sent():
    db = FakeDB([_row("old", hours_ago=4)])
    sent, send = _sender()
    assert await cm.run(ACT, db, send, DAY, now=NOW) == 0
    assert sent == []
    assert db.rows["old"]["processed"]


@pytest.mark.asyncio
async def test_nothing_goes_out_at_night_and_the_row_waits():
    db = FakeDB([_row("a")])
    sent, send = _sender()
    assert await cm.run(ACT, db, send, NIGHT, now=NOW) == 0
    assert not db.rows["a"]["processed"]
    # Morning, still fresh: it goes.
    assert await cm.run(ACT, db, send, DAY, now=NOW) == 1


@pytest.mark.asyncio
async def test_at_most_two_texts_per_run():
    db = FakeDB([_row("a", 0.3), _row("b", 0.2), _row("c", 0.1)])
    sent, send = _sender()
    assert await cm.run(ACT, db, send, DAY, now=NOW) == 2
    assert not db.rows["c"]["processed"]
    assert await cm.run(ACT, db, send, DAY, now=NOW) == 1


@pytest.mark.asyncio
async def test_a_row_another_instance_claimed_is_not_sent_twice():
    db = FakeDB([_row("a")], stolen={"a"})
    sent, send = _sender()
    assert await cm.run(ACT, db, send, DAY, now=NOW) == 0
    assert sent == []


@pytest.mark.asyncio
async def test_non_members_are_left_for_the_push():
    db = FakeDB([_row("a")], member=False)
    sent, send = _sender()
    assert await cm.run(ACT, db, send, DAY, now=NOW) == 0
    assert not db.rows["a"]["processed"]


def test_format_handles_missing_parts():
    assert cm.format_moment({"extra_data": {"title": "Goal reached in Steps"}}) == "Goal reached in Steps"
    assert cm.format_moment({"extra_data": {}, "reference_preview": "2 of 4 done today."}) == "2 of 4 done today."
    assert cm.format_moment({"extra_data": {}}) is None


def test_staleness_edges():
    assert not cm.is_stale((NOW - timedelta(hours=2, minutes=59)).isoformat(), NOW)
    assert cm.is_stale((NOW - timedelta(hours=3, minutes=1)).isoformat(), NOW)
    assert not cm.is_stale(None, NOW)
    assert not cm.is_stale("garbage", NOW)
