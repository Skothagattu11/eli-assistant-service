"""The people in a member's challenges — what the member calls them, and what
the assistant may say about them.

Companion C3 (docs/2026-10-12-companion-relationships-and-drafts.md).

THE RULES, each one a test

  Only people you share a challenge with   Every lookup goes through
                                            fn_challenge_people(viewer), so a
                                            username outside the member's active
                                            challenges resolves to nothing.
  Private to the namer                     member_contacts rows are the owner's;
                                            nothing here reads a row in the other
                                            direction.
  A label is wording, never access         get_progress returns the board facts
                                            fn_contact_progress returns — done
                                            today, days counted, rank — and
                                            nothing else, whoever is asking.
  Ask rarely                               Only in challenges of MAX_ASK_MEMBERS
                                            or fewer, one person per message, one
                                            ask per member per day, never again
                                            after a skip, never within
                                            REASK_AFTER_DAYS of the last ask.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

RELATIONSHIPS = ("wife", "husband", "partner", "girlfriend", "boyfriend", "other")
MAX_ASK_MEMBERS = 6
REASK_AFTER_DAYS = 30
MAX_NAME = 40


def _ts(v: Any) -> Optional[datetime]:
    if not v:
        return None
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def challenges(user_id: str, db: Any) -> List[Dict[str, Any]]:
    """[{id, title, members, people: [...]}] for the member's active challenges."""
    try:
        return db.rpc("fn_challenge_people", {"p_viewer": user_id}).execute().data or []
    except Exception as exc:  # noqa: BLE001
        logger.info("contacts.people_failed", error=str(exc)[:140])
        return []


