"""
Saved meals: the member's own shortcuts — "daily lunch", "usual breakfast".

WHY

The same lunch four days a week is four descriptions, four breakdowns and four
"yes"es. Saved once under a name the member chose, "daily lunch" logs exactly
the items and numbers they already approved. No second parse, so the numbers
cannot drift from what they saw the first time.

MATCHING A NAME

Members do not repeat a name exactly. "my daily lunch", "the daily lunch",
"daily lunch again" all mean "daily lunch", so names are compared after
`normalize` strips the filler. Then: exact name, then an alias, then a close
spelling. Anything looser comes back as candidates for the model to ask about —
logging the wrong saved meal is a silent error, asking is one line.

Service role only (hos-energy-app 20261023_companion_a3_saved_meals).
"""
from __future__ import annotations

import copy
import difflib
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

TABLE = "saved_meals"

#: Shown in the prompt each turn. More than this and the list costs more than
#: it saves; the rest are still found by name through the tool.
PROMPT_CAP = 15

#: How close a spelling has to be to count as the same name ("dialy lunch").
FUZZY_CUTOFF = 0.82

_FILLER = {"my", "the", "a", "an", "again", "same", "as", "log", "had",
           "ate", "i", "today", "please", "saved", "shortcut", "favorite", "favourite",
           # Portions travel as `servings`, never as part of the name.
           "half", "quarter", "third", "double", "twice", "x2", "x3", "of"}

