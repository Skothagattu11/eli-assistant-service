"""
ContextService — fetches and assembles all user context for the QA handler.

Architecture decision: fetch from source APIs with a 30-minute in-memory TTL cache.
No separate Supabase cache table — the cache key is user_id:date, so a date rollover
automatically invalidates stale context. Server restart triggers a re-fetch on first
message, which is acceptable.

What is fetched (in order):
  1. Profile           — /api/v1/users/{user_id}/profile
                          timezone, schedule, goals, blockers, training level,
                          time capacity, work hours, supplement stacks, active plans
  2. Daily plan        — /api/v1/personalization/daily-plan/{user_id}/{date}
                          protocol, tasks (+ alternatives), energy zone, health analysis
  3. Daily checkin     — /api/v1/checkins/{user_id}/{date}
                          completed task count (derived from tasks_completed_details)
  4. Health metrics    — /api/v1/health/metrics?user_id=&date=&days=3
                          WHOOP/Oura/Sahha/Spike merged: recovery, HRV, sleep, strain,
                          steps, baselines, 3-day trend
  5. Health context    — /api/v1/health/context?user_id=&date=
                          recurring commitments, meal windows, meeting counts
  6. Weekly goals      — /api/v1/weekly-performance/goals/{user_id}
                          week_type, weekly focus, per-goal progress and status
  7. Weekly adherence  — /api/v1/weekly-performance/adherence/{user_id}
                          overall completion %, per-category target vs actual

NOT fetched (require user JWT — server-to-server calls blocked):
  - /api/v1/sc/context          (sport/SC profile — needs auth)
  - /api/v1/users/{id}/progress (protocol streaks — needs auth)
"""

import time
from dataclasses import dataclass, field
from typing import Optional
import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)

_CACHE_TTL_SECONDS = 30 * 60   # 30 minutes
_CACHE_MAX_ENTRIES = 30        # evict oldest entries beyond this limit


@dataclass
class UserContext:
    user_id: str

    # ── Profile / Onboarding ───────────────────────────────────────────
    timezone: str = "America/New_York"
    wake_time: str = "07:00"
    sleep_time: str = "23:00"
    work_start_time: Optional[str] = None
    work_end_time: Optional[str] = None
    primary_goals: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    meeting_load: str = "2-4h"
    training_level: str = "intermediate"        # beginner | intermediate | advanced
    time_capacity: str = "30-45min"             # 20-30min | 30-45min | 60+min
    supplement_stacks: list = field(default_factory=list)
    active_plans: list = field(default_factory=list)  # [{sport, archetype, workout_time, training_level}]
    day_templates: list = field(default_factory=list)   # raw DayTemplate JSON from onboarding_data
    weekly_schedule: dict = field(default_factory=dict) # {day_name: template_name} e.g. {"Mon":"Gym Day"}

    # ── Daily Plan ────────────────────────────────────────────────────
    protocol_name: str = ""
    protocol_secondary: str = ""
    energy_zone: str = "green"
    tasks: list = field(default_factory=list)
    plan_reasoning: str = ""
    calendar_context: str = ""
    confidence_score: float = 0.0
    day_tagline: str = ""
    # Agent 1 analysis
    protocol_why: str = ""
    health_patterns: list = field(default_factory=list)
    health_red_flags: list = field(default_factory=list)
    health_urgency: str = "low"
    health_overall: str = ""
    # User guidance
    morning_message: str = ""
    protocol_explanation: str = ""
    today_approach: str = ""
    # Insights
    todays_brief: str = ""
    prevention_alerts: list = field(default_factory=list)

    # ── Check-in ──────────────────────────────────────────────────────
    tasks_completed: int = 0
    tasks_total: int = 0

    # ── Health metrics (unified: WHOOP / Oura / Sahha / Spike) ────────
    # Recovery
    recovery_score: Optional[float] = None
    hrv_rmssd: Optional[float] = None
    hrv_vs_baseline_pct: Optional[float] = None
    rhr: Optional[int] = None
    spo2: Optional[float] = None
    recovery_trend: Optional[str] = None        # improving | stable | declining
    # Sleep
    sleep_duration_hours: Optional[float] = None
    sleep_efficiency_pct: Optional[float] = None
    sleep_performance_pct: Optional[float] = None
    sleep_debt_hours: Optional[float] = None
    rem_pct: Optional[float] = None
    deep_pct: Optional[float] = None
    disturbances: Optional[int] = None
    respiratory_rate: Optional[float] = None
    # Strain & workout
    daily_strain: Optional[float] = None
    yesterday_strain: Optional[float] = None
    weekly_avg_strain: Optional[float] = None
    workout_strain: Optional[float] = None
    workout_duration_min: Optional[int] = None
    max_heart_rate: Optional[int] = None
    avg_heart_rate: Optional[int] = None
    # Activity
    daily_steps: Optional[int] = None
    active_calories: Optional[int] = None
    oura_readiness_score: Optional[int] = None
    # Source metadata
    data_source: str = "unknown"
    metric_sources: dict = field(default_factory=dict)
    connected_sources: dict = field(default_factory=dict)
    has_manual_overrides: bool = False
    manual_overrides: dict = field(default_factory=dict)
    # Baselines (30-day medians)
    baseline_recovery: Optional[float] = None
    baseline_hrv: Optional[float] = None
    baseline_sleep: Optional[float] = None

    # ── Calendar / Commitments ────────────────────────────────────────
    num_meetings_today: int = 0
    meeting_hours_today: float = 0.0
    evening_meetings: bool = False
    calendar_events: list = field(default_factory=list)
    todays_commitments: list = field(default_factory=list)
    meal_windows: list = field(default_factory=list)

    # ── Weekly Performance ────────────────────────────────────────────
    week_type: str = ""                         # recovery | balanced | push
    weekly_focus: str = ""                      # e.g. "Sleep quality + HRV recovery"
    weekly_goals: list = field(default_factory=list)
    # Each goal: {label, metric, target_value, current_value, current_pct, status, unit}
    # status: completed | exceeded | on_track | behind | not_started
    weekly_goals_completed: int = 0
    weekly_goals_on_track: int = 0
    weekly_goals_behind: int = 0
    weekly_goal_count: int = 0
    # Adherence (mid-week progress vs targets)
    weekly_adherence_pct: Optional[float] = None
    weekly_category_progress: dict = field(default_factory=dict)
    # {category: {target, actual, completion_pct}}


