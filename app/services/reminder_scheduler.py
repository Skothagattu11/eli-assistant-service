from datetime import datetime, date, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import get_active_activations, update_last_reminder_sent
from app.crud.sessions import get_session, save_session
from app.services.context_service import ContextService
from app.services.sunshine_client import get_sunshine_client

logger = structlog.get_logger(__name__)
_scheduler = AsyncIOScheduler()
_context_service = ContextService()


def _format_morning_brief(
    protocol_name: str,
    energy_zone: str,
    recovery_score: Optional[float],
    hrv_rmssd: Optional[float],
    sleep_hours: Optional[float],
    task_count: int,
    total_minutes: int,
) -> str:
    metrics = []
    if recovery_score is not None:
        metrics.append(f"Recovery {recovery_score:.0f}%")
    if hrv_rmssd is not None:
        metrics.append(f"HRV {hrv_rmssd:.0f}ms")
    if sleep_hours is not None:
        metrics.append(f"Sleep {sleep_hours:.1f}h")

    lines = ["Good morning."]
    if metrics:
        lines.append(" \u00b7 ".join(metrics))
    lines.append(f"\n{protocol_name} \u00b7 {task_count} tasks \u00b7 {total_minutes} min")
    lines.append("entropy://plan/today")
    lines.append('\nReply "What\'s first?" to start.')
    return "\n".join(lines)


def _format_task_reminder(task: dict) -> str:
    name = task.get("name", "Task")
    duration = task.get("duration_minutes", "?")
    task_id = task.get("task_id", "")
    deep_link = f"entropy://session/{task_id}"
    return f"{task.get('scheduled_time', '')} \u00b7 {name} \u00b7 {duration} min\n{deep_link}\n\nReply: Done \u00b7 Skip \u00b7 Swap \u00b7 Why"


def _format_evening_checkin(tasks_completed: int, tasks_total: int) -> str:
    return (
        f"End of day \u00b7 {tasks_completed}/{tasks_total} tasks complete.\n\n"
        f"How was your energy today? (1\u201310)"
    )


def _minutes_since_midnight(dt: datetime) -> int:
    return dt.hour * 60 + dt.minute


def _now_in_timezone(tz: str) -> datetime:
    """Return current time in the user's local timezone, falling back to UTC."""
    try:
        return datetime.now(ZoneInfo(tz))
    except (ZoneInfoNotFoundError, Exception):
        return datetime.now(timezone.utc)


def _parse_hhmm(time_str: str) -> Optional[int]:
    """Parse 'HH:MM' into minutes since midnight. Returns None on failure."""
    try:
        parts = time_str.split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except (ValueError, IndexError, AttributeError):
        return None


async def _run_reminders():
    """Called every 5 minutes. Sends due task reminders and morning briefs."""
    db = get_supabase()
    sunshine = get_sunshine_client() if settings.SUNSHINE_APP_ID else None
    today = date.today().isoformat()

    activations = get_active_activations(db)
    if not activations:
        return

    logger.info("Reminder check", active_users=len(activations))

    for act in activations:
        user_id = act["user_id"]
        conversation_sid = act.get("conversation_sid")
        if not conversation_sid:
            continue

        try:
            ctx = await _context_service.fetch(user_id, today)

            # Compute current time in user's local timezone
            now_local = _now_in_timezone(ctx.timezone or "UTC")
            now_minutes = _minutes_since_midnight(now_local)
            window_start = now_minutes
            window_end = now_minutes + 5

            # Preserve current pending_relay state so we don't clobber it
            existing_session = get_session(user_id, db) or {}
            pending_relay = existing_session.get("pending_relay", False)
            pending_message = existing_session.get("pending_message")

            # Morning brief — fires at wake_time
            wake_minutes = _parse_hhmm(ctx.wake_time)
            if wake_minutes is not None and window_start <= wake_minutes < window_end:
                msg = _format_morning_brief(
                    protocol_name=ctx.protocol_name,
                    energy_zone=ctx.energy_zone,
                    recovery_score=ctx.recovery_score,
                    hrv_rmssd=ctx.hrv_rmssd,
                    sleep_hours=ctx.sleep_duration_hours,
                    task_count=len(ctx.tasks),
                    total_minutes=sum(t.get("duration_minutes", 0) for t in ctx.tasks),
                )
                if sunshine:
                    await sunshine.send_message(conversation_sid, msg)
                save_session(
                    user_id, db=db,
                    last_context={"type": "morning_brief", "date": today},
                    pending_relay=pending_relay,
                    pending_message=pending_message,
                )
                update_last_reminder_sent(user_id, db)
                logger.info("Sent morning brief", user_id=user_id)
                continue

            # Evening check-in — 30 min before sleep_time
            sleep_minutes = _parse_hhmm(ctx.sleep_time)
            if sleep_minutes is not None:
                checkin_minutes = sleep_minutes - 30
                if window_start <= checkin_minutes < window_end:
                    msg = _format_evening_checkin(ctx.tasks_completed, ctx.tasks_total)
                    if sunshine:
                        await sunshine.send_message(conversation_sid, msg)
                    save_session(
                        user_id, db=db,
                        last_context={"type": "evening_checkin", "pending_checkin": True, "date": today},
                        pending_relay=pending_relay,
                        pending_message=pending_message,
                    )
                    update_last_reminder_sent(user_id, db)
                    logger.info("Sent evening check-in", user_id=user_id)
                    continue

            # Task reminders
            for task in ctx.tasks:
                task_minutes = task.get("scheduled_time_minutes")
                if task_minutes is None:
                    continue
                if window_start <= task_minutes < window_end:
                    msg = _format_task_reminder(task)
                    if sunshine:
                        await sunshine.send_message(conversation_sid, msg)
                    save_session(
                        user_id, db=db,
                        last_context={
                            "type": "task_reminder",
                            "task_id": task.get("task_id"),
                            "task_name": task.get("name"),
                            "scheduled_time": task.get("scheduled_time"),
                            "duration_minutes": task.get("duration_minutes"),
                        },
                        pending_relay=pending_relay,
                        pending_message=pending_message,
                    )
                    update_last_reminder_sent(user_id, db)
                    logger.info("Sent task reminder", user_id=user_id, task=task.get("name"))
                    break  # One reminder per 5-min window per user

        except Exception as e:
            logger.error("Reminder failed for user", user_id=user_id, error=str(e))


async def _run_archival():
    """Called every hour. Archives expired chat sessions."""
    from app.services.archive_service import archive_expired_sessions
    try:
        count = await archive_expired_sessions()
        if count:
            logger.info("Session archival complete", archived=count)
    except Exception as e:
        logger.error("Session archival failed", error=str(e))


def start_scheduler():
    _scheduler.add_job(_run_reminders, IntervalTrigger(minutes=5), id="reminders", replace_existing=True)
    _scheduler.add_job(_run_archival, IntervalTrigger(hours=1), id="archival", replace_existing=True)
    _scheduler.start()
    logger.info("Reminder scheduler started")


def stop_scheduler():
    _scheduler.shutdown(wait=False)
    logger.info("Reminder scheduler stopped")
