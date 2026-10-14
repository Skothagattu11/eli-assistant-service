"""Logged workouts in challenges, by text (hos-energy-app cc_w1)."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from app.services import assistant_tools as tools
from app.services import challenge_moments as cm
from app.services import workout_reviews as wr

AL, SAM = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"


class _Res:
    def __init__(self, data):
        self.data = data


class DB:
    """rpc(name, params).execute().data, answered per function."""
    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def rpc(self, name, params):
        self.calls.append((name, params))
        ans = self.answers.get(name)
        q = MagicMock()
        if isinstance(ans, Exception):
            q.execute.side_effect = ans
        else:
            q.execute.return_value = _Res(ans(params) if callable(ans) else ans)
        return q

    def reviewed(self):
        return [(p["p_entry"], p["p_goal"], p["p_approve"]) for n, p in self.calls if n == "fn_review_manual_entry_as"]


def _row(wid, goal, title, sport="run", minutes=45, author=AL, name="Al"):
    return {"workout_event_id": wid, "challenge_id": goal, "challenge_title": title, "author_id": author,
            "author_name": name, "sport": sport, "minutes": minutes, "day": "2026-10-14",
            "source": "manual_entry", "created_at": "2026-10-14T13:00:00Z"}


def test_routes_say_where_it_counts_waits_and_why_not():
    db = DB(fn_workout_challenge_routes_as=[
        {"title": "Run Club", "status": "pending"},
        {"title": "Solo Miles", "status": "counts"},
        {"title": "Yoga Month", "status": "skipped", "reason": "not_this_kind", "kind": "Yoga"},
        {"title": "Strength", "status": "skipped", "reason": "too_short", "min_session": 20},
    ])
    out = wr.routes(AL, "w1", db)
    assert out["counts"] == ["Solo Miles"] and out["waiting_for_approval"] == ["Run Club"]
    assert {"challenge": "Yoga Month", "why": "it isn't the kind of workout that challenge counts (Yoga)"} in out["not_counted"]
    assert {"challenge": "Strength", "why": "it needs at least 20 minutes"} in out["not_counted"]
    assert "asked to approve" in out["note"]


def test_no_challenges_or_no_id_says_nothing():
    assert wr.routes(AL, "w1", DB(fn_workout_challenge_routes_as=[])) is None
    assert wr.routes(AL, None, DB()) is None
    assert wr.routes(AL, "w1", DB(fn_workout_challenge_routes_as=RuntimeError("down"))) is None


def test_bare_approve_works_when_one_workout_waits_in_two_challenges():
    db = DB(fn_pending_reviews_as=[_row("w1", "g1", "Run Club"), _row("w1", "g2", "Most Active")],
            fn_review_manual_entry_as={"status": "approved"})
    out = wr.review(SAM, db, "approve")
    assert out["status"] == "approved" and out["challenges"] == ["Run Club", "Most Active"]
    assert db.reviewed() == [("w1", "g1", True), ("w1", "g2", True)]


def test_two_workouts_waiting_means_ask_which():
    db = DB(fn_pending_reviews_as=[_row("w1", "g1", "Run Club"), _row("w2", "g2", "Most Active", sport="spin")],
            fn_challenge_people=[])
    out = wr.review(SAM, db, "approve", who="Al")
    assert "which" in out["error"] and len(out["waiting"]) == 2 and db.reviewed() == []


def test_the_workout_word_picks_one():
    db = DB(fn_pending_reviews_as=[_row("w1", "g1", "Run Club"), _row("w2", "g2", "Most Active", sport="spin class")],
            fn_challenge_people=[], fn_review_manual_entry_as={"status": "declined"})
    out = wr.review(SAM, db, "decline", who="al", workout="spin")
    assert out["status"] == "declined" and db.reviewed() == [("w2", "g2", False)]


def test_who_by_relationship_uses_the_members_own_names():
    people = [{"id": "g1", "title": "Run Club", "people": [
        {"user_id": AL, "username": "alex", "nickname": "Al", "relationship": "husband"}]}]
    db = DB(fn_pending_reviews_as=[_row("w1", "g1", "Run Club", name="Al")], fn_challenge_people=people,
            fn_review_manual_entry_as={"status": "approved"})
    assert wr.review(SAM, db, "approve", who="my husband")["status"] == "approved"


def test_nobody_by_that_name_is_waiting():
    db = DB(fn_pending_reviews_as=[_row("w1", "g1", "Run Club")], fn_challenge_people=[])
    out = wr.review(SAM, db, "approve", who="zoe")
    assert out["error"] == "nothing from zoe is waiting on you" and db.reviewed() == []


def test_someone_else_decided_first():
    db = DB(fn_pending_reviews_as=[_row("w1", "g1", "Run Club")],
            fn_review_manual_entry_as=RuntimeError("Already reviewed"))
    out = wr.review(SAM, db, "approve")
    assert out["status"] == "not_changed" and out["already_decided_or_failed"] == ["Run Club"]


def test_list():
    db = DB(fn_pending_reviews_as=[_row("w1", "g1", "Run Club")])
    out = wr.review(SAM, db, "list")
    assert out["count"] == 1 and out["waiting"][0] == {
        "who": "Al", "workout": "run", "minutes": 45, "day": "2026-10-14",
        "challenge": "Run Club", "from": "typed in"}


def _execute(monkeypatch, db, args, posted):
    from app.core import database
    monkeypatch.setattr(database, "get_supabase", lambda: db)

    async def post(path, body, **_):
        posted.append(body)
        return {"ok": True, "id": "w9", "goal_id": "cardio"}
    monkeypatch.setattr(tools, "_api_post", post)
    monkeypatch.setattr(tools, "_log_day", lambda day, uid=None: "2026-10-14")
    return asyncio.run(tools.execute("log_workout", args, AL, can_write=True))


def test_log_workout_asks_for_minutes_first_when_in_a_challenge(monkeypatch):
    posted = []
    out = _execute(monkeypatch, DB(fn_in_workout_challenge_as=True), {"activity": "run"}, posted)
    assert out["logged"] is False and "minutes" in out["ask"] and posted == []


def test_log_workout_without_a_challenge_logs_as_before(monkeypatch):
    posted = []
    out = _execute(monkeypatch, DB(fn_in_workout_challenge_as=False, fn_workout_challenge_routes_as=[]),
                   {"activity": "yoga"}, posted)
    assert out["logged"] == "workout" and out["challenges"] is None and len(posted) == 1


def test_log_workout_reports_its_challenges(monkeypatch):
    posted = []
    db = DB(fn_in_workout_challenge_as=True,
            fn_workout_challenge_routes_as=[{"title": "Run Club", "status": "pending"}])
    out = _execute(monkeypatch, db, {"activity": "run", "duration_minutes": 45}, posted)
    assert out["challenges"]["waiting_for_approval"] == ["Run Club"]
    assert ("fn_workout_challenge_routes_as", {"p_user": AL, "p_workout": "w9"}) in db.calls


def test_review_is_a_write_tool():
    assert "review_workouts" in tools._WRITE_TOOLS
    assert "review_workouts" not in [d.name for d in tools.tools_for(False)[0].function_declarations]


def test_the_approval_text_asks_for_a_reply_and_keeps_two_days():
    row = {"notification_type": "challenge_approval_needed",
           "extra_data": {"title": "alex needs approval", "body": "run · 45 min in Run Club. Tap to review."}}
    assert cm.format_moment(row) == ('alex needs approval\nrun · 45 min in Run Club.\n'
                                     'Reply "approve" and I\'ll count it, or "decline".')
    now = datetime(2026, 10, 14, 18, tzinfo=timezone.utc)
    ten_hours = (now - timedelta(hours=10)).isoformat()
    assert not cm.is_stale(ten_hours, now, "challenge_approval_needed")
    assert cm.is_stale(ten_hours, now, "challenge_teammate_goal")
    assert "challenge_approval_needed" in cm.TYPES