#: Words members swap freely for the same habit. "my regular lunch" was texted
#: about a meal saved as "daily lunch" and needed an extra "did you mean?" turn;
#: dropping these makes both "lunch". Two shortcuts that differ only by one of
#: these ("usual lunch", "daily lunch") then count as one name, so saving the
#: second is refused as a duplicate rather than becoming a guess later.
_HABIT = {"usual", "regular", "daily", "normal", "typical", "standard",
          "everyday", "go-to", "goto"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize(name: str) -> str:
    """'My Regular Lunch!' → 'lunch'. Filler and habit words go, unless that
    leaves nothing: then only filler goes, so 'the usual' and 'my usual' are
    both 'usual' — a perfectly good name on its own."""
    words = _words(name)
    kept = [w for w in words if w not in _FILLER and w not in _HABIT]
    return " ".join(kept or [w for w in words if w not in _FILLER] or words)


def _words(name: str) -> List[str]:
    return re.findall(r"[a-z0-9'-]+", (name or "").lower())


def _spelled(name: str) -> str:
    """Filler gone, habit words kept — for catching a typo ('dialy lunch'),
    which normalize cannot see because the misspelt word is not a habit word."""
    words = _words(name)
    return " ".join([w for w in words if w not in _FILLER] or words)


def active(user_id: str, db: Any) -> List[Dict[str, Any]]:
    """Live shortcuts, most used first."""
    return (
        db.table(TABLE).select("*")
        .eq("user_id", user_id).eq("status", "active")
        .order("use_count", desc=True)
        .limit(100)
        .execute()
    ).data or []


def declined(user_id: str, db: Any) -> List[Dict[str, Any]]:
    return (
        db.table(TABLE).select("name,meal")
        .eq("user_id", user_id).eq("status", "declined")
        .limit(200)
        .execute()
    ).data or []


def resolve(rows: List[Dict[str, Any]], said: str) -> Dict[str, Any]:
    """{'match': row} or {'candidates': [names]} — never a guess."""
    want = normalize(said)
    if not want:
        return {"candidates": []}
    for r in rows:
        if normalize(r["name"]) == want:
            return {"match": r}
    for r in rows:
        if want in {normalize(a) for a in (r.get("aliases") or [])}:
            return {"match": r}
    names = {normalize(r["name"]): r for r in rows}
    close = difflib.get_close_matches(want, list(names), n=3, cutoff=FUZZY_CUTOFF)
    if len(close) == 1:
        return {"match": names[close[0]]}
    spelled = {_spelled(r["name"]): r for r in rows}
    typo = difflib.get_close_matches(_spelled(said), list(spelled), n=3, cutoff=FUZZY_CUTOFF)
    if len(typo) == 1:
        return {"match": spelled[typo[0]]}
    # Words in common ("lunch") are a hint, not a match.
    loose = close or [n for n in names if set(n.split()) & set(want.split())]
    return {"candidates": [names[n]["name"] for n in loose][:4]}


def add(user_id: str, db: Any, name: str, meal: Dict[str, Any],
        source_draft_id: Optional[str] = None) -> Dict[str, Any]:
    clean = {k: meal.get(k) for k in ("type", "title", "items", "totals")}
    row = (
        db.table(TABLE).insert({
            "user_id": user_id,
            "name": name.strip()[:60],
            "meal_type": meal.get("type"),
            "meal": clean,
            "source_draft_id": source_draft_id,
        }).execute()
    ).data[0]
    logger.info("saved_meal.created", user_id=user_id, kcal=(clean.get("totals") or {}).get("calories"))
    return row


def decline(user_id: str, db: Any, name: str, meal: Dict[str, Any]) -> None:
    """Remember a "no thanks" so the same offer is not made again."""
    db.table(TABLE).insert({
        "user_id": user_id, "name": name.strip()[:60] or "declined",
        "meal_type": meal.get("type"), "meal": {"title": meal.get("title")},
        "status": "declined",
    }).execute()
    logger.info("saved_meal.declined", user_id=user_id)


def update(user_id: str, db: Any, row: Dict[str, Any], patch: Dict[str, Any]) -> bool:
    out = (
        db.table(TABLE).update({**patch, "updated_at": _now()})
        .eq("id", row["id"]).eq("user_id", user_id)
        .execute()
    ).data or []
    return bool(out)


def add_alias(user_id: str, db: Any, row: Dict[str, Any], alias: str) -> bool:
    a = normalize(alias)
    have = {normalize(x) for x in (row.get("aliases") or [])} | {normalize(row["name"])}
    if not a or a in have:
        return False
    return update(user_id, db, row, {"aliases": [*(row.get("aliases") or []), alias.strip()[:60]]})


def touch(user_id: str, db: Any, row: Dict[str, Any]) -> None:
    update(user_id, db, row, {"use_count": int(row.get("use_count") or 0) + 1,
                              "last_used_at": _now()})


def scaled(meal: Dict[str, Any], servings: float) -> Dict[str, Any]:
    """The saved meal at `servings` × — "half my daily lunch" is 0.5."""
    out = copy.deepcopy(meal)
    if servings == 1:
        return out
    keys = ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g")
    for item in out.get("items") or []:
        for k in keys:
            if isinstance(item.get(k), (int, float)):
                item[k] = round(item[k] * servings, 1)
    out["totals"] = {k: round(float((meal.get("totals") or {}).get(k) or 0) * servings, 1)
                     for k in keys}
    return out


def item_lines(meal: Dict[str, Any], with_portions: bool = True) -> List[str]:
    """'Oatmeal, 1 cup (234g)' per item, in the saved order."""
    out = []
    for i in (meal.get("items") or [])[:8]:
        name = (i.get("name") or "").strip()
        if not name:
            continue
        name = name[:1].upper() + name[1:]
        portion = (i.get("portion") or i.get("serving_description") or "").strip()
        out.append(f"{name}, {portion}" if with_portions and portion else name)
    return out


def summary(row: Dict[str, Any]) -> Dict[str, Any]:
    meal = row.get("meal") or {}
    totals = meal.get("totals") or {}

    def n(v: Any) -> Optional[int]:
        try:
            return round(float(v)) if v is not None else None
        except (TypeError, ValueError):
            return None

    return {
        "name": row["name"],
        "also_called": row.get("aliases") or [],
        "meal_type": row.get("meal_type"),
        "items": [i.get("name") for i in (meal.get("items") or [])][:8],
        "calories": n(totals.get("calories")),
        "protein_g": n(totals.get("protein_g")),
        "times_used": row.get("use_count") or 0,
    }
