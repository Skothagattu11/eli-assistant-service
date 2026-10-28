"""Ask Eli about a scan — the app's endpoints.

    POST /api/eli/conversations                 start a chat about a scanned product
    POST /api/eli/conversations/{id}/messages   ask a question in it
    GET  /api/eli/conversations                 the member's recent Eli chats
    GET  /api/eli/conversations/{id}            one chat with its messages
    GET  /api/eli/usage                         questions used today and the limit
    POST /api/eli/chat-reply                    Eli in a challenge/club/group chat or DM

Members only (a bearer token); the subject is always the caller. Every model
call needs AI consent (user_profiles.ai_consent = 'granted', the same switch
the app shows) and stays within the daily allowance: FREE_DAILY questions, or
PLUS_DAILY with Plus (unlimited; PLUS_DAILY is only a fair-use ceiling). Over the limit the answer is 429 with `limit_reached`,
so the app can say so (and, on a US storefront only, offer Plus).
"""
from __future__ import annotations

import asyncio

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.auth import member_or_service
from app.core.database import get_supabase
from app.services import eli_media, eli_scan

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/eli", tags=["eli"])


def _member(caller: Optional[str] = Depends(member_or_service)) -> str:
    # A service key would leave no subject; Eli is for a signed-in member only.
    if not caller:
        raise HTTPException(status_code=401, detail="Sign in to talk to Eli")
    return caller


class Product(BaseModel):
    domain: str = Field("food", pattern="^(food|personal_care)$")
    barcode: Optional[str] = Field(None, max_length=64)
    name: Optional[str] = Field(None, max_length=200)
    brand: Optional[str] = Field(None, max_length=120)
    verdict: Optional[str] = Field(None, max_length=40)
    verdict_label: Optional[str] = Field(None, max_length=80)
    score: Optional[float] = None
    reasons: List[Dict[str, Any]] = Field(default_factory=list, max_length=12)
    nutrition: Optional[Dict[str, Any]] = None
    flags: Optional[List[str]] = Field(None, max_length=30)
    ingredients: Optional[str] = Field(None, max_length=3000)
    notes: Optional[str] = Field(None, max_length=500)


class StartBody(BaseModel):
    product: Product
    # The member's first question, typed in the app's quick-ask sheet. Without
    # one, Eli opens with the gist of the product.
    question: Optional[str] = Field(None, max_length=1000)


class Attachment(BaseModel):
    kind: str = Field(..., pattern="^(image|audio|video)$")
    path: str = Field(..., max_length=260)   # <user_id>/... in the eli-media bucket
    mime: str = Field(..., max_length=60)
    seconds: Optional[float] = None


class ChatBody(BaseModel):
    surface: str = Field(..., pattern="^(today|vitals|hub)$")
    # Empty is fine when something is attached: a voice note, or just a photo.
    text: str = Field("", max_length=1000)
    conversation_id: Optional[str] = None
    attachments: List[Attachment] = Field(default_factory=list, max_length=3)


class AskBody(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)


def _usage_dict(used: int, limit: int, plus: bool) -> Dict[str, Any]:
    return {"used": used, "limit": limit, "remaining": max(0, limit - used), "plus": plus, "unlimited": plus}


def _gate(user_id: str) -> Dict[str, Any]:
    """Consent, then the daily allowance. Returns the usage before this question."""
    if not eli_scan.ai_consent_granted(user_id):
        raise HTTPException(status_code=403, detail={"ai_consent": False,
                            "message": "Turn on AI features in Settings to talk to Eli."})
    used, limit, plus = eli_scan.usage_today(user_id)
    if used >= limit:
        raise HTTPException(status_code=429, detail={"limit_reached": True, **_usage_dict(used, limit, plus)})
    return _usage_dict(used, limit, plus)


def _conversation(user_id: str, conv_id: str) -> Dict[str, Any]:
    r = (get_supabase().table("eli_conversations").select("*")
         .eq("id", conv_id).eq("user_id", user_id).limit(1).execute())
    if not r.data:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return r.data[0]


def _messages(conv_id: str) -> List[Dict[str, Any]]:
    r = (get_supabase().table("eli_messages").select("role,content,attachments,created_at")
         .eq("conversation_id", conv_id).order("created_at").execute())
    return r.data or []


