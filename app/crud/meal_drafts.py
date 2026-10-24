"""
Meals the assistant has shown a member and is waiting on a "yes" for.

WHY A LIST, IN ITS OWN TABLE

The draft used to be one key in the active session's last_context, and members
lost meals they believed were logged:

  * one slot — "eggs and toast", then lunch before saying yes, and the eggs
    were overwritten without a word;
  * the session is archived at the member's midnight, and the draft went with it;
  * the post-workout vitamin D estimate wrote into the same key, so a sun
    estimate wiped a pending meal.

A row per draft (`meal_drafts`, hos-energy-app 20261014_companion_a1) fixes all
three. Every transition is logged as a `draft.*` event, so the abandon rate is a
query rather than a guess.

REFERRING TO A DRAFT

The model sees each open draft with a short ref — the first 6 hex characters of
its id — and passes that back. `resolve` accepts the ref, the full id, or
nothing (the newest), and only ever matches this member's OPEN drafts, so a ref
from an old transcript cannot touch a logged meal.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

TABLE = "meal_drafts"

#: More than this many open at once is a conversation gone wrong, not a member
#: eating. The oldest is closed as expired rather than letting the list grow.
MAX_OPEN = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _age_seconds(row: Dict[str, Any]) -> Optional[int]:
    try:
        ts = datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return int((datetime.now(timezone.utc) - ts).total_seconds())


def event(kind: str, user_id: str, row: Optional[Dict[str, Any]] = None, **extra: Any) -> None:
    """One structured line per transition: created, revised, logged, discarded,
    expired, nudged, last_call. This is the A0 instrumentation."""
    meal = (row or {}).get("meal") or {}
    logger.info(
        f"draft.{kind}",
        user_id=user_id,
        draft_id=(row or {}).get("id"),
        age_seconds=_age_seconds(row) if row else None,
        kcal=((meal.get("totals") or {}).get("calories")),
        source=(row or {}).get("source"),
        **extra,
    )


def ref(row: Dict[str, Any]) -> str:
    return str(row.get("id") or "")[:6]


def open_drafts(user_id: str, db: Any) -> List[Dict[str, Any]]:
    """This member's open drafts, oldest first."""
    return (
        db.table(TABLE).select("*")
        .eq("user_id", user_id).eq("status", "open")
        .order("created_at")
        .limit(MAX_OPEN + 5)
        .execute()
    ).data or []


def recent_logged(user_id: str, db: Any, limit: int = 40) -> List[Dict[str, Any]]:
    """Drafts this member said yes to, newest first. What "save that" points
    at, and the history a repeat meal is spotted in."""
    return (
        db.table(TABLE).select("*")
        .eq("user_id", user_id).eq("status", "logged")
        .order("closed_at", desc=True)
        .limit(limit)
        .execute()
    ).data or []


def add(user_id: str, db: Any, meal: Dict[str, Any], log_date: str,
        replace_id: Optional[str] = None, source: str = "text") -> Dict[str, Any]:
    row = (
        db.table(TABLE).insert({
            "user_id": user_id,
            "log_date": log_date,
            "meal_type": meal.get("type"),
            "meal": meal,
            "replace_id": (replace_id or "").strip() or None,
            "source": source,
        }).execute()
    ).data[0]
    event("created", user_id, row)

    still_open = open_drafts(user_id, db)
    for old in still_open[:-MAX_OPEN] if len(still_open) > MAX_OPEN else []:
        close(user_id, db, old, "expired", reason="too_many_open")
    return row


def revise(user_id: str, db: Any, row: Dict[str, Any], meal: Dict[str, Any],
           log_date: str, replace_id: Optional[str] = None) -> Dict[str, Any]:
    """Replace a draft's contents in place — a correction, not a new meal."""
    patch = {
        "meal": meal,
        "meal_type": meal.get("type"),
        "log_date": log_date,
        "updated_at": _now(),
    }
    if replace_id is not None:
        patch["replace_id"] = (replace_id or "").strip() or None
    out = (
        db.table(TABLE).update(patch)
        .eq("id", row["id"]).eq("user_id", user_id).eq("status", "open")
        .execute()
    ).data or []
    revised = out[0] if out else {**row, **patch}
    event("revised", user_id, revised)
    return revised


def close(user_id: str, db: Any, row: Dict[str, Any], status: str, **extra: Any) -> bool:
    """Move a draft out of `open`. Conditional on it still being open, so two
    replies racing to log the same draft cannot both win."""
    out = (
        db.table(TABLE).update({"status": status, "closed_at": _now(), "updated_at": _now()})
        .eq("id", row["id"]).eq("user_id", user_id).eq("status", "open")
        .execute()
    ).data or []
    if out:
        event(status, user_id, row, **extra)
    return bool(out)


def resolve(drafts: List[Dict[str, Any]], draft_ref: Optional[str]) -> Optional[Dict[str, Any]]:
    """The draft a ref names among OPEN drafts. No ref → the newest."""
    if not drafts:
        return None
    want = (draft_ref or "").strip().lower()
    if not want or want in ("latest", "last", "newest"):
        return drafts[-1]
    matches = [d for d in drafts if str(d.get("id") or "").lower().startswith(want)]
    return matches[0] if len(matches) == 1 else None


def summary(row: Dict[str, Any]) -> Dict[str, Any]:
    """What the model and the nudges need to name a draft."""
    meal = row.get("meal") or {}
    totals = meal.get("totals") or {}

    def n(v: Any) -> Optional[int]:
        try:
            return round(float(v)) if v is not None else None
        except (TypeError, ValueError):
            return None

    return {
        "ref": ref(row),
        "meal_type": row.get("meal_type") or meal.get("type"),
        "title": (meal.get("title") or "a meal")[:80],
        "calories": n(totals.get("calories")),
        "protein_g": n(totals.get("protein_g")),
        "day": row.get("log_date"),
        "age_minutes": (_age_seconds(row) or 0) // 60,
        "from_photo": row.get("source") == "photo",
        # Scheduler texts are not in the thread, so this is how the model knows
        # a bare "yes" may be the answer to one.
        "texted_about": bool(row.get("nudged_at") or row.get("last_call_at")),
    }


def last_touched(row: Dict[str, Any]) -> Optional[str]:
    """The latest of created, revised, nudged and last call — the moment the
    member was last asked about this draft."""
    stamps = [str(row.get(k)) for k in ("updated_at", "created_at", "nudged_at", "last_call_at")
              if row.get(k)]
    return max(stamps) if stamps else None


def mark(db: Any, row: Dict[str, Any], column: str) -> bool:
    """Stamp nudged_at / last_call_at, only if unset — the claim before a send."""
    out = (
        db.table(TABLE).update({column: _now()})
        .eq("id", row["id"]).eq("status", "open").is_(column, "null")
        .execute()
    ).data or []
    return bool(out)
