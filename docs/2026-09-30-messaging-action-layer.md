# Messaging Action Layer — implementation plan

**Date:** 2026-09-30
**Status:** phases 1–3 shipped and verified in production on 2026-09-30. See section 0.
**Owner service:** `hos-messaging-service`
**Spans:** `hos-messaging-service`, `hos-personalization-api`, `entropy/website`, `hos-deep-link`, `hos-notification-system`, `hos-energy-app`

---

## 0. What shipped — 2026-09-30

The outbound loop works end to end in production. Verified with a real iMessage
to a real phone: **42 seconds from send to a logged class.**

### Proven in production

| Step | Evidence |
|---|---|
| Mint | `POST /api/v1/actions/mint` with the service key |
| Resolve | returns action + params, **no member identity** |
| Auth | `401` with no session, `401` with a junk bearer |
| Universal Link | `/a/*` in AASA; `app.entropylifestyle.com/a/<token>` → web page |
| Perform | `fn_log_class` ran as the member; **new `club_class_logs` row** |
| Token spent | `used_at` set at the same instant |
| Sendblue send | `202 QUEUED`, delivered as **blue iMessage** |
| Idempotency | a token for an already-logged class wrote nothing |

### Shipped

- `action_tokens` + `messaging_consent` + `link_phone` migrations (applied)
- `action_routes.py` — mint / resolve / perform / pair
- `sendblue_client.py` + `sendblue_webhook.py` (behind `SENDBLUE_ENABLED`)
- `/a` web landing; `/a/*` routing on the deep-link site
- Connect sheet + Messages icon: marketing nav, both hamburgers, club top bar

### Known gaps — pick up here

1. **The app does not handle `/a/` links.** `deep_link_service.dart` knows
   `invite`, `post`, `profile`, `club/join`, `challenge` — there is no `action`
   case. With the app installed and `/a/*` in the AASA, iOS hands the link to
   the app, which falls through to a default screen. Web users get the full
   experience; **app users get dropped**. This is the largest remaining gap and
   affects the majority path.

2. ~~**The Sendblue webhook is not registered.**~~ **Fixed 2026-10-01 — and the
   diagnosis above was wrong.** A webhook *was* registered the whole time. It
   pointed at a dead ngrok tunnel from an early dev session:

       https://701b-....ngrok-free.app/webhook/incoming

   So inbound was never failing to arrive because of a missing registration; it
   was arriving at a tunnel that had not existed for days. The dashboard 400 was
   real but it was blocking the *edit*, not the registration — which is why
   re-login and hard refresh changed nothing, and why chasing it got us nowhere.

   Sendblue support pointed at the API instead of the dashboard:

       PUT https://api.sendblue.co/api/account/webhooks
       {"webhooks": {"receive": ["<url>"], "globalSecret": "<secret>"}}

   `PUT` **replaces the entire configuration**, so `globalSecret` has to be
   restated in the same call. Leaving it out would have dropped the secret, and
   `_verify` fails closed without one — every inbound call would then have been
   refused, which looks identical to the bug we had just finished fixing.

   Now registered to the production service and verified end to end:

   | Check | Result |
   |---|---|
   | `GET /webhooks/sendblue/inbound` | `200 {"status":"ok"}` — the probe route their validator needs |
   | `POST` with the account's `globalSecret` | `ignored_outbound` (an echo of our own send) |
   | `POST` with a wrong secret | `unauthorized` |
   | `GET /api/account/webhooks` after the PUT | the Cloud Run URL, secret intact |

   The previous configuration is saved at `/tmp/sendblue_webhooks_before.json`
   if the replacement ever needs backing out.

   Inbound has still never carried a **real member message** — the checks above
   are synthetic. The first genuine reply is the thing left to watch.

2b. **Outbound now needs `from_number`.** The account is on the `free_api`
   plan, which carries no default sender: `POST /api/send-message` returns
   `400 missing required parameter: "from_number"` unless `+15555550142` is
   named on every send. It did not need this on 2026-09-30, so any caller
   written against that run will start failing without having changed.

3. **One number was paired by hand** to test outbound while the webhook is
   blocked (`messaging_consent_source = 'manual_pilot'`, deliberately not
   labelled as an inbound text). The pairing UI mints codes correctly; the
   inbound half has never run.

4. **`SERVICE_API_KEY` is `hos_sub_api`** — a guessable string that is the only
   thing between the public internet and minting a token for *any* user id.
   Rotate before this carries real traffic.

