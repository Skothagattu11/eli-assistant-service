from dataclasses import dataclass, field
from typing import Optional
import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)


@dataclass
class UserContext:
    user_id: str
    # Profile
    timezone: str = "America/New_York"
    wake_time: str = "07:00"
    sleep_time: str = "23:00"
    primary_goals: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    meeting_load: str = "2-4h"
    # Plan
    protocol_name: str = ""
    protocol_secondary: str = ""
    energy_zone: str = "green"
    tasks: list = field(default_factory=list)
    plan_reasoning: str = ""
    calendar_context: str = ""      # narrative from Agent 2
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
    # WHOOP — recovery
    recovery_score: Optional[float] = None
    hrv_rmssd: Optional[float] = None
    hrv_vs_baseline_pct: Optional[float] = None
    rhr: Optional[int] = None
    spo2: Optional[float] = None
    recovery_trend: Optional[str] = None       # "improving" | "stable" | "declining"
    # WHOOP — sleep
    sleep_duration_hours: Optional[float] = None
    sleep_efficiency_pct: Optional[float] = None
    sleep_performance_pct: Optional[float] = None
    sleep_debt_hours: Optional[float] = None
    rem_pct: Optional[float] = None
    deep_pct: Optional[float] = None
    disturbances: Optional[int] = None
    respiratory_rate: Optional[float] = None
    # Wearable — strain & workout
    daily_strain: Optional[float] = None
    yesterday_strain: Optional[float] = None
    weekly_avg_strain: Optional[float] = None
    workout_strain: Optional[float] = None
    workout_duration_min: Optional[int] = None
    max_heart_rate: Optional[int] = None
    avg_heart_rate: Optional[int] = None
    # Activity (Oura/Sahha/Spike)
    daily_steps: Optional[int] = None
    active_calories: Optional[int] = None
    oura_readiness_score: Optional[int] = None
    # Source metadata
    data_source: str = "unknown"               # "whoop" | "oura" | "both" | "sahha" | "spike"
    metric_sources: dict = field(default_factory=dict)  # per-field source tracking
    connected_sources: dict = field(default_factory=dict)  # {whoop: bool, oura: bool, ...}
    has_manual_overrides: bool = False
    manual_overrides: dict = field(default_factory=dict)
    # Baselines (30-day medians)
    baseline_recovery: Optional[float] = None
    baseline_hrv: Optional[float] = None
    baseline_sleep: Optional[float] = None
    # Calendar / commitments
    num_meetings_today: int = 0
    meeting_hours_today: float = 0.0
    evening_meetings: bool = False
    calendar_events: list = field(default_factory=list)   # raw event list [{title, start, end, duration_minutes}]
    todays_commitments: list = field(default_factory=list) # recurring blocks active today [{name, start_time, duration_minutes, category}]
    # Meal anchors
    meal_windows: list = field(default_factory=list)      # [{name, time, flexibility_min}]
    # Check-in
    tasks_completed: int = 0
    tasks_total: int = 0


