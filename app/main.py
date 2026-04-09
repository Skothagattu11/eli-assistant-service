from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
import structlog
from fastapi import FastAPI, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

from app.api.activation_routes import router as activation_router
from app.api.sunshine_webhook import router as sunshine_router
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
app.include_router(sunshine_router)   # ready for AMB — wired up when Zendesk creds are set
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
    Chat UI endpoint — no external messaging channel required.
    Accepts: {"user_id": "...", "message": "..."}
    Returns:  {"reply": "...", "intent": "..."}
    """
    from app.services.message_dispatch import dispatch

    user_id = payload.get("user_id", "")
    text = (payload.get("message") or "").strip()
    if not user_id or not text:
        return {"reply": "Missing user_id or message.", "intent": "error"}

    db = get_supabase()

    reply, intent = await dispatch(
        user_id=user_id,
        text=text,
        conversation_id=f"CHtest_{user_id[:8]}",
        db=db,
        send_fn=None,
        is_test=True,          # chat UI — reply returned in JSON, nothing sent externally
    )

    return {"reply": reply or "I'm not sure how to respond to that.", "intent": intent}


@app.get("/chat", response_class=HTMLResponse)
async def chat_ui():
    html_path = Path(__file__).parent.parent / "chat.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import uvicorn
    import os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
