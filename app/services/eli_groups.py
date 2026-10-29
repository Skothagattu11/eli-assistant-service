"""
Eli group chats — an iMessage group with Eli's number in it.

Spec: docs/2026-10-22-eli-group-chats.md. Schema: hos-energy-app
supabase/migrations/20261108_eg1_eli_groups.sql.

A couple, a family, friends or one club share a thread with Eli. Anyone in it
can talk to anyone; Eli answers when addressed. A member's personal thread with
Eli is separate and stays exactly as it was.

THE RULES, each one a test

  Plus starts it          A group exists only because a Plus member made it (app,
                          fn_eli_group_create) or is in it (adopted). While the
                          owner's Plus is lapsed, Eli is paused in it.
  Joining is consent      Someone joins by texting the code to Eli 1:1, so Eli
                          never puts a number into a group that did not ask.
  Personal stays personal Eli never says one member's own data (sleep, weight,
                          meals, vitals, plan) in a group. A question about your
                          own data is answered in your personal thread instead,
                          and the group hears only that it was.
  Spoken to, not chatty   Eli replies when named, or to a direct follow-up to its
                          own last message. Everything else is read and stored as
                          context, never answered.
  Fair use                ELI_GROUP_DAILY replies per group per day.

TWO WAYS A GROUP COMES TO EXIST IN iMESSAGE

  SENDBLUE_GROUP_CREATE on   Eli creates it with /api/send-group-message when the
                             first invitee joins, then adds later joiners.
  off (lower Sendblue plan)  The owner starts a group in Messages with Eli's
                             number. Its first message arrives with a group_id we
                             have never seen, and adopt() binds it to the owner's
                             pending group whose joiners are all in it - or, with
                             no pending match, starts a new one for a Plus member
                             in the thread.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import structlog

from app.core.config import settings
from app.services import ai_consent

logger = structlog.get_logger(__name__)

#: A code as fn_eli_group_code makes it: six of an alphabet without 0/O/1/I/L.
_JOIN_RE = re.compile(r"^\s*join\s+([A-HJKMNP-Z2-9]{6})\s*[.!]?\s*$", re.I)
_CODE_ANYWHERE = re.compile(r"\b([A-HJKMNP-Z2-9]{6})\b")
_NAMED = re.compile(r"(?:^|[^\w@])@?eli\b", re.I)
_STOP = {"stop", "unsubscribe", "stopall", "quit", "leave"}

#: A follow-up to Eli without naming it again counts as addressed when it comes
#: this soon after Eli's reply to the same person.
FOLLOW_UP_SECONDS = 180
HISTORY = 20
MAX_ANCHORS = 8
PAUSED_NOTICE_EVERY = timedelta(hours=20)


# ── pure helpers ─────────────────────────────────────────────────────────────

def parse_join(text: str) -> Optional[str]:
    """'JOIN k7q2xa' -> 'K7Q2XA'. Only a message that is just that, so a
    sentence happening to contain 'join' never spends an invitation."""
    m = _JOIN_RE.match(text or "")
    return m.group(1).upper() if m else None


def is_named(text: str) -> bool:
    return bool(_NAMED.search(text or ""))


def is_follow_up(recent: List[Dict[str, Any]], sender: str, now: datetime) -> bool:
    """recent: newest first, NOT including this message. True when the last
    thing said was Eli answering this same sender, moments ago."""
    if len(recent) < 2:
        return False
    last, before = recent[0], recent[1]
    if last.get("role") != "eli" or before.get("from_number") != sender:
        return False
    # Only when Eli asked them something. After a plain answer, the person's
    # next line is usually to the group ("running late"), not to Eli.
    if not (last.get("content") or "").rstrip().endswith("?"):
        return False
    ts = _ts(last.get("created_at"))
    return bool(ts and (now - ts).total_seconds() <= FOLLOW_UP_SECONDS)


def strip_name(text: str) -> str:
    """'Hey Eli, who's ahead?' -> "who's ahead?" for the model and for 1:1."""
    t = re.sub(r"^\s*(?:hey|hi|ok|okay|yo)?\s*@?eli\b[\s,:!-]*", "", text or "", flags=re.I)
    return t.strip() or (text or "").strip()


def _ts(v: Any) -> Optional[datetime]:
    if not v:
        return None
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _our_number() -> str:
    return (getattr(settings, "SENDBLUE_FROM_NUMBER", "") or "").strip()


def humans(participants: List[str]) -> List[str]:
    ours = _our_number()
    return [p.strip() for p in participants or [] if p and p.strip() and p.strip() != ours]


# ── reads and writes ─────────────────────────────────────────────────────────

def _one(res: Any) -> Optional[Dict[str, Any]]:
    rows = getattr(res, "data", None) or []
    return rows[0] if rows else None


def group_by_sendblue(db: Any, sb_id: str) -> Optional[Dict[str, Any]]:
    return _one(db.table("eli_groups").select("*").eq("sendblue_group_id", sb_id).limit(1).execute())


