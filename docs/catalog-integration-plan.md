# Catalog Integration Plan — Rehab & Sport-Specific Deep Links

**Status:** Planned  
**Goal:** When Eli detects an injury, pain, or exercise question, it fetches the relevant rehab/sport catalog from the personalization API, provides a structured response, and emits a deep link directly into the app's rehab or workout catalog screen.

---

## Problem

Right now Eli gives excellent advisory text (e.g. "your calf pain is likely DOMS from 19.6 strain yesterday") but has no knowledge of the actual rehab protocols or sport-specific micro-sessions that exist in the platform. It cannot say "here's your Phase 1 calf strain protocol" or drop a link to the in-app rehab screen.

The personalization API (port 8002) already has:
- **6 injury rehab catalogs** with 5-phase protocols each (runners_knee, achilles_tendinopathy, plantar_fasciitis, tennis_elbow, ankle_sprain, **calf_strain**)
- **11 sport-specific micro-session catalogs** (general_fitness, running, pickleball, tennis, etc.) in 5 categories × 3 durations
- Per-user S&C profiles (sport, training_level, injuries list)

None of this is currently fetched or referenced by the messaging service.

---

## Architecture Overview

```
User: "I have calf pain"
  ↓
Intent router: REHAB_LOOKUP (new)
  ↓
rehab_handler.py
  ├── Body region detection (text → injury_id)
  ├── GET /api/v1/injury/rehab-session?injury_id=calf_strain&phase=1&sport={user_sport}
  ├── Build advisory response with top exercises
  └── Deep link: entropy://rehab/calf_strain/phase/1
        ↓
App opens rehab session player for Phase 1 calf strain
```

---

## Phase 1 — Enrich UserContext with SC + Rehab Profile

**File:** `app/services/context_service.py`

Add to `UserContext` dataclass:
```python
# Strength & Conditioning profile
sc_sport: str = "general_fitness"          # e.g. "running", "pickleball", "tennis"
sc_training_level: str = "intermediate"    # beginner | intermediate | advanced | elite
sc_injuries: list = field(default_factory=list)  # [{"body_part": "calf", "type": "strain"}]
sc_has_assessment: bool = False

# Active rehab
active_rehab: list = field(default_factory=list)  # [{"injury_id": "calf_strain", "phase": 2}]
```

Add to `context_service.py` snapshot fetch (parallel with existing calls):
```python
# In _fetch_snapshot(), add parallel fetch:
sc_res = await client.get(f"{base}/api/v1/sc/profile", params={"user_id": user_id})
if sc_res.status_code == 200:
    sc = sc_res.json()
    ctx.sc_sport = sc.get("sport", "general_fitness")
    ctx.sc_training_level = sc.get("training_level", "intermediate")
    ctx.sc_injuries = sc.get("injuries") or []
```

Add to `_build_context_block()` in qa_handler.py:
```python
if ctx.sc_sport and ctx.sc_sport != "general_fitness":
    parts.append(f"User's sport: {ctx.sc_sport}")
if ctx.sc_injuries:
    parts.append(f"Known injuries/history: {', '.join(str(i) for i in ctx.sc_injuries)}")
```

---

## Phase 2 — New Intent: REHAB_LOOKUP

**File:** `app/services/intent_router.py`

Add `REHAB_LOOKUP` to the `Intent` enum.

Add regex patterns to `classify_regex()`:
```python
REHAB_PATTERNS = re.compile(
    r"\b(pain|sore|soreness|ache|aching|tight|tightness|strain|sprain|injury|injured|"
    r"hurt|hurts|hurting|swollen|inflammation|DOMS|tendon|tendinopathy|"
    r"rehab|rehabilitation|prehab|exercises? for|protocol for|recovery exercises?|"
    r"foam roll|stretch(es|ing)?|mobiliz|movement)\b",
    re.IGNORECASE
)
```

Route to `Intent.REHAB_LOOKUP` when matched (falls through to `rehab_handler`).

---

## Phase 3 — Rehab Handler

**New file:** `app/handlers/rehab_handler.py`

### 3a. Body Region Detection
Map keywords in the user's text to `injury_id` and `body_region`:

```python
INJURY_MAP = {
    # Calf / lower leg
    r"\b(calf|calves|gastrocnemius|soleus)\b": "calf_strain",
    # Achilles
    r"\b(achilles|heel tendon)\b": "achilles_tendinopathy",
    # Plantar / foot
    r"\b(plantar|plantar fasci|heel|arch|foot pain)\b": "plantar_fasciitis",
    # Knee
    r"\b(knee|patella|patellofemoral|runner.?s knee|kneecap)\b": "runners_knee",
    # Ankle
    r"\b(ankle|rolled ankle|sprained ankle)\b": "ankle_sprain",
    # Elbow
    r"\b(elbow|lateral epicondyl|tennis elbow|golfer.?s elbow)\b": "tennis_elbow",
}
```

If no match → fall back to generic exercise advice via `qa_handler`.

### 3b. Fetch & Format Response

