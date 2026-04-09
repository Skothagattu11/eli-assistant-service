from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
import structlog
from fastapi import FastAPI, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

from app.api.activation_routes import router as activation_router
from app.api.twilio_webhook import router as twilio_router
from app.api.sunshine_webhook import router as sunshine_router
from app.api.sendblue_webhook import router as sendblue_router
from app.api.media_routes import router as media_router
from app.api.meal_routes import router as meal_router
from app.services.reminder_scheduler import start_scheduler, stop_scheduler
from app.services.context_service import ContextService
from app.core.database import get_supabase

logger = structlog.get_logger(__name__)
_context_service = ContextService()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting reminder scheduler")
    start_scheduler()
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
app.include_router(twilio_router)
app.include_router(sunshine_router)
app.include_router(sendblue_router)
app.include_router(media_router)
app.include_router(meal_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "hos-messaging-service"}


@app.get("/api/history/{user_id}")
async def get_history(user_id: str):
    """Return the last N conversation messages for replaying in the chat UI."""
    from app.crud.sessions import get_session  # local import to avoid circular
    db = get_supabase()
    session = get_session(user_id, db) or {}
    history = session.get("history", [])[-20:]   # last 20 messages
    summary = session.get("session_summary", "")
    return {"history": history, "session_summary": summary}


@app.post("/api/context/{user_id}/refresh")
async def refresh_user_context(user_id: str):
    """Invalidate cached context so the next fetch pulls fresh data."""
    _context_service.invalidate(user_id)
    logger.info("Context cache invalidated", user_id=user_id)
    return {"status": "ok", "message": "Cache cleared — next fetch will pull fresh data"}


@app.get("/api/context/{user_id}")
async def get_user_context(user_id: str, authorization: Optional[str] = Header(None)):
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
async def chat_message(payload: dict):
    """
    Direct chat endpoint — no Twilio required.
    Accepts: {"user_id": "...", "message": "..."}
    Returns: {"reply": "...", "intent": "..."}

    Used by the chat UI. Runs the same intent routing + handler pipeline
    as the Twilio webhook, but skips the ConversationSid/activation lookup.
    """
    from datetime import date
    from app.api.twilio_webhook import (
        _fetch_plan, _fetch_meal_summary, _intent_router as _ir,
        _context_service as _cs,
    )
    from app.services.intent_router import Intent
    from app.crud.sessions import get_session, save_session
    from app.handlers.task_handler import (
        handle_task_complete, handle_task_skip, handle_task_swap,
        handle_task_swap_confirm, handle_task_why,
    )
    from app.handlers.meal_handler import handle_meal_log
    from app.handlers.cart_handler import handle_cart_check
    from app.handlers.qa_handler import handle_qa

    user_id = payload.get("user_id", "")
    text = (payload.get("message") or "").strip()
    if not user_id or not text:
        return {"reply": "Missing user_id or message.", "intent": "error"}

    db = get_supabase()
    today = date.today().isoformat()
    session = get_session(user_id, db) or {}

    # Flatten pending flags from last_context into session
    _lc = session.get("last_context") or {}
    if _lc.get("pending_checkin"):
        session["pending_checkin"] = True
    if _lc.get("pending_swap"):
        session["pending_swap"] = True

    intent = _ir.classify_regex(text, session)
    plan = await _fetch_plan(user_id, today)
    if plan is None:
        plan = {"user_id": user_id, "date": today, "protocol_name": "", "tasks": [],
                "energy_zone": "green", "reasoning": "", "total_duration_minutes": 0,
                "gaps_analysis": [], "calendar_context": "", "confidence_score": 0.0}

    reply = None

    if intent == Intent.TASK_COMPLETE:
        reply = await handle_task_complete(user_id, session, plan, db)
    elif intent == Intent.TASK_SKIP:
        reply = await handle_task_skip(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP:
        reply = await handle_task_swap(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP_CONFIRM:
        reply = await handle_task_swap_confirm(user_id, text, session, plan, db)
    elif intent == Intent.TASK_WHY:
        reply = await handle_task_why(user_id, session, plan, db)
    elif intent == Intent.MEAL_FETCH:
        reply = await _fetch_meal_summary(user_id, today)
    elif intent == Intent.MEAL_LOG:
        reply = await handle_meal_log(user_id, text, db)
    else:
        # LLM classification for ambiguous messages
        llm_intent = await _ir.classify_with_llm(text)
        user_ctx = await _cs.fetch(user_id, today)

        if not user_ctx.tasks and plan.get("tasks"):
            user_ctx.tasks = plan["tasks"]
            user_ctx.tasks_total = len(plan["tasks"])
        if not user_ctx.protocol_name and plan.get("protocol_name"):
            user_ctx.protocol_name = plan["protocol_name"]
        if not user_ctx.energy_zone and plan.get("energy_zone"):
            user_ctx.energy_zone = plan["energy_zone"]

        if llm_intent == Intent.CART_CHECK:
            reply = await handle_cart_check(user_id, text, user_ctx, db)
            intent = Intent.CART_CHECK
        elif llm_intent == Intent.MEAL_LOG:
            reply = await handle_meal_log(user_id, text, db)
            intent = Intent.MEAL_LOG
        else:
            reply = await handle_qa(user_id, text, user_ctx, session, db)
            intent = Intent.QUESTION

    return {"reply": reply or "I'm not sure how to respond to that.", "intent": str(intent)}


@app.get("/chat", response_class=HTMLResponse)
async def chat_ui():
    html_path = Path(__file__).parent.parent / "chat.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import uvicorn
    import os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
