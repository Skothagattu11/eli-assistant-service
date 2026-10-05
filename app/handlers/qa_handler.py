from typing import Optional
import structlog
from supabase import Client

from app.crud.sessions import append_exchange
from app.services.context_service import UserContext
from app.services.gemini_client import get_client, make_config, history_to_contents, FLASH

logger = structlog.get_logger(__name__)

SYSTEM_PROMPT = """You are a personal health coach for HolisticOS. You have the user's full health data, wearable metrics, and today's protocol.

Answer each question using the actual data available — numbers, trends, task names, times, whatever is relevant to the question. Use your judgment about what data matters for the answer.

Response mode — pick the one that fits:

1. STATUS / DATA READ (how am I doing, what's my recovery, is my HRV good):
   2-4 sentences. Cite the numbers, give a plain verdict.

2. DATA BREAKDOWN (meal details, macro breakdown, weekly goal progress, task list):
   List every item with its actual numbers. Do NOT summarise into sentences.

3. ADVISORY / GUIDANCE (what should I do about X, how do I improve Y, what's the best approach for Z, questions that go beyond reading the data we have):
   Write a detailed, substantive response — as many paragraphs as the topic warrants. Structure it clearly: start with the direct answer, explain the reasoning, give concrete action steps, note what to watch for. Think like a coach writing a proper recommendation, not just a one-liner. Reference the user's actual metrics and context where relevant, but don't be limited by it — draw on sport science and health principles to fill gaps.

If a topic warrants deeper exploration, end with a deep link on its own line:
entropy://insights/{topic}

Available catalog deep links — use these when relevant:
- Injury rehab protocols: entropy://rehab/{injury_id}/phase/{phase}
  injury_ids: calf_strain, achilles_tendinopathy, plantar_fasciitis, runners_knee, ankle_sprain, tennis_elbow
  phases: 1=Acute, 2=Subacute, 3=Strengthening, 4=Functional, 5=Return to Sport
- Sport micro-sessions: entropy://micro-session/{category}/{duration_minutes}
  categories: pre_activity, post_activity, mobility, flexibility, stability  |  durations: 5, 10, 15
- Sport catalog: entropy://catalog/sport/{sport_key}
  sports: running, pickleball, tennis, general_fitness
- Injury prevention: entropy://prehab/{sport}

No emoji. Write like a knowledgeable coach.

NO MARKDOWN. Every surface that shows this draws it exactly as written — iMessage
has no renderer, and neither does the app's chat. **Action Steps:** arrives with
the asterisks showing, and so do ## headings, `backticks` and [links](url). This
matters most in mode 2 and mode 3, where the content is list-shaped and markdown
is the habit: start a list line with a • instead, never a hyphen or an asterisk,
and write headings as a plain line ending in a colon. Put a URL or a deep link on
its own line, bare."""


