"""
ContextService — fetches and assembles all user context for the QA handler.

Architecture decision: fetch from source APIs with a 30-minute in-memory TTL cache.
No separate Supabase cache table — the cache key is user_id:date, so a date rollover
automatically invalidates stale context. Server restart triggers a re-fetch on first
message, which is acceptable.

Single endpoint call:
  GET /api/v1/context/{user_id}/snapshot?date={date}

  Returns a fully-typed UserContextSnapshot covering:
    - Profile (onboarding data, day templates, weekly schedule, supplement stacks)
    - Health metrics (WHOOP/Oura/Sahha/Spike, with DB fallback)
    - 30-day baselines
    - Today's daily plan (protocol, tasks, health analysis, calendar context)
    - Weekly performance (goals + progress + adherence)

  Pass Authorization: Bearer <jwt> to enable live wearable fetches.
"""

import time
from dataclasses import dataclass, field
from typing import Optional
import asyncio

import httpx
import structlog

from app.core.config import settings, get_p_headers

logger = structlog.get_logger(__name__)

_CACHE_TTL_SECONDS = 30 * 60   # 30 minutes
# One entry per member per day, and the reminder loop now keeps every active
# member's entry warm (see fetch(max_age_s=...)). At 30 the loop evicted the
# very entries the chat was about to need.
_CACHE_MAX_ENTRIES = 1000      # evict oldest entries beyond this limit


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
    sleep_consistency_pct: Optional[float] = None
    sleep_debt_hours: Optional[float] = None
    rem_pct: Optional[float] = None
    deep_pct: Optional[float] = None
    light_pct: Optional[float] = None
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

    # ── Adaptive signals (enhanced engine) ───────────────────────────
    day_classification: Optional[str] = None    # green | yellow | orange | red
    # HR training guidance
    hr_prescription: Optional[str] = None       # upgrade | maintain | downgrade
    hr_zone_ceiling_bpm: Optional[int] = None
    hr_zone_type: Optional[str] = None          # aerobic_z2 | recovery_z2 | threshold
    hr_prescription_reason: Optional[str] = None
    hr_vs_baseline: Optional[str] = None        # upgrade | maintain | downgrade
    hr_vs_baseline_message: Optional[str] = None
    # Sleep guidance
    sleep_target_hours: Optional[float] = None
    sleep_bedtime_rec: Optional[str] = None     # recommended bedtime "HH:MM"
    sleep_guidance_reason: Optional[str] = None
    # Nutrition guidance
    fueling_score: Optional[float] = None       # 0-100
    fueling_status: Optional[str] = None        # adequate | low_carb | under_fueled
    nutrition_adjustment: Optional[str] = None  # maintain_current_pattern | etc.
    nutrition_vs_baseline_message: Optional[str] = None
    # Today's meals (from nutrition_log)
    nutrition_meals: list = field(default_factory=list)  # [{type, totals, items}]
    nutrition_daily_totals: Optional[dict] = None        # {calories, protein_g, carbs_g, fat_g}
    # Weekly reconciliation
    weekly_today_decision: Optional[str] = None   # workout | rest | modified
    weekly_decision_reason: Optional[str] = None
    weekly_trend: Optional[str] = None            # on_track | behind | ahead

    # ── Strength & Conditioning profile ──────────────────────────────
    sc_sport: str = "general_fitness"           # running | pickleball | tennis | etc.
    sc_training_level: str = "intermediate"     # beginner | intermediate | advanced | elite
    sc_injuries: list = field(default_factory=list)   # [{body_part, type, notes}]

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

    # ── Challenges ────────────────────────────────────────────────────
    # The member's running challenges from /community/challenges/active —
    # participation-scoped, so standalone challenges are included — with
    # requirement, today, daysCounted and standing (rank, leader, gap).
    challenges: list = field(default_factory=list)
    # True only when the list was actually read. An empty list that loaded means
    # "in no running challenges"; one that did not load means "unknown" — and
    # the model must be told which, because given silence it invented two.
    challenges_loaded: bool = False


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
                    auth_token: Optional[str] = None,
                    max_age_s: Optional[float] = None) -> UserContext:
        """max_age_s: re-fetch when the cached entry is older than this, even
        inside the TTL. The reminder loop passes a value below the TTL so it
        refreshes each member's entry before it expires, and a member's message
        finds it warm instead of waiting 5-15 s on the snapshot endpoint."""
        cache_key = f"{user_id}:{for_date}"
        now = time.monotonic()
        ttl = _CACHE_TTL_SECONDS if max_age_s is None else min(max_age_s, _CACHE_TTL_SECONDS)

        # Only use cache for unauthenticated fetches; always re-fetch when caller
        # supplies a JWT so we get live wearable data instead of cached nulls.
        if not force_refresh and not auth_token and cache_key in self._cache:
            cached_at, cached_ctx = self._cache[cache_key]
            if now - cached_at < ttl:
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
        headers = get_p_headers(user_auth_token=auth_token)

        async with httpx.AsyncClient(timeout=12.0, headers=headers) as client:
            # Both at once. They are independent — the snapshot is the day's
            # health and plan, the SC profile is sport and injury enrichment —
            # and running them in series put the smaller one's latency on the
            # front of every cold turn for no reason. The context fetch is the
            # second-largest cost in a conversation after the model itself.
            #
            # return_exceptions so one failing does not cancel the other: the
            # SC profile is explicitly non-fatal, and losing the snapshot
            # because an enrichment call timed out would be a bad trade.
            snap_r, sc_r, ch_r = await asyncio.gather(
                client.get(f"{base}/api/v1/context/{user_id}/snapshot",
                           params={"date": for_date}),
                client.get(f"{base}/api/v1/sc/profile",
                           params={"user_id": user_id}),
                # The same list the morning digest reads. The chat had none of
                # it, so "how am I doing in Step Stampede" was answered blind.
                client.get(f"{base}/api/v1/community/challenges/active",
                           params={"user_id": user_id}),
                return_exceptions=True,
            )

            # Mapped first: the snapshot branch below returns early on failure,
            # and a missing plan is no reason to forget the challenges.
            try:
                if not isinstance(ch_r, BaseException) and ch_r.status_code == 200:
                    ctx.challenges = (ch_r.json() or {}).get("challenges") or []
                    ctx.challenges_loaded = True
                    # Which sports each workout target counts, so Eli can
                    # route a typed workout by what it was (workout_sports).
                    from app.services.workout_sports import attach_workout_rules  # noqa: PLC0415
                    await attach_workout_rules(ctx.challenges)
            except Exception:  # noqa: BLE001
                pass  # best-effort, like the SC profile

            try:
                r = snap_r
                if isinstance(r, BaseException):
                    raise r
                if r.status_code != 200:
                    logger.warning("Snapshot fetch failed", user_id=user_id,
                                   status=r.status_code, body=r.text[:200])
                    return ctx

                snap = r.json()
                self._map_snapshot(ctx, snap)
                logger.info("Snapshot loaded", user_id=user_id,
                            fetched=snap.get("sources_fetched"),
                            failed=snap.get("sources_failed"))
            except Exception as e:
                logger.warning("Snapshot fetch error", user_id=user_id, error=str(e))

            # SC profile — non-fatal, enriches sport/injury context
            try:
                if isinstance(sc_r, BaseException):
                    raise sc_r
                if sc_r.status_code == 200:
                    sc = sc_r.json()
                    ctx.sc_sport          = sc.get("sport") or "general_fitness"
                    ctx.sc_training_level = sc.get("training_level") or "intermediate"
                    ctx.sc_injuries       = sc.get("injuries") or []
            except Exception:
                pass  # SC profile is best-effort

        return ctx

    # ── Snapshot → UserContext mapper ─────────────────────────────────────────

    def _map_snapshot(self, ctx: "UserContext", snap: dict) -> None:
        """Map a UserContextSnapshot dict into a UserContext dataclass."""

        # ── Profile ───────────────────────────────────────────────────
        p = snap.get("profile") or {}
        if p:
            ctx.timezone        = p.get("timezone") or "America/New_York"
            ctx.wake_time       = p.get("wake_time") or "07:00"
            ctx.sleep_time      = p.get("sleep_time") or "23:00"
            ctx.work_start_time = p.get("work_start_time")
            ctx.work_end_time   = p.get("work_end_time")
            ctx.primary_goals   = p.get("primary_goals") or []
            ctx.blockers        = p.get("blockers") or []
            ctx.meeting_load    = p.get("meeting_load") or "2-4h"
            ctx.training_level  = p.get("training_level") or "intermediate"
            ctx.time_capacity   = p.get("time_capacity") or "30-45min"

            ctx.day_templates   = [
                {"name": t.get("name", ""), "days": t.get("days", [])}
                for t in (p.get("day_templates") or [])
            ]
            ctx.weekly_schedule = p.get("weekly_schedule") or {}

            ctx.supplement_stacks = [
                {"name": s.get("name", ""), "supplements": s.get("supplements", [])}
                for s in (p.get("supplement_stacks") or [])
            ]
            ctx.active_plans = [
                {
                    "sport":        ap.get("sport", "general_fitness"),
                    "archetype":    ap.get("archetype", ""),
                    "workout_time": ap.get("workout_time", ""),
                }
                for ap in (p.get("active_plans") or [])
            ]

        # ── Health metrics ─────────────────────────────────────────────
        h = snap.get("health") or {}
        if h:
            ctx.recovery_score       = h.get("recovery_score")
            ctx.hrv_rmssd            = h.get("hrv_rmssd")
            ctx.hrv_vs_baseline_pct  = h.get("hrv_vs_baseline_pct")
            ctx.rhr                  = h.get("rhr")
            ctx.recovery_trend       = h.get("recovery_trend")
            ctx.sleep_duration_hours  = h.get("sleep_duration_hours")
            ctx.sleep_efficiency_pct  = h.get("sleep_efficiency_pct")
            ctx.sleep_performance_pct = h.get("sleep_performance_pct")
            ctx.sleep_consistency_pct = h.get("sleep_consistency_pct")
            ctx.sleep_debt_hours      = h.get("sleep_debt_hours")
            ctx.rem_pct               = h.get("rem_pct")
            ctx.deep_pct              = h.get("deep_pct")
            ctx.light_pct             = h.get("light_pct")
            ctx.disturbances          = h.get("disturbances")
            ctx.respiratory_rate      = h.get("respiratory_rate")
            ctx.daily_strain         = h.get("daily_strain")
            ctx.yesterday_strain     = h.get("yesterday_strain")
            ctx.weekly_avg_strain    = h.get("weekly_avg_strain")
            ctx.workout_strain       = h.get("workout_strain")
            ctx.workout_duration_min = h.get("workout_duration_min")
            ctx.avg_heart_rate       = h.get("avg_heart_rate")
            ctx.max_heart_rate       = h.get("max_heart_rate")
            ctx.daily_steps          = h.get("daily_steps")
            ctx.active_calories      = h.get("active_calories")
            ctx.oura_readiness_score = h.get("oura_readiness_score")
            ctx.data_source          = h.get("data_source") or "unknown"
            ctx.connected_sources    = h.get("connected_sources") or {}
            ctx.has_manual_overrides = h.get("has_manual_overrides", False)
            ctx.manual_overrides     = h.get("manual_overrides") or {}

        b = snap.get("baselines") or {}
        if b:
            ctx.baseline_recovery = b.get("recovery")
            ctx.baseline_hrv      = b.get("hrv")
            ctx.baseline_sleep    = b.get("sleep")

        # ── Health analysis ────────────────────────────────────────────
        ha = snap.get("health_analysis") or {}
        if ha:
            ctx.health_overall   = ha.get("overall") or ""
            ctx.health_urgency   = ha.get("urgency") or "none"
            ctx.health_patterns  = ha.get("patterns") or []
            ctx.health_red_flags = ha.get("red_flags") or []
            ctx.prevention_alerts = [
                {"severity": a.get("severity"), "title": a.get("title"), "message": a.get("message")}
                for a in (ha.get("prevention_alerts") or [])
            ]

        # ── Protocol / Daily plan ──────────────────────────────────────
        pr = snap.get("protocol") or {}
        if pr:
            ctx.protocol_name      = pr.get("protocol_name") or ""
            ctx.protocol_secondary = pr.get("protocol_secondary") or ""
            ctx.energy_zone        = pr.get("energy_zone") or "green"
            ctx.day_tagline        = pr.get("day_tagline") or ""
            ctx.protocol_why       = pr.get("protocol_why") or ""
            ctx.protocol_explanation = pr.get("protocol_explanation") or ""
            ctx.todays_brief       = pr.get("todays_brief") or ""
            ctx.today_approach     = pr.get("today_approach") or ""
            ctx.morning_message    = pr.get("morning_message") or ""
            ctx.plan_reasoning     = pr.get("plan_reasoning") or ""
            ctx.tasks              = pr.get("tasks") or []
            ctx.tasks_completed    = pr.get("tasks_completed") or 0
            ctx.tasks_total        = pr.get("tasks_total") or len(ctx.tasks)

        # ── Calendar context ───────────────────────────────────────────
        cal = snap.get("calendar") or {}
        if cal:
            ctx.num_meetings_today  = cal.get("num_meetings_today") or 0
            ctx.meeting_hours_today = cal.get("meeting_hours_today") or 0.0
            ctx.evening_meetings    = cal.get("evening_meetings") or False
            ctx.calendar_context    = cal.get("calendar_context") or ""
            ctx.todays_commitments  = [
                {
                    "name":             c.get("name"),
                    "start_time":       c.get("start_time"),
                    "duration_minutes": c.get("duration_minutes"),
                    "category":         c.get("category"),
                }
                for c in (cal.get("todays_commitments") or [])
            ]
            ctx.meal_windows = [
                {"name": m.get("name"), "time": m.get("time")}
                for m in (cal.get("meal_windows") or [])
            ]

        # ── Adaptive signals (enhanced engine) ────────────────────────
        tt = snap.get("tasks_today") or {}
        hr = tt.get("hr_guidance") or {}
        if hr:
            ctx.day_classification       = snap.get("day_classification")
            ctx.hr_prescription          = hr.get("prescription")
            ctx.hr_zone_ceiling_bpm      = hr.get("zone_ceiling_bpm")
            ctx.hr_zone_type             = hr.get("zone_type")
            ctx.hr_prescription_reason   = hr.get("prescription_reason")
            ctx.hr_vs_baseline           = hr.get("vs_baseline")
            ctx.hr_vs_baseline_message   = hr.get("vs_baseline_message")

        nt = snap.get("nutrition_today") or {}
        guidance = nt.get("guidance") or {}
        if guidance:
            ctx.fueling_score                 = nt.get("fueling_score")
            ctx.fueling_status                = guidance.get("fueling_status")
            ctx.nutrition_adjustment          = guidance.get("adjustment")
            ctx.nutrition_vs_baseline_message = guidance.get("vs_baseline_message")
        ctx.nutrition_meals        = nt.get("meals") or []
        ctx.nutrition_daily_totals = nt.get("daily_totals")

        sg = tt.get("sleep_guidance") or {}
        if sg:
            ctx.sleep_target_hours    = sg.get("target_hours")
            ctx.sleep_bedtime_rec     = sg.get("bedtime")
            ctx.sleep_guidance_reason = sg.get("reason")

        wr = tt.get("weekly_reconciliation") or {}
        if wr:
            ctx.weekly_today_decision  = wr.get("today_decision")
            ctx.weekly_decision_reason = wr.get("decision_reason")
            ctx.weekly_trend           = wr.get("weekly_trend")

        # ── Weekly performance ─────────────────────────────────────────
        wk = snap.get("weekly") or {}
        if wk:
            ctx.week_type            = wk.get("week_type") or ""
            ctx.weekly_focus         = wk.get("weekly_focus") or ""
            ctx.weekly_adherence_pct = wk.get("weekly_adherence_pct")
            ctx.weekly_goals_completed = wk.get("goals_completed") or 0
            ctx.weekly_goals_on_track  = wk.get("goals_on_track") or 0
            ctx.weekly_goals_behind    = wk.get("goals_behind") or 0
            raw_goals = wk.get("goals") or []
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
            ctx.weekly_goal_count       = len(raw_goals)
            ctx.weekly_category_progress = wk.get("category_progress") or {}

        return ctx


# The one cache for the process. Chat (message_dispatch), the reminder loop
# and group chats all read the same member context; with separate instances
# the loop fetched every member's snapshot every 30 minutes and the chat still
# found its own cache cold, paying the 5-15 s snapshot call on the message.
context_service = ContextService()
