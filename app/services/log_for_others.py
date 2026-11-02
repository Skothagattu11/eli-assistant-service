"""
Log a meal for other people: "log the dal for me, Priya and @sam".

The app already has this (hos-energy-app 20261110_club_log_for_others.sql);
this is the same thing through Eli, on the same database functions, so the
rules cannot drift between the two:

  Plus logs, anyone receives   Only the person logging needs Plus. A free
                               member asking gets the Plus pitch and the link.
  Club consent                 You can log for someone who shares an active club
                               with you and has "Who can log for me" on there,
                               and has not blocked you (fn_club_can_log_for).
                               Eli never says which of those it was, so a block
                               is never revealed.
  Theirs to answer             The entry lands pending in their log; they get a
                               push and can Keep, Change portion or Remove it.

Who is meant is matched the way contacts.resolve matches people everywhere
else in Eli: the name they saved for them ("Sammy"), who they are ("my wife")
or @username. Several people at once, each with their own portion.

The meal is the draft they were just shown (estimate_meal), or the one they
logged for themselves a moment ago. Their own portion is never logged here:
that is confirm_meal, as always.
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import structlog

from app.core.database import get_supabase
from app.crud import meal_drafts
from app.services import contacts

logger = structlog.get_logger(__name__)

PLUS_URL = "https://entropylifestyle.com/club"
PLUS_SAY = ("Logging meals for other people is part of Entropy Plus. "
            "Want to know more about Plus?")
#: The website's PLUS_INCLUDES (entropy-website src/lib/challenge-engine.ts),
#: for when they say yes. Price from the /club page.
PLUS_ABOUT = {
    "price": "$9.99 a month, one person subscribes, invited members join free, cancel anytime",
    "includes": [
        "Log meals for the people you eat with",
        "Your own club - invite anyone, they join free",
        "Unlimited scans and photo logging",
        "Unlimited Eli in the app, and Eli in your app chats",
        "Mix challenges: habits, logs and workouts in one",
        "Join any club, no invite needed",
    ],
}

MAX_PEOPLE = 10
#: A meal they logged for themselves this recently can still be shared ("log
#: that for Priya too"). Older than this, they mean something else.
RECENT_LOGGED = timedelta(hours=2)
MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
NOT_ALLOWED = ("they haven't turned on logging for them from you. They can do it in the app: "
               "their club's menu, Who can log for me")
NOT_FOUND = ("that name did not match anyone in their clubs - offer the names in "
             "people_they_can_log_for, never say they share no club")


def can_log_for_others(user_id: str, db: Any) -> bool:
    try:
        return bool(db.rpc("fn_can_create_club_for", {"p_user": user_id}).execute().data)
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_for_others.plus_read_failed", error=str(exc)[:160])
        return False


def people(user_id: str, db: Any) -> List[Dict[str, Any]]:
    """Everyone they share an active club with, once each, with the clubs."""
    rows = db.rpc("fn_eli_log_people", {"p_logger": user_id}).execute().data or []
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        uid = str(r.get("user_id"))
        p = out.setdefault(uid, {
            "user_id": uid, "username": r.get("username"), "nickname": r.get("nickname"),
            "relationship": r.get("relationship"),
            "relationship_other": r.get("relationship_other"), "clubs": []})
        p["clubs"].append({"id": str(r.get("club_id")), "name": r.get("club_name"),
                           "can_log": bool(r.get("can_log"))})
    return list(out.values())


def _meal(user_id: str, db: Any, draft_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The draft they were shown, else the meal they logged for themselves just now."""
    one = meal_drafts.resolve(meal_drafts.open_drafts(user_id, db), draft_id)
    if one:
        return one
    if draft_id and draft_id not in ("latest", "last", "newest"):
        return None
    recent = meal_drafts.recent_logged(user_id, db, limit=1)
    if recent:
        closed = recent[0].get("closed_at")
        try:
            at = datetime.fromisoformat(str(closed).replace("Z", "+00:00"))
        except ValueError:
            return None
        if datetime.now(timezone.utc) - at <= RECENT_LOGGED:
            return recent[0]
    return None