def _build_context_block(ctx: UserContext) -> str:
    parts = []

    # ── User profile & onboarding ──────────────────────────────────────
    profile_parts = []
    if ctx.training_level:
        profile_parts.append(f"training level: {ctx.training_level}")
    if ctx.time_capacity:
        profile_parts.append(f"time capacity: {ctx.time_capacity}")
    if ctx.work_start_time and ctx.work_end_time:
        profile_parts.append(f"work hours: {ctx.work_start_time}–{ctx.work_end_time}")
    if profile_parts:
        parts.append(f"User profile: {', '.join(profile_parts)}")
    if ctx.primary_goals:
        parts.append(f"Goals: {', '.join(ctx.primary_goals)}")
    if ctx.blockers:
        parts.append(f"Blockers: {', '.join(ctx.blockers)}")
    if ctx.sc_sport and ctx.sc_sport != "general_fitness":
        parts.append(f"User's sport: {ctx.sc_sport} (training level: {ctx.sc_training_level})")
    if ctx.sc_injuries:
        inj_strs = [
            f"{i.get('body_part','?')} {i.get('type','')}" if isinstance(i, dict) else str(i)
            for i in ctx.sc_injuries
        ]
        parts.append(f"Known injury history: {', '.join(inj_strs)}")

    if ctx.active_plans:
        for ap in ctx.active_plans:
            sport = ap.get("sport", "")
            archetype = ap.get("archetype", "")
            wt = ap.get("workout_time", "")
            line = "Active plan:"
            if sport and sport != "general_fitness":
                line += f" sport={sport}"
            if archetype:
                line += f", archetype={archetype}"
            if wt:
                line += f", workout time={wt}"
            parts.append(line)
    if ctx.supplement_stacks:
        names = [s.get("name", str(s)) for s in ctx.supplement_stacks[:5]]
        parts.append(f"Supplements: {', '.join(names)}")

    # ── Weekly schedule / day types ───────────────────────────────────
    if ctx.weekly_schedule:
        day_order = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        sched_lines = [
            f"  {d}: {ctx.weekly_schedule[d]}"
            for d in day_order if d in ctx.weekly_schedule
        ]
        if sched_lines:
            parts.append("Weekly day types:\n" + "\n".join(sched_lines))
    elif ctx.day_templates:
        # Fallback: list template names even if days aren't mapped
        names = [t.get("name", "") for t in ctx.day_templates if isinstance(t, dict) and t.get("name")]
        if names:
            parts.append(f"Day type templates: {', '.join(names)}")

    # ── Protocol & daily plan ──────────────────────────────────────────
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

    # ── Health analysis ───────────────────────────────────────────────
    if ctx.health_overall:
        parts.append(f"Health assessment: {ctx.health_overall} (urgency: {ctx.health_urgency})")
    if ctx.health_patterns:
        parts.append(f"Health patterns: {', '.join(ctx.health_patterns)}")
    if ctx.health_red_flags:
        parts.append(f"Red flags: {', '.join(ctx.health_red_flags)}")
    if ctx.prevention_alerts:
        for a in ctx.prevention_alerts:
            parts.append(f"Alert [{a['severity']}]: {a['title']} — {a['message']}")

    # ── Wearable — sleep ──────────────────────────────────────────────
    sleep_parts = []
    if ctx.sleep_duration_hours is not None:
        sleep_parts.append(f"{ctx.sleep_duration_hours:.1f}h")
    if ctx.sleep_efficiency_pct is not None:
        sleep_parts.append(f"{ctx.sleep_efficiency_pct:.0f}% efficiency")
    if ctx.sleep_performance_pct is not None:
        sleep_parts.append(f"{ctx.sleep_performance_pct:.0f}% performance")
    if ctx.sleep_consistency_pct is not None:
        sleep_parts.append(f"{ctx.sleep_consistency_pct:.0f}% consistency")
    if ctx.sleep_debt_hours:
        sleep_parts.append(f"{ctx.sleep_debt_hours:.1f}h debt")
    if ctx.rem_pct is not None:
        rem_display = ctx.rem_pct * 100 if ctx.rem_pct < 1 else ctx.rem_pct
        sleep_parts.append(f"REM {rem_display:.0f}%")
    if ctx.deep_pct is not None:
        deep_display = ctx.deep_pct * 100 if ctx.deep_pct < 1 else ctx.deep_pct
        sleep_parts.append(f"Deep {deep_display:.0f}%")
    if ctx.light_pct is not None:
        light_display = ctx.light_pct * 100 if ctx.light_pct < 1 else ctx.light_pct
        sleep_parts.append(f"Light {light_display:.0f}%")
    if ctx.disturbances is not None:
        sleep_parts.append(f"{ctx.disturbances} disturbances")
    if ctx.respiratory_rate is not None:
        sleep_parts.append(f"resp rate {ctx.respiratory_rate:.1f}/min")
    if sleep_parts:
        parts.append(f"Sleep: {', '.join(sleep_parts)}")

    # ── Wearable — recovery ───────────────────────────────────────────
    if ctx.recovery_score is not None:
        rec_line = f"Recovery: {ctx.recovery_score:.0f}%"
        if ctx.recovery_trend:
            rec_line += f" ({ctx.recovery_trend})"
        if ctx.hrv_rmssd is not None:
            rec_line += f", HRV {ctx.hrv_rmssd:.0f}ms"
            if ctx.hrv_vs_baseline_pct is not None:
                rec_line += f" ({ctx.hrv_vs_baseline_pct:+.0f}% vs baseline)"
        if ctx.rhr is not None:
            rec_line += f", RHR {ctx.rhr}bpm"
        parts.append(rec_line)

    # ── Nothing measured ──────────────────────────────────────────────
    # Every biometric line above is written only when its field is present, so
    # a member with no wearable produces SILENCE here — and a model reading
    # this block then answers "how did I sleep" from the nearest numbers it can
    # see, which are the weekly goals. Those render unmeasured progress as 0.0,
    # so the honest answer "no data" came out as "you slept 0 minutes".
    #
    # Saying the absence out loud is what fixes it. A stated gap cannot be
    # mistaken for a reading; an omitted one invites the model to fill it.
    # Per domain, not all-or-nothing: this member has a resting HR and no sleep
    # at all, and an all-None test would let that one stray number silence the
    # warning about the domain actually missing.
    _unmeasured = []
    if ctx.sleep_duration_hours is None and ctx.sleep_performance_pct is None:
        _unmeasured.append("sleep")
    if ctx.recovery_score is None and ctx.hrv_rmssd is None:
        _unmeasured.append("recovery/HRV")
    if ctx.daily_strain is None:
        _unmeasured.append("strain")
    if _unmeasured:
        parts.append(
            f"NO READINGS TODAY for: {', '.join(_unmeasured)}. These are UNMEASURED, "
            "not zero. Any 0 shown against one of these in the weekly goals means no "
            "data was collected, never that the value was zero. Do not report such a "
            "zero as a measurement — say the data is not coming through."
        )

    # ── Wearable — source & baselines ─────────────────────────────────
    if ctx.data_source and ctx.data_source != "unknown":
        source_str = ctx.data_source.upper()
        if ctx.connected_sources:
            connected = [k for k, v in ctx.connected_sources.items() if v]
            source_str += f" (connected: {', '.join(connected)})"
        parts.append(f"Wearable data source: {source_str}")
    if ctx.has_manual_overrides and ctx.manual_overrides:
        overrides = ", ".join(f"{k}: {v}" for k, v in ctx.manual_overrides.items())
        parts.append(f"Manual overrides: {overrides}")
    if ctx.baseline_recovery is not None:
        baseline_parts = [f"recovery {ctx.baseline_recovery:.0f}%"]
        if ctx.baseline_hrv is not None:
            baseline_parts.append(f"HRV {ctx.baseline_hrv:.0f}ms")
        if ctx.baseline_sleep is not None:
            baseline_parts.append(f"sleep {ctx.baseline_sleep:.1f}h")
        parts.append(f"30-day baselines: {', '.join(baseline_parts)}")

    # ── Activity ──────────────────────────────────────────────────────
    activity_parts = []
    if ctx.daily_steps:
        activity_parts.append(f"{ctx.daily_steps:,} steps")
    if ctx.active_calories:
        activity_parts.append(f"{ctx.active_calories} active cal")
    if ctx.oura_readiness_score is not None:
        activity_parts.append(f"Oura readiness {ctx.oura_readiness_score}")
    if activity_parts:
        parts.append(f"Activity: {', '.join(activity_parts)}")

    # ── Strain & workout ──────────────────────────────────────────────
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

    # ── Calendar & commitments ────────────────────────────────────────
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

    # ── Weekly performance goals ──────────────────────────────────────
    if ctx.week_type or ctx.weekly_focus:
        wk_line = f"This week: {ctx.week_type} week"
        if ctx.weekly_focus:
            wk_line += f" — focus: {ctx.weekly_focus}"
        parts.append(wk_line)
    if ctx.weekly_goals:
        parts.append(
            f"Weekly goals ({ctx.weekly_goals_completed} completed, "
            f"{ctx.weekly_goals_on_track} on track, "
            f"{ctx.weekly_goals_behind} behind of {ctx.weekly_goal_count}):"
        )
        for g in ctx.weekly_goals:
            label   = g.get("label") or g.get("metric", "")
            status  = g.get("status", "")
            cur     = g.get("current_value")
            target  = g.get("target_value")
            pct     = g.get("current_pct")
            unit    = g.get("unit", "")
            line = f"  · {label}: {status}"
            if cur is not None and target is not None:
                line += f" ({cur}{unit} / {target}{unit})"
            elif pct is not None:
                line += f" ({pct:.0f}%)"
            parts.append(line)
    if ctx.weekly_adherence_pct is not None:
        parts.append(f"Weekly protocol adherence: {ctx.weekly_adherence_pct:.0f}%")
    if ctx.weekly_category_progress:
        cat_lines = []
        for cat, prog in ctx.weekly_category_progress.items():
            actual = prog.get("actual", 0)
            target = prog.get("target", 0)
            pct    = prog.get("completion_pct")
            cat_lines.append(
                f"{cat}: {actual}/{target}" + (f" ({pct:.0f}%)" if pct is not None else "")
            )
        if cat_lines:
            parts.append("Category progress this week: " + ", ".join(cat_lines))

    # ── Adaptive signals (enhanced engine) ───────────────────────────
    if ctx.day_classification:
        parts.append(f"Day classification: {ctx.day_classification}")

    if ctx.hr_prescription:
        hr_line = f"HR training guidance: {ctx.hr_prescription}"
        if ctx.hr_zone_type:
            hr_line += f" ({ctx.hr_zone_type})"
        if ctx.hr_zone_ceiling_bpm:
            hr_line += f", stay under {ctx.hr_zone_ceiling_bpm}bpm"
        parts.append(hr_line)
        if ctx.hr_prescription_reason:
            parts.append(f"  Reason: {ctx.hr_prescription_reason}")
        if ctx.hr_vs_baseline_message:
            parts.append(f"  vs baseline: {ctx.hr_vs_baseline_message}")

    if ctx.fueling_score is not None:
        fuel_line = f"Fueling today: score {ctx.fueling_score:.0f}/100, status={ctx.fueling_status}"
        if ctx.nutrition_adjustment:
            fuel_line += f", guidance={ctx.nutrition_adjustment}"
        parts.append(fuel_line)
        if ctx.nutrition_vs_baseline_message:
            parts.append(f"  Nutrition note: {ctx.nutrition_vs_baseline_message}")

    if ctx.nutrition_daily_totals:
        t = ctx.nutrition_daily_totals
        cal = t.get("calories") or 0
        pro = t.get("protein_g") or 0
        carbs = t.get("carbs_g") or 0
        fat = t.get("fat_g") or 0
        parts.append(f"Nutrition today: {cal:.0f} kcal, protein {pro:.0f}g, carbs {carbs:.0f}g, fat {fat:.0f}g")

    if ctx.nutrition_meals:
        parts.append("Meals logged:")
        for m in ctx.nutrition_meals:
            mtype = m.get("type", "")
            mtot = m.get("totals") or {}
            mcal = mtot.get("calories") or 0
            mpro = mtot.get("protein_g") or 0
            mcarb = mtot.get("carbs_g") or 0
            mfat = mtot.get("fat_g") or 0
            parts.append(f"  {mtype} — {mcal:.0f} kcal | {mpro:.0f}g protein | {mcarb:.0f}g carbs | {mfat:.0f}g fat")
            items = m.get("items") or []
            for i in items:
                if not isinstance(i, dict):
                    continue
                iname = i.get("name", "")
                ical = i.get("calories") or 0
                ipro = i.get("protein_g") or 0
                icarb = i.get("carbs_g") or 0
                ifat = i.get("fat_g") or 0
                parts.append(f"    · {iname}: {ical:.0f} kcal, {ipro:.0f}g P, {icarb:.0f}g C, {ifat:.0f}g F")

    if ctx.sleep_target_hours:
        sleep_rec = f"Sleep recommendation: {ctx.sleep_target_hours:.1f}h target"
        if ctx.sleep_bedtime_rec:
            sleep_rec += f", bedtime {ctx.sleep_bedtime_rec}"
        parts.append(sleep_rec)
        if ctx.sleep_guidance_reason:
            parts.append(f"  Sleep reason: {ctx.sleep_guidance_reason}")

    if ctx.weekly_today_decision:
        wk_line = f"Today's workout decision: {ctx.weekly_today_decision}"
        if ctx.weekly_trend:
            wk_line += f" (weekly trend: {ctx.weekly_trend})"
        parts.append(wk_line)
        if ctx.weekly_decision_reason:
            parts.append(f"  Decision reason: {ctx.weekly_decision_reason}")

    # ── Today's tasks ─────────────────────────────────────────────────
    if ctx.tasks_completed or ctx.tasks_total:
        parts.append(f"Tasks completed today: {ctx.tasks_completed}/{ctx.tasks_total}")

    if ctx.tasks:
        parts.append("Today's scheduled tasks (in order):")
        for i, t in enumerate(ctx.tasks, 1):
            name       = t.get("name", "")
            time_str   = t.get("scheduled_time") or ""
            dur        = t.get("duration_minutes") or ""
            cat        = t.get("category") or ""
            energy     = t.get("energy_level_needed") or ""
            reasoning  = t.get("reasoning") or ""
            health_tag = t.get("health_tag") or ""
            health_reason = t.get("health_reason") or ""
            desc       = t.get("task_description") or ""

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
                parts.append(f"     Swap options: {', '.join(alt_names)}")
    elif ctx.plan_reasoning:
        parts.append(f"Plan reasoning: {ctx.plan_reasoning}")

    return "\n".join(parts)


