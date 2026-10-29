from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
import structlog
from fastapi import Depends, FastAPI, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

from app.core.auth import assert_own, member_or_service, service_only
from app.api.activation_routes import router as activation_router
from app.api.sunshine_webhook import router as sunshine_router
from app.api.sinch_webhook import router as sinch_router
from app.api.sendblue_webhook import router as sendblue_router
from app.api.messaging_admin_routes import router as messaging_admin_router
from app.api.media_routes import router as media_router
from app.api.meal_routes import router as meal_router
from app.api.fatsecret_routes import router as fatsecret_router
from app.api.product_routes import router as product_router
from app.api.scan_routes import router as scan_router
from app.api.eli_routes import router as eli_router
from app.api.january_routes import router as january_router
from app.api.personal_care_routes import router as personal_care_router
from app.api.resolve_routes import router as resolve_router
from app.services.reminder_scheduler import start_scheduler, stop_scheduler
from app.services.context_service import ContextService
from app.core.database import get_supabase
from app.core.config import settings

logger = structlog.get_logger(__name__)
_context_service = ContextService()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting reminder scheduler")
    start_scheduler()
    if not settings.PERSONALIZATION_SERVICE_KEY:
        logger.warning(
            "[CONFIG] PERSONALIZATION_SERVICE_KEY is not set — calls to personalization API "
            "will send no X-Service-Key header and may receive 401 in production. "
            "Set PERSONALIZATION_SERVICE_KEY to match SERVICE_API_KEY on hos-personalization-api."
        )
    from app.services.gemini_client import warn_if_api_key  # noqa: PLC0415

    warn_if_api_key()
    yield
    logger.info("Stopping reminder scheduler")
    stop_scheduler()