5. **Credentials in plain env vars.** The Sendblue key, secret and webhook
   secret were pasted in a working session and are set with `--update-env-vars`.
   Rotate and move to Secret Manager.

6. **Push delivery is still broken** (section 2, "Known-broken"). 7 delivered
   out of 5,452 attempts. Unrelated to this layer but it is the other half of
   how members get nudged.

---

## 1. Decisions taken

These were settled before this plan was written. They are recorded here so the
reasoning is not re-litigated later.

| Decision | Choice |
|---|---|
| Existing AMB channels | **Keep both.** Sinch stays the active Apple Messages for Business channel; Sunshine stays in the tree for reference. Neither is removed. |
| New channel | **Add a Sendblue client** to exercise the workflows being built. Sendblue can open a thread; AMB cannot. |
| Conversation start | **User-initiated.** Entry points in the app and on the website let a user open the thread themselves. No cold outbound. |
| First entry point | **Challenges and engagement.** Health logging lands incrementally behind it. |
| Assistant | **Deterministic first, Gemini second.** Extend the existing regex→LLM ladder rather than replacing it with an agent. |

### Why Sendblue is being added rather than swapped in

Apple Messages for Business is inbound-initiated by design: the user opens the
thread, and the business answers. That is why `get_or_create_conversation()`
needs a `conversation_sid` before the scheduler can send anything, and it shows
in production — **4 `imessage_activations` against 264 club members and 655 chat
sessions.** The channel works. Almost nobody has opened the door.

Every use case in the Messaging Action Layer spec is proactive. That is
structurally the opposite shape. Sendblue sends iMessage from a number we
control, to anyone who has given us their number and consented, with SMS
fallback.

The trade is real and should stay visible: Sendblue is unofficial relative to
Apple's terms, and carries account-suspension, rate-limit and deliverability
risk that AMB does not. It is being added as a **test channel for workflows we
are building**, behind a flag, not as a declared replacement.

---

## 2. Current state — corrected inventory

An earlier pass of this review under-scoped the repo and reported several things
as missing that already exist. This is the corrected picture.

### Already built

| Capability | Where | Notes |
|---|---|---|
| **Universal Links domain** | `hos-deep-link` → `app.entropylifestyle.com` | AASA + `assetlinks.json` served, verified, deployed on Render |
| **App-installed / not-installed branch** | `hos-deep-link/index.html` | Installed opens the app screen; not installed shows a branded landing page with store buttons. This is spec §24's hardest half, already solved. |
| **Short-path convention** | `render.yaml` + AASA | `/r/CODE`, `/c/CODE`, `/ch/CODE`, `/invite/`, `/post/`, `/profile/`, `/u/`, `/protocol/`, `/club/join/`, `/challenge/join/` |
| **Active AMB channel** | `app/services/sinch_client.py` | `us.conversation.api.sinch.com`. `main.py:53` — *"kept for reference; Sinch is the active AMB channel"* |
| **Second AMB client** | `app/services/sunshine_client.py` | Zendesk Sunshine. Drop-in signatures with Sinch. |
| **Intent routing** | `app/services/intent_router.py` | Regex first, Gemini fallback. `task_complete`, `task_skip`, `task_swap`, `task_why`, `checkin_rating`, `rehab_lookup`, `cart_check`, `deactivate`, `question`, `chitchat` |
| **Dispatch** | `app/services/message_dispatch.py` | `classify_regex()` → handler; unmatched falls to `classify_with_llm()` |
| **User context** | `app/services/context_service.py` | `UserContext`: timezone, wake/sleep, goals, blockers, training level, capacity, supplement stacks, active plans, day templates, weekly schedule, protocol, `energy_zone`, tasks, `health_patterns`, `health_red_flags`, `health_urgency` |
| **Meal pipeline** | `app/api/meal_routes.py` | `/api/meal/analyze` (Gemini → macros), `/api/meal/confirm` → personalization API, barcode via Open Food Facts, FatSecret search |
| **Proactive scheduler** | `app/services/reminder_scheduler.py` | APScheduler 5-min tick, timezone-aware, morning brief / task reminder / evening check-in builders |
| **Club web micro-experiences** | `entropy/website` `/c/[slug]` | Email-OTP auth → `hos-personalization-api` with Supabase JWT. Check in, log/unlog class, RSVP, join/leave challenge, standings, leaderboard, members, schedule, my clubs. Metadata: *"No app download required."* |
| **Community finding** | `/find` + `community_find_routes.py` | `GET /find`, `POST /waitlist`, `POST /session-by-email` |
| **Receptivity scoring** | `hos-notification-system/app/services/receptivity_scorer.py` | `0.5×time + 0.3×session + 0.2×health`, unknown signals dropped and weights renormalised, `SEND_THRESHOLD = 0.50` |
| **Quiet hours** | `hos-notification-system/app/services/supabase_client.py` | `is_quiet_hours()`, `get_quiet_hours_end_utc()` |

