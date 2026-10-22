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
           .select("phone_number, user_id, role, invited_via, joined_at, left_at")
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

INTRO = ("Hi all, I'm Eli. Say my name when you want me, for a question, an idea "
         "or where your challenges stand. Anything about one person's own data I "
         "answer in their own thread with me, never here.")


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

def shared_challenges(db: Any, group_members: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Challenges at least two people in this group are both in, with only
    those people on them. Board facts the challenge already shows its members:
    who is done today. Nothing about anyone outside the group."""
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
            others = [p for p in c.get("people") or [] if str(p.get("user_id")) in in_group]
            if not others:
                continue
            row = out.setdefault(str(c.get("id")), {"title": c.get("title"), "people": {}})
            for p in others:
                row["people"][str(p["user_id"])] = bool(p.get("done_today"))
            # The anchor is in it too; fn_challenge_people lists only the others.
            row["people"].setdefault(anchor, None)
    return [c for c in out.values() if len(c["people"]) >= 2]


def context_block(group: Dict[str, Any], group_members: List[Dict[str, Any]],
                  names: Dict[str, str], challenges: List[Dict[str, Any]],
                  club_name: Optional[str]) -> str:
    kind = group.get("kind") or "friends"
    lines = [f"## This group\nA {kind} group chat"
             + (f" for the club {club_name}" if club_name else "")
             + (f', named "{group["name"]}"' if group.get("name") else "") + "."]
    people = []
    for m in group_members:
        if m.get("left_at"):
            continue
        uid = str(m.get("user_id") or "")
        people.append(names.get(uid) or ("a member" if uid else "a guest without an account"))
    lines.append("People here: " + ", ".join(people) + ".")
    if challenges:
        lines.append("\n## Challenges people here share (done today?)")
        for c in challenges[:8]:
            bits = []
            for uid, done in c["people"].items():
                who = names.get(uid) or "a member"
                bits.append(f"{who}: {'done' if done else 'not yet' if done is False else 'in it'}")
            lines.append(f"- {c['title']}: " + "; ".join(bits))
    return "\n".join(lines)


SYSTEM = """You are Eli, Entropy's health and habits assistant, in an iMessage group chat.

Several people share this thread. You were just addressed. Reply to the person who
spoke, in one to three short sentences, plain text (iMessage shows no markdown).

Rules:
- Never state, guess or summarise any one person's own health data (sleep, weight,
  meals, vitals, workouts, plans, medications) here, even if asked. Say that person
  can ask you in their own thread with you.
- What you may use: general health and habit knowledge, ideas for the group, and the
  challenge facts below (who is done today), which everyone in those challenges
  already sees.
- Encourage; never shame someone for not being done. No medical diagnoses.
- Use people's names as given. Never mention phone numbers.
- If the message isn't really for you, a short friendly line is enough."""


ROUTER = """Decide whether a message to a health assistant is PERSONAL.

PERSONAL means it is about the sender's OWN data or account: their sleep, weight,
meals, calories, vitals, workouts, steps, plan, tasks or reminders, or it asks to log,
record, change or remind something for them.

Not personal: general questions, ideas, questions about the group, about a challenge
or who is ahead, or about someone else.

Reply with JSON only: {"personal": true} or {"personal": false}."""


async def is_personal(text: str) -> bool:
    from app.services.gemini_client import FLASH_LITE, extract_json, get_client, make_config  # noqa: PLC0415
    try:
        resp = await get_client().aio.models.generate_content(
            model=FLASH_LITE, contents=text,
            config=make_config(system_instruction=ROUTER, json_mode=True,
                               temperature=0.0, max_tokens=40, thinking_budget=0))
        return bool((extract_json(resp.text or "") or {}).get("personal"))
    except Exception as exc:  # noqa: BLE001
        # Unsure is personal: the cost of a wrong guess is a reply in the
        # sender's own thread, not their data in front of the group.
        logger.warning("eli_groups.router_failed", error=str(exc)[:160])
        return True


async def group_answer(text: str, sender_name: str, block: str,
                       history: List[Dict[str, Any]], names_by_phone: Dict[str, str]) -> Optional[str]:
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
            config=make_config(system_instruction=SYSTEM + "\n\n" + block,
                               temperature=0.5, max_tokens=400, thinking_budget=0))
        return (resp.text or "").strip() or None
    except Exception as exc:  # noqa: BLE001
        logger.error("eli_groups.generate_failed", error=str(exc)[:200])
        return None


# ── one inbound group message ────────────────────────────────────────────────

PersonalFn = Callable[[str, str, str], Awaitable[None]]


async def handle(body: Dict[str, Any], db: Any, client: Any,
                 personal: PersonalFn, now: Optional[datetime] = None) -> Dict[str, Any]:
    """`personal(user_id, phone, text)` answers in the sender's own thread -
    the webhook passes its 1:1 dispatch, so a personal question in a group gets
    exactly the answer it would have got 1:1."""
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
        if group.get("status") == "active":
            known = sync_participants(db, group, participants, members(db, group["id"]))
            if not recent(db, group["id"], 1):
                await client.send_group_message(INTRO, group_id=sb_id)
                store(db, group["id"], "eli", INTRO)
            group_members = known
        else:
            return {"status": "group_unbound"}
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
            msg = "Okay, I'm stepping out of this group. Bye for now."
        else:
            msg = "Okay, I won't reply to you here any more."
        await client.send_group_message(msg, group_id=sb_id)
        store(db, group["id"], "eli", msg)
        return {"status": "group_left"}

    if not text or not (is_named(text) or is_follow_up(history, sender, now)):
        return {"status": "group_listened"}

    if not plus_active(db, group.get("owner_id")):
        last = _ts(group.get("paused_notice_at"))
        if not last or now - last >= PAUSED_NOTICE_EVERY:
            msg = "I'm paused in this group until its Entropy Plus is back on."
            await client.send_group_message(msg, group_id=sb_id)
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

    if await is_personal(question):
        if sender_uid:
            await personal(sender_uid, sender, question)
            msg = f"Answered you in our own thread, {sender_name}."
        else:
            msg = ("That one needs your own data. Text me 1:1 at this number "
                   "and I'll set you up.")
        await client.send_group_message(msg, group_id=sb_id)
        store(db, group["id"], "eli", msg)
        return {"status": "group_personal"}

    club_name = None
    if group.get("club_id"):
        row = _one(db.table("clubs").select("name").eq("id", group["club_id"]).limit(1).execute())
        club_name = (row or {}).get("name")
    block = context_block(group, group_members, names,
                          shared_challenges(db, group_members), club_name)
    by_phone = {m["phone_number"]: names.get(str(m.get("user_id") or ""), "A guest")
                for m in group_members}
    reply = await group_answer(question, sender_name, block, history, by_phone)
    if not reply:
        return {"status": "group_no_reply"}
    await client.send_group_message(reply, group_id=sb_id)
    store(db, group["id"], "eli", reply)
    return {"status": "group_answered"}
