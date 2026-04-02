import structlog
from supabase import Client

from app.crud.sessions import append_exchange
from app.services.context_service import UserContext
from app.services.gemini_client import get_client, make_config, history_to_contents, FLASH

logger = structlog.get_logger(__name__)

SYSTEM_PROMPT = """You are a personal health coach for HolisticOS. You have the user's full health data, wearable metrics, and today's protocol.

Answer each question using the actual data available — numbers, trends, task names, times, whatever is relevant to the question. Use your judgment about what data matters for the answer.

Keep answers to 2-4 sentences. If a topic warrants deeper exploration, end with a deep link on its own line:
entropy://insights/{topic}

No bullet points. No emoji. Write like a knowledgeable coach, not a list."""


def _build_context_block(ctx: UserContext) -> str:
    parts = []

    parts.append(f"Protocol: {ctx.protocol_name}" + (f" + {ctx.protocol_secondary}" if ctx.protocol_secondary else ""))
    parts.append(f"Energy zone: {ctx.energy_zone}")
    if ctx.day_tagline:
        parts.append(f"Today's tagline: {ctx.day_tagline}")
    if ctx.protocol_why:
        parts.append(f"Why this protocol: {ctx.protocol_why}")
    if ctx.protocol_explanation:
        parts.append(f"Protocol explanation: {ctx.protocol_explanation}")
    if ctx.todays_brief:
        parts.append(f"Today's brief: {ctx.todays_brief}")
    if ctx.today_approach:
        parts.append(f"Today's approach: {ctx.today_approach}")
    if ctx.morning_message:
        parts.append(f"Morning message: {ctx.morning_message}")
    if ctx.health_overall:
        parts.append(f"Health assessment: {ctx.health_overall} (urgency: {ctx.health_urgency})")
    if ctx.health_patterns:
        parts.append(f"Health patterns: {', '.join(ctx.health_patterns)}")
    if ctx.health_red_flags:
        parts.append(f"Red flags: {', '.join(ctx.health_red_flags)}")
    if ctx.prevention_alerts:
        for a in ctx.prevention_alerts:
            parts.append(f"Alert [{a['severity']}]: {a['title']} — {a['message']}")
    if ctx.primary_goals:
        parts.append(f"Goals: {', '.join(ctx.primary_goals)}")

    # WHOOP sleep details
    sleep_parts = []
    if ctx.sleep_duration_hours is not None:
        sleep_parts.append(f"{ctx.sleep_duration_hours:.1f}h")
    if ctx.sleep_efficiency_pct is not None:
        sleep_parts.append(f"{ctx.sleep_efficiency_pct:.0f}% efficiency")
    if ctx.sleep_debt_hours:
        sleep_parts.append(f"{ctx.sleep_debt_hours:.1f}h debt")
    if ctx.rem_pct is not None:
        sleep_parts.append(f"REM {ctx.rem_pct:.0f}%")
    if ctx.deep_pct is not None:
        sleep_parts.append(f"Deep {ctx.deep_pct:.0f}%")
    if ctx.disturbances is not None:
        sleep_parts.append(f"{ctx.disturbances} disturbances")
    if sleep_parts:
        parts.append(f"Sleep: {', '.join(sleep_parts)}")

    # Data source
    if ctx.data_source and ctx.data_source != "unknown":
        source_str = ctx.data_source.upper()
        if ctx.connected_sources:
            connected = [k for k, v in ctx.connected_sources.items() if v]
            source_str += f" (connected: {', '.join(connected)})"
        parts.append(f"Wearable data source: {source_str}")
    if ctx.has_manual_overrides and ctx.manual_overrides:
        overrides = ", ".join(f"{k}: {v}" for k, v in ctx.manual_overrides.items())
        parts.append(f"Manual overrides applied: {overrides}")
    if ctx.baseline_recovery is not None:
        parts.append(f"30-day baselines: recovery {ctx.baseline_recovery:.0f}%, HRV {ctx.baseline_hrv:.0f}ms, sleep {ctx.baseline_sleep:.1f}h")

    # Activity
    activity_parts = []
    if ctx.daily_steps:
        activity_parts.append(f"{ctx.daily_steps:,} steps")
    if ctx.active_calories:
        activity_parts.append(f"{ctx.active_calories} active cal")
    if ctx.oura_readiness_score is not None:
        activity_parts.append(f"Oura readiness {ctx.oura_readiness_score}")
    if activity_parts:
        parts.append(f"Activity: {', '.join(activity_parts)}")

    # Wearable strain & workout
    strain_parts = []
    if ctx.daily_strain is not None:
        strain_parts.append(f"today {ctx.daily_strain:.1f}")
    if ctx.yesterday_strain is not None:
        strain_parts.append(f"yesterday {ctx.yesterday_strain:.1f}")
    if ctx.weekly_avg_strain is not None:
        strain_parts.append(f"3-day avg {ctx.weekly_avg_strain:.1f}")
    if strain_parts:
        parts.append(f"Strain (0-21): {', '.join(strain_parts)}")
    if ctx.workout_strain and ctx.workout_duration_min:
        workout_line = f"Today's workout: {ctx.workout_duration_min} min, strain {ctx.workout_strain:.1f}"
        if ctx.avg_heart_rate:
            workout_line += f", avg HR {ctx.avg_heart_rate} bpm"
        if ctx.max_heart_rate:
            workout_line += f", max HR {ctx.max_heart_rate} bpm"
        parts.append(workout_line)

    # Calendar commitments
    if ctx.num_meetings_today:
        meeting_line = f"Meetings today: {ctx.num_meetings_today} ({ctx.meeting_hours_today:.1f}h)"
        if ctx.evening_meetings:
            meeting_line += " — includes evening meetings"
        parts.append(meeting_line)
    if ctx.calendar_context:
        parts.append(f"Calendar: {ctx.calendar_context}")
    if ctx.todays_commitments:
        parts.append("Recurring commitments today:")
        for c in ctx.todays_commitments:
            line = f"  · {c.get('name', '')} at {c.get('start_time', '')} ({c.get('duration_minutes', '?')} min)"
            if c.get("category"):
                line += f" [{c['category']}]"
            parts.append(line)
    if ctx.meal_windows:
        meal_times = [f"{m.get('name', '')} at {m.get('time', '')}" for m in ctx.meal_windows if m.get("time")]
        if meal_times:
            parts.append(f"Meal windows: {', '.join(meal_times)}")

    if ctx.tasks_completed or ctx.tasks_total:
        parts.append(f"Tasks completed today: {ctx.tasks_completed}/{ctx.tasks_total}")

    if ctx.tasks:
        parts.append("Today's scheduled tasks (in order):")
        for i, t in enumerate(ctx.tasks, 1):
            name = t.get("name", "")
            time_str = t.get("scheduled_time") or ""
            dur = t.get("duration_minutes") or ""
            cat = t.get("category") or ""
            energy = t.get("energy_level_needed") or ""
            reasoning = t.get("reasoning") or ""
            health_tag = t.get("health_tag") or ""
            health_reason = t.get("health_reason") or ""
            desc = t.get("task_description") or ""

            line = f"  {i}. {name}"
            if time_str:
                line += f" at {time_str}"
            if dur:
                line += f" ({dur} min)"
            if cat:
                line += f" [{cat}]"
            if energy:
                line += f" — {energy} energy"
            parts.append(line)
            if desc:
                parts.append(f"     Description: {desc}")
            if reasoning:
                parts.append(f"     Why: {reasoning}")
            if health_tag:
                parts.append(f"     Health tag: {health_tag}" + (f" — {health_reason}" if health_reason else ""))
            alts = t.get("alternatives") or []
            if alts:
                alt_names = [f"{a['name']} ({a.get('duration_minutes', '?')}min)" for a in alts[:3]]
                parts.append(f"     Alternatives: {', '.join(alt_names)}")
    elif ctx.plan_reasoning:
        parts.append(f"Plan reasoning: {ctx.plan_reasoning}")

    return "\n".join(parts)


async def handle_qa(
    user_id: str,
    text: str,
    user_ctx: UserContext,
    session: dict,
    db: Client,
) -> str:
    history = session.get("history", [])
    context_block = _build_context_block(user_ctx)

    # Prepend session summary so the model knows what was discussed earlier
    session_summary = session.get("session_summary", "")

    logger.info("QA context", user_id=user_id, task_count=len(user_ctx.tasks),
                protocol=user_ctx.protocol_name, has_summary=bool(session_summary))

    client = get_client()
    config = make_config(system_instruction=SYSTEM_PROMPT, temperature=0.4)

    chat = client.aio.chats.create(
        model=FLASH,
        config=config,
        history=history_to_contents(history[-6:]),
    )

    user_message = f"User context:\n{context_block}"
    if session_summary:
        user_message += f"\n\nEarlier in this session: {session_summary}"
    user_message += f"\n\nQuestion: {text}"

    response = await chat.send_message(user_message)
    answer = response.text.strip()

    # One DB write for both sides of the exchange
    append_exchange(user_id, text, answer, db)

    return answer