### Not built

| Gap | Impact |
|---|---|
| **Action tokens** | No token carries an intent + payload + expiry. This is the keystone. |
| **`/a/CODE` resolver** | Domain and verification exist; the action route does not. |
| **Web pages for meal / water / workout** | `/c/[slug]` covers club actions only. |
| **Reply intents for logging** | No `log_water`, `log_meal`, `confirm_attendance`, `show_leaderboard`. |
| **Conversation entry points** | No way for a user to start the thread from app or website. |
| **Consent + phone capture** | `user_profiles.phone_number` is unused. No consent timestamp anywhere. |
| **Sendblue client** | `expert_relay_service.py` is a 3-line stub returning `"Sent to expert."` |
| **Daily cap / fatigue rules** | Quiet hours only. No per-day cap, no per-category backoff. |
| **Messaging preference center** | `notification_preferences` (124 rows) has push categories, not messaging ones. |

### Known-broken, fix before building on top

Push delivery is failing across the board. Last 7 days: **5,452 attempts to 123
users, 7 delivered, 5 opened.** Current state by most recent attempt — 62 users
registered with no subscribed device, 25 unknown to OneSignal (`invalid_aliases`),
16 with a working subscription.

`onesignal_client.py` targets correctly (`include_aliases: {external_id: [...]}`,
`target_channel: "push"`), and at least one user with a confirmed-live
subscription (`enabled: true`, `notification_types: 31`) still resolves to
`no_recipients`. Unexplained. There is a `push_health.py` suggesting this is
already being chased.

**This matters here because the action layer's entire value is delivery.** A
nudge that does not arrive is worth nothing regardless of how good the link is.

---

## 3. Architecture

```
                        ENTROPY INTELLIGENCE
                                 │
         ┌───────────────────────┼───────────────────────┐
         │                       │                       │
        APP                     WEB                  MESSAGES
   hos-energy-app        entropy/website        hos-messaging-service
         │                       │                       │
   deep experience         quick action           proactive action
   entropy://              /c/<slug>              Sinch · Sendblue
                           /a/<token>
         │                       │                       │
         └───────────────────────┼───────────────────────┘
                                 │
                    hos-personalization-api
                                 │
                          Supabase (flowly)
```

**The link is the product.** A message is only as useful as the single tap it
carries. Everything below serves that.

---

## 4. Action tokens

### Why a token rather than a query string

A raw `?action=log_water&oz=12&user=<uuid>` is forgeable, un-expirable, and
leaks a user id into anything that logs URLs. A token is opaque, single-use,
expiring, and revocable.

### Precedent

`intake_tokens` already does this shape: `token uuid, user_id, email, used_at,
expires_at`. Follow it.

### Schema

```sql
create table public.action_tokens (
  token        text primary key,              -- short, URL-safe, ~10 chars
  user_id      uuid not null references auth.users(id),
  action       text not null,                 -- log_water | log_meal | log_workout
                                              -- | confirm_class | join_challenge
                                              -- | view_leaderboard | view_challenge
  params       jsonb not null default '{}',   -- {oz:12} | {event_id} | {challenge_id}
  source       text not null,                 -- message | push | qr
  channel      text,                          -- sinch | sendblue | onesignal
  message_id   text,                          -- closes the reminder lifecycle
  expires_at   timestamptz not null,
  used_at      timestamptz,
  created_at   timestamptz not null default now()
);

create index on public.action_tokens (user_id, action, created_at desc);
create index on public.action_tokens (expires_at) where used_at is null;
```

`params` stays jsonb so a new action does not need a migration.

### Auth model — the important decision

Web actions in `community_routes.py` all use `Depends(_bearer)` with a Supabase
JWT. A token arriving from iMessage carries no session.

**Rejected:** the token alone authenticates. A forwarded screenshot would become
a write capability on someone else's account.

**Chosen:** *the token identifies the action; a session authorises it.*

```
/a/<token>
   ├─ resolve token server-side → {user_id, action, params}
   ├─ expired or used?           → friendly "this link has expired" + re-issue path
   ├─ browser has a session?
   │     ├─ yes, and session user == token user → perform action
   │     ├─ yes, different user                 → refuse, offer sign-out
   │     └─ no  → email-OTP flow (already built), then perform action
   └─ mark used_at
```

