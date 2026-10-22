"""
Eli in the app's own chats: challenge chats, club chats, group chats and DMs.

Spec: docs/2026-10-22-eli-group-chats.md ("In the app"). Schema: hos-energy-app
supabase/migrations/20261108_eg3_eli_in_app_chats.sql.

All of those are one model: `conversations` + `conversation_participants` +
`direct_messages`, drawn by one screen. The app sends a message the way it always
has, then calls POST /api/eli/chat-reply with its id. Everything below decides
from the database, not from what the app says:

  Tagged   "@Eli" in the message: Eli answers that message, once. Counts against
           the asker's own Eli allowance (eli_scan: 10 a day free, Plus unlimited).
  Added    conversations.eli_enabled, by a Plus member, whose Plus is still on:
           Eli answers every message except a bare ack ("ok", "thanks", 👍).
  Neither  nothing.

Same rules as the iMessage groups (eli_groups.py), which this reuses: clubs and
challenges people in the chat share are known for everyone; goals and health
only for someone who switched eli_share_health on for this chat. "write" and
"own" questions from a member who doesn't share are answered in their own Eli
chat in the app, and the chat hears only that it was.

Eli posts as a real account (ELI_USER_ID): direct_messages.sender_id is NOT NULL
and references auth.users. Never into a pending message request - the request
trigger would accept it on the member's behalf.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import structlog

from app.services import eli_groups

logger = structlog.get_logger(__name__)

ELI_USER_ID = "00000000-0000-4000-8000-0000000e1100"

#: The app calls right after sending. Older than this is not a live question.
ANSWER_WINDOW = timedelta(minutes=5)
HISTORY = 20

_TAG = re.compile(r"(?:^|[^\w@])@eli\b", re.I)
_TAG_STRIP = re.compile(r"(?:^|\s)@eli\b[\s,:!-]*", re.I)
_ACK = re.compile(
    r"^\s*(?:ok(?:ay)?|k+|kk|thanks?|thank\s+you|ty|thx|lol+|haha+|nice|cool|great|yes|yep|yeah|"
    r"no|nope|sure|got\s+it|sounds\s+good|will\s+do|on\s+it)[\s!.]*$", re.I)

APP_SYSTEM = eli_groups.SYSTEM.replace(
    "in an iMessage group chat.", "in a chat inside the Entropy app.").replace(
    "plain text (iMessage shows no markdown)", "plain text (the chat shows no markdown)")


def is_tagged(text: str) -> bool:
    return bool(_TAG.search(text or ""))


def is_ack(text: str) -> bool:
    """'ok', 'thanks!', '👍', '😂😂' - not worth an answer when Eli is just in the chat."""
    t = (text or "").strip()
    if not t:
        return True
    if not re.search(r"[A-Za-z0-9]", t):
        return True  # emoji or punctuation only
    return bool(_ACK.match(t))


def strip_tag(text: str) -> str:
    t = _TAG_STRIP.sub(" ", text or "").strip()
    return t or (text or "").strip()


def _one(res: Any) -> Optional[Dict[str, Any]]:
    rows = getattr(res, "data", None) or []
    return rows[0] if rows else None


def _ts(v: Any) -> Optional[datetime]:
    return eli_groups._ts(v)


def _kind_label(conv: Dict[str, Any]) -> str:
    if conv.get("goal_id"):
        return "challenge"
    if conv.get("club_id"):
        return "club"
    return "two-person" if conv.get("type") == "direct" else "group"


#: A second redirect for the same person this soon gets the short note: the
#: "share my stats" hint once is help, twice in a row reads like a broken bot.
REDIRECT_QUIET = timedelta(minutes=30)


def recently_redirected(db: Any, conversation_id: str, user_id: str, now: datetime) -> bool:
    try:
        rows = (db.table("direct_messages").select("id")
                .eq("conversation_id", conversation_id).eq("sender_id", ELI_USER_ID)
                .eq("attachment_metadata->>asked_by", user_id)
                .eq("attachment_metadata->>private", "true")
                .gte("created_at", (now - REDIRECT_QUIET).isoformat())
                .limit(1).execute().data)
        return bool(rows)
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_chats.redirect_lookup_failed", error=str(exc)[:160])
        return False


def private_note(sender_name: str, kind: str, repeat: bool) -> str:
    """What the chat sees when Eli answers someone in their own Eli chat. The app
    makes it a tap into that answer (attachment_metadata.eli_conversation_id)."""
    if repeat:
        return f"Answered you privately again, {sender_name}. Tap to open it."
    say = f"Answered you privately, {sender_name}. Tap to open it."
    if kind == "own":
        say += ' To have your stats answered here, say "@Eli share my stats here".'
    return say


def tag_uses_today(db: Any, user_id: str) -> int:
    start = datetime.now(timezone.utc) - timedelta(hours=24)
    try:
        res = (db.table("direct_messages").select("id", count="exact")
               .eq("sender_id", ELI_USER_ID).eq("attachment_metadata->>asked_by", user_id)
               .eq("attachment_metadata->>mode", "tag").gte("created_at", start.isoformat()).execute())
        return res.count or 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_chats.count_failed", error=str(exc)[:160])
        return 0


def _history(db: Any, conversation_id: str, before: str) -> List[Dict[str, Any]]:
    """Newest first, the shape eli_groups.group_answer takes."""
    res = (db.table("direct_messages")
           .select("sender_id, message_type, content, created_at, is_deleted")
           .eq("conversation_id", conversation_id).lt("created_at", before)
           .order("created_at", desc=True).limit(HISTORY).execute())
    out = []
    for m in getattr(res, "data", None) or []:
        if m.get("is_deleted") or m.get("message_type") not in ("text", "system") or not m.get("content"):
            continue
        sid = str(m.get("sender_id") or "")
        out.append({"role": "eli" if sid == ELI_USER_ID else "member",
                    "from_number": sid, "content": m["content"], "created_at": m.get("created_at")})
    return out


async def answer_privately(user_id: str, text: str) -> Optional[str]:
    """The member's own Eli chat in the app (surface 'hub'), as POST /api/eli/chat
    would answer it - with logging tools, because the asker is signed in."""
    from app.core.database import get_supabase, get_user_local_date  # noqa: PLC0415
    from app.services import assistant, eli_scan  # noqa: PLC0415

    db = get_supabase()
    today, _ = get_user_local_date(user_id)
    try:
        ctx = await eli_scan._context_service.fetch(user_id, today)
    except Exception as exc:  # noqa: BLE001
        logger.warning("eli_chats.private_context_failed", error=str(exc)[:160])
        ctx = None
    reply, _urls = await assistant.run(user_id, text, history=[], ctx=ctx, can_write=True,
                                       surface=eli_scan.surface_note("hub"))
    if not reply:
        return None
    conv = db.table("eli_conversations").insert({
        "user_id": user_id, "domain": "hub", "product_name": eli_scan.SURFACES["hub"],
        "product_snapshot": {}}).execute().data[0]
    for role, content in (("user", text), ("assistant", reply)):
        db.table("eli_messages").insert({"conversation_id": conv["id"], "user_id": user_id,
                                         "role": role, "content": content}).execute()
    return conv["id"]


def _post(db: Any, conversation_id: str, content: str, reply_to: str, asked_by: str,
          mode: str, extra: Optional[Dict[str, Any]] = None) -> Optional[str]:
    row = _one(db.table("direct_messages").insert({
        "conversation_id": conversation_id, "sender_id": ELI_USER_ID, "message_type": "text",
        "content": content, "reply_to_id": reply_to,
        "attachment_metadata": {"kind": "eli_reply", "asked_by": asked_by, "mode": mode, **(extra or {})},
    }).execute())
    return (row or {}).get("id")


#: One push per person per chat per minute - the app's own message debounce.
PUSH_EVERY = timedelta(seconds=60)
_last_push: Dict[tuple, datetime] = {}


def push_recipients(parts: List[Dict[str, Any]], asker: str, reply_text: str,
                    names: Dict[str, str], now: datetime) -> List[str]:
    """Who hears about Eli's answer: everyone in the chat but Eli and the asker
    (who is watching 'Eli is thinking'), not muted, not 'none', and for
    'mentions' only when the answer names them; at most once a minute each."""
    out = []
    low = (reply_text or "").lower()
    for p in parts:
        uid = str(p["user_id"])
        if uid in (ELI_USER_ID, asker) or p.get("is_muted"):
            continue
        pref = p.get("notification_preference") or "all"
        if pref == "none":
            continue
        if pref == "mentions" and not (names.get(uid) and names[uid].lower() in low):
            continue
        out.append(uid)
    return out


async def push_reply(conversation: Dict[str, Any], recipients: List[str], text: str,
                     now: Optional[datetime] = None) -> int:
    """Same endpoint and shape the app uses after a member's message
    (PushNotificationSchedulerService.triggerNewMessage); the database sends no
    chat pushes itself (notify_new_message is a no-op)."""
    import httpx  # noqa: PLC0415

    from app.core.config import settings  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)
    title = "Eli" + (f" in {conversation['name']}" if conversation.get("name") else "")
    headers = {"X-Service-Token": settings.NOTIFICATION_SERVICE_TOKEN} \
        if getattr(settings, "NOTIFICATION_SERVICE_TOKEN", "") else {}
    sent = 0
    for uid in recipients:
        key = (conversation["id"], uid)
        last = _last_push.get(key)
        if last and now - last < PUSH_EVERY:
            continue
        _last_push[key] = now
        try:
            async with httpx.AsyncClient(timeout=8.0) as c:
                r = await c.post(f"{settings.NOTIFICATION_API_URL.rstrip('/')}/api/v1/events/social/message",
                                 headers=headers,
                                 json={"user_id": uid, "sender_id": ELI_USER_ID, "sender_name": title,
                                       "conversation_id": conversation["id"], "message_preview": text})
            sent += r.status_code == 200
        except Exception as exc:  # noqa: BLE001
            logger.warning("eli_chats.push_failed", error=str(exc)[:140])
    return sent


async def reply(db: Any, user_id: str, conversation_id: str, message_id: str,
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """One message the app just sent. Returns {status, ...}; only 'answered'
    and 'private' put anything in the chat."""
    from app.services import eli_scan  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)
    msg = _one(db.table("direct_messages")
               .select("id, conversation_id, sender_id, message_type, content, created_at, is_deleted")
               .eq("id", message_id).limit(1).execute())
    if not msg or str(msg.get("conversation_id")) != conversation_id:
        return {"status": "no_message"}
    if str(msg.get("sender_id")) != user_id:
        return {"status": "not_yours"}
    if msg.get("is_deleted") or msg.get("message_type") != "text" or not msg.get("content"):
        return {"status": "skip"}
    sent = _ts(msg.get("created_at"))
    if not sent or now - sent > ANSWER_WINDOW:
        return {"status": "too_old"}

    conv = _one(db.table("conversations")
                .select("id, type, name, goal_id, club_id, request_status, eli_enabled, eli_enabled_by")
                .eq("id", conversation_id).limit(1).execute())
    if not conv:
        return {"status": "no_message"}
    if conv.get("request_status") == "pending":
        return {"status": "request_pending"}

    parts = (db.table("conversation_participants")
             .select("user_id, eli_share_health, left_at, is_muted, notification_preference")
             .eq("conversation_id", conversation_id).is_("left_at", "null").execute().data or [])
    me = next((p for p in parts if str(p["user_id"]) == user_id), None)
    if not me:
        return {"status": "not_in_chat"}

    text = msg["content"]
    tagged = is_tagged(text)
    added = bool(conv.get("eli_enabled")) and eli_groups.plus_active(db, conv.get("eli_enabled_by"))
    if not tagged and not added:
        return {"status": "not_for_eli"}
    if not tagged and is_ack(text):
        return {"status": "ack"}
    if _one(db.table("direct_messages").select("id").eq("sender_id", ELI_USER_ID)
            .eq("reply_to_id", message_id).limit(1).execute()):
        return {"status": "already"}

    if not eli_scan.ai_consent_granted(user_id):
        return {"status": "consent"}
    mode = "added" if added else "tag"
    if mode == "tag":
        used, limit, _plus = eli_scan.usage_today(user_id)
        if used + tag_uses_today(db, user_id) >= limit:
            return {"status": "limit"}

    members = [{"user_id": str(p["user_id"]), "phone_number": str(p["user_id"]),
                "share_health": bool(p.get("eli_share_health")), "left_at": None}
               for p in parts if str(p["user_id"]) != ELI_USER_ID]
    names = eli_groups.names_for(db, [m["user_id"] for m in members])
    sender_name = names.get(user_id) or "A member"
    question = strip_tag(text)

    share = eli_groups.sharing_command(question)
    if share is not None:
        db.table("conversation_participants").update({"eli_share_health": share}) \
            .eq("conversation_id", conversation_id).eq("user_id", user_id).execute()
        say = (f"Done, {sender_name}. I'll use your goals and health (today and this week) in this chat."
               if share else f"Done, {sender_name}. Your health stays in your own Eli chat from now on.")
        mid = _post(db, conversation_id, say, message_id, user_id, mode)
        return {"status": "sharing_on" if share else "sharing_off", "message_id": mid}

    kind = await eli_groups.route(question, _kind_label(conv))
    if kind == "write" or (kind == "own" and not me.get("eli_share_health")):
        conv_id = await answer_privately(user_id, question)
        if not conv_id:
            return {"status": "no_reply"}
        say = private_note(sender_name, kind, recently_redirected(db, conversation_id, user_id, now))
        mid = _post(db, conversation_id, say, message_id, user_id, mode,
                    {"eli_conversation_id": conv_id, "private": True})
        return {"status": "private", "message_id": mid, "eli_conversation_id": conv_id}

    group = {"id": conversation_id, "kind": _kind_label(conv), "name": conv.get("name"),
             "club_id": conv.get("club_id")}
    block = await eli_groups.build_context(db, group, members, names)
    history = _history(db, conversation_id, msg["created_at"])
    by_id = {m["user_id"]: names.get(m["user_id"], "A member") for m in members}
    answer = await eli_groups.group_answer(question, sender_name, block, history, by_id, system=APP_SYSTEM)
    if not answer:
        return {"status": "no_reply"}
    mid = _post(db, conversation_id, answer, message_id, user_id, mode)
    pushed = await push_reply(conv, push_recipients(parts, user_id, answer, names, now), answer, now)
    return {"status": "answered", "message_id": mid, "pushed": pushed}
