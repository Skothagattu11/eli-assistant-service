import asyncio
from datetime import datetime, date, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import os
import re
import httpx
import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import settings, get_p_headers
from app.core.database import get_supabase
from app.crud.activations import get_active_activations, update_last_reminder_sent
from app.crud.sessions import get_session, save_session
from app.services.context_service import ContextService, UserContext, context_service
from app.services.gemini_client import get_client, make_config, FLASH
from app.services import ai_consent, ai_gateway, activity_checkin, challenge_moments, digest, draft_nudges, log_writer
from app.services.sendblue_client import get_sendblue_client

logger = structlog.get_logger(__name__)
# misfire_grace_time defaults to ONE second. Cloud Run throttles CPU between
# requests, so the loop wakes a few seconds after a job is due and APScheduler
# skips the run outright — logging only "was missed by 0:00:04". The hourly
# archival was skipped this way every hour from 2026-09-15 to 2026-10-01, so no
# chat was summarised in that time. Same failure, same fix as
# hos-notification-system (a426326).
_scheduler = AsyncIOScheduler(
    job_defaults={"misfire_grace_time": 300, "coalesce": True, "max_instances": 1}
)
_context_service = context_service  # shared with the reminder loop: one warm cache


# ─────────────────────────────────────────────────────────────────────────────
# UNUSED SINCE THE DIGESTS LANDED — kept, not dead weight.
#
# These built the Sunshine-shaped morning brief, evening check-in and per-task
# reminder that the three digests replaced. Nothing calls them now.
#
# They are kept because they hold work the digests do not yet do: yesterday's
# completed/skipped task names, a task preview, an LLM-written morning line.
# When the morning digest grows past "you slept 7h 45m", this is the material
# to grow it from. Delete them only after that content has a new home.
# ─────────────────────────────────────────────────────────────────────────────

async def _fetch_yesterday_summary(user_id: str, yesterday_str: str) -> dict:
    """
    Fetch yesterday's checkin and return a structured summary including
    which tasks were completed, skipped, and their categories/names.
    Returns a dict with keys: completed, skipped, total,
    completed_names, skipped_names, energy_rating.
    """
    base = settings.PERSONALIZATION_API_URL
    result = {
        "completed": 0, "skipped": 0, "total": 0,
        "completed_names": [], "skipped_names": [],
        "energy_rating": None,
    }
    try:
        async with httpx.AsyncClient(timeout=6.0, headers=get_p_headers()) as client:
            r = await client.get(f"{base}/api/v1/checkins/{user_id}/{yesterday_str}")
            if r.status_code == 200:
                data = r.json()
                details = data.get("tasks_completed_details") or []
                result["energy_rating"] = data.get("energy_rating")
                for t in details:
                    name = t.get("task_name") or t.get("name") or ""
                    if t.get("completed") is True and not t.get("skipped"):
                        result["completed"] += 1
                        if name:
                            result["completed_names"].append(name)
                    elif t.get("skipped"):
                        result["skipped"] += 1
                        if name:
                            result["skipped_names"].append(name)
                result["total"] = len(details) if details else (data.get("tasks_total") or 0)
    except Exception as e:
        logger.warning("Yesterday checkin fetch failed", user_id=user_id, error=str(e))
    return result