def _history(rows: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Text-only history for the model; a photo or video earlier reads as a note."""
    out = []
    for m in rows:
        note = eli_media.history_note(m.get("attachments"))
        out.append({"role": m["role"], "content": " ".join(x for x in (note, m.get("content") or "") if x)})
    return out


def _append(conv_id: str, user_id: str, role: str, content: str,
            attachments: Optional[List[Dict[str, Any]]] = None) -> None:
    row: Dict[str, Any] = {"conversation_id": conv_id, "user_id": user_id, "role": role, "content": content}
    if attachments:
        row["attachments"] = attachments
    get_supabase().table("eli_messages").insert(row).execute()


async def _remember(conv: Dict[str, Any], history: List[Dict[str, str]]) -> None:
    try:
        summary = await eli_scan.summarize(conv, history)
        patch: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
        if summary:
            patch["summary"] = summary
        get_supabase().table("eli_conversations").update(patch).eq("id", conv["id"]).execute()
    except Exception as e:
        logger.warning("eli.remember_failed", error=str(e))


_pending: set = set()


def _remember_later(conv: Dict[str, Any], history: List[Dict[str, str]]) -> None:
    # The memory note is for the next chat; the member shouldn't wait for it.
    # Cloud Run keeps CPU after the response (--no-cpu-throttling), and the set
    # holds the task so it is not collected half way.
    task = asyncio.create_task(_remember(conv, list(history)))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


class ChatReplyBody(BaseModel):
    conversation_id: str = Field(..., max_length=64)
    message_id: str = Field(..., max_length=64)


@router.post("/chat-reply")
async def chat_reply(body: ChatReplyBody, user_id: str = Depends(_member)):
    """Eli in the app's own chats (eli_chats.py). Called by the app right after
    the member sends a message; Eli answers when tagged or added, else nothing.
    Everything is decided from the database - the app only names the message."""
    from app.services import eli_chats  # noqa: PLC0415

    out = await eli_chats.reply(get_supabase(), user_id, body.conversation_id, body.message_id)
    if out.get("status") == "not_in_chat":
        raise HTTPException(status_code=403, detail="Not in this chat")
    return out


@router.get("/usage")
async def usage(user_id: str = Depends(_member)):
    used, limit, plus = eli_scan.usage_today(user_id)
    return _usage_dict(used, limit, plus)


@router.post("/conversations")
async def start(body: StartBody, user_id: str = Depends(_member)):
    """Open a chat about a product with the member's first question (or, with
    none, Eli's gist of the product). Either way it counts as one question."""
    before = _gate(user_id)
    p = body.product
    question = (body.question or "").strip()
    row = get_supabase().table("eli_conversations").insert({
        "user_id": user_id, "domain": p.domain, "product_key": p.barcode,
        "product_name": p.name, "product_snapshot": p.model_dump(exclude_none=True),
    }).execute().data[0]
    try:
        if question:
            text = await eli_scan.reply(user_id, row, [{"role": "user", "content": question}])
        else:
            text = await eli_scan.opening(user_id, row)
    except Exception as e:
        logger.error("eli.opening_failed", error=str(e))
        get_supabase().table("eli_conversations").delete().eq("id", row["id"]).execute()
        raise HTTPException(status_code=502, detail="Eli couldn't answer just now. Try again in a moment.")
    asked = question or f"Tell me about {p.name or 'this product'}."
    _append(row["id"], user_id, "user", asked)
    _append(row["id"], user_id, "assistant", text)
    _remember_later(row, [{"role": "user", "content": asked}, {"role": "assistant", "content": text}])
    usage_after = {**before, "used": before["used"] + 1, "remaining": max(0, before["remaining"] - 1)}
    return {"conversation_id": row["id"], "reply": text, "usage": usage_after}


@router.post("/conversations/{conv_id}/messages")
async def ask(conv_id: str, body: AskBody, user_id: str = Depends(_member)):
    conv = _conversation(user_id, conv_id)
    before = _gate(user_id)
    history = [{"role": m["role"], "content": m["content"]} for m in _messages(conv_id)]
    history.append({"role": "user", "content": body.text.strip()})
    try:
        text = await eli_scan.reply(user_id, conv, history)
    except Exception as e:
        logger.error("eli.reply_failed", error=str(e))
        raise HTTPException(status_code=502, detail="Eli couldn't answer just now. Try again in a moment.")
    _append(conv_id, user_id, "user", body.text.strip())
    _append(conv_id, user_id, "assistant", text)
    history.append({"role": "assistant", "content": text})
    _remember_later(conv, history)
    usage_after = {**before, "used": before["used"] + 1, "remaining": max(0, before["remaining"] - 1)}
    return {"reply": text, "usage": usage_after}


@router.get("/conversations")
async def list_conversations(limit: int = 20, user_id: str = Depends(_member)):
    r = (get_supabase().table("eli_conversations")
         .select("id,domain,product_name,product_snapshot,summary,created_at,updated_at")
         .eq("user_id", user_id).order("updated_at", desc=True).limit(min(max(limit, 1), 50)).execute())
    return {"conversations": r.data or []}


@router.get("/conversations/{conv_id}")
async def get_conversation(conv_id: str, user_id: str = Depends(_member)):
    conv = _conversation(user_id, conv_id)
    rows = _messages(conv_id)
    for m in rows:
        if m.get("attachments"):
            m["attachments"] = eli_media.signed(m["attachments"])
    return {"conversation": conv, "messages": rows}


@router.post("/chat")
async def chat(body: ChatBody, user_id: str = Depends(_member)):
    """Eli from a tab (Today, Vitals, Hub): the assistant with its logging tools
    and the member's real day, as Eli. Same consent and daily allowance as a
    scan chat; one question per message."""
    from app.services import assistant  # noqa: PLC0415 - heavy, only for this route
    from app.core.database import get_user_local_date  # noqa: PLC0415

    before = _gate(user_id)
    db = get_supabase()
    text = body.text.strip()
    if not text and not body.attachments:
        raise HTTPException(status_code=422, detail="Say something, or send a photo, voice note or video.")
    try:
        media = await eli_media.load(user_id, [a.model_dump() for a in body.attachments])
    except eli_media.MediaError as e:
        raise HTTPException(status_code=400, detail=str(e))
    heard = ""
    for m in media:
        if m.kind == "audio":
            try:
                heard = " ".join(x for x in (heard, await eli_media.transcribe(m)) if x)
            except Exception as e:
                logger.warning("eli.transcribe_failed", error=str(e))
                raise HTTPException(status_code=502, detail="Eli couldn't hear that one. Try again, or type it.")
    if heard:
        text = " ".join(x for x in (text, heard) if x)
    visual = [(m.data, m.mime) for m in media if m.kind in ("image", "video")]
    if not text and not visual:
        raise HTTPException(status_code=422, detail="Eli couldn't make out any words in that voice note.")
    ask = text or ("(They sent a video.)" if any(m.kind == "video" for m in media) else "(They sent a photo.)")
    if body.conversation_id:
        conv = _conversation(user_id, body.conversation_id)
    else:
        conv = db.table("eli_conversations").insert({
            "user_id": user_id, "domain": body.surface,
            "product_name": eli_scan.SURFACES[body.surface], "product_snapshot": {},
        }).execute().data[0]
    history = _history(_messages(conv["id"]))

    today, _tz = get_user_local_date(user_id)
    assistant.prefetch_outlook(user_id, ask)
    try:
        ctx = await eli_scan._context_service.fetch(user_id, today)
    except Exception as e:
        logger.warning("eli.chat_context_failed", error=str(e))
        ctx = None
    try:
        reply, _urls = await assistant.run(
            user_id, ask, history=history, ctx=ctx, can_write=True,
            memory=eli_scan._past_notes_block(user_id, conv["id"]),
            surface=eli_scan.surface_note(body.surface),
            media=visual or None,
        )
    except Exception as e:
        logger.error("eli.chat_failed", error=str(e))
        reply = None
    if not reply:
        if not body.conversation_id:
            db.table("eli_conversations").delete().eq("id", conv["id"]).execute()
        raise HTTPException(status_code=502, detail="Eli couldn't answer just now. Try again in a moment.")
    stored = [m.stored() for m in media]
    # One user row per message, attachments or not: one question against the allowance.
    _append(conv["id"], user_id, "user", text, stored or None)
    _append(conv["id"], user_id, "assistant", reply)
    history += [{"role": "user", "content": " ".join(x for x in (eli_media.history_note(stored), text) if x)},
                {"role": "assistant", "content": reply}]
    _remember_later(conv, history)
    usage_after = {**before, "used": before["used"] + 1, "remaining": max(0, before["remaining"] - 1)}
    return {"conversation_id": conv["id"], "reply": reply, "usage": usage_after,
            **({"heard": heard} if heard else {})}