```python
async def handle_rehab(user_id, text, user_ctx, db):
    injury_id = _detect_injury(text)
    if not injury_id:
        return None  # fall through to QA handler
    
    # Fetch Phase 1 session (acute phase as default)
    params = {"injury_id": injury_id, "phase": 1, "grade": 1}
    if user_ctx.sc_sport:
        params["sport"] = user_ctx.sc_sport
    
    res = await httpx.get(f"{PERSONALIZATION_URL}/api/v1/injury/rehab-session", params=params)
    session = res.json()
    
    # Build response
    condition_name = INJURY_NAMES[injury_id]
    exercises = _top_exercises(session, limit=3)
    
    reply = f"{condition_name} — Phase 1 (Acute) Protocol\n\n"
    for ex in exercises:
        reply += f"· {ex['exercise_name']}: {ex['sets']}×{ex['reps']}, rest {ex['rest_seconds']}s\n"
        if ex.get('coaching_cues'):
            reply += f"  {ex['coaching_cues'][0]}\n"
    reply += f"\nentropy://rehab/{injury_id}/phase/1"
    
    return reply
```

### 3c. Wire into message_dispatch.py

```python
elif intent == Intent.REHAB_LOOKUP:
    from app.handlers.rehab_handler import handle_rehab
    reply = await handle_rehab(user_id, text, user_ctx, db)
    if not reply:
        reply = await handle_qa(user_id, text, user_ctx, session, db)
```

---

## Phase 4 — QA Handler System Prompt Update

Update the system prompt in `qa_handler.py` to know about available catalogs:

```python
SYSTEM_PROMPT += """

Available deep links for catalog references:
- Injury rehab protocols: entropy://rehab/{injury_id}/phase/{phase}
  Valid injury_ids: runners_knee, achilles_tendinopathy, plantar_fasciitis, 
                    tennis_elbow, ankle_sprain, calf_strain
  Phases: 1=Acute, 2=Subacute, 3=Strengthening, 4=Functional, 5=Return to Sport

- Sport micro-sessions: entropy://micro-session/{category}/{duration_minutes}
  Categories: pre_activity, post_activity, mobility, flexibility, stability
  Durations: 5, 10, 15

- Sport catalog browse: entropy://catalog/sport/{sport_key}
  Sports: running, pickleball, tennis, general_fitness, and more

When the user mentions pain, injury, or asks for exercises — ALWAYS emit the 
relevant deep link on its own line at the end of your response.
"""
```

---

## Phase 5 — Deep Link Labels in chat.html

Update `deeplinkLabel()` in `chat.html` to handle new patterns:

```javascript
function deeplinkLabel(url) {
  const path = url.replace('entropy://', '');
  const parts = path.split('/');
  const section = parts[0];

  if (section === 'rehab') {
    const injury = parts[1]?.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
    const phase = parts[3];
    const phases = ['', 'Acute', 'Subacute', 'Strengthening', 'Functional', 'Return to Sport'];
    return `${injury} — ${phases[phase] || 'Phase ' + phase} Protocol`;
  }
  if (section === 'micro-session') {
    const cat = parts[1]?.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
    const dur = parts[2];
    return `${dur}-min ${cat} Session`;
  }
  if (section === 'catalog') {
    const sport = parts[2]?.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
    return sport ? `${sport} Workouts` : 'Browse Catalog';
  }
  // ... existing cases
}
```

---

## Phase 6 — Context Block Enhancement (Optional / High Value)

For injury-related conversations, pre-load the available conditions list so the QA handler knows what's in the catalog without a separate fetch:

```python
# In _build_context_block(), if sc_sport is set:
parts.append(f"Available rehab catalogs: runners_knee, achilles_tendinopathy, "
             f"plantar_fasciitis, tennis_elbow, ankle_sprain, calf_strain")
parts.append(f"Available micro-session categories: pre_activity, post_activity, "
             f"mobility, flexibility, stability (5/10/15 min each)")
```

This lets the QA handler reference and link these even without hitting the rehab endpoint — useful for general advice questions where a rehab fetch would be overkill.

---

## Implementation Order

| Step | File(s) | Effort | Priority |
|------|---------|--------|----------|
| 1. Add SC profile fetch to context_service | context_service.py | ~1h | High |
| 2. Add REHAB_LOOKUP intent + patterns | intent_router.py | 30m | High |
| 3. Build rehab_handler.py | handlers/rehab_handler.py (new) | ~2h | High |
| 4. Wire dispatch | message_dispatch.py | 20m | High |
| 5. Update QA system prompt with catalog awareness | qa_handler.py | 30m | Medium |
| 6. Update deep link labels | chat.html | 20m | Medium |
| 7. Add catalog context to context block | qa_handler.py | 20m | Low |

**Total estimated effort: ~5 hours**

---

## Deep Link Registry (New Patterns)

| Deep Link | Destination |
|-----------|-------------|
| `entropy://rehab/{injury_id}/phase/{phase}` | Rehab session player for specific injury + phase |
| `entropy://micro-session/{category}/{duration}` | Sport micro-session player |
| `entropy://catalog/sport/{sport_key}` | Sport-specific exercise catalog browse |
| `entropy://catalog/rehab` | Full injury rehab catalog |
| `entropy://prehab/{sport}` | Injury prevention protocol for a sport |

---

## Notes

- The injury endpoint is **unauthenticated** (static catalog) — no auth header needed
- SC profile endpoint needs `?user_id=` query param — already available in context
- Micro-sessions are pre-generated and saved in `sc_profiles.saved_micro_sessions` — very fast to retrieve
- Grade detection: default to grade 1 (mild) unless user explicitly says "severe" or "can't walk"
- Phase detection: default to phase 1 (Acute) for new/recent pain; if user says "been going on for weeks" use phase 2-3