def members(db: Any, group_id: str) -> List[Dict[str, Any]]:
    res = (db.table("eli_group_members")
           .select("phone_number, user_id, role, invited_via, joined_at, left_at, share_health")
           .eq("group_id", group_id).execute())
    return getattr(res, "data", None) or []


def recent(db: Any, group_id: str, n: int = HISTORY) -> List[Dict[str, Any]]:
    res = (db.table("eli_group_messages").select("role, from_number, user_id, content, created_at")
           .eq("group_id", group_id).order("created_at", desc=True).limit(n).execute())
    return getattr(res, "data", None) or []


def store(db: Any, group_id: str, role: str, content: str,
          from_number: Optional[str] = None, user_id: Optional[str] = None) -> None:
    try:
        db.table("eli_group_messages").insert({
            "group_id": group_id, "role": role, "content": content[:4000],
            "from_number": from_number, "user_id": user_id,
        }).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_groups.store_failed", error=str(exc)[:160])


def replies_today(db: Any, group_id: str) -> int:
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        res = (db.table("eli_group_messages").select("id", count="exact")
               .eq("group_id", group_id).eq("role", "eli")
               .gte("created_at", start.isoformat()).execute())
        return res.count or 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_groups.count_failed", error=str(exc)[:160])
        return 0


def plus_active(db: Any, user_id: Optional[str]) -> bool:
    if not user_id:
        return False
    try:
        return bool(db.rpc("fn_plus_active", {"p_user": user_id}).execute().data)
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_groups.plus_read_failed", error=str(exc)[:160])
        return False


def activation_for(db: Any, phone: str) -> Optional[str]:
    """The account bound to this handset, or None for a guest."""
    try:
        row = _one(db.table("imessage_activations").select("user_id")
                   .eq("phone_number", phone).eq("channel", "sendblue").eq("active", True)
                   .limit(1).execute())
        return str(row["user_id"]) if row else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_groups.activation_failed", error=str(exc)[:160])
        return None


def names_for(db: Any, user_ids: List[str]) -> Dict[str, str]:
    """user_id -> username. Never display_name: it holds real legal names."""
    ids = [u for u in dict.fromkeys(user_ids) if u]
    if not ids:
        return {}
    try:
        res = db.table("user_profiles").select("user_id, username").in_("user_id", ids).execute()
        return {str(r["user_id"]): (r.get("username") or "").strip()
                for r in (getattr(res, "data", None) or []) if (r.get("username") or "").strip()}
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_groups.names_failed", error=str(exc)[:160])
        return {}