def meal_name(meal: Dict[str, Any]) -> str:
    """What the push says they logged: the foods, not the sentence they typed."""
    names = [str(i.get("name") or "").strip() for i in (meal.get("items") or [])]
    names = [n for n in names if n]
    if names:
        text = ", ".join(names[:3]) + (" and more" if len(names) > 3 else "")
    else:
        text = str(meal.get("title") or "A meal").strip()
    text = text[:80]
    return text[:1].upper() + text[1:]


def entry(meal: Dict[str, Any], log_date: str, servings: float) -> Dict[str, Any]:
    """The app's FoodLogEntry JSON for one person's portion. user_id, source and
    who added it are set by fn_club_log_food_as, not here."""
    t = meal.get("totals") or {}

    def g(key: str) -> float:
        return round(float(t.get(key) or 0) * servings, 1)

    kind = str(meal.get("type") or "snack").lower()
    return {
        "id": str(uuid.uuid4()),
        "date": f"{log_date}T00:00:00.000",
        "logged_at": datetime.now(timezone.utc).isoformat(),
        "meal_type": kind if kind in MEAL_TYPES else "snack",
        "name": meal_name(meal),
        "emoji": None,
        "calories": int(round(float(t.get("calories") or 0) * servings)),
        "protein_grams": g("protein_g"),
        "carbs_grams": g("carbs_g"),
        "fat_grams": g("fat_g"),
        "fiber_grams": g("fiber_g"),
    }


def _servings(v: Any) -> float:
    try:
        s = float(v if v is not None else 1)
    except (TypeError, ValueError):
        return 1.0
    return s if 0 < s <= 5 else 1.0


_SELF = {"me", "myself", "i", "mine", "us", "both", "both of us", "too", "also"}


