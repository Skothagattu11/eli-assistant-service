"""An in-memory `app.crud.meal_drafts`, for tests that exercise the draft flow.

Implements the storage half (open_drafts, add, revise, close, mark) against a
list and reuses the real pure helpers (ref, resolve, summary), so a test that
passes here is testing the same matching rules production uses.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.crud import meal_drafts as real


class FakeDrafts:
    def __init__(self):
        self.rows: list[dict] = []
        self.events: list[tuple] = []

    def _now(self):
        return datetime.now(timezone.utc).isoformat()

    def open_drafts(self, user_id, db=None):
        return [r for r in self.rows if r["user_id"] == user_id and r["status"] == "open"]

    def add(self, user_id, db, meal, log_date, replace_id=None, source="text", age_minutes=0):
        created = (datetime.now(timezone.utc) - timedelta(minutes=age_minutes)).isoformat()
        row = {"id": uuid.uuid4().hex, "user_id": user_id, "log_date": log_date,
               "meal_type": meal.get("type"), "meal": meal, "replace_id": replace_id,
               "source": source, "status": "open", "nudged_at": None,
               "last_call_at": None, "reminded_at": None,
               "created_at": created, "updated_at": created}
        self.rows.append(row)
        self.events.append(("created", row["id"]))
        return row

    def revise(self, user_id, db, row, meal, log_date, replace_id=None):
        row.update(meal=meal, meal_type=meal.get("type"), log_date=log_date,
                   updated_at=self._now())
        if replace_id is not None:
            row["replace_id"] = replace_id
        self.events.append(("revised", row["id"]))
        return row

    def close(self, user_id, db, row, status, **extra):
        live = next((r for r in self.rows if r["id"] == row["id"]), None)
        if not live or live["status"] != "open":
            return False
        live["status"] = status
        self.events.append((status, row["id"]))
        return True

    def recent_logged(self, user_id, db=None, limit=40):
        logged = [r for r in self.rows if r["user_id"] == user_id and r["status"] == "logged"]
        return list(reversed(logged))[:limit]

    def mark(self, db, row, column):
        live = next((r for r in self.rows if r["id"] == row["id"]), None)
        if not live or live["status"] != "open" or live.get(column):
            return False
        live[column] = self._now()
        return True

    def event(self, kind, user_id, row=None, **extra):
        self.events.append((kind, (row or {}).get("id")))

    def module(self):
        return SimpleNamespace(
            open_drafts=self.open_drafts, add=self.add, revise=self.revise,
            close=self.close, mark=self.mark, event=self.event,
            recent_logged=self.recent_logged,
            ref=real.ref, resolve=real.resolve, summary=real.summary,
            last_touched=real.last_touched,
            MAX_OPEN=real.MAX_OPEN,
        )