app = FastAPI(title="HolisticOS Messaging Service", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(activation_router)
app.include_router(sunshine_router)   # kept for reference; Sinch is the active AMB channel
app.include_router(sinch_router)
app.include_router(sendblue_router)  # proactive channel; can open a conversation, unlike AMB
app.include_router(messaging_admin_router)  # operator: unlink a handset so it can register again
app.include_router(media_router)
app.include_router(meal_router)
app.include_router(fatsecret_router)
app.include_router(product_router)
app.include_router(scan_router)
app.include_router(eli_router)  # Ask Eli about a scan
app.include_router(january_router)
app.include_router(personal_care_router)
app.include_router(resolve_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "hos-messaging-service"}


@app.get("/api/history/{user_id}")
async def get_history(user_id: str, caller: Optional[str] = Depends(member_or_service)):
    """Return the last N conversation messages for replaying in the chat UI (active session)."""
    assert_own(caller, user_id)
    from app.crud.sessions import get_session, LLM_WINDOW
    db = get_supabase()
    session = get_session(user_id, db) or {}
    history = session.get("history", [])[-LLM_WINDOW:]
    summary = session.get("session_summary", "")
    chat_id = session.get("chat_id")
    return {"history": history, "session_summary": summary, "chat_id": chat_id}


# ── Multi-chat session endpoints ───────────────────────────────────────────────

@app.get("/api/sessions/{user_id}/active")
async def get_active_session(user_id: str, caller: Optional[str] = Depends(member_or_service)):
    """Return the current active session for a user, creating one if needed."""
    assert_own(caller, user_id)
    from app.crud.sessions import get_or_create_session
    db = get_supabase()
    session = get_or_create_session(user_id, db)
    return {
        "chat_id":         session.get("chat_id"),
        "title":           session.get("title"),
        "is_active":       session.get("is_active"),
        "expires_at":      session.get("expires_at"),
        "created_at":      session.get("created_at"),
        "session_summary": session.get("session_summary", ""),
        "message_count":   len(session.get("history") or []),
    }


@app.post("/api/sessions/{user_id}/new")
async def create_new_session(user_id: str, payload: dict = {}, caller: Optional[str] = Depends(member_or_service)):
    """Create a new chat session (user clicked 'New Chat')."""
    assert_own(caller, user_id)
    from app.crud.sessions import create_session, deactivate_session, get_active_session
    db = get_supabase()
    user_tz = payload.get("user_tz")  # None → the profile's timezone
    # Deactivate current active session
    current = get_active_session(user_id, db)
    if current:
        deactivate_session(current["chat_id"], db)
    session = create_session(user_id, db, user_tz=user_tz)
    return {
        "chat_id":    session.get("chat_id"),
        "is_active":  session.get("is_active"),
        "expires_at": session.get("expires_at"),
        "created_at": session.get("created_at"),
    }


@app.get("/api/sessions/{user_id}")
async def list_sessions(user_id: str, limit: int = 20, caller: Optional[str] = Depends(member_or_service)):
    """List all sessions for a user (active + recently expired, not yet archived)."""
    assert_own(caller, user_id)
    from app.crud.sessions import list_user_sessions
    db = get_supabase()
    sessions = list_user_sessions(user_id, db, limit=limit)
    return {"sessions": sessions}


@app.get("/api/sessions/{user_id}/chat/{chat_id}/messages")
async def get_session_messages(user_id: str, chat_id: str, caller: Optional[str] = Depends(member_or_service)):
    """Full message history for a specific active session."""
    assert_own(caller, user_id)
    from app.crud.sessions import get_session_by_id
    db = get_supabase()
    session = get_session_by_id(chat_id, db)
    if not session or session.get("user_id") != user_id:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Session not found")
    return {
        "chat_id":         session.get("chat_id"),
        "title":           session.get("title"),
        "history":         session.get("history", []),
        "session_summary": session.get("session_summary", ""),
        "is_active":       session.get("is_active"),
        "expires_at":      session.get("expires_at"),
    }


# ── Archived history endpoints ─────────────────────────────────────────────────

@app.get("/api/history/{user_id}/date/{date_str}")
async def get_history_by_date(user_id: str, date_str: str, caller: Optional[str] = Depends(member_or_service)):
    """Archived sessions for a user on a specific date (YYYY-MM-DD)."""
    assert_own(caller, user_id)
    from app.crud.chat_history import get_history_by_date as _get
    db = get_supabase()
    return {"date": date_str, "sessions": _get(user_id, date_str, db)}


@app.get("/api/history/{user_id}/chat/{chat_id}")
async def get_archived_chat(user_id: str, chat_id: str, caller: Optional[str] = Depends(member_or_service)):
    """Full transcript of a specific archived chat."""
    assert_own(caller, user_id)
    from app.crud.chat_history import get_chat_transcript
    from fastapi import HTTPException
    db = get_supabase()
    row = get_chat_transcript(chat_id, db)
    if not row or row.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Archived chat not found")
    return row


@app.get("/api/history/{user_id}/all")
async def get_all_history(user_id: str, limit: int = 20, caller: Optional[str] = Depends(member_or_service)):
    """All archived sessions for a user, newest first."""
    assert_own(caller, user_id)
    from app.crud.chat_history import get_user_history
    db = get_supabase()
    return {"sessions": get_user_history(user_id, db, limit=limit)}


@app.post("/api/context/{user_id}/refresh")
async def refresh_user_context(user_id: str, caller: Optional[str] = Depends(member_or_service)):
    """Invalidate cached context so the next fetch pulls fresh data."""
    assert_own(caller, user_id)
    _context_service.invalidate(user_id)
    logger.info("Context cache invalidated", user_id=user_id)
    return {"status": "ok", "message": "Cache cleared — next fetch will pull fresh data"}


@app.get("/api/context/{user_id}")
async def get_user_context(user_id: str, authorization: Optional[str] = Header(None),
                           caller: Optional[str] = Depends(member_or_service)):
    assert_own(caller, user_id)
    # Use user's timezone (fetched first) to determine "today"
    # Default to America/New_York; context_service will refine from profile
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo("America/New_York")
        today_str = datetime.now(tz).strftime("%Y-%m-%d")
    except Exception:
        today_str = datetime.utcnow().strftime("%Y-%m-%d")
    # Extract JWT from Authorization header if present — forwarded to personalization API
    # so WHOOP/Sahha data endpoints can authenticate the user
    auth_token = None
    if authorization and authorization.startswith("Bearer "):
        auth_token = authorization[7:]
    ctx = await _context_service.fetch(user_id, today_str, auth_token=auth_token)
    return {
        "user_id": ctx.user_id,
        "timezone": ctx.timezone,
        "wake_time": ctx.wake_time,
        "sleep_time": ctx.sleep_time,
        "protocol_name": ctx.protocol_name,
        "energy_zone": ctx.energy_zone,
        "day_tagline": ctx.day_tagline,
        # WHOOP recovery
        "recovery_score": ctx.recovery_score,
        "hrv_rmssd": ctx.hrv_rmssd,
        "hrv_vs_baseline_pct": ctx.hrv_vs_baseline_pct,
        "rhr": ctx.rhr,
        "recovery_trend": ctx.recovery_trend,
        # WHOOP sleep
        "sleep_duration_hours": ctx.sleep_duration_hours,
        "sleep_efficiency_pct": ctx.sleep_efficiency_pct,
        "sleep_debt_hours": ctx.sleep_debt_hours,
        "rem_pct": ctx.rem_pct,
        "deep_pct": ctx.deep_pct,
        # Wearable strain & workout
        "daily_strain": ctx.daily_strain,
        "yesterday_strain": ctx.yesterday_strain,
        "workout_strain": ctx.workout_strain,
        "workout_duration_min": ctx.workout_duration_min,
        "avg_heart_rate": ctx.avg_heart_rate,
        # Activity
        "daily_steps": ctx.daily_steps,
        "active_calories": ctx.active_calories,
        "oura_readiness_score": ctx.oura_readiness_score,
        # Source metadata
        "data_source": ctx.data_source,
        "connected_sources": ctx.connected_sources,
        "has_manual_overrides": ctx.has_manual_overrides,
        "baseline_recovery": ctx.baseline_recovery,
        "baseline_hrv": ctx.baseline_hrv,
        "baseline_sleep": ctx.baseline_sleep,
        # Calendar & commitments
        "num_meetings_today": ctx.num_meetings_today,
        "meeting_hours_today": ctx.meeting_hours_today,
        "evening_meetings": ctx.evening_meetings,
        "todays_commitments": ctx.todays_commitments,
        "meal_windows": ctx.meal_windows,
        # Plan
        "primary_goals": ctx.primary_goals,
        "tasks": [{"task_id": t.get("task_id"), "name": t.get("name"),
                   "scheduled_time": t.get("scheduled_time"), "duration_minutes": t.get("duration_minutes"),
                   "category": t.get("category"), "health_tag": t.get("health_tag")} for t in ctx.tasks],
        "tasks_completed": ctx.tasks_completed,
        "tasks_total": ctx.tasks_total,
        "todays_brief": ctx.todays_brief,
    }


@app.post("/api/chat")
async def chat_message(payload: dict,
                       caller: Optional[str] = Depends(member_or_service)):
    """
    Chat UI endpoint — no external messaging channel required.
    Accepts: {"user_id": "...", "message": "...", "chat_id": "..." (optional)}
    Returns:  {"reply": "...", "intent": "...", "chat_id": "..."}
    """
    from app.services.message_dispatch import dispatch
    from app.crud.sessions import get_or_create_session

    # A member bearer decides whose chat this is; the body cannot. Only a
    # service-key caller may name someone else — see app/core/auth.py.
    user_id = caller or payload.get("user_id", "")
    text = (payload.get("message") or "").strip()
    chat_id = payload.get("chat_id") or None

    if not user_id or not text:
        return {"reply": "Missing user_id or message.", "intent": "error"}
    from app.services import ai_consent, ai_gateway
    ai_consent.refuse_if_declined(user_id)
    ai_gateway.bind_subject(user_id)

    db = get_supabase()

    # Ensure a session exists; create one if not
    session = get_or_create_session(user_id, db)
    if not chat_id:
        chat_id = session.get("chat_id")

    reply, intent = await dispatch(
        user_id=user_id,
        text=text,
        conversation_id=f"CHtest_{user_id[:8]}",
        db=db,
        send_fn=None,
        is_test=True,          # chat UI — reply returned in JSON, nothing sent externally
        chat_id=chat_id,
        # A verified caller, either way: a member bearer (user_id came from the
        # token, not the body) or a service key. Neither is a forwarded link.
        can_write=True,
    )

    return {
        "reply":   reply or "I'm not sure how to respond to that.",
        "intent":  intent,
        "chat_id": chat_id,
    }


@app.get("/chat", response_class=HTMLResponse)
async def chat_ui():
    html_path = Path(__file__).parent.parent / "chat.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/shopping", response_class=HTMLResponse)