class ContextService:
    async def fetch(self, user_id: str, for_date: str) -> UserContext:
        ctx = UserContext(user_id=user_id)
        base = settings.PERSONALIZATION_API_URL

        async with httpx.AsyncClient(timeout=12.0) as client:
            # ── Profile ────────────────────────────────────────────────
            try:
                r = await client.get(f"{base}/api/v1/users/{user_id}/profile")
                if r.status_code == 200:
                    p = r.json()
                    od = p.get("onboarding_data", {})
                    ctx.timezone = p.get("timezone") or "America/New_York"
                    ctx.wake_time = od.get("wake_time", "07:00")
                    ctx.sleep_time = od.get("sleep_time", "23:00")
                    ctx.primary_goals = od.get("primary_goals", [])
                    ctx.blockers = od.get("blockers", [])
                    ctx.meeting_load = od.get("meeting_load", "2-4h")
            except Exception as e:
                logger.warning("Profile fetch failed", user_id=user_id, error=str(e))

            # ── Daily plan ─────────────────────────────────────────────
            try:
                r = await client.get(f"{base}/api/v1/personalization/daily-plan/{user_id}/{for_date}")
                if r.status_code == 200:
                    resp = r.json()
                    plan = resp.get("plan") or resp

                    ctx.protocol_name = plan.get("protocol_name", "")
                    ctx.protocol_secondary = plan.get("protocol_secondary") or ""
                    ctx.energy_zone = plan.get("energy_zone", "green")
                    ctx.tasks = plan.get("tasks", [])
                    ctx.plan_reasoning = plan.get("reasoning", "")
                    ctx.calendar_context = plan.get("calendar_context", "")
                    ctx.confidence_score = plan.get("confidence_score", 0.0)
                    ctx.tasks_total = len(ctx.tasks)

                    a1 = plan.get("agent1_response") or {}
                    ha = a1.get("health_analysis") or {}
                    ctx.health_patterns = ha.get("patterns_detected") or []
                    ctx.health_red_flags = ha.get("red_flags") or []
                    ctx.health_urgency = ha.get("urgency_level") or "low"
                    ctx.health_overall = ha.get("overall_assessment") or ""

                    ps = a1.get("protocol_selection") or {}
                    primary = ps.get("primary") or {}
                    ctx.protocol_why = primary.get("why") or ""
                    ctx.day_tagline = a1.get("day_tagline") or ""

                    ug = a1.get("user_guidance") or {}
                    ctx.morning_message = ug.get("morning_message") or ""
                    ctx.protocol_explanation = ug.get("protocol_explanation") or ""
                    ctx.today_approach = ug.get("today_approach") or ""

                    insights = resp.get("insights") or plan.get("insights") or {}
                    brief = insights.get("todays_brief") or {}
                    ctx.todays_brief = brief.get("headline") or ""
                    alerts = insights.get("prevention_alerts") or []
                    ctx.prevention_alerts = [
                        {"severity": a.get("severity"), "title": a.get("title"), "message": a.get("message")}
                        for a in alerts
                    ]

                    logger.info("Plan loaded", user_id=user_id, task_count=len(ctx.tasks),
                                protocol=ctx.protocol_name, zone=ctx.energy_zone)
            except Exception as e:
                logger.warning("Daily plan fetch failed", user_id=user_id, error=str(e))

            # ── Daily checkin (completed task count) ───────────────────
            try:
                r = await client.get(f"{base}/api/v1/checkins/{user_id}/{for_date}")
                if r.status_code == 200:
                    checkin = r.json()
                    details = checkin.get("tasks_completed_details") or []
                    if isinstance(details, str):
                        import json as _json
                        details = _json.loads(details)
                    ctx.tasks_completed = sum(1 for t in details if t.get("completed") and not t.get("skipped"))
                    # tasks_total from checkin overrides plan count if set
                    top_total = checkin.get("tasks_total") or 0
                    if top_total > 0:
                        ctx.tasks_total = top_total
                    elif ctx.tasks_total == 0:
                        ctx.tasks_total = len(details)
            except Exception as e:
                logger.warning("Checkin fetch failed", user_id=user_id, error=str(e))

            # ── Unified health metrics (merged from all wearable sources) ──
            # /health/metrics is the merge endpoint — it unifies WHOOP, Oura,
            # Sahha, Spike, and manual entries using max/min rules, then returns
            # metric_sources showing which device provided each value, baselines,
            # and 3-day history for trend context.
            try:
                r = await client.get(
                    f"{base}/api/v1/health/metrics",
                    params={"user_id": user_id, "date": for_date, "days": 3},
                )
                if r.status_code == 200:
                    data = r.json()
                    metrics = data.get("metrics", [])
                    if metrics:
                        m = metrics[0]   # today (newest first)

                        # Recovery
                        ctx.recovery_score = m.get("recovery_score")
                        ctx.hrv_rmssd = m.get("hrv_rmssd")
                        ctx.hrv_vs_baseline_pct = m.get("hrv_vs_baseline_pct")
                        ctx.rhr = m.get("rhr") or m.get("resting_heart_rate")
                        ctx.spo2 = m.get("spo2")
                        ctx.data_source = m.get("data_source", "unknown")
                        ctx.metric_sources = m.get("metric_sources") or {}

                        # Sleep
                        ctx.sleep_duration_hours = m.get("sleep_duration_hours")
                        ctx.sleep_efficiency_pct = m.get("sleep_efficiency_pct")
                        ctx.sleep_performance_pct = m.get("sleep_performance_pct")
                        ctx.sleep_consistency_pct = m.get("sleep_consistency_pct")
                        ctx.sleep_debt_hours = m.get("sleep_debt_hours")
                        ctx.rem_pct = m.get("rem_pct")
                        ctx.deep_pct = m.get("deep_pct")
                        ctx.disturbances = m.get("disturbances")
                        ctx.respiratory_rate = m.get("respiratory_rate")

                        # Strain & workout
                        ctx.daily_strain = m.get("daily_strain")
                        ctx.workout_strain = m.get("workout_strain")
                        ctx.workout_duration_min = m.get("workout_duration_min")
                        ctx.max_heart_rate = m.get("max_heart_rate")
                        ctx.avg_heart_rate = m.get("avg_heart_rate")

                        # Activity (Oura/Sahha/Spike)
                        ctx.daily_steps = m.get("daily_steps")
                        ctx.active_calories = m.get("active_calories")
                        ctx.oura_readiness_score = m.get("oura_readiness_score")

                        # Manual overrides
                        ctx.has_manual_overrides = m.get("has_manual_overrides", False)
                        ctx.manual_overrides = m.get("manual_overrides") or {}

                        # Calendar context embedded in metrics
                        ctx.num_meetings_today = m.get("num_meetings_today") or 0
                        ctx.meeting_hours_today = m.get("meeting_hours_today") or 0.0
                        ctx.evening_meetings = m.get("evening_meetings") or False

                        # 3-day trend from history
                        if len(metrics) >= 2:
                            ctx.yesterday_strain = metrics[1].get("daily_strain")
                        if len(metrics) >= 3:
                            strains = [x.get("daily_strain") for x in metrics if x.get("daily_strain")]
                            ctx.weekly_avg_strain = round(sum(strains) / len(strains), 1) if strains else None
                            recoveries = [x.get("recovery_score") for x in metrics if x.get("recovery_score")]
                            if len(recoveries) >= 2:
                                ctx.recovery_trend = (
                                    "improving" if recoveries[0] > recoveries[-1] + 5
                                    else "declining" if recoveries[0] < recoveries[-1] - 5
                                    else "stable"
                                )

                    # Baselines (30-day medians for each metric)
                    baselines = data.get("baselines") or {}
                    ctx.baseline_recovery = baselines.get("recovery_score")
                    ctx.baseline_hrv = baselines.get("hrv_rmssd")
                    ctx.baseline_sleep = baselines.get("sleep_duration_hours")

                    # Which wearables are connected
                    ctx.connected_sources = {
                        "whoop": data.get("whoop_authenticated", False),
                        "oura": data.get("oura_authenticated", False),
                        "sahha": data.get("sahha_authenticated", False),
                        "spike": data.get("spike_authenticated", False),
                    }

                    logger.info("Unified metrics loaded", user_id=user_id,
                                source=ctx.data_source, recovery=ctx.recovery_score,
                                strain=ctx.daily_strain, days=len(metrics))
            except Exception as e:
                logger.warning("Unified metrics fetch failed", user_id=user_id, error=str(e))

            # ── Health context (commitments + recurring blocks + meal anchors) ─
            # Separate from metrics — this endpoint returns the user's recurring
            # schedule blocks and meal windows which aren't in /health/metrics.
            try:
                r = await client.get(
                    f"{base}/api/v1/health/context",
                    params={"user_id": user_id, "date": for_date},
                )
                if r.status_code == 200:
                    hc = r.json()
                    ctx.todays_commitments = [
                        {
                            "name": b.get("name"),
                            "start_time": b.get("start_time"),
                            "duration_minutes": b.get("duration_minutes"),
                            "category": b.get("category"),
                            "emoji": b.get("emoji"),
                        }
                        for b in (hc.get("todays_recurring_blocks") or [])
                    ]
                    ctx.meal_windows = hc.get("meal_windows") or []
                    # Fill meetings from context if not already set
                    if not ctx.num_meetings_today:
                        ctx.num_meetings_today = hc.get("num_meetings_today") or 0
                        ctx.meeting_hours_today = hc.get("meeting_hours_today") or 0.0
                        ctx.evening_meetings = hc.get("evening_meetings") or False
            except Exception as e:
                logger.warning("Health context fetch failed", user_id=user_id, error=str(e))

        return ctx