async def _build_morning_message(
    ctx: UserContext,
    yesterday: dict,
) -> str:
    """
    Use Gemini Flash to write a motivational, emotionally connecting morning brief.
    Covers: yesterday's recap → today's biometrics → today's protocol + tasks.
    Falls back to a plain template if Gemini fails.
    """
    # ── Data block for the model ──────────────────────────────────────────────
    lines = []

    # Yesterday recap — counts + specific task names + skipped
    if yesterday.get("total"):
        lines.append(
            f"Yesterday: {yesterday['completed']}/{yesterday['total']} tasks completed"
        )
    if yesterday.get("completed_names"):
        lines.append(f"Completed tasks: {', '.join(yesterday['completed_names'])}")
    if yesterday.get("skipped_names"):
        lines.append(f"Skipped tasks: {', '.join(yesterday['skipped_names'])}")
    if yesterday.get("energy_rating") is not None:
        lines.append(f"Yesterday's energy rating: {yesterday['energy_rating']}/10")
    if ctx.yesterday_strain is not None:
        lines.append(f"Yesterday strain: {ctx.yesterday_strain:.1f}")

    # Today's biometrics (from last night's sleep)
    if ctx.recovery_score is not None:
        lines.append(f"Recovery: {ctx.recovery_score:.0f}%")
    if ctx.hrv_rmssd is not None:
        lines.append(f"HRV: {ctx.hrv_rmssd:.0f} ms")
    if ctx.sleep_duration_hours is not None:
        eff = f" ({ctx.sleep_efficiency_pct:.0f}% efficiency)" if ctx.sleep_efficiency_pct else ""
        lines.append(f"Sleep: {ctx.sleep_duration_hours:.1f} h{eff}")
    if ctx.rhr is not None:
        lines.append(f"Resting HR: {ctx.rhr} bpm")

    # Today's plan
    if ctx.protocol_name:
        lines.append(f"Today's protocol: {ctx.protocol_name} ({ctx.energy_zone} zone)")
    if ctx.day_tagline:
        lines.append(f"Day theme: {ctx.day_tagline}")
    if ctx.protocol_why:
        lines.append(f"Why this protocol: {ctx.protocol_why}")
    if ctx.today_approach:
        lines.append(f"Approach: {ctx.today_approach}")

    # Tasks
    task_names = [t.get("name", "") for t in ctx.tasks if t.get("name")]
    total_min = sum(t.get("duration_minutes", 0) for t in ctx.tasks)
    if task_names:
        lines.append(f"Tasks today ({len(task_names)}, {total_min} min total): "
                     f"{', '.join(task_names[:5])}")

    # Weekly context
    if ctx.weekly_focus:
        lines.append(f"Week focus: {ctx.weekly_focus}")
    if ctx.weekly_goals_completed and ctx.weekly_goal_count:
        lines.append(
            f"Weekly goals: {ctx.weekly_goals_completed}/{ctx.weekly_goal_count} done, "
            f"{ctx.weekly_goals_on_track} on-track"
        )
    if ctx.primary_goals:
        lines.append(f"User's goals: {', '.join(ctx.primary_goals[:3])}")

    # Health patterns / alerts
    if ctx.health_overall:
        lines.append(f"Health insight: {ctx.health_overall}")
    if ctx.health_patterns:
        lines.append(f"Patterns: {'; '.join(ctx.health_patterns[:2])}")

    data_block = "\n".join(lines)

    system_prompt = (
        "You write the daily morning message for a high-performance health app called Entropy. "
        "The user has signed up for a specific wellness protocol (strength, sleep, recovery, etc.) "
        "and receives a personalized daily plan of tasks each morning. "
        "Your message should be warm, direct, and motivating — like a coach who knows them well. "
        "Structure:\n"
        "  (1) Brief, specific acknowledgment of yesterday: mention task names completed or skipped "
        "and what that means (e.g. skipping strength means today is a chance to address it). "
        "If energy rating was given yesterday, reference how they felt.\n"
        "  (2) Today's biometrics: honestly frame recovery/HRV/sleep — if low, acknowledge it and "
        "explain why the protocol is still right; if high, build on the momentum.\n"
        "  (3) Today's protocol and 2-3 specific task names as concrete next actions.\n"
        "Rules: 3-5 sentences total. No emojis. No markdown. No bullet lists — flowing sentences only. "
        "Speak to the user directly as 'you'. Do not mention the app name. "
        "Do not end with a question — the task list and deep links follow."
    )

    user_prompt = (
        f"Write the morning brief for this user.\n\n"
        f"Data:\n{data_block}\n\n"
        f"3-5 sentences. Reference specific task names from yesterday AND today. "
        f"If tasks were skipped yesterday, address how today connects to that. "
        f"Be specific and motivating — not generic."
    )

    # Health data reaches the model only with an explicit yes; anyone else
    # gets the plain fallback below (ai_consent.py: NULL is not consent here).
    if ai_consent.granted(ctx.user_id):
        try:
            client = get_client()
            config = make_config(system_instruction=system_prompt, temperature=0.5, max_tokens=180)
            with ai_gateway.use_subject(ctx.user_id, "reminder", background=True):
                resp = await client.aio.models.generate_content(
                    model=FLASH,
                    contents=user_prompt,
                    config=config,
                )
            message = (resp.text or "").strip()
            if message:
                return message
        except Exception as e:
            logger.warning("Gemini morning message failed", user_id=ctx.user_id, error=str(e))

    # Plain fallback
    metrics = []
    if ctx.recovery_score is not None:
        metrics.append(f"Recovery {ctx.recovery_score:.0f}%")
    if ctx.hrv_rmssd is not None:
        metrics.append(f"HRV {ctx.hrv_rmssd:.0f}ms")
    if ctx.sleep_duration_hours is not None:
        metrics.append(f"Sleep {ctx.sleep_duration_hours:.1f}h")
    parts = ["Good morning."]
    if metrics:
        parts.append(" \u00b7 ".join(metrics))
    if ctx.protocol_name:
        parts.append(f"{ctx.protocol_name} \u00b7 {len(ctx.tasks)} tasks \u00b7 {total_min} min")
    return "\n".join(parts)


async def _morning_brief_content(ctx: UserContext, yesterday_str: str) -> dict:
    """Return Sunshine rich message content for morning brief.

    Fetches yesterday's checkin (task names + types completed/skipped + energy rating),
    generates a Gemini-powered motivational morning message covering yesterday's recap,
    today's biometrics, and today's protocol + task list. Deep links into the plan and first task.
    """
    yesterday = await _fetch_yesterday_summary(ctx.user_id, yesterday_str)
    message = await _build_morning_message(ctx, yesterday)

    # Build the task preview list (first 3 tasks with times)
    task_lines = []
    for t in ctx.tasks[:3]:
        name = t.get("name", "")
        duration = t.get("duration_minutes")
        time_str = t.get("scheduled_time", "")
        parts = [time_str, name, f"{duration}m"] if time_str else [name, f"{duration}m"]
        task_lines.append(" \u00b7 ".join(p for p in parts if p))
    if len(ctx.tasks) > 3:
        task_lines.append(f"+ {len(ctx.tasks) - 3} more \u2192 entropy://plan/today")

    task_preview = "\n".join(task_lines)
    full_text = f"{message}\n\n{task_preview}" if task_preview else message

    # Actions — link + postback can mix (Sunshine API rule)
    actions = [
        {"type": "link", "text": "View Today's Plan", "uri": "entropy://plan/today"},
    ]
    # Deep link into the first task if available
    first_task = ctx.tasks[0] if ctx.tasks else None
    if first_task and first_task.get("task_id"):
        actions.append({
            "type": "link",
            "text": f"Start: {first_task['name'][:20]}",
            "uri": f"entropy://session/{first_task['task_id']}",
        })
    actions.append({"type": "postback", "text": "What's first?", "payload": "WHATS_NEXT"})

    return {
        "type": "text",
        "text": full_text,
        "actions": actions,
    }


def _task_reminder_content(task: dict) -> dict:
    """Return Sunshine rich message content for a task reminder with quick-reply buttons."""
    name = task.get("name", "Task")
    duration = task.get("duration_minutes", "?")
    task_id = task.get("task_id", "")

    # Sunshine API: reply actions cannot be mixed with link actions in same message.
    # Use postback (which CAN mix with links) for task commands.
    return {
        "type": "text",
        "text": f"{task.get('scheduled_time', '')} \u00b7 {name} \u00b7 {duration} min",
        "actions": [
            {"type": "link", "text": "Start Session", "uri": f"entropy://session/{task_id}"},
            {"type": "postback", "text": "Done", "payload": "TASK_COMPLETE"},
            {"type": "postback", "text": "Skip", "payload": "TASK_SKIP"},
            {"type": "postback", "text": "Why?", "payload": "TASK_WHY"},
        ],
    }