async def shopping_assistant():
    html_path = Path(__file__).parent.parent / "shopping-assistant-demo.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/imessage", response_class=HTMLResponse)
async def imessage_landing():
    html_path = Path(__file__).parent.parent / "imessage.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/link-imessage", response_class=HTMLResponse)
async def link_imessage_page():
    html_path = Path(__file__).parent.parent / "link-imessage.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


from pydantic import BaseModel as _BaseModel


class _LinkSunshineRequest(_BaseModel):
    user_id: str
    conversation_id: str


@app.post("/api/link-sunshine")
async def link_sunshine(req: _LinkSunshineRequest,
                        _: None = Depends(service_only)):
    """Link a Supabase user to their Sunshine conversation (replaces auto-registered ID)."""
    db = get_supabase()
    from app.crud.activations import save_activation, get_activation_by_conversation

    # Delete any orphaned auto-registered activation for this conversation
    existing = get_activation_by_conversation(req.conversation_id, db)
    if existing and existing["user_id"] != req.user_id:
        try:
            db.table("imessage_activations").delete().eq(
                "user_id", existing["user_id"]
            ).execute()
        except Exception:
            pass

    # Delete any old activation for this user (different conversation)
    try:
        db.table("imessage_activations").delete().eq(
            "user_id", req.user_id
        ).execute()
    except Exception:
        pass

    # Create the linked activation
    activation = save_activation(
        user_id=req.user_id,
        phone_number=req.user_id,
        conversation_sid=req.conversation_id,
        db=db,
        channel="sunshine",
    )
    logger.info("Sunshine linked to user", user_id=req.user_id,
                conversation_id=req.conversation_id)

    # Send confirmation to iMessage
    from app.services.sunshine_client import get_sunshine_client
    sunshine = get_sunshine_client()
    await sunshine.send_message(
        req.conversation_id,
        "Account linked! I now have access to your health data, protocols, and meal history. How can I help?",
    )

    return {"linked": True, "user_id": req.user_id, "conversation_id": req.conversation_id}


if __name__ == "__main__":
    import uvicorn
    import os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
