# iMessage Messaging Service — Design Spec
**Date**: 2026-04-02
**Status**: Approved for implementation

---

## Problem

Users need a persistent, conversational engagement layer outside the app. Push notifications (OneSignal) are one-way and dismissed. iMessage lands in the same inbox as personal contacts, supports replies, and keeps a permanent thread. The goal is one chat box per user (AMB) that handles reminders, task logging, Q&A, meal logging, and cart checking — all writing back to Supabase as the source of truth.

Messages are intentionally minimal. Full session content, tutorials, and detailed guidance live in the app. Messages carry just enough context and a deep link to pull the user in.

---

## Scope

**In scope:**
- New `hos-messaging-service` FastAPI microservice
- Twilio Conversations API (SMS sandbox now, AMB channel when approved)
- SendBlue expert relay
- Reminder scheduler (reads from `daily_plans`)
- Intent router (regex → Haiku → Sonnet)
- Session state in Supabase
- Deep links into Flutter app (`holisticos://`)
- Expert relay: user → expert (SendBlue) → user (Twilio)

**Out of scope (future phases):**
- Apple Pay / shopping flows
- Full onboarding via iMessage (separate spec)
- Android / cross-platform messaging
- Expert CMS dashboard

---

## Architecture

```
User's Messages app (SMS now → AMB when approved)
        ↕
Twilio Conversations API (CSP layer)
        ↕
hos-messaging-service (FastAPI, new service)
        ├── Intent Router
        │       ├── Regex handler (done/skip/swap/meal keywords)
        │       ├── Haiku classifier (ambiguous messages)
        │       └── Sonnet handlers (Q&A, cart check)
        ├── Reminder Scheduler (cron)
        ├── Expert Relay (SendBlue API)
        └── Supabase (session state, task updates, meal logs)
                ↕
        hos-personalization-api (health context, daily plans)
```

### Message Flow — Inbound (User → System)

```
1. User sends text or image via SMS/AMB
2. Twilio webhook POST → /webhooks/twilio/inbound
3. Load session context from imessage_sessions
4. Intent router:
   a. Regex match → structured handler (instant, free)
   b. Image or open text + expert exists → "Send to coach?" prompt
   c. No match → Haiku classify → route to handler
5. Handler executes → writes to Supabase
6. Response sent back via Twilio
```

### Message Flow — Expert Relay

```
1. User taps "Yes" on "Send to coach?" prompt
2. Backend fetches user context from personalization API
3. SendBlue API sends to expert's thread with context prepended
4. Expert replies in their native Messages app
5. SendBlue webhook POST → /webhooks/sendblue/inbound
6. Look up expert_relay_sessions → get user's Twilio conversation ID
7. Forward to user: "Coach [Name]: [reply]"
```

### Reminder Scheduler

```
Cron: every 5 minutes
→ SELECT tasks from daily_plans
  WHERE scheduled_time BETWEEN now() AND now() + 5min
  AND user_id IN (SELECT user_id FROM imessage_activations WHERE active = true)
→ For each task: send reminder via Twilio with deep link
→ Update last_reminder_sent_at to prevent duplicates
```

---

## Database Schema (Supabase)

### `imessage_activations`
Stores the Twilio conversation identity per user. Created at onboarding or when user taps "Enable SMS/iMessage updates" in the app.

```sql
CREATE TABLE imessage_activations (
    user_id              TEXT PRIMARY KEY REFERENCES user_profiles(user_id),
    twilio_identity      TEXT NOT NULL UNIQUE,
    phone_number         TEXT,
    amb_opaque_id        TEXT,
    active               BOOLEAN DEFAULT true,
    last_reminder_sent_at TIMESTAMPTZ,
    activated_at         TIMESTAMPTZ DEFAULT now(),
    updated_at           TIMESTAMPTZ DEFAULT now()
);
```

### `imessage_sessions`
Conversation state. Enables contextual replies ("Done" knows what task it refers to).

```sql
CREATE TABLE imessage_sessions (
    user_id         TEXT PRIMARY KEY REFERENCES user_profiles(user_id),
    last_context    JSONB,      -- {type, task_id, task_name, sent_at}
    history         JSONB,      -- last 5 exchanges [{role, content}]
    pending_relay   BOOLEAN DEFAULT false,
    pending_message TEXT,
    updated_at      TIMESTAMPTZ DEFAULT now()
);
```

### `expert_relay_sessions`
Maps user Twilio thread ↔ expert SendBlue thread.

```sql
CREATE TABLE expert_relay_sessions (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id             TEXT REFERENCES user_profiles(user_id),
    expert_id           TEXT,
    twilio_identity     TEXT,
    sendblue_number     TEXT,
    sendblue_thread_id  TEXT,
    active              BOOLEAN DEFAULT true,
    created_at          TIMESTAMPTZ DEFAULT now()
);
```

---

## Message Format — Deep Links Only

Messages are intentionally terse. No tutorial steps, no full instructions, no detailed guidance. Every task that has followable content gets a deep link. The app delivers the experience.

### Morning Brief
```
Good morning.
Recovery 61% · HRV 52ms · Sleep 6.8h

Recovery Focus · 5 tasks · 45 min
[Open today's plan →]  holisticos://plan/today

Reply "What's first?" to start.
```

### Task Reminder
```
7:30am · Breathwork · 10 min
[Open session →]  holisticos://session/{task_id}

Reply: Done · Skip · Swap · Why
```

Deep link opens the full guided session inside the app. No content in the message.

### "Why" Reply
```
Your HRV is 12% below baseline. Breathwork
resets your nervous system before your
meeting-heavy morning.

[Learn more →]  holisticos://session/{task_id}/why
```

One sentence of context, deep link for depth.