async def _fetch_real_tasks_completed(user_id: str, date_str: str) -> tuple[int, int]:
    """
    Fetch task counts from the checkin endpoint.
    The top-level `tasks_completed` field is often 0 (auto-submit bug); always
    count from `tasks_completed_details` — completed=True AND skipped=False.
    Returns (completed, total).
    """
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=6.0, headers=get_p_headers()) as client:
            r = await client.get(f"{base}/api/v1/checkins/{user_id}/{date_str}")
            if r.status_code == 200:
                data = r.json()
                details = data.get("tasks_completed_details") or []
                completed = sum(
                    1 for t in details
                    if t.get("completed") is True and not t.get("skipped")
                )
                total = len(details) if details else (data.get("tasks_total") or 0)
                if completed or total:
                    return completed, total
    except Exception as e:
        logger.warning("Checkin fetch for task count failed", user_id=user_id, error=str(e))
    return 0, 0


async def _build_evening_summary(ctx: UserContext, tasks_completed: int, tasks_total: int) -> str:
    """
    Use Gemini Flash to generate a personalized 2-3 sentence day summary
    using the user's full health context, task progress, and weekly goal status.
    Falls back to a plain template if Gemini fails.
    """
    # Build a rich data block for the model
    lines = []
    if ctx.protocol_name:
        lines.append(f"Protocol: {ctx.protocol_name} ({ctx.energy_zone} zone)")
    lines.append(f"Tasks completed: {tasks_completed}/{tasks_total}")

    if ctx.recovery_score is not None:
        lines.append(f"Recovery: {ctx.recovery_score:.0f}%")
    if ctx.hrv_rmssd is not None:
        lines.append(f"HRV: {ctx.hrv_rmssd:.0f} ms")
    if ctx.sleep_duration_hours is not None:
        lines.append(f"Sleep: {ctx.sleep_duration_hours:.1f} h")
    if ctx.daily_strain is not None:
        lines.append(f"Strain: {ctx.daily_strain:.1f}")
    if ctx.daily_steps is not None:
        lines.append(f"Steps: {ctx.daily_steps:,}")
    if ctx.health_overall:
        lines.append(f"Health summary: {ctx.health_overall}")

    # Weekly goal progress
    if ctx.weekly_goals:
        completed_goals = ctx.weekly_goals_completed
        total_goals = ctx.weekly_goal_count
        on_track = ctx.weekly_goals_on_track
        behind = ctx.weekly_goals_behind
        lines.append(
            f"Weekly goals: {completed_goals}/{total_goals} complete, "
            f"{on_track} on-track, {behind} behind"
        )
        goal_labels = [g["label"] for g in ctx.weekly_goals if g.get("label")][:3]
        if goal_labels:
            lines.append(f"Active goals: {', '.join(goal_labels)}")

    if ctx.primary_goals:
        lines.append(f"User goals: {', '.join(ctx.primary_goals[:3])}")

    data_block = "\n".join(lines)

    system_prompt = (
        "You write concise end-of-day check-in messages for a health app. "
        "Style: direct, warm, 2-3 sentences max. No emojis. No markdown. "
        "Acknowledge the day specifically — tasks done, a health metric highlight, "
        "or weekly goal progress. End with a natural transition into the energy rating ask. "
        "Do NOT include the rating scale itself — that is shown as buttons below the message."
    )

    user_prompt = (
        f"Write an end-of-day check-in message for this user.\n\n"
        f"Data:\n{data_block}\n\n"
        f"Keep it to 2-3 sentences. Mention 1-2 specific data points. "
        f"End naturally so 'How was your energy today?' can follow as a button prompt."
    )

    # Health data reaches the model only with an explicit yes; anyone else
    # gets the plain fallback below (ai_consent.py: NULL is not consent here).
    if ai_consent.granted(ctx.user_id):
        try:
            client = get_client()
            config = make_config(system_instruction=system_prompt, temperature=0.4, max_tokens=120)
            with ai_gateway.use_subject(ctx.user_id, "reminder", background=True):
                resp = await client.aio.models.generate_content(
                    model=FLASH,
                    contents=user_prompt,
                    config=config,
                )
            summary = (resp.text or "").strip()
            if summary:
                return summary
        except Exception as e:
            logger.warning("Gemini evening summary failed", user_id=ctx.user_id, error=str(e))

    # Plain fallback
    parts = [f"End of day · {tasks_completed}/{tasks_total} tasks complete."]
    if ctx.recovery_score is not None:
        parts.append(f"Recovery {ctx.recovery_score:.0f}%.")
    return " ".join(parts)


async def _evening_checkin_content(ctx: UserContext, date_str: str) -> dict:
    """Return Sunshine rich message content for evening check-in.

    Fetches the real task count from the checkin endpoint (top-level
    `tasks_completed` is unreliable), then generates a Gemini-personalized
    day summary before presenting the energy rating buttons.
    """
    tasks_completed, tasks_total = await _fetch_real_tasks_completed(ctx.user_id, date_str)
    # Fallback to context values if checkin fetch returned nothing
    if not tasks_total:
        tasks_completed = ctx.tasks_completed
        tasks_total = ctx.tasks_total or len(ctx.tasks)

    summary = await _build_evening_summary(ctx, tasks_completed, tasks_total)

    return {
        "type": "text",
        "text": f"{summary}\n\nHow was your energy today?",
        "actions": [
            {"type": "reply", "text": "1-3 Low", "payload": "CHECKIN_LOW"},
            {"type": "reply", "text": "4-6 Mid", "payload": "CHECKIN_MID"},
            {"type": "reply", "text": "7-8 Good", "payload": "CHECKIN_GOOD"},
            {"type": "reply", "text": "9-10 Great", "payload": "CHECKIN_GREAT"},
        ],
    }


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


#: Local hours a proactive message may land in. Outside this, nothing sends —
#: the same window the push side enforces. A reminder is not worth a 4am buzz.
_WAKING_START, _WAKING_END = 6, 23

#: How long a reminder waits before saying it again.
#:
#: A reminder repeats until the member stops it, which is what makes it a
#: reminder rather than an announcement. 20 minutes is long enough not to
#: hector and short enough to still be about the thing.
#:
#: It is bounded by the waking window above, so an unanswered reminder goes
#: quiet overnight instead of repeating into the small hours — the member's
#: silence at 23:00 is not consent to be woken at 03:00.
_SNOOZE_MINUTES = 20