Most users will already have a session — `/c/<slug>` persists `entropy.email`
in `localStorage` and signs returning members in on the address alone. The OTP
fallback is the existing `auth-flow.tsx`, not new work.

This matches spec §24 exactly and keeps a leaked link inert.

### Routing

Add `/a/*` to:
1. `hos-deep-link/.well-known/apple-app-site-association` → `paths`
2. `hos-deep-link/index.html` switch → `entropy://action?token=…`
3. `hos-energy-app/android/.../AndroidManifest.xml` intent filters
4. `hos-energy-app/lib/core/services/deep_link_service.dart` parse
5. `entropy/website` `src/app/a/[token]/page.tsx` — the web fallback

App installed → native screen. Not installed → web micro-experience. Both write
to the same API.

---

## 5. Channel abstraction

The seam already exists. `reminder_scheduler.py:408`:

```python
sunshine = get_sinch_client() if settings.SINCH_APP_ID else None
```

Sinch was built as a drop-in against Sunshine's signatures. Sendblue slots into
the same shape.

### `app/services/sendblue_client.py`

Implement the same surface:

```python
get_or_create_conversation(external_id, display_name) -> str   # returns phone E.164
send_message(conversation_id, text) -> bool
send_rich(conversation_id, content) -> bool                    # degrades to text + link
```

Sendblue has no conversation object — the phone number *is* the thread. So
`get_or_create_conversation` returns the user's verified E.164 and the
`imessage_activations` row records `channel='sendblue'` with `phone_number` set,
leaving `conversation_sid` null.

`send_rich` matters: Sinch/AMB supports structured rich messages; Sendblue does
not. Degrade to text plus an `/a/<token>` link. **Every rich payload must have a
text+link fallback** or the two channels diverge in capability and the content
builders fork.

### Routing

```
proactive nudge   → Sendblue  (can initiate; the whole point)
user-initiated    → Sinch AMB (official, branded, already built)
```

Behind `MESSAGING_CHANNEL_DEFAULT` and a per-user override column so the two can
be A/B'd on real users rather than argued in the abstract.

---

## 6. Consent and entry points

**Nothing sends before this exists.** Sendblue means outbound to phone numbers.

### Schema

```sql
alter table public.user_profiles
  add column if not exists messaging_consent_at    timestamptz,
  add column if not exists messaging_consent_source text,   -- app | website | club_page
  add column if not exists messaging_opted_out_at   timestamptz;
```

`user_profiles.phone_number` already exists and is unused — it becomes the
delivery address, verified by OTP before first send.

`IntentRouter.DEACTIVATE` already fires on "stop" — wire it to set
`messaging_opted_out_at` and stop all sends, not just unsubscribe from a session.

### Entry points to build

| Where | Surface | Behaviour |
|---|---|---|
| **App** | Challenge detail, club detail, wallet | "Get nudges in Messages" → phone + OTP → consent → opens thread with a greeting |
| **Website `/c/<slug>`** | After check-in or challenge join | Same, in the existing sheet pattern |
| **Website `/find`** | After community selection | "Not near one of these? Message us and we'll help you find one." |
| **First-run** | Post-onboarding | Opt-in card, not a forced step |

### First message (spec §23)

```
Entropy

You're connected ✓

I can send you reminders for classes, challenges and logging.
You choose what I message about.

Manage preferences →
```

The link is an `/a/<token>` to the preference center.

### Install and explanation links

Every message that references an app-only feature carries an install link —
`app.entropylifestyle.com` already serves the store-button landing page, so this
is a URL, not a build.

"Explain when needed" maps to the existing `QUESTION` intent → `qa_handler` with
`UserContext`. It already works; it needs the entry points above to be reachable.

---

## 7. The assistant — deterministic first, Gemini second

The ladder in `message_dispatch.py` is already the right shape and should not be
replaced with an agent loop.

```
inbound text
   ↓
classify_regex(text, session)        ← cheap, predictable, testable
   ↓ matched?
   ├─ yes → handler → reply
   └─ no  → classify_with_llm(text)  ← Gemini, bounded to the intent enum
              ↓ matched?
              ├─ yes → handler → reply
              └─ no  → qa_handler(text, UserContext)  ← free-form, health-aware
```

### New intents

Add to `Intent` and `classify_regex`:

| Intent | Regex triggers |
|---|---|
| `LOG_WATER` | bare number + optional unit; `oz`, `ml`, `glass`, `water` |
| `LOG_MEAL` | `ate`, `had`, `lunch`, `dinner`, `breakfast`, `snack` |
| `LOG_WORKOUT` | `trained`, `worked out`, `finished`, `session done` |
| `CONFIRM_ATTENDANCE` | `going`, `i'm in`, `yes`, `coming` |
| `DECLINE_ATTENDANCE` | `can't`, `not going`, `skip tonight` |
| `SHOW_LEADERBOARD` | `rank`, `leaderboard`, `standings`, `where am i` |
| `SHOW_CHALLENGE` | `challenge`, `progress`, `how many left` |
| `JOIN_CHALLENGE` | `join`, `sign me up` |
| `REMIND_LATER` | `later`, `remind me`, `not now` |

### Conversation context (spec §19)

A bare `16` is meaningless without knowing what was asked. Store short-lived
context on the session:

```json
{
  "active_context": "hydration",
  "message_id": "882912",
  "expected_intents": ["log_water", "skip", "remind_later"],
  "expires_at": "2026-09-30T18:00:00Z"
}
```

`chat_sessions` already holds JSONB history — this rides in the same row. Regex
resolution consults `active_context` first, which is what makes `16` → 16 oz
deterministic rather than a Gemini guess.

### Health context

`UserContext` already carries `energy_zone`, `health_patterns`,
`health_red_flags`, `health_urgency`, tasks, protocol and schedule. That is
enough for the assistant to answer "should I train tonight?" without new
plumbing.

**Caveat worth stating:** health data quality is currently poor.
`health_data_cache` writes empty shells, no wearable is connected for the users
sampled, and `entropy_daily_zones` falls back to `"no recovery data — defaulting
to green"`. The assistant must degrade honestly — *"I don't have recovery data
for you today"* — rather than assert a green zone it inferred from nothing.

---

## 8. Phases

Each phase is useful alone and ships independently.

### Phase 0 — unblock delivery
- Diagnose `no_recipients` on live subscriptions
- Decide whether push or Sendblue is the first delivery path for the pilot

*Nothing below is worth building on a channel that does not deliver.*

### Phase 1 — tokens on actions that already work
- `action_tokens` table + mint helper
- `/a/[token]` resolver in `entropy/website`
- `/a/*` added to AASA, `index.html`, AndroidManifest, `deep_link_service.dart`
- Wire to existing actions only: `confirm_class`, `join_challenge`,
  `view_leaderboard`, `view_challenge`

**No new backend logic.** Every one of these already exists in
`community_routes.py`. This makes the entire engagement layer linkable.

### Phase 2 — consent and entry points
- Consent columns + phone OTP verification
- Entry points in app, `/c/<slug>`, `/find`
- First-message flow
- `DEACTIVATE` wired to a real opt-out

### Phase 3 — Sendblue
- `sendblue_client.py` on the existing seam
- `send_rich` text+link degradation
- Channel routing flag + per-user override
- Pilot on the challenges/engagement nudges only

### Phase 4 — health logging
- Water web page (smallest: one write, highest frequency)
- Workout web page
- Meal web page — reuses the existing analyze/confirm pipeline
- Matching reply intents + `active_context`

### Phase 5 — decision engine and preferences
- Reuse `receptivity_scorer` rather than writing a second one
- Add daily cap, per-category backoff, cross-channel dedupe
- Messaging categories in the preference center

**Sleep is explicitly out of scope.** There is no manual sleep-entry endpoint and
no reliable data path behind one. Revisit when wearable connection works.

---

## 9. Measurement

The metric is **action completion after intervention**, not open rate.

```
messages_sent → link_clicked → action_completed
```

`action_tokens.used_at` gives completion for free — no separate analytics
pipeline needed for the primary metric. `message_id` on the token closes the
loop back to the send.

---

## 10. Open questions

1. **Sendblue number** — one shared Entropy number, or per-club numbers? Per-club
   reads more personal for engagement nudges but multiplies cost and setup.
2. **Consent scope** — does one opt-in cover health *and* community, or are they
   separate? Spec §16 implies separate categories; simplest v1 is one consent
   plus per-category toggles.
3. **Sinch vs Sendblue for inbound** — if a user replies to a Sendblue thread, it
   arrives on the Sendblue webhook, not Sinch. Dispatch is shared, so this works,
   but the `imessage_activations` row must record which channel owns the thread.
4. **Push vs messages overlap** — `hos-notification-system` and
   `hos-messaging-service` can both nudge the same user about the same thing.
   They need a shared suppression key before both are live.