def sync_participants(db: Any, group: Dict[str, Any], participants: List[str],
                      known: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Record anyone a human added in Messages. Never marks anyone as gone: a
    payload's participant list is not documented as complete."""
    have = {m["phone_number"] for m in known}
    added = []
    for phone in humans(participants):
        if phone in have:
            continue
        row = {"group_id": group["id"], "phone_number": phone,
               "user_id": activation_for(db, phone), "invited_via": "added"}
        try:
            db.table("eli_group_members").insert(row).execute()
            added.append({**row, "role": "member", "joined_at": None, "left_at": None})
        except Exception as exc:  # noqa: BLE001
            logger.info("eli_groups.member_insert_skipped", error=str(exc)[:120])
    return known + added


# ── joining (a 1:1 text "JOIN CODE") ─────────────────────────────────────────

INTRO = ("Hi all, I'm Eli. Say my name when you want me: a question, an idea, where "
         "your challenges stand, or something to log. Everyone here sees my answers, "
         "so I bring up your own health only when you ask me yourself.")


async def join(db: Any, client: Any, phone: str, code: str) -> str:
    """Handle 'JOIN CODE' sent 1:1. Returns the reply for that person."""
    user_id = activation_for(db, phone)
    try:
        out = db.rpc("fn_eli_group_join", {"p_code": code, "p_phone": phone,
                                           "p_user": user_id}).execute().data or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_groups.join_failed", error=str(exc)[:160])
        return "I couldn't open that invitation just now. Try again in a minute."

    if not out.get("ok"):
        return {
            "no_group": "I don't recognise that code. Check it with whoever invited you.",
            "paused": "That group chat is paused right now, so I can't add you yet.",
            "club_only": ("That group chat is for the club's members. Join the club in the "
                          "app and link this number to your account first."),
            "full": "That group chat is full.",
        }.get(out.get("reason"), "I couldn't add you to that group chat.")

    label = out.get("name") or "the group chat"
    if out.get("already"):
        return f"You're already in {label}."

    sb_id = out.get("sendblue_group_id")
    if sb_id:
        if await client.add_to_group(sb_id, phone):
            return f"You're in {label}. You'll see the thread in Messages now."
        _undo_join(db, out["group_id"], phone)
        return ("I couldn't add you. Group chats with me need iMessage on this number.")

    numbers = [n for n in out.get("numbers") or [] if n]
    if getattr(settings, "SENDBLUE_GROUP_CREATE", False):
        if len(numbers) >= 2:
            sent = await client.send_group_message(INTRO, numbers=numbers)
            new_id = sent.get("group_id") if isinstance(sent, dict) else None
            if new_id:
                _bind(db, out["group_id"], new_id)
                store(db, out["group_id"], "eli", INTRO)
                return f"You're in {label}. I've started the thread in Messages."
            logger.warning("eli_groups.create_failed", group_id=out["group_id"])
        return f"You're in {label}. The thread starts as soon as I can open it."

    # Adoption mode: the owner starts it in Messages. Tell them who joined.
    owner_phone = _owner_phone(db, out["group_id"])
    if owner_phone and owner_phone != phone:
        who = names_for(db, [user_id]).get(user_id or "") if user_id else None
        await client.send_message(owner_phone, (
            f"{who or 'Someone new'} joined {label}. Start a group in Messages with them "
            f"and this number, then say hi to me there."))
    return f"You're in {label}. You'll be added to the thread in Messages shortly."


def _bind(db: Any, group_id: str, sb_id: str) -> None:
    db.table("eli_groups").update({"sendblue_group_id": sb_id, "status": "active",
                                   "updated_at": _now()}).eq("id", group_id).execute()


def _undo_join(db: Any, group_id: str, phone: str) -> None:
    try:
        db.table("eli_group_members").update({"left_at": _now()}) \
            .eq("group_id", group_id).eq("phone_number", phone).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_groups.undo_failed", error=str(exc)[:160])


def _owner_phone(db: Any, group_id: str) -> Optional[str]:
    row = _one(db.table("eli_group_members").select("phone_number")
               .eq("group_id", group_id).eq("role", "owner").limit(1).execute())
    return row["phone_number"] if row else None


# ── a group_id we have never seen ────────────────────────────────────────────

UNSUPPORTED = ("Hi, I'm Eli. Group chats with me are part of Entropy Plus, and nobody "
               "here has it yet, so I'll stay quiet. Text me 1:1 any time.")


def adopt(db: Any, sb_id: str, participants: List[str]) -> Optional[Dict[str, Any]]:
    """Bind an unseen iMessage group to an eli_groups row, or make one.

    1. A pending group whose owner and every joiner are in this thread: the
       group the owner was told to start.
    2. Else a Plus member with a linked handset is in it: a new 'friends' group.
    3. Else an 'unsupported' row, so the notice is sent once, not per message.
    """
    people = humans(participants)
    present = set(people)
    owners = {}
    for phone in people:
        uid = activation_for(db, phone)
        if uid:
            owners[phone] = uid

    for phone, uid in owners.items():
        res = (db.table("eli_groups").select("id, created_at").eq("owner_id", uid)
               .eq("status", "pending").is_("sendblue_group_id", "null")
               .order("created_at", desc=True).execute())
        for g in getattr(res, "data", None) or []:
            joined = {m["phone_number"] for m in members(db, g["id"])
                      if m.get("joined_at") and not m.get("left_at")}
            if joined and joined <= present:
                _bind(db, g["id"], sb_id)
                return _one(db.table("eli_groups").select("*").eq("id", g["id"]).execute())

    for phone, uid in owners.items():
        if not plus_active(db, uid):
            continue
        code = db.rpc("fn_eli_group_code", {}).execute().data
        row = _one(db.table("eli_groups").insert({
            "owner_id": uid, "kind": "friends", "sendblue_group_id": sb_id,
            "join_code": code, "status": "active"}).execute())
        if row:
            db.table("eli_group_members").insert({
                "group_id": row["id"], "phone_number": phone, "user_id": uid,
                "role": "owner", "invited_via": "added", "joined_at": _now()}).execute()
        return row

    code = db.rpc("fn_eli_group_code", {}).execute().data
    return _one(db.table("eli_groups").insert({
        "kind": "friends", "sendblue_group_id": sb_id, "join_code": code,
        "status": "unsupported"}).execute())


# ── what Eli may say in a group ──────────────────────────────────────────────
#
# Two tiers (eg2):
#   everyone   username, clubs people here share, challenges people here share
#              with done today / days counted / rank - what those people can
#              already see about each other.
#   by choice  goals, today's plan progress and today's health, only for a
#              member who switched share_health on for THIS group.

_SHARE_ON = re.compile(
    r"^(?:please\s+)?(?:start\s+)?shar(?:e|ing)\s+my\s+(?:stats|data|health|numbers)"
    r"(?:\s+(?:here|with\s+(?:the\s+)?(?:group|everyone|you\s+all)))?\s*[.!]?$", re.I)
_SHARE_OFF = re.compile(
    r"^(?:please\s+)?(?:stop|don'?t|do\s+not)\s+shar(?:e|ing)\s+my\s+(?:stats|data|health|numbers)\b", re.I)


def sharing_command(text: str) -> Optional[bool]:
    """'Eli, share my stats here' -> True; 'Eli stop sharing my stats' -> False.
    Anchored, so 'show me my stats' is a question, not a switch."""
    t = strip_name(text)
    if _SHARE_OFF.match(t):
        return False
    if _SHARE_ON.match(t):
        return True
    return None


def shared_challenges(db: Any, group_members: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Challenges at least two people in this group are both in, with only
    those people on them: done today, days counted, rank. Board facts the
    challenge already shows its members; nothing about anyone outside the group.

    [{title, people: {user_id: {done, days, rank, of}}}]"""
    in_group = {str(m["user_id"]) for m in group_members if m.get("user_id") and not m.get("left_at")}
    if len(in_group) < 2:
        return []
    out: Dict[str, Dict[str, Any]] = {}
    for anchor in list(in_group)[:MAX_ANCHORS]:
        try:
            chs = db.rpc("fn_challenge_people", {"p_viewer": anchor}).execute().data or []
        except Exception as exc:  # noqa: BLE001
            logger.info("eli_groups.challenges_failed", error=str(exc)[:120])
            continue
        for c in chs:
            if not isinstance(c, dict):
                continue
            others = [p for p in c.get("people") or [] if str(p.get("user_id")) in in_group]
            if not others:
                continue
            row = out.setdefault(str(c.get("id")), {"id": str(c.get("id")), "title": c.get("title"),
                                                    "people": {}})
            for p in others:
                row["people"].setdefault(str(p["user_id"]), {"done": bool(p.get("done_today"))})
            # The anchor is in it too; fn_challenge_people lists only the others.
            row["people"].setdefault(anchor, {"done": None})
    rows = [c for c in out.values() if len(c["people"]) >= 2]
    if rows:
        try:
            targets = {str(g["id"]): g.get("target") or {} for g in
                       (db.table("club_goals").select("id, target")
                        .in_("id", [c["id"] for c in rows]).execute().data or [])}
        except Exception as exc:  # noqa: BLE001
            logger.info("eli_groups.targets_failed", error=str(exc)[:120])
            targets = {}
        for c in rows:
            c["about"] = describe_target(targets.get(c["id"]) or {})

    # Days counted and rank, read the way a fellow member sees them.
    for uid in {u for c in rows for u in c["people"]}:
        viewer = next((v for c in rows if uid in c["people"] for v in c["people"] if v != uid), None)
        if not viewer:
            continue
        try:
            prog = db.rpc("fn_contact_progress", {"p_viewer": viewer, "p_subject": uid}).execute().data or []
        except Exception as exc:  # noqa: BLE001
            logger.info("eli_groups.progress_failed", error=str(exc)[:120])
            continue
        by_title = {p.get("challenge"): p for p in prog if isinstance(p, dict) and p.get("challenge")}
        for c in rows:
            p = by_title.get(c["title"])
            if p and uid in c["people"]:
                c["people"][uid].update(done=bool(p.get("done_today")), days=p.get("days_counted"),
                                        rank=p.get("rank"), of=p.get("members"))
    return rows


_METRIC_WORDS = {
    "water": "water every day", "calories": "hitting their calorie target",
    "steps": "daily steps", "sleep": "sleep", "protein": "protein target",
}


def describe_target(t: Dict[str, Any]) -> str:
    """A challenge's rules in words: what counts, and when it ends."""
    from datetime import date  # noqa: PLC0415
    kind = t.get("metric_type") or ""
    if kind == "habit":
        what = "habits: " + ", ".join(h.get("name", "") for h in t.get("habits") or [] if h.get("name"))
    elif kind == "workout_sessions":
        what = (f"{(t.get('category_label') or 'workout').lower()} {t.get('days_per_week') or t.get('weekly_goal') or '?'}"
                f" days a week, {t.get('min_session') or 15}+ min")
    elif kind == "sunlight":
        what = f"{t.get('day_threshold') or 15}+ min of sunlight a day"
    else:
        what = _METRIC_WORDS.get(kind, kind.replace("_", " ") or "a daily goal")
    end = t.get("end_date")
    if not end and t.get("start_date") and t.get("weeks"):
        try:
            end = (date.fromisoformat(t["start_date"]) + timedelta(days=7 * int(t["weeks"]) - 1)).isoformat()
        except (TypeError, ValueError):
            end = None
    return what + (f"; ends {end}" if end else "")


def clubs_in_common(db: Any, user_ids: List[str]) -> List[Dict[str, Any]]:
    """[{name, people: [user_id]}] for clubs two or more people here are in."""
    ids = [u for u in dict.fromkeys(user_ids) if u]
    if len(ids) < 2:
        return []
    try:
        rows = (db.table("club_members").select("user_id, club_id, status")
                .in_("user_id", ids).execute().data or [])
    except Exception as exc:  # noqa: BLE001
        logger.info("eli_groups.clubs_failed", error=str(exc)[:120])
        return []
    by_club: Dict[str, List[str]] = {}
    for r in rows:
        if (r.get("status") or "active") == "active":
            by_club.setdefault(str(r["club_id"]), []).append(str(r["user_id"]))
    shared = {cid: sorted(set(us)) for cid, us in by_club.items() if len(set(us)) >= 2}
    if not shared:
        return []
    try:
        names = {str(c["id"]): c.get("name") for c in
                 (db.table("clubs").select("id, name").in_("id", list(shared)).execute().data or [])}
    except Exception:  # noqa: BLE001
        names = {}
    return [{"name": names.get(cid) or "a club", "people": us} for cid, us in shared.items()]


def _num(v: Any, fmt: str) -> Optional[str]:
    try:
        return fmt.format(float(v)) if v is not None else None
    except (TypeError, ValueError):
        return None


def health_line(ctx: Any) -> str:
    """Today, from the same UserContext the 1:1 assistant reads."""
    bits = []
    goals = [g for g in (getattr(ctx, "primary_goals", None) or []) if g]
    if goals:
        bits.append("goals " + ", ".join(str(g).replace("_", " ") for g in goals[:4]))
    if getattr(ctx, "tasks_total", 0):
        bits.append(f"plan {ctx.tasks_completed}/{ctx.tasks_total} done")
    for label, attr, fmt, unit in (
        ("sleep", "sleep_duration_hours", "{:.1f}", "h"),
        ("sleep performance", "sleep_performance_pct", "{:.0f}", "%"),
        ("recovery", "recovery_score", "{:.0f}", "%"),
        ("HRV", "hrv_rmssd", "{:.0f}", " ms"),
        ("resting HR", "rhr", "{:.0f}", ""),
        ("steps", "daily_steps", "{:,.0f}", ""),
        ("strain", "daily_strain", "{:.1f}", ""),
    ):
        v = _num(getattr(ctx, attr, None), fmt)
        if v is not None:
            bits.append(f"{label} {v}{unit}")
    trend = getattr(ctx, "recovery_trend", None)
    if trend:
        bits.append(f"recovery trend {trend}")
    return "; ".join(bits) or "nothing recorded today yet"


def week_line(summary: Dict[str, Any]) -> Optional[str]:
    """The last 7 days, from trends.summarise: every number computed there, with
    its coverage, so the model never averages anything itself."""
    bits = []
    r = summary.get("readiness") or {}
    if r.get("average") is not None:
        bits.append(f"readiness avg {r['average']:.0f} ({r['days_with_data']}/{r['days_asked']} days"
                    + (f", {r['direction']}" if r.get("direction") else "") + ")")
    missing = []
    for m in summary.get("metrics") or []:
        if m.get("no_data") or not m.get("average_text"):
            missing.append(str(m.get("label") or m.get("metric") or "?"))
            continue
        label = "" if str(m["label"]).split()[-1] in str(m["average_text"]) else f"{m['label']} "
        s = f"{label}avg {m['average_text']} ({m['days_with_data']}/{m['days_asked']} days"
        if m.get("vs_usual") in ("above", "below"):
            s += f", {m['vs_usual']} their usual {m.get('their_usual')}"
        bits.append(s + ")")
    if missing:
        # Said outright, so a gap reads as "not recorded", never as "not shared".
        bits.append("no readings this week for " + ", ".join(missing))
    return "; ".join(bits) or None


async def health_for(user_ids: List[str]) -> Dict[str, str]:
    """user_id -> today's health and the last 7 days, for members who share it here."""
    import asyncio  # noqa: PLC0415
    from app.core.database import get_user_local_date  # noqa: PLC0415
    from app.services import trends  # noqa: PLC0415
    from app.services.assistant_tools import _readiness_window  # noqa: PLC0415
    from app.services.message_dispatch import _context_service  # noqa: PLC0415

    async def today_of(uid: str) -> Optional[str]:
        try:
            day, _ = get_user_local_date(uid)
            return health_line(await _context_service.fetch(uid, day))
        except Exception as exc:  # noqa: BLE001
            logger.info("eli_groups.health_failed", error=str(exc)[:120])
            return None

    async def week_of(uid: str) -> Optional[str]:
        try:
            payload = await _readiness_window(uid, 7)
            return week_line(trends.summarise(payload, 7)) if payload else None
        except Exception as exc:  # noqa: BLE001
            logger.info("eli_groups.week_failed", error=str(exc)[:120])
            return None

    async def one(uid: str) -> tuple:
        today, week = await asyncio.gather(today_of(uid), week_of(uid))
        parts = [f"today: {today}" if today else None, f"last 7 days: {week}" if week else None]
        return uid, " | ".join(p for p in parts if p) or None

    got = await asyncio.gather(*(one(u) for u in user_ids))
    return {u: line for u, line in got if line}


def context_block(group: Dict[str, Any], group_members: List[Dict[str, Any]],
                  names: Dict[str, str], challenges: List[Dict[str, Any]],
                  club_name: Optional[str], common_clubs: Optional[List[Dict[str, Any]]] = None,
                  health: Optional[Dict[str, str]] = None) -> str:
    health = health or {}
    kind = group.get("kind") or "friends"
    # The date, so "ends 2026-10-27" means something to the model.
    lines = [f"Today is {datetime.now(timezone.utc).date().isoformat()} (UTC).\n\n## This group\nA {kind} group chat"
             + (f" for the club {club_name}" if club_name else "")
             + (f', named "{group["name"]}"' if group.get("name") else "") + "."]
    people, private = [], []
    for m in group_members:
        if m.get("left_at"):
            continue
        uid = str(m.get("user_id") or "")
        who = names.get(uid) or ("a member" if uid else "a guest without an account")
        people.append(who + (" (shares their health here)" if uid in health else ""))
        if uid and uid not in health:
            private.append(who)
    lines.append("People here: " + ", ".join(people) + ".")

    if common_clubs:
        lines.append("\n## Clubs people here share")
        for c in common_clubs[:6]:
            lines.append(f"- {c['name']}: " + ", ".join(names.get(u, "a member") for u in c["people"]))

    if challenges:
        lines.append("\n## Challenges people here share")
        for c in challenges[:8]:
            bits = []
            for uid, p in c["people"].items():
                who = names.get(uid) or "a member"
                done = p.get("done")
                s = ("today's goal met" if done else "today's goal not met yet" if done is False
                     else "in it")
                if p.get("days") is not None:
                    s += f", {p['days']} days counted so far"
                if p.get("rank"):
                    s += f", overall rank {p['rank']}" + (f" of {p['of']}" if p.get("of") else "")
                bits.append(f"{who}: {s}")
            about = f" ({c['about']})" if c.get("about") else ""
            lines.append(f"- {c['title']}{about}: " + "; ".join(bits))

    if health:
        lines.append("\n## Shared by choice")
        for uid, line in health.items():
            lines.append(f"- {names.get(uid) or 'a member'}: {line}")
    if private:
        lines.append("\nNot sharing their health here: " + ", ".join(private)
                     + '. They can say "Eli, share my stats here" to change that.')
    return "\n".join(lines)


SYSTEM = """You are Eli, Entropy's health and habits assistant, in an iMessage group chat.

Several people share this thread. You were just addressed. Reply to the person who
spoke, in one to three short sentences, plain text (iMessage shows no markdown).

Rules:
- Use only the facts in the context below. Clubs and challenges are known for
  everyone here. Health data (goals, plan, sleep, recovery, HRV, steps, strain) is
  known ONLY for people under "Shared by choice"; for anyone else, never state or
  guess it - say they can share it with "Eli, share my stats here".
- For someone under "Shared by choice", a number that isn't there was not
  recorded: say so ("no sleep logged this week") and never ask them to share again.
- Say only what the facts say. "Today's goal not met yet" does NOT mean they logged
  nothing or are at zero - it means the day isn't done. Overall rank is the standing
  across the whole challenge, not today. If a fact you need isn't there, say so.
- Compare and celebrate kindly; never shame someone for being behind or not done.
  Asked to compare ("who's had the better week?"), answer it: name one real win for
  each person from the facts (only shared data), then a light verdict or a tie.
  Don't dodge with "it depends".
- Ideas should be healthy, specific and doable together: a walk, a workout, a meal
  they cook, getting outside, an early night. Tie them to what you can see (a shared
  challenge, someone's low recovery or short sleep). No sugary drinks, alcohol or
  junk food as suggestions.
- Talk like a friend in the thread: use a name only when it helps say who you mean,
  not at the end of every reply. No medical diagnoses. Never mention phone numbers.
- If the message isn't really for you, a short friendly line is enough."""


ROUTER = """Classify one message sent to a health assistant in a group chat.

"write": it asks to log, record, change, cancel or set something for the sender
  (water, a meal, weight, a workout, sleep, a reminder, their plan), or to log a
  meal for other people ("log it for Priya too", "same for @sam", "log dinner for
  all of us").
"own": it asks about the sender's OWN data: their sleep, recovery, weight, meals,
  steps, workouts, plan or progress.
"group": anything else - general questions, ideas, the group, a challenge or who is
  ahead, or someone else.

Reply with JSON only: {"kind": "write"} or {"kind": "own"} or {"kind": "group"}."""

#: Added to ROUTER in a chat that belongs to one challenge. Everyone in it already
#: sees each other's standing there, so "my status" means that, not health data.
ROUTER_CHALLENGE = """

This chat belongs to one challenge, and everyone in it already sees each other's
standing in it. A question about the sender's standing, status, rank, place, score,
streak, days done or what's left IN THIS CHALLENGE ("what's my status", "how am I
doing", "where do I stand", "am I winning") is "group". It is "own" only when it asks
for personal health or logs (sleep, recovery, weight, meals, heart rate) or their
plan outside this challenge."""


def answering_a_meal(db: Any, user_id: str) -> bool:
    """They have a meal draft from the last few minutes (the 1:1 rule)."""
    from app.services.message_dispatch import _fresh_draft  # noqa: PLC0415

    return _fresh_draft(user_id, db)


async def route(text: str, chat_kind: Optional[str] = None) -> str:
    """write / own / group. [chat_kind] 'challenge' tells the router the chat is
    one challenge's, where the sender's standing in it is shared, not private."""
    from app.services.gemini_client import FLASH_LITE, extract_json, get_client, make_config  # noqa: PLC0415
    import asyncio  # noqa: PLC0415

    system = ROUTER + (ROUTER_CHALLENGE if chat_kind == "challenge" else "")
    config = make_config(system_instruction=system, json_mode=True,
                         temperature=0.0, max_tokens=40, thinking_budget=0)
    try:
        try:
            resp = await get_client().aio.models.generate_content(
                model=FLASH_LITE, contents=text, config=config)
        except Exception as exc:  # noqa: BLE001
            # Vertex 429s under load; one retry clears most, as in assistant._generate.
            if "429" not in str(exc) and "RESOURCE_EXHAUSTED" not in str(exc):
                raise
            await asyncio.sleep(2.0)
            resp = await get_client().aio.models.generate_content(
                model=FLASH_LITE, contents=text, config=config)
        kind = str((extract_json(resp.text or "") or {}).get("kind") or "")
        return kind if kind in ("write", "own", "group") else "own"
    except Exception as exc:  # noqa: BLE001
        # Unsure is "own": without sharing that is a reply in the sender's own
        # thread, never their data in front of the group.
        logger.warning("eli_groups.router_failed", error=str(exc)[:160])
        return "own"


async def group_answer(text: str, sender_name: str, block: str,
                       history: List[Dict[str, Any]], names_by_phone: Dict[str, str],
                       system: Optional[str] = None) -> Optional[str]:
    from google.genai import types  # noqa: PLC0415
    from app.services.gemini_client import FLASH, get_client, make_config  # noqa: PLC0415

    contents: list = []
    for h in reversed(history):  # oldest first
        if h.get("role") == "eli":
            contents.append(types.Content(role="model", parts=[types.Part(text=h["content"])]))
        else:
            who = names_by_phone.get(h.get("from_number") or "", "Someone")
            contents.append(types.Content(role="user", parts=[types.Part(text=f"{who}: {h['content']}")]))
    contents.append(types.Content(role="user", parts=[types.Part(text=f"{sender_name}: {text}")]))
    try:
        resp = await get_client().aio.models.generate_content(
            model=FLASH, contents=contents,
            config=make_config(system_instruction=(system or SYSTEM) + "\n\n" + block,
                               temperature=0.5, max_tokens=400, thinking_budget=0))
        return (resp.text or "").strip() or None
    except Exception as exc:  # noqa: BLE001
        logger.error("eli_groups.generate_failed", error=str(exc)[:200])
        return None


async def build_context(db: Any, group: Dict[str, Any], group_members: List[Dict[str, Any]],
                        names: Dict[str, str]) -> str:
    """Everything Eli may know in this group, as one prompt block."""
    live = [m for m in group_members if not m.get("left_at")]
    uids = [str(m["user_id"]) for m in live if m.get("user_id")]
    # Sharing here is not AI consent: only a member who said yes to AI has
    # their health handed to the model.
    sharers = [str(m["user_id"]) for m in live if m.get("user_id") and m.get("share_health")
               and ai_consent.granted(str(m["user_id"]))]
    club_name = None
    if group.get("club_id"):
        row = _one(db.table("clubs").select("name").eq("id", group["club_id"]).limit(1).execute())
        club_name = (row or {}).get("name")
    return context_block(group, live, names, shared_challenges(db, live), club_name,
                         clubs_in_common(db, uids), await health_for(sharers) if sharers else {})


# ── one inbound group message ────────────────────────────────────────────────

#: personal(user_id, phone, text) runs the sender's 1:1 assistant (with its
#: logging tools) and returns what it would have said, for the group to see.
PersonalFn = Callable[[str, str, str], Awaitable[Optional[str]]]


GROUP_AI_OFF = ("AI features are off for your account, so I can't answer you here. "
                "Text me AI ON 1:1 to turn them back on.")


async def _say(db: Any, client: Any, group: Dict[str, Any], sb_id: str, msg: str) -> None:
    await client.send_group_message(msg, group_id=sb_id)
    store(db, group["id"], "eli", msg)


async def handle(body: Dict[str, Any], db: Any, client: Any,
                 personal: PersonalFn, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Eli is part of the group, like Meta AI or Muse in a group text: every
    answer goes to the group. A log or reminder runs through `personal(user_id,
    phone, text)` (the webhook's 1:1 dispatch, with its tools) and its reply is
    posted in the group; a question about the sender's own data is answered
    with it. Anyone else's goals and health only if they shared them here."""
    now = now or datetime.now(timezone.utc)
    sb_id = (body.get("group_id") or "").strip()
    sender = (body.get("from_number") or "").strip()
    text = (body.get("content") or "").strip()
    participants = body.get("participants") or []

    group = group_by_sendblue(db, sb_id)
    if not group:
        group = adopt(db, sb_id, participants)
        if not group:
            return {"status": "group_unbound"}
        if group.get("status") == "unsupported":
            await client.send_group_message(UNSUPPORTED, group_id=sb_id)
            return {"status": "group_unsupported"}
        if group.get("status") != "active":
            return {"status": "group_unbound"}
        group_members = sync_participants(db, group, participants, members(db, group["id"]))
        if not recent(db, group["id"], 1):
            await _say(db, client, group, sb_id, INTRO)
    else:
        if group.get("status") in ("closed", "unsupported"):
            return {"status": f"group_{group['status']}"}
        group_members = sync_participants(db, group, participants, members(db, group["id"]))

    me = next((m for m in group_members if m["phone_number"] == sender), None)
    if me and me.get("left_at"):
        return {"status": "group_muted_member"}

    history = recent(db, group["id"])
    store(db, group["id"], "member", text or "[attachment]", sender, (me or {}).get("user_id"))

    if text.lower() in _STOP:
        db.table("eli_group_members").update({"left_at": _now()}) \
            .eq("group_id", group["id"]).eq("phone_number", sender).execute()
        if me and me.get("role") == "owner":
            db.table("eli_groups").update({"status": "closed"}).eq("id", group["id"]).execute()
            await _say(db, client, group, sb_id, "Okay, I'm stepping out of this group. Bye for now.")
        else:
            await _say(db, client, group, sb_id, "Okay, I won't reply to you here any more.")
        return {"status": "group_left"}

    if not text or not (is_named(text) or is_follow_up(history, sender, now)):
        return {"status": "group_listened"}

    if not plus_active(db, group.get("owner_id")):
        last = _ts(group.get("paused_notice_at"))
        if not last or now - last >= PAUSED_NOTICE_EVERY:
            await client.send_group_message("I'm paused in this group until its Entropy Plus is back on.",
                                            group_id=sb_id)
            db.table("eli_groups").update({"paused_notice_at": now.isoformat()}) \
                .eq("id", group["id"]).execute()
        return {"status": "group_paused"}

    if replies_today(db, group["id"]) >= int(getattr(settings, "ELI_GROUP_DAILY", 200)):
        return {"status": "group_cap"}

    question = strip_name(text)
    uids = [str(m["user_id"]) for m in group_members if m.get("user_id")]
    names = names_for(db, uids)
    sender_uid = str((me or {}).get("user_id") or "") or activation_for(db, sender)
    sender_name = names.get(sender_uid or "", "") or ("A member" if sender_uid else "A guest")

    share = sharing_command(text)
    if share is not None:
        if not (me and sender_uid):
            await _say(db, client, group, sb_id,
                       "I only hold health data for people with an Entropy account. Text me 1:1 to set one up.")
            return {"status": "group_share_guest"}
        db.table("eli_group_members").update({"share_health": share}) \
            .eq("group_id", group["id"]).eq("phone_number", sender).execute()
        me["share_health"] = share
        await _say(db, client, group, sb_id,
                   f"Done, {sender_name}. Anyone here can ask me about your goals and health (today and this week)."
                   if share else
                   f"Done, {sender_name}. I'll use your health here only when you ask me yourself.")
        return {"status": "group_sharing_on" if share else "group_sharing_off"}

    # AI consent, as in the 1:1 thread (ai_consent.py): a member who said no
    # gets no AI here either; one never asked is consenting by texting Eli, and
    # is told so in their own thread, not in front of the group.
    if sender_uid:
        refusal, disclose = ai_consent.for_inbound(sender_uid)
        if refusal == ai_consent.DECLINED_REPLY:
            await _say(db, client, group, sb_id, GROUP_AI_OFF)
            return {"status": "group_ai_off"}
        if refusal:
            return {"status": "group_no_reply"}
        if disclose:
            await client.send_message(sender, ai_consent.DISCLOSURE)

    kind = await route(question)
    # "yes" to "Good to log?" or "Log it for them?" reads as chat to the router,
    # which sees one message. Eli just asked this sender, and they have a meal
    # waiting, so it is the answer and goes back to their own assistant.
    if (kind != "write" and sender_uid and is_follow_up(history, sender, now)
            and answering_a_meal(db, sender_uid)):
        kind = "write"
    if kind in ("write", "own") and not sender_uid:
        await _say(db, client, group, sb_id,
                   "That one needs your own data. Text me 1:1 at this number and I'll set you up.")
        return {"status": "group_guest"}
    if kind == "write":
        said = await personal(sender_uid, sender, question)
        if not said:
            return {"status": "group_no_reply"}
        await _say(db, client, group, sb_id, said)
        return {"status": "group_logged"}
    if kind == "own" and me is not None:
        # Asked in the group: the sender's own data is theirs to share, for this answer.
        me = {**me, "share_health": True}
        group_members = [me if m.get("phone_number") == sender else m for m in group_members]

    block = await build_context(db, group, group_members, names)
    by_phone = {m["phone_number"]: names.get(str(m.get("user_id") or ""), "A guest")
                for m in group_members}
    reply = await group_answer(question, sender_name, block, history, by_phone)
    if not reply:
        return {"status": "group_no_reply"}
    await _say(db, client, group, sb_id, reply)
    return {"status": "group_answered"}