def _snooze_due(rem: dict, now_utc: datetime) -> bool:
    """Whether a reminder that has already fired should say itself again."""
    if not rem.get("fires"):
        return False
    last = rem.get("last_sent")
    if not last:
        return True
    try:
        sent = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return (now_utc - sent) >= timedelta(minutes=_SNOOZE_MINUTES)


async def _digest_link(user_id: str) -> Optional[str]:
    """A /m link that opens this member's own day.

    Reuses the assistant's minting path so a digest link and a link the
    assistant hands out in conversation are the same kind of thing — one short
    code per member, revoked together on STOP.

    None on failure, and the digest still sends: a text that names the day's
    numbers is useful without a link, and a link that 404s is worse than none.
    """
    try:
        from app.services.assistant_tools import _short_url, _vitals_token  # noqa: PLC0415

        token = await _vitals_token(user_id)
        return _short_url(token, None, []) if token else None
    except Exception as e:  # noqa: BLE001
        logger.warning("digest.link_failed", error=str(e)[:160])
        return None


#: Members who get the full morning summary. Comma-separated user_ids, or "*"
#: for everyone.
#:
#: Unset means nobody, and every member keeps the short morning text they get
#: today. That is the deliberate default: this is the first proactive message
#: whose CONTENT is new, it lands at the member's wake time, and a bad line
#: reaches everyone at once with no way to recall it. So it opens on one number
#: and widens by env var, with no deploy either way.
_SUMMARY_ALLOWLIST = "MORNING_SUMMARY_USER_IDS"


def _gets_full_summary(user_id: str) -> bool:
    raw = (os.environ.get(_SUMMARY_ALLOWLIST) or "").strip()
    if not raw:
        return False
    if raw == "*":
        return True
    return str(user_id) in {p.strip() for p in raw.split(",") if p.strip()}


def _sun_logged(user_id: str, day: str) -> bool:
    """Did they complete a sun session today?

    Read here rather than off UserContext, which has no sun field at all — a
    `getattr(ctx, "sun_exposure_min", 0)` looked right, compiled, and would have
    returned 0 forever. The table is the same one the vitals page sums
    (`_sun` in vitals_routes): sessions carry a timestamp, so the window is the
    day in UTC and a session straddling midnight counts to the day it started.

    False on any failure. This only gates whether a card is OFFERED, so a read
    error costs one missed offer rather than a wrong claim.
    """
    try:
        start = f"{day}T00:00:00+00:00"
        end = f"{(date.fromisoformat(day) + timedelta(days=1)).isoformat()}T00:00:00+00:00"
        rows = (
            get_supabase().table("sun_exposure_sessions").select("status")
            .eq("user_id", user_id)
            .gte("started_at", start).lt("started_at", end)
            .execute()
        ).data or []
        return any((r.get("status") or "").lower() == "completed" for r in rows)
    except Exception as e:  # noqa: BLE001
        logger.info("digest.sun_read_failed", error=str(e)[:120])
        return False


_SLEEP_PETAL_RE = re.compile(r"(\d+)\s*h(?:\s*(\d+)\s*m)?", re.I)


def _sleep_hours_from_petals(petals) -> Optional[float]:
    """Hours from the vitals sleep petal, whose value is text like "7h 00m".

    None when there is no sleep petal or it cannot be read — which the caller
    treats as "no reading", not as zero. A zero here would be reported as a night
    of no sleep.
    """
    for p in petals or []:
        if (p or {}).get("id") != "sleep":
            continue
        raw = str((p or {}).get("value") or "")
        m = _SLEEP_PETAL_RE.search(raw)
        if not m:
            return None
        hours = int(m.group(1)) + (int(m.group(2) or 0) / 60.0)
        return round(hours, 2) or None
    return None


