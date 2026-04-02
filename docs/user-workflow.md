# User Workflow — Trigger-by-Trigger Reference
**Service**: hos-messaging-service
**Date**: 2026-04-02

This document describes every trigger, what data is fetched, and exactly what gets sent or written.

---

## Trigger Types

```
Scheduled (system-initiated)
├── Morning Brief        at wake_time          (onboarding_data.wake_time)
├── Task Reminders       at each scheduled_time (daily_plan.tasks[].scheduled_time)
└── Evening Check-in     30 min before sleep_time

User-Initiated (reply or unprompted)
├── Reply to reminder    "Done" / "Skip" / "Swap" / "Why" / number
├── Meal log             "had oatmeal and eggs"
├── Cart check           "almond butter, eggs, white bread"
└── Open question        anything else → Claude Q&A
```

---

## Data Sources

The messaging service fetches from personalization API on every trigger. It stores nothing about the user's health itself.

### Calls made to personalization API

```
GET /api/v1/users/{user_id}/profile
    Returns: UserProfile
    Used for: wake_time, sleep_time, timezone, goals, blockers,
              meeting_load, meal_schedule, recurring_blocks

GET /api/v1/personalization/daily-plan/{user_id}/{date}
    Returns: DailyPlan
    Used for: protocol_name, energy_zone, tasks[], insights.todays_brief,
              calendar_context, reasoning

GET /api/v1/health/metrics?user_id={user_id}&days=1
    Returns: DailyMetrics
    Used for: recovery_score, hrv_rmssd, hrv_vs_baseline_pct,
              rhr, sleep_duration_hours, daily_strain, recovery_trend

GET /api/v1/checkins/{user_id}/{date}
    Returns: DailyCheckin
    Used for: tasks_completed, tasks_total, energy_rating (evening check-in)

PATCH /api/v1/checkins/{user_id}/{date}
    Used when: user replies "Done", "Skip", or evening rating
```

### Own Supabase tables (session state only)

```
imessage_sessions.last_context    → what the last message was about
imessage_sessions.history         → last 5 exchanges for Claude context
imessage_activations.active       → whether to send at all
```

---

## Trigger 1 — Morning Brief

**When**: Cron fires at `user_profile.onboarding_data.wake_time` in user's timezone

**Fetches**: UserProfile + DailyPlan + DailyMetrics

**Sends**:
```
Good morning.
Recovery 61% · HRV 52ms · Sleep 6.8h

Recovery Focus · 5 tasks · 45 min
[Open today's plan →]  holisticos://plan/today

Reply "What's first?" to start.
```

**Writes to session**:
```json
last_context: { "type": "morning_brief", "date": "2026-04-02" }
```

**Notes**:
- Numbers come from DailyMetrics (recovery_score, hrv_rmssd, sleep_duration_hours)
- Protocol name from DailyPlan.protocol_name
- Task count and total duration calculated from DailyPlan.tasks[]
- No LLM used

---

## Trigger 2 — Task Reminder

**When**: Cron fires at each `ScheduledTask.scheduled_time` in DailyPlan

**Fetches**: DailyPlan (cached from morning brief if within same session, else re-fetched)

**Sends**:
```
7:30am · Breathwork · 10 min
[Open session →]  holisticos://session/{task_id}

Reply: Done · Skip · Swap · Why
```

- Full guided session content is in the app, not in the message
- Deep link opens the session screen directly

**Writes to session**:
```json
last_context: {
  "type": "task_reminder",
  "task_id": "breathwork_10",
  "task_name": "Breathwork",
  "scheduled_time": "07:30",
  "duration_minutes": 10,
  "sent_at": "2026-04-02T07:30:00"
}
```

**Notes**:
- Only sends if `imessage_activations.active = true`
- `last_reminder_sent_at` prevents duplicate sends within 10 min window
- No LLM used

---

## Trigger 3 — User Replies "Done"

**When**: Regex matches `^(done|finished|completed|✓|👍)$`

**Reads**: `imessage_sessions.last_context` → gets `task_id` + `task_name`

**Writes**: PATCH to `/api/v1/checkins/{user_id}/{date}` — marks task complete

**Sends**:
```
Breathwork done ✓  2/5 today.

Next: Protein breakfast · before 9am
[Log meal →]  holisticos://log/meal
```

- "Next task" is the next unfinished task in DailyPlan.tasks[] by scheduled_time
- No LLM used

---

## Trigger 4 — User Replies "Skip"

**When**: Regex matches `^(skip|not today|pass|nope)$`

**Reads**: `last_context.task_id`

**Writes**: PATCH to checkin → marks task skipped

**Sends**:
```
Skipped. Next: Protein breakfast · before 9am
```

No LLM used.

---

## Trigger 5 — User Replies "Swap"

**When**: Regex matches `^(swap|alternative|different|another)$`

**Reads**: `last_context.task_id` → looks up `ScheduledTask.alternatives[]` from DailyPlan (pre-computed by personalization API)

**Sends**:
```
Alternatives for Breathwork:

1. Box breathing · 8 min
2. Cold shower · 3 min
3. Walking meditation · 15 min

Reply 1, 2, or 3.
```

**Writes to session**:
```json
last_context: { ...previous, "pending_swap": true, "alternatives": [...] }
```