def people(chs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Everyone across those challenges, once each, with the challenges they share."""
    out: Dict[str, Dict[str, Any]] = {}
    for c in chs:
        for p in c.get("people") or []:
            uid = str(p.get("user_id"))
            row = out.setdefault(uid, {**p, "user_id": uid, "challenges": [], "shared": []})
            row["challenges"].append(c.get("title"))
            row["shared"].append({"id": c.get("id"), "title": c.get("title"),
                                  "kind": c.get("kind") or "club", "group": c.get("group"),
                                  "done_today": p.get("done_today")})
    return list(out.values())


def where(s: Dict[str, Any]) -> str:
    """A shared challenge in words. Runs say which group, because one challenge
    can be joined twice — "your private Neck Posture Reset group"."""
    title = s.get("title") or "your challenge"
    if s.get("kind") == "run" and s.get("group") in ("public", "private"):
        return f"your {s['group']} {title} group"
    return title


def label(p: Dict[str, Any]) -> Optional[str]:
    """Who they are to the member, in words: "wife", "gym buddy"."""
    if p.get("relationship") == "other":
        return (p.get("relationship_other") or "").strip() or None
    return p.get("relationship") or None


def display(p: Dict[str, Any]) -> str:
    """What to call them: the member's name for them, else @username."""
    return (p.get("nickname") or "").strip() or f"@{p.get('username') or 'someone'}"


def view(p: Dict[str, Any]) -> Dict[str, Any]:
    """The shape the model sees. No ids, nothing beyond the board."""
    return {
        "username": p.get("username"),
        "your_name_for_them": p.get("nickname"),
        "who_they_are_to_you": label(p),
        "challenges": p.get("challenges"),
        "done_today": p.get("done_today"),
    }


def resolve(everyone: List[Dict[str, Any]], who: str) -> List[Dict[str, Any]]:
    """Match "sam", "@sam_k", "Sammy" or "my wife" against the member's people.
    Exact matches win; otherwise prefix matches; never anyone outside the list."""
    q = (who or "").strip().lower().lstrip("@")
    if q.startswith("my "):
        q = q[3:]
    if not q:
        return []
    exact = [p for p in everyone
             if q in ((p.get("username") or "").lower(), (p.get("nickname") or "").lower(),
                      (label(p) or "").lower())]
    if exact:
        return exact
    return [p for p in everyone
            if (p.get("username") or "").lower().startswith(q)
            or (p.get("nickname") or "").lower().startswith(q)]


def _upsert(user_id: str, db: Any, subject_id: str, patch: Dict[str, Any]) -> None:
    db.table("member_contacts").upsert(
        {"owner_id": user_id, "subject_id": subject_id, "source": "assistant",
         "updated_at": datetime.now(timezone.utc).isoformat(), **patch},
        on_conflict="owner_id,subject_id",
    ).execute()


def set_contact(user_id: str, db: Any, who: str, nickname: Optional[str] = None,
                relationship: Optional[str] = None,
                relationship_other: Optional[str] = None) -> Dict[str, Any]:
    everyone = people(challenges(user_id, db))
    found = resolve(everyone, who)
    if not found:
        return {"error": f"no one called '{who}' is in your challenges",
                "people": [view(p) for p in everyone][:12]}
    if len(found) > 1:
        return {"error": "more than one person matches — ask which",
                "matches": [view(p) for p in found]}
    p = found[0]

    patch: Dict[str, Any] = {"declined": False}
    if nickname is not None:
        name = nickname.strip()
        if len(name) > MAX_NAME:
            return {"error": f"names are up to {MAX_NAME} characters"}
        patch["nickname"] = name or None
    if relationship is not None:
        rel = relationship.strip().lower()
        if rel in ("", "none", "clear"):
            patch["relationship"], patch["relationship_other"] = None, None
        elif rel in RELATIONSHIPS and rel != "other":
            patch["relationship"], patch["relationship_other"] = rel, None
        else:
            other = (relationship_other or (rel if rel != "other" else "")).strip()
            if not other:
                return {"error": "say who they are to you, in a word or two"}
            patch["relationship"], patch["relationship_other"] = "other", other[:MAX_NAME]
    if len(patch) == 1:
        return {"error": "nothing to set — a name, who they are to you, or both"}
    try:
        _upsert(user_id, db, p["user_id"], patch)
    except Exception as exc:  # noqa: BLE001
        logger.warning("contacts.set_failed", error=str(exc)[:160])
        return {"error": "could not save that"}
    merged = {**p, **{k: v for k, v in patch.items() if k != "declined"}}
    logger.info("contacts.set", fields=sorted(k for k in patch if k != "declined"))
    return {"saved": True, **view(merged),
            "note": "Private to the member. Changes only how you and the app name them."}


def forget(user_id: str, db: Any, who: str) -> Dict[str, Any]:
    everyone = people(challenges(user_id, db))
    found = resolve(everyone, who)
    if len(found) != 1:
        return {"error": "say which person", "matches": [view(p) for p in found]}
    p = found[0]
    db.table("member_contacts").delete().eq("owner_id", user_id).eq("subject_id", p["user_id"]).execute()
    logger.info("contacts.forgotten")
    return {"forgotten": True, "username": p.get("username"),
            "note": "Their username shows again, and you may be asked about them later."}


def decline(user_id: str, db: Any, who: str) -> Dict[str, Any]:
    everyone = people(challenges(user_id, db))
    found = resolve(everyone, who)
    if len(found) != 1:
        return {"error": "say which person", "matches": [view(p) for p in found]}
    _upsert(user_id, db, found[0]["user_id"], {"declined": True})
    return {"ok": True, "note": "You will not ask about them again."}


def progress_rows(user_id: str, db: Any, subject_id: str) -> List[Dict[str, Any]]:
    """fn_contact_progress: the subject's board line in each shared challenge."""
    return db.rpc("fn_contact_progress", {"p_viewer": user_id, "p_subject": subject_id}).execute().data or []


def progress(user_id: str, db: Any, who: str) -> Dict[str, Any]:
    everyone = people(challenges(user_id, db))
    found = resolve(everyone, who)
    if not found:
        return {"error": f"no one called '{who}' is in your challenges"}
    if len(found) > 1:
        return {"error": "more than one person matches — ask which",
                "matches": [view(p) for p in found]}
    p = found[0]
    try:
        rows = progress_rows(user_id, db, p["user_id"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("contacts.progress_failed", error=str(exc)[:160])
        return {"error": "could not read the board just now"}
    return {
        **view(p),
        "shared_challenges": rows,
        "only_this": ("This is everything you may say about them: their progress in the "
                      "challenges you share. You have NOTHING else — no sleep, weight, food, "
                      "water, heart rate or anything health-related — and must say so if asked."),
    }


# ── poking ───────────────────────────────────────────────────────────────────
#
# The app's poke, asked for in words: "poke my husband", "nudge sam to get his
# steps in". fn_challenge_poke_as applies the app's rules (both in the running
# challenge, no self-pokes) plus a 2-hour cooldown, writes the in-app notice
# naming the poker as the POKED person knows them, and records the poke — which
# is what hos-notification-system checks before it sends the push.


def _which_challenge(p: Dict[str, Any], challenge: Optional[str]) -> tuple:
    """(the shared challenge to poke in, or None, and the choices if ambiguous)."""
    # Poking is a club-challenge action (fn_challenge_poke_as); runs cheer in the app.
    shared = [s for s in p.get("shared") or [] if s.get("id") and s.get("kind", "club") == "club"]
    if challenge:
        q = challenge.strip().lower()
        hit = [s for s in shared if q in (s.get("title") or "").lower()]
        return (hit[0], []) if len(hit) == 1 else (None, shared)
    if len(shared) == 1:
        return shared[0], []
    not_done = [s for s in shared if not s.get("done_today")]
    return (not_done[0], []) if len(not_done) == 1 else (None, shared)


async def _push(poker_id: str, pokee_id: str, poker_name: str, ch: Dict[str, Any],
                club_id: Optional[str]) -> bool:
    import httpx  # noqa: PLC0415

    from app.core.config import settings  # noqa: PLC0415

    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(f"{settings.NOTIFICATION_API_URL.rstrip('/')}/api/v1/events/challenge/poke",
                             json={"user_id": pokee_id, "poker_id": poker_id, "poker_name": poker_name,
                                   "challenge_id": ch["id"], "challenge_name": ch.get("title") or "your challenge",
                                   "club_id": club_id})
        return r.status_code == 200
    except Exception as exc:  # noqa: BLE001
        logger.warning("contacts.poke_push_failed", error=str(exc)[:140])
        return False


async def poke(user_id: str, db: Any, who: str, challenge: Optional[str] = None,
               anyway: bool = False) -> Dict[str, Any]:
    everyone = people(challenges(user_id, db))
    found = resolve(everyone, who)
    if not found:
        return {"error": f"no one called '{who}' is in your challenges"}
    if len(found) > 1:
        return {"error": "more than one person matches — ask which", "matches": [view(p) for p in found]}
    p = found[0]
    if not any(s.get("kind", "club") == "club" for s in p.get("shared") or []):
        return {"error": "you only share expert or group challenges with them, where pokes "
                         "are not available — they can be cheered from the challenge in the app"}
    ch, choices = _which_challenge(p, challenge)
    if ch is None:
        return {"ask_which": True, "challenges": [s.get("title") for s in choices],
                "note": "You share more than one challenge — ask which one to poke them in."}
    if ch.get("done_today") and not anyway:
        return {"already_done": True, "who": display(p), "challenge": ch.get("title"),
                "note": "They already did today. Say so; poke only if the member still wants to (anyway=true)."}
    try:
        out = db.rpc("fn_challenge_poke_as", {"p_poker": user_id, "p_goal": ch["id"],
                                               "p_user_ids": [p["user_id"]]}).execute().data or {}
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        logger.warning("contacts.poke_failed", error=msg[:160])
        if "running" in msg:
            return {"error": "that challenge is not running, so there is no one to poke"}
        return {"error": "could not send the poke"}
    if out.get("skipped_recent"):
        return {"already_poked": True, "who": display(p), "challenge": ch.get("title"),
                "note": "You poked them in the last 2 hours. Say so — no second poke."}
    poked = out.get("poked") or []
    if not poked:
        return {"error": "they could not be poked in that challenge"}
    pushed = await _push(user_id, p["user_id"], poked[0].get("poker_name") or "Someone", ch,
                         out.get("club_id"))
    logger.info("contacts.poked", pushed=pushed)
    return {"poked": True, "who": display(p), "challenge": ch.get("title"),
            "they_see": f"{poked[0].get('poker_name')} poked you — Show up for {ch.get('title')} today.",
            "note": "Done. One line back: who you poked and in which challenge."}


# ── asking ───────────────────────────────────────────────────────────────────


def asked_today(everyone: List[Dict[str, Any]], now: datetime) -> bool:
    return any((_ts(p.get("asked_at")) or datetime.min.replace(tzinfo=timezone.utc)) > now - timedelta(hours=20)
               for p in everyone)


def ask_candidate(chs: List[Dict[str, Any]], now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The one person worth asking about now, or None.

    Small challenges only — in a 21-person challenge, asking about everyone is
    spam. Unlabelled, never declined, not asked in the last REASK_AFTER_DAYS,
    and no ask at all if one already went out today.
    """
    now = now or datetime.now(timezone.utc)
    everyone = people(chs)
    if asked_today(everyone, now):
        return None
    # By id, not title: a public and a private group of the same challenge share
    # a title, and only the small one may prompt an ask.
    small = {c.get("id") for c in chs if (c.get("members") or 0) <= MAX_ASK_MEMBERS}
    for p in everyone:
        if not small.intersection(s.get("id") for s in p.get("shared") or []):
            continue
        if p.get("nickname") or p.get("relationship") or p.get("declined"):
            continue
        last = _ts(p.get("asked_at"))
        if last and now - last < timedelta(days=REASK_AFTER_DAYS):
            continue
        return p
    return None


def ask_text(p: Dict[str, Any], small_ids: Optional[set] = None) -> str:
    shared = p.get("shared") or []
    # Name the small challenge the ask is about when we know it.
    pick = next((s for s in shared if small_ids and s.get("id") in small_ids), None) or \
        next((s for s in shared if s.get("title")), None)
    place = where(pick) if pick else next((c for c in (p.get("challenges") or []) if c), "your challenge")
    return (f"@{p.get('username') or 'someone'} is in {place} with you. Want to tell me who "
            "they are to you? wife, husband, partner, girlfriend, boyfriend, or something "
            "else. You can also give them a name to see instead of their username, or just "
            "say skip.")


def mark_asked(user_id: str, db: Any, p: Dict[str, Any]) -> None:
    try:
        _upsert(user_id, db, p["user_id"], {"asked_at": datetime.now(timezone.utc).isoformat()})
    except Exception as exc:  # noqa: BLE001
        logger.info("contacts.mark_asked_failed", error=str(exc)[:140])


def block(chs: List[Dict[str, Any]], now: Optional[datetime] = None) -> str:
    """PEOPLE IN THEIR CHALLENGES for the prompt: everyone the member has named
    or labelled, and anyone they were asked about in the last day — so "she's
    my wife" after an ask lands on the right person."""
    now = now or datetime.now(timezone.utc)
    lines = []
    for p in people(chs):
        named = p.get("nickname") or p.get("relationship")
        recent = _ts(p.get("asked_at"))
        recently_asked = (recent and now - recent < timedelta(hours=24)
                          and not named and not p.get("declined"))
        if not named and not recently_asked:
            continue
        bits = [f"@{p.get('username') or 'someone'}"]
        if p.get("nickname"):
            bits.append(f"you call them {p['nickname']}")
        if label(p):
            bits.append(f"your {label(p)}")
        bits.append("in " + ", ".join(c for c in p.get("challenges") or [] if c))
        if recently_asked:
            bits.append("YOU ASKED who they are to them recently and have no answer yet")
        lines.append("• " + " — ".join(bits))
    if not lines:
        return ""
    return "PEOPLE IN THEIR CHALLENGES (private to this member)\n" + "\n".join(lines[:15])