def _split_who(asked: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One name per entry.

    The model passes their words, and their words are often a phrase: "me and
    maya", "Maya (quiet_meadow)", "priya, sam". Resolved whole, none
    of those match anybody, and the member was told the person they share a
    club with "is not in a club with you" (live, 2026-10-31). Split on and / & /
    commas / brackets, drop the member themselves, and keep the portion."""
    out: List[Dict[str, Any]] = []
    for a in asked:
        who = str(a.get("who") or "").strip()
        parts = [x.strip(" .@") for x in re.split(r"\s*(?:,|&|\+|\band\b|\(|\))\s*", who, flags=re.I)]
        parts = [x for x in parts if x and x.lower() not in _SELF]
        if len(parts) <= 1:
            out.append({**a, "who": parts[0] if parts else who})
            continue
        out.extend({**a, "who": x} for x in parts)
    return out


def plan(everyone: List[Dict[str, Any]], asked: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Match each name to one person and a club they may be logged in.

    Returns {"ok": [(person, club_id, servings)], "could_not": [...], "ask": [...]}.
    """
    ok: list = []
    could_not: list = []
    ask: list = []
    seen: set = set()
    raw = asked
    asked = _split_who(asked)
    # "Maya (quiet_meadow)" is one person said two ways: both halves
    # resolving to the same member is that member once, which `seen` handles;
    # a half that matches nobody is noise only when another half matched.
    matched_any = any(contacts.resolve(everyone, str(a.get("who") or "")) for a in asked)
    for a in asked:
        who = str(a.get("who") or "").strip()
        if not who:
            continue
        found = contacts.resolve(everyone, who)
        if not found:
            if matched_any and len(asked) > len(raw):
                continue
            could_not.append({"who": who, "why": NOT_FOUND})
            continue
        if len(found) > 1:
            ask.append({"who": who, "which_one": [contacts.display(p) for p in found][:6]})
            continue
        p = found[0]
        if p["user_id"] in seen:
            continue
        seen.add(p["user_id"])
        club = next((c for c in p["clubs"] if c["can_log"]), None)
        if not club:
            could_not.append({"who": contacts.display(p), "why": NOT_ALLOWED})
            continue
        ok.append((p, club["id"], _servings(a.get("servings"))))
    return {"ok": ok, "could_not": could_not, "ask": ask}


async def log_meal_for(user_id: str, asked: List[Dict[str, Any]], draft_id: Optional[str] = None,
                       check_only: bool = False) -> Dict[str, Any]:
    db = get_supabase()
    if not can_log_for_others(user_id, db):
        return {"plus_required": True, "say": PLUS_SAY, "url": PLUS_URL,
                "if_they_want_to_know_more": PLUS_ABOUT,
                "note": "Nothing was logged. Say exactly this, with the link, and ask nothing else."}

    asked = [a for a in (asked or []) if isinstance(a, dict)]
    if not asked:
        return {"error": "who is it for? Ask them for names or @usernames"}
    if len(asked) > MAX_PEOPLE:
        return {"error": f"up to {MAX_PEOPLE} people at a time — ask them to split it"}

    row = _meal(user_id, db, draft_id)
    if not row:
        return {"error": "there is no meal to share — estimate it first, show it, then log it for them"}
    meal = row.get("meal") or {}

    try:
        everyone = people(user_id, db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("log_for_others.people_failed", error=str(exc)[:160])
        return {"error": "could not read their clubs just now — try again in a minute"}
    p = plan(everyone, asked)
    if p["ask"] and not p["ok"]:
        return {"error": "more than one person matches — ask which", "matches": p["ask"]}

    log_date = str(row.get("log_date") or date.today().isoformat())
    shown = {person["user_id"]: {"name": contacts.display(person), "servings": s,
                                 "calories": entry(meal, log_date, s)["calories"]}
             for person, _club, s in p["ok"]}
    view = list(shown.values())
    out: Dict[str, Any] = {"meal": meal_name(meal), "day": log_date}
    if p["could_not"]:
        out["could_not"] = p["could_not"]
        if any(c["why"] == NOT_FOUND for c in p["could_not"]):
            # A name that did not match is not proof they share no club. Hand
            # over who they CAN log for, so the reply offers names instead of
            # telling them their wife "is not in a club with you".
            out["people_they_can_log_for"] = [
                contacts.display(x) for x in everyone if any(c["can_log"] for c in x["clubs"])
            ][:12]
    if p["ask"]:
        out["ask_which"] = p["ask"]

    if check_only or not p["ok"]:
        out["will_log_for"] = view
        out["logged"] = False
        if p["ok"]:
            out["note"] = "Nothing logged yet. Ask them to confirm, then call again without check_only."
        return out

    by_club: Dict[str, list] = {}
    for person, club, s in p["ok"]:
        by_club.setdefault(club, []).append(
            {"user_id": person["user_id"], "entry": entry(meal, log_date, s)})
    done: list = []
    for club, items in by_club.items():
        try:
            db.rpc("fn_club_log_food_as", {"p_logger": user_id, "p_club": club,
                                           "p_log_date": log_date, "p_items": items}).execute()
            done.extend(i["user_id"] for i in items)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            logger.warning("log_for_others.write_failed", error=msg[:200])
            if "plus_required" in msg:
                return {"plus_required": True, "say": PLUS_SAY, "url": PLUS_URL,
                        "if_they_want_to_know_more": PLUS_ABOUT}
            for person, c, _s in p["ok"]:
                if c == club:
                    out.setdefault("could_not", []).append(
                        {"who": contacts.display(person),
                         "why": NOT_ALLOWED if "not_allowed" in msg else "it did not save, try again"})

    out["logged"] = bool(done)
    out["logged_for"] = [shown[u] for u in done]
    if done:
        out["note"] = ("Logged in their food logs. Each of them gets a notification and can keep, "
                       "change the portion or remove it. Their own portion is NOT logged by this.")
    logger.info("log_for_others.logged", people=len(done), clubs=len(by_club))
    return out