User replies "2" → `task_swap_confirm_handler` → writes swap to checkin → confirms.

No LLM used. Alternatives come from `ScheduledTask.alternatives[]`.

---

## Trigger 6 — User Replies "Why"

**When**: Regex matches `^(why|reason|explain)`

**Reads**: `last_context.task_id` → fetches `ScheduledTask.reasoning` and `ScheduledTask.health_reason` from DailyPlan

**Sends**:
```
Your HRV is 12% below baseline. Breathwork
resets your nervous system before your
meeting-heavy morning.

[Learn more →]  holisticos://session/{task_id}/why
```

- First sentence is `ScheduledTask.health_reason` (already in plan)
- Second sentence is trimmed from `ScheduledTask.reasoning`
- Deep link opens the full rationale screen in the app
- No LLM used — reasoning already exists in the plan

---

## Trigger 7 — User Sends Meal Log

**When**: Regex matches `(had|ate|just had|eating|breakfast|lunch|dinner|snack)`

**Uses**: Claude Haiku to parse free text → structured entry

**Input to Haiku**:
```
Parse this meal into structured data:
"had oatmeal with banana and black coffee"

Return: { items: [...], estimated_calories: int, protein_g: int }
```

**Writes**: INSERT to `meal_logs` table in Supabase

**Sends**:
```
Logged ✓ — oatmeal, banana, coffee · ~380 cal · 6g protein

You're low on protein for the morning window.
[View nutrition →]  holisticos://log/meal
```

- Protein feedback based on user's daily protein target from onboarding_data
- Deep link opens meal log in app for editing/detail

---

## Trigger 8 — User Sends Cart Items

**When**: Haiku classifies as `CART_CHECK` (list of items, no meal verb)

**Fetches**: UserProfile (goals, blockers) + DailyPlan (protocol_name, energy_zone)

**Uses**: Claude Sonnet with user context to evaluate each item

**Context sent to Sonnet**:
```python
{
    "protocol": "Recovery Focus",
    "energy_zone": "yellow",
    "primary_goals": ["focus", "energy"],
    "blockers": ["eat_late"],
    "items": ["almond butter", "flavored oikos", "white bread", "eggs"]
}
```

**Writes**: Approved items → `shopping_lists` table in Supabase

**Sends**:
```
Checking against Recovery Focus + your goals:

✓ Almond butter
✓ Eggs
⚠ Flavored Oikos — swap for plain
✗ White bread — skip today

Saved 2 approved items.
[View list →]  holisticos://shopping/saved
```

---

## Trigger 9 — Open Question / Q&A

**When**: Haiku classifies as `QUESTION`

**Fetches**: UserProfile + DailyPlan + DailyMetrics + DailyCheckin

**Builds context snapshot for Sonnet**:
```python
{
    "protocol": plan.protocol_name,
    "energy_zone": plan.energy_zone,
    "recovery_score": metrics.recovery_score,
    "hrv_vs_baseline": "-12%",
    "sleep_hours": metrics.sleep_duration_hours,
    "primary_goals": profile.onboarding_data.primary_goals,
    "tasks_today": [t.name for t in plan.tasks],
    "tasks_completed": checkin.tasks_completed,
    "todays_brief": plan.insights["todays_brief"],
    "conversation_history": session.history   # last 5 turns
}
```

**Response rule**: Sonnet answers in 2–3 sentences max. If the question needs depth → append a deep link.

**Example**:
```
User: "Why is my HRV still low even though I feel good?"

Bot: "HRV lags subjective feel by 48-72h. You trained hard
     Tuesday — your body is still catching up even if you
     feel recovered.

     [Learn about HRV →]  holisticos://insights/hrv"
```

**Writes to session**: Appends exchange to `imessage_sessions.history`

---

## Trigger 10 — Send to Coach? Prompt

**When**: User sends image OR open text message AND expert is associated in `expert_relay_sessions`

Triggered BEFORE routing to Q&A or other handlers.

**Sends**:
```
Send this to Coach Sarah?

Reply: Yes · No
```

**Writes to session**:
```json
pending_relay: true,
pending_message: "<original message>"
```

- If user replies "Yes" → `relay_confirm_handler` → SendBlue to expert
- If user replies "No" → `relay_deny_handler` → routes original message to Q&A handler
- If no reply after 30 min → auto-clear, route to Q&A handler

---

## Trigger 11 — Evening Check-in

**When**: Cron fires 30 min before `onboarding_data.sleep_time`

**Fetches**: DailyCheckin (tasks_completed, tasks_total)

**Sends**:
```
End of day · 4/5 tasks complete.

How was your energy today? (1–10)
```

**Writes to session**:
```json
last_context: { "type": "evening_checkin", "pending_checkin": true }
```

User replies a number (1–10) → `checkin_rating_handler` → PATCH checkin with `energy_rating`

Follow-up:
```
Got it. Anything worth noting — wins or challenges?
(Or reply "Skip" to finish)
```

User reply → writes to `checkin.notes` → done.

---

## What the Service Does NOT Do

- Does not store health metrics — always fetches from personalization API
- Does not send tutorial steps, exercise instructions, or guided content in messages
- Does not attempt to be the full experience — it pulls users into the app via deep links
- Does not replace OneSignal — push stays for Android users and silent background events