async def handle_qa(
    user_id: str,
    text: str,
    user_ctx: UserContext,
    session: dict,
    db: Client,
    chat_id: Optional[str] = None,
) -> str:
    # Use chat_id from session if not supplied
    effective_chat_id = chat_id or session.get("chat_id")

    history = session.get("history", [])
    context_block = _build_context_block(user_ctx)

    # Prepend session summary so the model knows what was discussed earlier
    session_summary = session.get("session_summary", "")

    logger.info("QA context", user_id=user_id, task_count=len(user_ctx.tasks),
                protocol=user_ctx.protocol_name, has_summary=bool(session_summary),
                chat_id=effective_chat_id)

    client = get_client()
    config = make_config(system_instruction=SYSTEM_PROMPT, temperature=0.4, max_tokens=4096)

    from app.crud.sessions import LLM_WINDOW
    chat = client.aio.chats.create(
        model=FLASH,
        config=config,
        history=history_to_contents(history[-LLM_WINDOW:]),
    )

    user_message = f"User context:\n{context_block}"
    if session_summary:
        user_message += f"\n\nEarlier in this session: {session_summary}"
    user_message += f"\n\nQuestion: {text}"

    response = await chat.send_message(user_message)
    answer = response.text.strip()

    # One DB write for both sides of the exchange — scoped to correct chat
    append_exchange(user_id, text, answer, db, chat_id=effective_chat_id)

    return answer