async def _morning_extras(user_id: str, day: str, ctx) -> dict:
    """Readiness, yesterday and the week — the morning summary's inputs.

    FAILS SOFT, ALWAYS

    Every return path is a dict that `build_morning` accepts. On any failure that
    dict is empty, and build_morning falls back to the two-line text it sent
    before this existed — a path with its own test. The alternative is a member
    getting silence at 07:00 because a snapshot call timed out, and silence is
    the one outcome a daily digest cannot afford.

    One extra HTTP call, morning only. The afternoon and evening digests are
    unchanged, so this is one round trip per member per day rather than three.
    """
    if not _gets_full_summary(user_id):
        return {}

    extras: dict = {}

    # The snapshot carries readiness AND the petals that explain it. Fetched the
    # way a service must: mint the member's own short code with the service key,
    # then present it — /api/v1/vitals/{date} is link-or-member authenticated and
    # a scheduler is neither.
    try:
        from app.services.assistant_tools import _vitals_token  # noqa: PLC0415

        token = await _vitals_token(user_id)
        if token:
            base = settings.PERSONALIZATION_API_URL.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as c:
                r = await c.get(f"{base}/api/v1/vitals/{day}",
                                headers={"x-vitals-token": token})
            if r.status_code == 200:
                snap = r.json() or {}
                extras["readiness"] = snap.get("readiness")
                extras["petals"] = snap.get("petals")
                # SLEEP COMES FROM HERE, NOT FROM ctx.
                #
                # ctx.sleep_duration_hours is the wearable figure out of the
                # context snapshot. A member who tells the assistant how they
                # slept has it written to manual_health_entries through the vitals
                # endpoint, which that snapshot does not pick up — so a logged
                # night left the digest still saying "Sleep — reply with last
                # night's hours", asking for something they had just given us.
                #
                # The vitals snapshot is the source that sees both: this member's
                # sleep petal reads "7h 00m" with source "manual" while ctx has
                # None. The caller falls back to ctx when there is no petal.
                hours = _sleep_hours_from_petals(snap.get("petals"))
                if hours is not None:
                    extras["sleep_hours"] = hours
            else:
                logger.info("digest.vitals_unavailable", status=r.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("digest.vitals_failed", error=str(e)[:160])

    # Yesterday, from what the assistant actually recorded.
    try:
        yday = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        extras["yesterday"] = log_writer.get_day(user_id, yday)
    except Exception as e:  # noqa: BLE001
        logger.warning("digest.yesterday_failed", error=str(e)[:160])

    # Classes since Monday. None on failure rather than 0 — a read error must
    # not be reported as "no classes", which is the zero-is-not-a-reading rule
    # applied to a number nobody measured.
    try:
        d = date.fromisoformat(day)
        monday = (d - timedelta(days=d.weekday())).isoformat()
        rows = (
            get_supabase().table("club_class_logs").select("log_date")
            .eq("user_id", user_id).gte("log_date", monday).execute()
        ).data or []
        extras["classes_this_week"] = len(rows)
    except Exception as e:  # noqa: BLE001
        logger.info("digest.classes_failed", error=str(e)[:120])

    # When today's sun is worth going out in, for this member's skin.
    #
    # The only time-sensitive thing in the message: everything else can be acted
    # on whenever. The computation already existed inside the cron that fires the
    # vitamin D push, where the member reading their day in full could not see it.
    #
    # An unavailable window is NOT an error — no saved location, no UV data, or a
    # February day where no hour clears the threshold. digest.sun_bullet decides
    # which of those is worth a line, so the whole payload is passed through.
    try:
        base = settings.PERSONALIZATION_API_URL.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(f"{base}/api/v1/vitamin-d/best-window/{user_id}",
                            headers=get_p_headers())
        if r.status_code == 200:
            extras["sun"] = r.json()
        else:
            logger.info("digest.sun_unavailable", status=r.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("digest.sun_failed", error=str(e)[:160])

    # Active challenges, with progress and what is still needed.
    #
    # Fetched rather than read from the DB here because the challenge model is not
    # obvious and belongs to the service that owns it: every ACTIVE challenge in
    # production is `tracking: v2`, participation is club membership rather than a
    # `challenge_participants` row, and progress comes from an RPC indexed by
    # challenge week. Duplicating that in the scheduler would mean two places to
    # fix when it changes again.
    try:
        base = settings.PERSONALIZATION_API_URL.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(f"{base}/api/v1/community/challenges/active",
                            params={"user_id": user_id}, headers=get_p_headers())
        if r.status_code == 200:
            extras["challenges"] = (r.json() or {}).get("challenges") or []
        else:
            logger.info("digest.challenges_unavailable", status=r.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("digest.challenges_failed", error=str(e)[:160])

    # No coach-protocol fetch: the morning shows challenges, not protocols (see
    # digest.build_morning). Expert-led challenges come with the challenges above.

    # Today's plan, already in hand from the context fetch above.
    extras["protocol_name"] = getattr(ctx, "protocol_name", "") or ""
    tasks = getattr(ctx, "tasks", None) or []
    extras["task_count"] = len(tasks)
    mins = sum(int(t.get("duration_minutes") or 0) for t in tasks)
    extras["total_minutes"] = mins or None

    return extras


def _due_reminders(user_id: str, db) -> list:
    """Every reminder this member has set, plan tasks included.

    WHY CPT_ IS HERE NOW

    It used to be excluded, on the reasoning that a plan-task reminder deep-links
    into the app and therefore "stays on push". That stopped being true the day the
    push pipeline started skipping Sendblue members outright
    (hos-personalization-api 3c32c13, "the push pipeline stops consuming Sendblue
    members' reminders").

    Both halves were individually right and together they said push owns it AND
    iMessage owns it, so nobody sent it. Observed: a live `CPT_` reminder at 12:30
    local, active, that no channel delivered — and `task_reminder` deliveries for
    this member going 22-29/day, then 4, then 0 for three days straight from the
    day that commit shipped.

    One pipeline per member is the right shape; this makes it true. The cost is the
    deep-link a push carried, which is worth less than the reminder arriving.

    VOLUME IS NOT THE OLD VOLUME

    The 22-29/day came from the push side re-nagging: _MAX_FIRES_PER_ARMING 3,
    every 21 minutes, with no way to answer it. This path sends once on the first
    fire and again only when the member snoozes. Adding CPT_ adds one message per
    reminder per day, for reminders the member set by hand.

    RUN_ / RUNH_ (CHALLENGE SESSIONS AND HABITS) — THE SAME GAP AGAIN

    A reminder set on a challenge habit from Today is stored as RUNH_<run>_<item>
    (a session as RUN_...). The push cron skips Sendblue members, this list left
    both prefixes out, and the app drops its own local habit reminder once a
    server one exists for that habit ("the server one fires until done") — so
    for a Sendblue member, setting the reminder silenced the habit completely.
    Observed live 2026-10-27: an active RUNH_ reminder at 14:44, fires_today 0,
    next_fire_at never advanced.

    PUSH FIRST, THEN THIS (2026-10-29)

    Every reminder is listed here (the morning digest previews the day's), but
    one is only TEXTED once hos-personalization-api has handed it over: push at
    its time, push again 15 minutes later, and only if neither was opened and
    the task is not done does it set `stage` to 'imessage', 30 minutes after the
    second push. `stage` is in each item; _run_reminders sends 'imessage' and
    repeats 'texted'. A reminder push owns is never texted, and no reminder is
    folded into a digest any more.
    """
    try:
        res = (
            db.table("user_task_reminders")
            .select("id, task_name, remind_at_time, current_task_id, "
                    "apply_to_recurring, fires_today, updated_at, stage")
            .eq("user_id", user_id)
            .eq("is_active", True)
            .execute()
        )
        rows = getattr(res, "data", None) or []
    except Exception as e:  # noqa: BLE001
        logger.warning("digest.reminder_read_failed", error=str(e)[:160])
        return []
    # CPT_ included — see the docstring. Still a prefix allowlist rather than
    # "everything", so a reminder kind added later has to be considered rather
    # than inheriting a channel by default.
    prefixes = ("custom_", "SUPP_", "foundation_", "CPT_", "RUN_", "RUNH_")
    return [
        {
            "what": r.get("task_name"),
            "at": r.get("remind_at_time"),
            "id": r.get("id"),
            "recurring": bool(r.get("apply_to_recurring")),
            "fires": int(r.get("fires_today") or 0),
            "last_sent": r.get("updated_at"),
            "stage": r.get("stage"),
        }
        for r in rows
        if str(r.get("current_task_id") or "").startswith(prefixes)
    ]


def _profile_times(user_id: str, db) -> dict:
    """wake_time and sleep_time as the PROFILE holds them — absent if absent.

    Deliberately not ctx.wake_time: ContextService defaults that to "07:00"
    when the profile is empty, which would make every unanchored member look
    anchored to 07:00.
    """
    try:
        res = (
            db.table("user_profiles")
            .select("onboarding_data")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        od = (rows[0].get("onboarding_data") or {}) if rows else {}
        return {"wake_time": od.get("wake_time"), "sleep_time": od.get("sleep_time")}
    except Exception as e:  # noqa: BLE001
        logger.warning("digest.profile_read_failed", user_id=user_id, error=str(e)[:160])
        return {"wake_time": None, "sleep_time": None}


async def _send_text(number: str, content: dict) -> bool:
    """Send one proactive message, and say whether it left the building.

    The content builders return Sunshine-shaped dicts — `{"type", "text",
    "actions"}` — because that is what the AMB channel wanted. Sendblue takes
    plain text, so the text is what travels and the quick-reply actions are
    dropped; they have no Sendblue equivalent and a half-rendered button is
    worse than a sentence.

    Returns False rather than raising. The caller uses the result to decide
    whether to record the send, which is the whole point of this function
    existing: every send used to be wrapped in `if sunshine:` while the
    bookkeeping ran unconditionally, so the scheduler recorded morning briefs
    it had never sent.
    """
    text = (content or {}).get("text")
    if not text:
        logger.warning("reminder.empty_content", number_len=len(number or ""))
        return False
    try:
        res = await get_sendblue_client().send_message(number, text)
        if not res:
            logger.warning("reminder.send_rejected", number_len=len(number or ""))
            return False
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("reminder.send_failed", error=str(e)[:200])
        return False


def _already_sent(session: dict, kind: str, date_str: str) -> bool:
    """Whether this member already got this message today.

    Reads the session's own last_context, which the sends already write, so
    this needs no new table. Guards against the 5-minute loop overlapping
    itself across Cloud Run revisions — max_instances=1 holds within one
    instance and not between two.
    """
    last = (session or {}).get("last_context") or {}
    return last.get("type") == kind and last.get("date") == date_str


#: Members who get post-workout check-ins. Same lever as the morning summary, and
#: unset means nobody — this sends a message every time a session is detected,
#: which is the one new message type whose VOLUME is set by the member's
#: behaviour rather than by us.
_ACTIVITY_ALLOWLIST = "ACTIVITY_CHECKIN_USER_IDS"

#: Optional ceiling per member per day. Unset means no cap, which is the chosen
#: behaviour — but the observed data is 2.17 sessions on an active day, 4+ on 13%
#: of them and 8 on the worst. If that turns into a muted thread, setting this
#: caps it without a deploy.
_ACTIVITY_DAILY_CAP = "ACTIVITY_CHECKIN_DAILY_CAP"


def _gets_activity_checkins(user_id: str) -> bool:
    raw = (os.environ.get(_ACTIVITY_ALLOWLIST) or "").strip()
    if not raw:
        return False
    return raw == "*" or str(user_id) in {p.strip() for p in raw.split(",") if p.strip()}


def _sent_today(user_id: str, db) -> int:
    try:
        rows = (
            db.table("activity_checkins_sent").select("event_id")
            .eq("user_id", user_id)
            .gte("sent_at", f"{date.today().isoformat()}T00:00:00+00:00")
            .execute()
        ).data or []
        return len(rows)
    except Exception:  # noqa: BLE001
        # Unknown, so do not block on it. The per-event dedupe below is what
        # actually prevents repeats; this is only the optional ceiling.
        return 0


def _claim_event(event_id: str, user_id: str, db) -> bool:
    """True the first time this session is claimed, False for a repeat.

    The claim is the dedupe. The poll runs every 5 minutes and a session stays
    inside its window for hours, so without this one run would produce roughly 60
    identical messages.

    Claimed BEFORE sending, deliberately: a crash between claim and send costs
    one missed check-in, and the other order costs a member sixty texts.
    """
    try:
        db.table("activity_checkins_sent").insert(
            {"event_id": event_id, "user_id": user_id}).execute()
        return True
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "duplicate key" in msg or "23505" in msg:
            return False
        logger.warning("activity.claim_failed", error=msg[:140])
        return False


async def _run_activity_checkins(activations: list, db) -> None:
    """One message per finished workout, to members who are opted in.

    Timed from the session's END rather than from when we heard about it: those
    are hours apart in real data, and "how did that go?" is only right relative to
    when the member actually finished.
    """
    opted = [a for a in activations
             if a.get("phone_number") and _gets_activity_checkins(a["user_id"])]
    if not opted:
        return

    try:
        cap = int(os.environ.get(_ACTIVITY_DAILY_CAP) or 0)
    except ValueError:
        cap = 0

    since = (datetime.now(timezone.utc) - timedelta(
        hours=activity_checkin.STALE_AFTER_HOURS + 1)).isoformat()

    for act in opted:
        user_id, number = act["user_id"], act["phone_number"]
        try:
            events = (
                db.table("user_detected_events")
                .select("id, name, start_time, end_time, duration_seconds, raw")
                .eq("user_id", user_id).eq("category", "workout")
                .gte("end_time", since)
                .order("end_time", desc=True).limit(10).execute()
            ).data or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("activity.events_read_failed", error=str(exc)[:140])
            continue

        for ev in events:
            if not activity_checkin.is_due(ev):
                continue
            if cap and _sent_today(user_id, db) >= cap:
                logger.info("activity.capped", cap=cap)
                break
            if not _claim_event(ev["id"], user_id, db):
                continue

            msg = activity_checkin.build_checkin(ev)
            if not msg:
                continue
            if await _send_text(number, {"text": msg}):
                logger.info("activity.checkin_sent", name=ev.get("name"))
            else:
                logger.warning("activity.checkin_send_failed")


def _member_local_now(user_id: str) -> datetime:
    """The member's local clock, from their profile timezone (same lookup the
    day boundaries use). UTC when it cannot be resolved."""
    try:
        from app.core.database import get_user_local_date  # noqa: PLC0415

        _today, tz_name = get_user_local_date(user_id, get_supabase())
        return _now_in_timezone(tz_name)
    except Exception:  # noqa: BLE001
        return datetime.now(timezone.utc)


async def _run_reminders():
    """Called every 5 minutes. Sends due task reminders and morning briefs."""
    db = get_supabase()
    from datetime import timedelta
    # No server-wide `today` here on purpose. It is resolved per member inside
    # the loop, because one UTC date for everybody is what sent "Nothing logged
    # yet today" to members who had logged all day. _member_today falls back to
    # the server's date itself when a timezone cannot be resolved.

    activations = get_active_activations(db)
    if not activations:
        return

    logger.info("Reminder check", active_users=len(activations))

    # Post-workout check-ins run first and separately from the digests: they are
    # timed off a session's own end, not off the member's day, so they do not
    # belong in the three-window loop below.
    await _run_activity_checkins(activations, db)

    # Live challenge moments (hos-messaging-service#3): "maya hit today's goal",
    # "Goal reached in Steps". The push side leaves these for assistant members;
    # texting them here is what replaces the push. Never lets a failure stop the
    # digests below.
    try:
        await challenge_moments.run(activations, db, _send_text, _member_local_now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("moments.run_failed", error=str(exc)[:160])

    # Meals shown and never confirmed: one nudge, one last call. Same shape and
    # the same isolation as the moments above.
    if settings.DRAFT_NUDGES_ENABLED:
        try:
            await draft_nudges.run(activations, db, _send_text, _member_local_now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("nudges.run_failed", error=str(exc)[:160])

    for act in activations:
        user_id = act["user_id"]
        # Sendblue addresses by number. The old guard here was
        # `if not conversation_sid: continue` — a Sinch concept that Sendblue
        # rows do not carry — so every Sendblue member was dropped before
        # reaching a send. get_active_activations now filters to
        # channel='sendblue' with a phone_number, so this is belt and braces.
        number = act.get("phone_number")
        if not number:
            continue

        # TODAY WHERE THE MEMBER IS, NOT WHERE THE SERVER IS.
        #
        # This loop used one `date.today()` computed once, for everybody. Cloud
        # Run is UTC, and the evening digest goes out at 20:30 local — 00:30
        # UTC — so for every Eastern member that date was ALREADY TOMORROW. The
        # evening message then read an empty day and said "Nothing logged yet
        # today" to someone who had logged all day.
        #
        # It was not intermittent, it was the evening: morning (07:00 local,
        # 11:00 UTC) and afternoon (13:00, 17:00 UTC) both fall before the
        # rollover and were always right, which is what made it look random.
        #
        # log_writer._member_today is the fix that already existed for exactly
        # this bug on the logging side; the digests simply never used it.
        today = log_writer._member_today(user_id).isoformat()
        yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()

        try:
            # Refreshed at 20 minutes, inside the 30-minute TTL: this loop runs
            # every 5, so the entry never expires and the member's next message
            # to Eli reads it from cache.
            ctx = await _context_service.fetch(user_id, today, max_age_s=20 * 60)

            # Determine if this is the evening check-in window so we can
            # force-refresh the context (stale 30-min cache misses end-of-day data).
            now_local_pre = _now_in_timezone(ctx.timezone or "UTC")
            sleep_min_pre = _parse_hhmm(ctx.sleep_time)
            is_evening_window = (
                sleep_min_pre is not None
                and _minutes_since_midnight(now_local_pre) >= sleep_min_pre - 35
                and _minutes_since_midnight(now_local_pre) < sleep_min_pre - 25
            )
            if is_evening_window:
                ctx = await _context_service.fetch(user_id, today, force_refresh=True)

            # Compute current time in user's local timezone
            now_local = _now_in_timezone(ctx.timezone or "UTC")

            # Nothing proactive outside waking hours, whatever the member's
            # configured times say. A wake_time of 04:30 is a real answer to
            # "when do you get up" and not permission to text at 04:30; and a
            # null timezone resolves to UTC above, which for a member in
            # Kolkata is 05:30 off. The push side enforces the same window.
            if not (_WAKING_START <= now_local.hour < _WAKING_END):
                continue

            now_minutes = _minutes_since_midnight(now_local)
            window_start = now_minutes
            window_end = now_minutes + 5

            # Preserve current pending_relay state so we don't clobber it
            existing_session = get_session(user_id, db) or {}
            pending_relay = existing_session.get("pending_relay", False)
            pending_message = existing_session.get("pending_message")
            profile = _profile_times(user_id, db)

            # ── the three digests ───────────────────────────────────────
            #
            # These replace what used to be here: a morning brief, an evening
            # check-in, and one send per scheduled task. That shape made the
            # message count a function of how much the member tracked, which
            # is the thing that gets a thread muted.
            #
            # Anchored to the member's own wake and sleep where those are
            # known, read from the PROFILE rather than from ctx —
            # ContextService fills ctx.wake_time with "07:00" when the profile
            # has none, so ctx cannot distinguish a real 07:00 from a default,
            # and 130 of 166 profiles have none.
            windows = digest.resolve_windows(
                profile_wake=profile.get("wake_time"),
                profile_sleep=profile.get("sleep_time"),
                activated_at=act.get("activated_at"),
            )
            if windows is None:
                # Unanchorable and still inside the grace period: their real
                # times may be one onboarding screen away.
                continue

            all_reminders = _due_reminders(user_id, db)

            # Reminders are texted on their own clock, before the digest block,
            # because most ticks have no digest at all.
            #
            # Push first (2026-10-29): only reminders hos-personalization-api has
            # handed over after two unanswered pushes are texted. 'imessage' is
            # the first text; 'texted' repeats on the snooze clock until done.
            handed_over = [r for r in all_reminders if r.get("stage") in ("imessage", "texted")]
            now_utc = datetime.now(timezone.utc)
            for rem in handed_over:
                first_fire = rem.get("stage") == "imessage"
                # A reminder repeats until the member stops it. That is the
                # difference between a reminder and an announcement, and with
                # an explicit way out it is the member's choice how long it
                # goes on — unlike the push side, which re-nagged 165 times in
                # a week with no way to answer it.
                repeat = rem.get("stage") == "texted" and _snooze_due(rem, now_utc)
                if not (first_fire or repeat):
                    continue

                text = digest.build_reminder_only(rem)
                if not text or not await _send_text(number, {"text": text}):
                    continue

                # The thread is now about this reminder, so a bare "done"
                # closes it rather than guessing at a plan task.
                save_session(
                    user_id, db=db,
                    last_context={
                        "type": "reminder",
                        "reminder_id": rem.get("id"),
                        "what": rem.get("what"),
                        "date": today,
                    },
                    pending_relay=pending_relay, pending_message=pending_message,
                )
                update_last_reminder_sent(user_id, db)

                # fires_today counts the repeats and updated_at times them, so
                # the next tick knows both that it has gone out and when.
                if rem.get("id"):
                    try:
                        db.table("user_task_reminders").update({
                            "fires_today": int(rem.get("fires") or 0) + 1,
                            "stage": "texted",
                            "updated_at": now_utc.isoformat(),
                        }).eq("id", rem["id"]).execute()
                    except Exception as e:  # noqa: BLE001
                        logger.warning("reminder.mark_failed", error=str(e)[:160])

                logger.info("reminder.sent_standalone", user_id=user_id,
                            what=rem.get("what"), repeat=bool(repeat))

            due_name = next(
                (name for name, minute in windows.as_dict().items()
                 if window_start <= minute < window_end),
                None,
            )
            if due_name is None:
                continue
            if _already_sent(existing_session, f"digest_{due_name}", today):
                continue

            day = log_writer.get_day(user_id, today)
            totals = day.get("day_totals") or {}
            link = await _digest_link(user_id)
            # No reminders ride in a digest any more: push carries them, and
            # the ones nobody answered are texted on their own above.
            mine: list = []

            if due_name == "morning":
                extras = await _morning_extras(user_id, today, ctx)
                # The vitals snapshot sees a manually logged night; the context
                # snapshot only sees the wearable. So when extras carries sleep it
                # wins, and ctx is the fallback. Popped rather than passed, because
                # sleep_hours is also an explicit argument below.
                slept = extras.pop("sleep_hours", None)
                content = digest.build_morning(
                    sleep_hours=(slept if slept is not None
                                 else ctx.sleep_duration_hours),
                    weight_logged=day.get("weight_kg") is not None,
                    link=link, reminders=mine,
                    # `mine` is what this digest DELIVERS; `agenda` is everything
                    # due today, for the preview. With a 45-minute fold window
                    # `mine` is only the reminders around breakfast, so the one
                    # message that reads as the day's agenda had no agenda in it —
                    # a 09:00 supplement and a 21:00 magnesium were both invisible
                    # at 07:00. The standalone sends are unchanged.
                    agenda=all_reminders,
                    **extras,
                )
            elif due_name == "afternoon":
                content = digest.build_afternoon(
                    totals=totals, water_ml=day.get("water_ml"), link=link,
                    reminders=mine,
                )
            else:
                content = digest.build_evening(
                    totals=totals,
                    water_ml=day.get("water_ml"),
                    workout_logged=bool(ctx.workout_duration_min),
                    link=link, reminders=mine,
                    # Behind the same allowlist as the morning summary: this adds
                    # a line to a message every consented member already gets,
                    # and the reply path it invites is new. The offer carries no
                    # link — saying yes is what fetches one, via share_card.
                    offer_card=_gets_full_summary(user_id),
                    meals=len(day.get("meals") or []),
                    sun_logged=_sun_logged(user_id, today),
                )

            if not content:
                continue
            if not await _send_text(number, {"text": content}):
                continue  # nothing sent, so nothing recorded — retry next tick

            save_session(
                user_id, db=db,
                last_context={"type": f"digest_{due_name}", "date": today},
                pending_relay=pending_relay,
                pending_message=pending_message,
            )
            update_last_reminder_sent(user_id, db)
            logger.info("digest.sent", user_id=user_id, window=due_name,
                        source=windows.source, reminders=len(mine))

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


async def _run_pc_pipeline():
    from app.services.pc_rule_pipeline import run_once
    try:
        await run_once()
    except Exception as e:
        logger.error("pc_rule_pipeline failed", error=str(e))


async def _run_eli_media_purge():
    from app.services import eli_media  # noqa: PLC0415
    try:
        await asyncio.to_thread(eli_media.purge_expired)
    except Exception as e:
        logger.error("eli_media.purge_failed", error=str(e))


async def _run_daily_outlooks():
    from app.services import daily_outlook  # noqa: PLC0415
    try:
        await daily_outlook.run_due()
    except Exception as e:
        logger.error("daily_outlook.job_failed", error=str(e))


def start_scheduler():
    _scheduler.add_job(_run_reminders, IntervalTrigger(minutes=5), id="reminders", replace_existing=True)
    # Late is harmless — it archives whatever has expired by then. Skipped costs
    # an hour of members' memory, so it gets the whole interval as grace.
    _scheduler.add_job(_run_archival, IntervalTrigger(hours=1), id="archival",
                       replace_existing=True, misfire_grace_time=3600)
    # Unknown personal care ingredients → rule proposals (spec §8.2). An
    # interval, not a 3am cron: Cloud Run may not be awake at a fixed minute,
    # and with the whole interval as grace a late run still happens. Safe on
    # every instance — each ingredient is claimed before it is processed.
    _scheduler.add_job(_run_pc_pipeline, IntervalTrigger(hours=6), id="pc_rule_pipeline",
                       replace_existing=True, misfire_grace_time=6 * 3600)
    # Eli media is kept 30 days. Daily is plenty; a late run deletes a little later.
    _scheduler.add_job(_run_eli_media_purge, IntervalTrigger(hours=24), id="eli_media_purge",
                       replace_existing=True, misfire_grace_time=24 * 3600)
    # Outlook numbers ahead of the question (daily_outlook). Every 15 minutes so
    # each member's row lands soon after their own morning, whatever timezone.
    _scheduler.add_job(_run_daily_outlooks, IntervalTrigger(minutes=15), id="daily_outlooks",
                       replace_existing=True, misfire_grace_time=15 * 60, max_instances=1)
    _scheduler.start()
    logger.info("Reminder scheduler started")


def stop_scheduler():
    _scheduler.shutdown(wait=False)
    logger.info("Reminder scheduler stopped")