class ContextService:
    """Fetches and caches user context. One instance per app (singleton in main.py)."""

    def __init__(self):
        # key: "user_id:date" → (fetched_at_unix, UserContext)
        self._cache: dict[str, tuple[float, UserContext]] = {}

    def invalidate(self, user_id: str) -> None:
        """Force re-fetch on next call for this user (call after plan regeneration)."""
        keys = [k for k in self._cache if k.startswith(f"{user_id}:")]
        for k in keys:
            del self._cache[k]

    async def fetch(self, user_id: str, for_date: str, force_refresh: bool = False,
                    auth_token: Optional[str] = None) -> UserContext:
        cache_key = f"{user_id}:{for_date}"
        now = time.monotonic()

        # Only use cache for unauthenticated fetches; always re-fetch when caller
        # supplies a JWT so we get live wearable data instead of cached nulls.
        if not force_refresh and not auth_token and cache_key in self._cache:
            cached_at, cached_ctx = self._cache[cache_key]
            if now - cached_at < _CACHE_TTL_SECONDS:
                logger.debug("Context cache hit", user_id=user_id, age_s=int(now - cached_at))
                return cached_ctx

        ctx = await self._fetch_all(user_id, for_date, auth_token=auth_token)
        self._cache[cache_key] = (now, ctx)
        # Evict oldest entries if cache grows too large
        if len(self._cache) > _CACHE_MAX_ENTRIES:
            oldest_key = min(self._cache, key=lambda k: self._cache[k][0])
            del self._cache[oldest_key]
        return ctx

    async def _fetch_all(self, user_id: str, for_date: str,
                         auth_token: Optional[str] = None) -> UserContext:
        ctx = UserContext(user_id=user_id)
        base = settings.PERSONALIZATION_API_URL
        headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}

        async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:

            # ── 1. Profile ────────────────────────────────────────────
            try:
                r = await client.get(f"{base}/api/v1/users/{user_id}/profile")
                if r.status_code == 200:
                    p = r.json()
                    od = p.get("onboarding_data") or {}
                    ctx.timezone = p.get("timezone") or "America/New_York"

                    ctx.wake_time       = od.get("wake_time", "07:00")
                    ctx.sleep_time      = od.get("sleep_time", "23:00")
                    ctx.work_start_time = od.get("work_start_time")
                    ctx.work_end_time   = od.get("work_end_time")
                    ctx.primary_goals   = od.get("primary_goals") or od.get("primary_goal") and [od["primary_goal"]] or []
                    ctx.blockers        = od.get("blockers") or []
                    ctx.meeting_load    = od.get("meeting_load", "2-4h")
                    ctx.training_level  = od.get("training_level", "intermediate")
                    ctx.time_capacity   = od.get("time_capacity", "30-45min")

                    # Supplement stacks
                    raw_stacks = od.get("supplement_stacks") or []
                    ctx.supplement_stacks = [
                        s if isinstance(s, dict) else {"name": str(s)}
                        for s in raw_stacks
                    ]

                    # Active plans (sport / archetype combos)
                    raw_plans = od.get("active_plans") or od.get("archetype_profiles") or []
                    ctx.active_plans = [
                        {
                            "sport":          ap.get("sport", "general_fitness"),
                            "archetype":      ap.get("archetype", ""),
                            "workout_time":   ap.get("workout_time", ""),
                            "training_level": ap.get("training_level", ctx.training_level),
                        }
                        for ap in raw_plans if isinstance(ap, dict)
                    ]

                    # Day templates — user-defined day types (Gym Day, Office Day, Rest Day etc.)
                    # Stored as onboarding_data.day_templates [{name, days:[0-6], schedule, ...}]
                    # days array uses 0=Mon…6=Sun (same as Python weekday())
                    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
                    raw_templates = od.get("day_templates") or []
                    ctx.day_templates = raw_templates
                    weekly = {}
                    for tmpl in raw_templates:
                        if not isinstance(tmpl, dict):
                            continue
                        name = tmpl.get("name", "")
                        for day_idx in (tmpl.get("days") or []):
                            if isinstance(day_idx, int) and 0 <= day_idx <= 6:
                                weekly[day_names[day_idx]] = name
                    ctx.weekly_schedule = weekly
            except Exception as e:
                logger.warning("Profile fetch failed", user_id=user_id, error=str(e))

            # ── 2. Daily plan ─────────────────────────────────────────
            try:
                r = await client.get(f"{base}/api/v1/personalization/daily-plan/{user_id}/{for_date}")
                if r.status_code == 200:
                    resp = r.json()
                    plan = resp.get("plan") or resp

                    ctx.protocol_name      = plan.get("protocol_name", "")
                    ctx.protocol_secondary = plan.get("protocol_secondary") or ""
                    ctx.energy_zone        = plan.get("energy_zone", "green")
                    ctx.tasks              = plan.get("tasks", [])
                    ctx.plan_reasoning     = plan.get("reasoning", "")
                    ctx.calendar_context   = plan.get("calendar_context", "")
                    ctx.confidence_score   = plan.get("confidence_score", 0.0)
                    ctx.tasks_total        = len(ctx.tasks)

                    a1 = plan.get("agent1_response") or {}
                    ha = a1.get("health_analysis") or {}
                    ctx.health_patterns  = ha.get("patterns_detected") or []
                    ctx.health_red_flags = ha.get("red_flags") or []
                    ctx.health_urgency   = ha.get("urgency_level") or "low"
                    ctx.health_overall   = ha.get("overall_assessment") or ""

                    ps      = a1.get("protocol_selection") or {}
                    primary = ps.get("primary") or {}
                    ctx.protocol_why = primary.get("why") or ""
                    ctx.day_tagline  = a1.get("day_tagline") or ""

                    ug = a1.get("user_guidance") or {}
                    ctx.morning_message      = ug.get("morning_message") or ""
                    ctx.protocol_explanation = ug.get("protocol_explanation") or ""
                    ctx.today_approach       = ug.get("today_approach") or ""

                    insights = resp.get("insights") or plan.get("insights") or {}
                    brief    = insights.get("todays_brief") or {}
                    ctx.todays_brief    = brief.get("headline") or ""
                    alerts              = insights.get("prevention_alerts") or []
                    ctx.prevention_alerts = [
                        {"severity": a.get("severity"), "title": a.get("title"), "message": a.get("message")}
                        for a in alerts
                    ]

                    logger.info("Plan loaded", user_id=user_id,
                                task_count=len(ctx.tasks), protocol=ctx.protocol_name, zone=ctx.energy_zone)
            except Exception as e:
                logger.warning("Daily plan fetch failed", user_id=user_id, error=str(e))

            # ── 3. Daily checkin ──────────────────────────────────────
            try:
                r = await client.get(f"{base}/api/v1/checkins/{user_id}/{for_date}")
                if r.status_code == 200:
                    checkin = r.json()
                    details = checkin.get("tasks_completed_details") or []
                    if isinstance(details, str):
                        import json as _json
                        details = _json.loads(details)
                    ctx.tasks_completed = sum(1 for t in details if t.get("completed") and not t.get("skipped"))
                    top_total = checkin.get("tasks_total") or 0
                    if top_total > 0:
                        ctx.tasks_total = top_total
                    elif ctx.tasks_total == 0:
                        ctx.tasks_total = len(details)
            except Exception as e:
                logger.warning("Checkin fetch failed", user_id=user_id, error=str(e))

            # ── 4. Unified health metrics ─────────────────────────────
            try:
                r = await client.get(
                    f"{base}/api/v1/health/metrics",
                    params={"user_id": user_id, "date": for_date, "days": 3},
                )
                if r.status_code == 200:
                    data    = r.json()
                    metrics = data.get("metrics", [])
                    if metrics:
                        m = metrics[0]
                        ctx.recovery_score       = m.get("recovery_score")
                        ctx.hrv_rmssd            = m.get("hrv_rmssd")
                        ctx.hrv_vs_baseline_pct  = m.get("hrv_vs_baseline_pct")
                        ctx.rhr                  = m.get("rhr") or m.get("resting_heart_rate")
                        ctx.spo2                 = m.get("spo2")
                        ctx.data_source          = m.get("data_source", "unknown")
                        ctx.metric_sources       = m.get("metric_sources") or {}

                        ctx.sleep_duration_hours  = m.get("sleep_duration_hours")
                        ctx.sleep_efficiency_pct  = m.get("sleep_efficiency_pct")
                        ctx.sleep_performance_pct = m.get("sleep_performance_pct")
                        ctx.sleep_debt_hours      = m.get("sleep_debt_hours")
                        ctx.rem_pct               = m.get("rem_pct")
                        ctx.deep_pct              = m.get("deep_pct")
                        ctx.disturbances          = m.get("disturbances")
                        ctx.respiratory_rate      = m.get("respiratory_rate")

                        ctx.daily_strain       = m.get("daily_strain")
                        ctx.workout_strain     = m.get("workout_strain")
                        ctx.workout_duration_min = m.get("workout_duration_min")
                        ctx.max_heart_rate     = m.get("max_heart_rate")
                        ctx.avg_heart_rate     = m.get("avg_heart_rate")

                        ctx.daily_steps        = m.get("daily_steps")
                        ctx.active_calories    = m.get("active_calories")
                        ctx.oura_readiness_score = m.get("oura_readiness_score")

                        ctx.has_manual_overrides = m.get("has_manual_overrides", False)
                        ctx.manual_overrides     = m.get("manual_overrides") or {}

                        ctx.num_meetings_today  = m.get("num_meetings_today") or 0
                        ctx.meeting_hours_today = m.get("meeting_hours_today") or 0.0
                        ctx.evening_meetings    = m.get("evening_meetings") or False

                        if len(metrics) >= 2:
                            ctx.yesterday_strain = metrics[1].get("daily_strain")
                        if len(metrics) >= 2:
                            strains    = [x.get("daily_strain") for x in metrics if x.get("daily_strain")]
                            recoveries = [x.get("recovery_score") for x in metrics if x.get("recovery_score")]
                            ctx.weekly_avg_strain = round(sum(strains) / len(strains), 1) if strains else None
                            if len(recoveries) >= 2:
                                ctx.recovery_trend = (
                                    "improving"  if recoveries[0] > recoveries[-1] + 5 else
                                    "declining"  if recoveries[0] < recoveries[-1] - 5 else
                                    "stable"
                                )

                    baselines = data.get("baselines") or {}
                    ctx.baseline_recovery = baselines.get("recovery_score")
                    ctx.baseline_hrv      = baselines.get("hrv_rmssd")
                    ctx.baseline_sleep    = baselines.get("sleep_duration_hours")

                    ctx.connected_sources = {
                        "whoop": data.get("whoop_authenticated", False),
                        "oura":  data.get("oura_authenticated", False),
                        "sahha": data.get("sahha_authenticated", False),
                        "spike": data.get("spike_authenticated", False),
                    }

                    logger.info("Unified metrics loaded", user_id=user_id,
                                source=ctx.data_source, recovery=ctx.recovery_score,
                                strain=ctx.daily_strain, days=len(metrics))
            except Exception as e:
                logger.warning("Unified metrics fetch failed", user_id=user_id, error=str(e))

            # ── 5. Health context (commitments + meal anchors) ─────────
            try:
                r = await client.get(
                    f"{base}/api/v1/health/context",
                    params={"user_id": user_id, "date": for_date},
                )
                if r.status_code == 200:
                    hc = r.json()
                    ctx.todays_commitments = [
                        {
                            "name":             b.get("name"),
                            "start_time":       b.get("start_time"),
                            "duration_minutes": b.get("duration_minutes"),
                            "category":         b.get("category"),
                            "emoji":            b.get("emoji"),
                        }
                        for b in (hc.get("todays_recurring_blocks") or [])
                    ]
                    ctx.meal_windows = hc.get("meal_windows") or []
                    if not ctx.num_meetings_today:
                        ctx.num_meetings_today  = hc.get("num_meetings_today") or 0
                        ctx.meeting_hours_today = hc.get("meeting_hours_today") or 0.0
                        ctx.evening_meetings    = hc.get("evening_meetings") or False
            except Exception as e:
                logger.warning("Health context fetch failed", user_id=user_id, error=str(e))

            # ── 6. Weekly goals (live progress) ───────────────────────
            try:
                r = await client.get(f"{base}/api/v1/weekly-performance/goals/{user_id}")
                if r.status_code == 200:
                    wg = r.json()
                    ctx.week_type   = wg.get("week_type", "")
                    ctx.weekly_focus = wg.get("focus", "")

                    raw_goals = wg.get("goals") or []
                    ctx.weekly_goals = [
                        {
                            "label":         g.get("label") or g.get("metric", ""),
                            "metric":        g.get("metric", ""),
                            "target_value":  g.get("target_value"),
                            "current_value": g.get("current_value"),
                            "current_pct":   g.get("current_pct"),
                            "status":        g.get("status", ""),
                            "unit":          g.get("unit", ""),
                        }
                        for g in raw_goals
                    ]
                    ctx.weekly_goal_count      = wg.get("goal_count", len(raw_goals))
                    ctx.weekly_goals_completed = wg.get("completed_count", 0)
                    ctx.weekly_goals_on_track  = wg.get("on_track_count", 0)
                    ctx.weekly_goals_behind    = wg.get("behind_count", 0)

                    logger.info("Weekly goals loaded", user_id=user_id,
                                week_type=ctx.week_type, goal_count=ctx.weekly_goal_count,
                                on_track=ctx.weekly_goals_on_track, behind=ctx.weekly_goals_behind)
                elif r.status_code == 404:
                    logger.info("No weekly plan yet", user_id=user_id)
            except Exception as e:
                logger.warning("Weekly goals fetch failed", user_id=user_id, error=str(e))

            # ── 7. Weekly adherence (category-level progress vs targets)
            try:
                r = await client.get(f"{base}/api/v1/weekly-performance/adherence/{user_id}")
                if r.status_code == 200:
                    wa = r.json()
                    ctx.weekly_adherence_pct      = wa.get("overall_completion_pct")
                    ctx.weekly_category_progress  = wa.get("category_progress") or {}
                    # category_progress: {category: {target, actual, completion_pct}}
                    logger.info("Weekly adherence loaded", user_id=user_id,
                                adherence_pct=ctx.weekly_adherence_pct)
                elif r.status_code == 404:
                    pass  # no weekly plan yet — silent
            except Exception as e:
                logger.warning("Weekly adherence fetch failed", user_id=user_id, error=str(e))

        return ctx