### Swap Options
```
Alternatives for Breathwork:

1. Box breathing · 8 min
2. Cold shower · 3 min
3. Walking meditation · 15 min

Reply 1, 2, or 3.
```

No descriptions. If user wants details → they tap into app.

### Task Complete Acknowledgement
```
Breathwork done ✓  2/5 today.

Next: Protein breakfast · before 9am
[Log meal →]  holisticos://log/meal
```

### Evening Check-in
```
End of day · 4/5 tasks complete.

How was your energy today? (1–10)
```

### Cart Check Result
```
Checking against Recovery Focus + protein goal:

✓ Almond butter
✓ Eggs
⚠ Flavored Oikos — swap for plain
✗ White bread — skip today

Saved 3 items.
[View list →]  holisticos://shopping/saved
```

---

## Deep Link Registry

All links registered as Universal Links in `hos_mvp_2`:

| Link | Opens |
|------|-------|
| `holisticos://plan/today` | Today's daily plan |
| `holisticos://session/{task_id}` | Guided session screen |
| `holisticos://session/{task_id}/why` | Task rationale detail screen |
| `holisticos://log/meal` | Meal logging screen |
| `holisticos://shopping/saved` | Saved cart items |
| `holisticos://activate/messaging` | "Enable SMS reminders" flow |
| `holisticos://checkin/today` | Daily check-in screen |

---

## Intent Router

### Layer 1 — Regex (<10ms, free)

| Pattern | Handler |
|---------|---------|
| `^(done|finished|completed|✓|👍)$` | `task_complete_handler` |
| `^(skip|not today|pass|nope)$` | `task_skip_handler` |
| `^(swap|alternative|different|another)$` | `task_swap_handler` |
| `^(why|reason|explain)` | `task_why_handler` |
| `^[123]$` + `pending_swap=true` | `task_swap_confirm_handler` |
| `^(yes|yeah|yep|sure|ok)$` + `pending_relay=true` | `relay_confirm_handler` |
| `^(no|nope|nah)$` + `pending_relay=true` | `relay_deny_handler` |
| `(had|ate|just had|eating|breakfast|lunch|dinner|snack)` | `meal_log_handler` |
| `^\d+$` + `pending_checkin=true` | `checkin_rating_handler` |

### Layer 2 — Haiku Classification (~200ms)

Returns: `TASK_ACTION` · `QUESTION` · `CART_CHECK` · `CHITCHAT`

### Layer 3 — Sonnet Handlers

- **Q&A**: health context from personalization API + conversation history → Sonnet → short answer + deep link for depth
- **Cart check**: user protocol + goals → Sonnet per-item alignment → save approved → deep link to list
- **Meal log**: Haiku parse → structured entry → Supabase write

---

## Error Handling

| Scenario | Behavior |
|----------|----------|
| Twilio delivery failure | Log error, set `active=false`, trigger OneSignal push |
| SendBlue delivery failure | Log error, notify expert via app push instead |
| Personalization API timeout | Use cached context from `imessage_sessions.last_context` |
| User sends image (SMS phase) | "Image received. [Open app →] holisticos://plan/today" |
| Duplicate reminder (cron overlap) | `last_reminder_sent_at` prevents re-send within 10 min window |
| `pending_relay=true` no response after 30 min | Auto-clear, route to AI Q&A handler |

---

## Environment Variables

```bash
# Twilio
TWILIO_ACCOUNT_SID=ACxxxxxxxx
TWILIO_AUTH_TOKEN=xxxxxxxx
TWILIO_CONVERSATIONS_SERVICE_SID=ISxxxxxxxx
TWILIO_MESSAGING_SERVICE_SID=MGxxxxxxxx

# SendBlue (expert relay)
SENDBLUE_API_KEY=xxxxxxxx
SENDBLUE_API_SECRET=xxxxxxxx

# Internal
PERSONALIZATION_API_URL=http://localhost:8002
SUPABASE_URL=https://xxx.supabase.co
SUPABASE_KEY=eyJ...
ANTHROPIC_API_KEY=sk-ant-...

# Feature flags
EXPERT_RELAY_ENABLED=true
IMAGE_RELAY_ENABLED=false   # SMS phase — enable when AMB approved
```

---

## Migration Path: SMS → AMB

When Apple approves AMB registration:
1. Add AMB channel to Twilio Conversations (one config step in Twilio dashboard)
2. Set `TWILIO_CHANNEL=amb` env var
3. Populate `amb_opaque_id` in `imessage_activations` for existing users
4. `IMAGE_RELAY_ENABLED=true`
5. Text reply commands ("Done · Skip") become tapable buttons in AMB

No backend rewrite. Twilio Conversations abstracts the channel.

---

## Service Structure

```
hos-messaging-service/
├── app/
│   ├── main.py
│   ├── api/
│   │   ├── twilio_webhook.py
│   │   └── sendblue_webhook.py
│   ├── services/
│   │   ├── intent_router.py
│   │   ├── reminder_scheduler.py
│   │   ├── expert_relay_service.py
│   │   ├── twilio_client.py
│   │   ├── sendblue_client.py
│   │   └── context_service.py
│   ├── handlers/
│   │   ├── task_handler.py
│   │   ├── meal_handler.py
│   │   ├── cart_handler.py
│   │   └── qa_handler.py
│   └── core/
│       ├── database.py
│       └── config.py
├── docs/
│   ├── design-spec.md        ← this file
│   └── user-workflow.md      ← trigger-by-trigger walkthrough
├── requirements.txt
├── render.yaml
└── CLAUDE.md
```

---

## Out of Scope (Future Specs)

- Full iMessage onboarding (form sheets, list pickers) — needs AMB approval
- Apple Pay
- Group / family plans
- Android / RCS fallback
- Expert web dashboard
