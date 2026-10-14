"""Workouts and challenges, by text.

A workout the member logs (log_workout) is sent by the database to every
running challenge it fits (cc_w1): it counts at once when nobody else is in the
challenge, otherwise a teammate has to approve it. This module says where a
logged workout went, and lets a teammate approve or decline what is waiting on
them: "approve Sammy's run".
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog

from app.services import contacts

logger = structlog.get_logger()

WHY = {
    "not_this_kind": "it isn't the kind of workout that challenge counts ({kind})",
    "too_short": "it needs at least {min} minutes",
    "no_minutes": "it needs the minutes",
    "too_old": "only the last week can be added",
    "outside_dates": "that day isn't in the challenge",
}


def in_workout_challenge(user_id: str, db: Any) -> bool:
    try:
        return db.rpc("fn_in_workout_challenge_as", {"p_user": user_id}).execute().data is True
    except Exception as exc:  # noqa: BLE001 - unsure: log it rather than block the member
        logger.info("workout_reviews.in_challenge_failed", error=str(exc)[:140])
        return False


def routes(user_id: str, workout_id: Optional[str], db: Any) -> Optional[Dict[str, Any]]:
    """{counts: [...], waiting_for_approval: [...], not_counted: [{challenge, why}]}
    for one logged workout, or None when it is in no workout challenge."""
    if not workout_id:
        return None
    try:
        rows = db.rpc("fn_workout_challenge_routes_as",
                      {"p_user": user_id, "p_workout": workout_id}).execute().data or []
    except Exception as exc:  # noqa: BLE001
        logger.info("workout_reviews.routes_failed", error=str(exc)[:140])
        return None
    return shape(rows)


def sun_routes(user_id: str, session_id: Optional[str], db: Any) -> Optional[Dict[str, Any]]:
    """The same, for sun logged after the fact (cc_s1) in Sunlight challenges."""
    if not session_id:
        return None
    try:
        rows = db.rpc("fn_sun_challenge_routes_as",
                      {"p_user": user_id, "p_session": session_id}).execute().data or []
    except Exception as exc:  # noqa: BLE001
        logger.info("workout_reviews.sun_routes_failed", error=str(exc)[:140])
        return None
    return shape(rows)


def shape(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    out: Dict[str, Any] = {"counts": [], "waiting_for_approval": [], "not_counted": []}
    for r in rows:
        title, status = r.get("title"), r.get("status")
        if status == "counts":
            out["counts"].append(title)
        elif status == "pending":
            out["waiting_for_approval"].append(title)
        elif status == "declined":
            out["not_counted"].append({"challenge": title, "why": "a teammate declined it"})
        else:
            why = WHY.get(r.get("reason") or "", "it doesn't fit that challenge")
            out["not_counted"].append({"challenge": title, "why": why.format(
                kind=r.get("kind") or "a different kind", min=r.get("min_session") or 15)})
    if out["waiting_for_approval"]:
        out["note"] = "A teammate in each of those challenges has been asked to approve it."
    return out


def _pending(user_id: str, db: Any) -> List[Dict[str, Any]]:
    return db.rpc("fn_pending_reviews_as", {"p_user": user_id}).execute().data or []


def _view(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"who": r.get("author_name"), "workout": r.get("sport"), "minutes": r.get("minutes"),
            "day": r.get("day"), "challenge": r.get("challenge_title"),
            "from": "typed in" if r.get("source") == "manual_entry" else "their watch"}


def _authors(user_id: str, db: Any, rows: List[Dict[str, Any]], who: str) -> set:
    """The author ids "who" names: the member's own names and relationships for
    people ("my wife", "Sammy"), else the name on the entry."""
    ids = {str(r.get("author_id")) for r in rows}
    known = [p for p in contacts.people(contacts.challenges(user_id, db)) if p["user_id"] in ids]
    hit = {p["user_id"] for p in contacts.resolve(known, who)}
    if hit:
        return hit
    q = who.strip().lower().lstrip("@")
    q = q[3:] if q.startswith("my ") else q
    return {str(r.get("author_id")) for r in rows
            if (r.get("author_name") or "").lower().startswith(q)} if q else set()


def review(user_id: str, db: Any, action: str, who: Optional[str] = None,
           challenge: Optional[str] = None, workout: Optional[str] = None) -> Dict[str, Any]:
    """action: list | approve | decline."""
    try:
        rows = _pending(user_id, db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("workout_reviews.pending_failed", error=str(exc)[:140])
        return {"error": "couldn't load what's waiting right now"}

    if action == "list":
        return {"waiting": [_view(r) for r in rows][:10], "count": len(rows)}
    if action not in ("approve", "decline"):
        return {"error": "action is list, approve or decline"}

    if who:
        mine = _authors(user_id, db, rows, who)
        picked = [r for r in rows if str(r.get("author_id")) in mine]
    else:
        # A bare "approve" in reply to the approval text: fine when one workout is waiting.
        picked = rows
    if challenge:
        c = challenge.strip().lower()
        picked = [r for r in picked if c in (r.get("challenge_title") or "").lower()] or picked
    if workout:
        w = workout.strip().lower()
        picked = [r for r in picked if w in (r.get("sport") or "").lower()] or picked
    if not picked:
        return {"error": f"nothing from {who} is waiting on you" if who else "nothing is waiting on you",
                "waiting": [_view(r) for r in rows][:10]}
    # One workout can wait in several challenges ("approve Sammy's run" means
    # all of them); two different workouts need the member to say which.
    if len({r.get("workout_event_id") for r in picked}) > 1:
        return {"error": "more than one is waiting: ask which", "waiting": [_view(r) for r in picked]}

    done, failed = [], []
    for r in picked:
        try:
            db.rpc("fn_review_manual_entry_as", {
                "p_user": user_id, "p_entry": r["workout_event_id"], "p_goal": r["challenge_id"],
                "p_approve": action == "approve"}).execute()
            done.append(r.get("challenge_title"))
        except Exception as exc:  # noqa: BLE001 - e.g. someone else decided it first
            logger.info("workout_reviews.review_failed", error=str(exc)[:140])
            failed.append(r.get("challenge_title"))
    out: Dict[str, Any] = {"status": "approved" if action == "approve" else "declined",
                           "who": picked[0].get("author_name"), "workout": picked[0].get("sport"),
                           "minutes": picked[0].get("minutes"), "challenges": done}
    if failed:
        out["already_decided_or_failed"] = failed
    if not done:
        out["status"] = "not_changed"
    return out
