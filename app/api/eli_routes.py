"""Ask Eli about a scan — the app's endpoints.

    POST /api/eli/conversations                 start a chat about a scanned product
    POST /api/eli/conversations/{id}/messages   ask a question in it
    GET  /api/eli/conversations                 the member's recent Eli chats
    GET  /api/eli/conversations/{id}            one chat with its messages
    GET  /api/eli/usage                         questions used today and the limit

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
from app.services import eli_scan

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


class ChatBody(BaseModel):
    surface: str = Field(..., pattern="^(today|vitals|hub)$")
    text: str = Field(..., min_length=1, max_length=1000)
    conversation_id: Optional[str] = None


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
    r = (get_supabase().table("eli_messages").select("role,content,created_at")
         .eq("conversation_id", conv_id).order("created_at").execute())
    return r.data or []


def _append(conv_id: str, user_id: str, role: str, content: str) -> None:
    get_supabase().table("eli_messages").insert(
        {"conversation_id": conv_id, "user_id": user_id, "role": role, "content": content}).execute()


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
    return {"conversation": conv, "messages": _messages(conv_id)}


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
    if body.conversation_id:
        conv = _conversation(user_id, body.conversation_id)
    else:
        conv = db.table("eli_conversations").insert({
            "user_id": user_id, "domain": body.surface,
            "product_name": eli_scan.SURFACES[body.surface], "product_snapshot": {},
        }).execute().data[0]
    history = [{"role": m["role"], "content": m["content"]} for m in _messages(conv["id"])]

    today, _tz = get_user_local_date(user_id)
    try:
        ctx = await eli_scan._context_service.fetch(user_id, today)
    except Exception as e:
        logger.warning("eli.chat_context_failed", error=str(e))
        ctx = None
    try:
        reply, _urls = await assistant.run(
            user_id, text, history=history, ctx=ctx, can_write=True,
            memory=eli_scan._past_notes_block(user_id, conv["id"]),
            surface=eli_scan.surface_note(body.surface),
        )
    except Exception as e:
        logger.error("eli.chat_failed", error=str(e))
        reply = None
    if not reply:
        if not body.conversation_id:
            db.table("eli_conversations").delete().eq("id", conv["id"]).execute()
        raise HTTPException(status_code=502, detail="Eli couldn't answer just now. Try again in a moment.")
    _append(conv["id"], user_id, "user", text)
    _append(conv["id"], user_id, "assistant", reply)
    history += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
    _remember_later(conv, history)
    usage_after = {**before, "used": before["used"] + 1, "remaining": max(0, before["remaining"] - 1)}
    return {"conversation_id": conv["id"], "reply": reply, "usage": usage_after}
