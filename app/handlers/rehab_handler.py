"""
Rehab & sport catalog handler.

When a user mentions pain/injury, this handler:
  1. Detects the injured body region from their text
  2. Fetches the matching Phase 1–3 protocol from the personalization API
  3. Returns a structured response + a deep link to the in-app rehab player

For sport micro-sessions:
  Fetches the user's saved micro-session catalog for their configured sport.

Falls back to None (→ QA handler) if no injury can be identified.
"""
import re
from typing import Optional

import httpx
import structlog

from app.core.config import settings
from app.services.context_service import UserContext

logger = structlog.get_logger(__name__)

# ── Injury detection ──────────────────────────────────────────────────────────

# Order matters — more specific patterns first
INJURY_MAP: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(calf|calves|gastrocnemius|soleus|lower leg)\b", re.I),          "calf_strain"),
    (re.compile(r"\b(achilles|heel tendon|back of (the )?heel)\b", re.I),            "achilles_tendinopathy"),
    (re.compile(r"\b(plantar|plantar fasci|heel spur|arch of (the )?foot|foot arch)\b", re.I), "plantar_fasciitis"),
    (re.compile(r"\b(knee|patella|patellofemoral|runner.?s knee|kneecap|front of (the )?knee)\b", re.I), "runners_knee"),
    (re.compile(r"\b(ankle|rolled ankle|sprained ankle|lateral ankle)\b", re.I),     "ankle_sprain"),
    (re.compile(r"\b(elbow|lateral epicondyl|tennis elbow|golfer.?s elbow)\b", re.I),"tennis_elbow"),
]

INJURY_NAMES: dict[str, str] = {
    "calf_strain":            "Calf Strain",
    "achilles_tendinopathy":  "Achilles Tendinopathy",
    "plantar_fasciitis":      "Plantar Fasciitis",
    "runners_knee":           "Runner's Knee",
    "ankle_sprain":           "Ankle Sprain",
    "tennis_elbow":           "Tennis Elbow",
}

PHASE_NAMES: dict[int, str] = {
    1: "Acute — Pain management & gentle ROM",
    2: "Subacute — Progressive loading",
    3: "Strengthening — Heavy isotonic",
    4: "Functional — Sport-specific",
    5: "Return to Sport",
}

# Sport micro-session category labels
CATEGORY_LABELS: dict[str, str] = {
    "pre_activity":  "Pre-Activity Warm-Up",
    "post_activity": "Post-Activity Cool-Down",
    "mobility":      "Mobility",
    "flexibility":   "Flexibility",
    "stability":     "Stability",
}


def _detect_injury(text: str) -> Optional[str]:
    for pattern, injury_id in INJURY_MAP:
        if pattern.search(text):
            return injury_id
    return None


def _detect_phase(text: str) -> int:
    """Infer rehab phase from language cues. Defaults to 1 (Acute)."""
    lower = text.lower()
    if any(w in lower for w in ["weeks", "week ago", "been going on", "chronic", "ongoing", "months"]):
        return 2
    if any(w in lower for w in ["getting better", "almost healed", "nearly healed", "improving", "almost there"]):
        return 3
    return 1


def _detect_grade(text: str) -> int:
    """Infer severity grade. Grade 2 = moderate/severe, default Grade 1 = mild."""
    lower = text.lower()
    if any(w in lower for w in ["severe", "can't walk", "cannot walk", "can't move", "really bad", "very painful"]):
        return 2
    return 1


def _format_exercise(ex: dict) -> str:
    name  = ex.get("exercise_name", "")
    sets  = ex.get("sets", "")
    reps  = ex.get("reps", "")
    rest  = ex.get("rest_seconds", "")
    cues  = ex.get("coaching_cues") or []
    line  = f"· {name}: {sets}×{reps}"
    if rest:
        line += f"  (rest {rest}s)"
    if cues:
        line += f"\n  {cues[0]}"
    return line


# ── Main rehab handler ────────────────────────────────────────────────────────

async def handle_rehab(
    user_id: str,
    text: str,
    user_ctx: UserContext,
) -> Optional[str]:
    """
    Returns a formatted rehab protocol response + deep link, or None if no
    specific injury could be identified (falls through to QA handler).
    """
    injury_id = _detect_injury(text)
    if not injury_id:
        return None

    phase = _detect_phase(text)
    grade = _detect_grade(text)
    base  = settings.PERSONALIZATION_API_URL

    params: dict = {"injury_id": injury_id, "phase": phase, "grade": grade}
    if user_ctx.sc_sport and user_ctx.sc_sport != "general_fitness":
        params["sport"] = user_ctx.sc_sport

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(f"{base}/api/v1/injury/rehab-session", params=params)
            if r.status_code != 200:
                logger.warning("Rehab session fetch failed", injury_id=injury_id,
                               status=r.status_code)
                return None
            session_data = r.json()
    except Exception as e:
        logger.warning("Rehab handler fetch error", error=str(e))
        return None

    condition_name = INJURY_NAMES[injury_id]
    phase_label    = PHASE_NAMES.get(phase, f"Phase {phase}")

    # Collect exercises across all sections (warm_up, main_work, corrective, cool_down)
    exercises: list[tuple[str, dict]] = []
    for section in (session_data.get("sections") or []):
        section_name = section.get("section_name", "")
        for ex in (section.get("exercises") or []):
            exercises.append((section_name, ex))

    # Cap at 5 exercises for readability
    top_exercises = exercises[:5]

    lines = [f"{condition_name} — {phase_label}"]
    lines.append("")

    for _section, ex in top_exercises:
        lines.append(_format_exercise(ex))

    # Add first coaching note if available
    coaching_notes = session_data.get("coaching_notes") or []
    if coaching_notes:
        lines.append("")
        lines.append(coaching_notes[0])

    # Session summary if short
    summary = session_data.get("session_summary") or ""
    if summary and len(summary) < 120:
        lines.append(summary)

    # Deep link to in-app rehab player
    lines.append(f"\nentropy://rehab/{injury_id}/phase/{phase}")

    logger.info("Served rehab protocol", user_id=user_id, injury_id=injury_id, phase=phase)
    return "\n".join(lines)


# ── Sport micro-session handler ───────────────────────────────────────────────

async def handle_sport_session(
    user_id: str,
    category: str,
    duration: int,
    user_ctx: UserContext,
) -> Optional[str]:
    """
    Fetch a sport-specific micro-session for the user's configured sport.
    category: pre_activity | post_activity | mobility | flexibility | stability
    duration: 5 | 10 | 15
    """
    base  = settings.PERSONALIZATION_API_URL
    sport = user_ctx.sc_sport or "general_fitness"

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(
                f"{base}/api/v1/sc/micro-sessions/generate",
                params={"user_id": user_id, "category": category, "duration": duration},
            )
            if r.status_code != 200:
                return None
            session_data = r.json()
    except Exception as e:
        logger.warning("Sport session fetch error", error=str(e))
        return None

    cat_label = CATEGORY_LABELS.get(category, category.replace("_", " ").title())
    exercises: list[dict] = []
    for section in (session_data.get("sections") or []):
        exercises.extend(section.get("exercises") or [])

    lines = [f"{sport.replace('_', ' ').title()} — {duration}-min {cat_label}"]
    lines.append("")
    for ex in exercises[:5]:
        lines.append(_format_exercise(ex))

    lines.append(f"\nentropy://micro-session/{category}/{duration}")
    return "\n".join(lines)
