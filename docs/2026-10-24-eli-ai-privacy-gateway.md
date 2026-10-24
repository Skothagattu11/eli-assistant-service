# Eli AI Privacy Gateway — spec

Status: steps 1–5 implemented 2026-10-24 (see §12) · steps 6–7 pending

Every Gemini call from hos-messaging-service will pass through one gateway that
removes identifiers, link codes, photo metadata and unneeded fields, so Gemini can
read one request's data but cannot tell whose it is or connect it to another
request. The member is known only to our server and Supabase.

---

## 1. Goal and scope

**Guarantees, once shipped**

1. No Gemini request carries a user id, name, email, phone number, address, date of
   birth, device serial, GPS coordinate or a link access code.
2. No Gemini request carries an identifier that is stable across requests (database
   UUIDs are replaced by per-conversation handles).
3. Images and audio reach Gemini without embedded metadata (EXIF/GPS/device/time).
4. Every tool result is filtered through a per-tool list of allowed fields; anything
   not on the list is dropped (deny by default).
5. Nothing is sent unless the member's AI consent is granted, checked at the gateway
   itself, not only at the webhook.
6. Every request is recorded in `ai_egress_log` by data category, never by content,
   so we can answer the policy's §10 "accounting of disclosures" request.
7. A runtime tripwire catches anything that looks like an identifier on its way out,
   redacts it and logs the event; the same check fails CI.

**What this does not promise.** A conversation about one person's own sleep and meals
cannot be made truly anonymous — the content describes them. The design makes the
data *pseudonymous and unlinkable on Google's side*, and relies on the Google Cloud
BAA, Vertex's no-training terms and zero data retention for the rest. Public wording
stays "pseudonymous", as the privacy policy already says (§5.5).

**In scope:** every Gemini call in hos-messaging-service (list in §2).
**Out of scope here:** hos-personalization-api's own Gemini/Claude calls (same pattern
should follow — see §10), the app's on-device AI, the privacy-policy text itself
(changes listed in §10).

---

## 2. What reaches Gemini today

All calls go to Vertex AI (`genai.Client(vertexai=True)` in `app/services/gemini_client.py`,
project `your-gcp-project`, `us-central1`). Search grounding is not used anywhere.

| Path | Code | What is sent | Identifier risk today |
|---|---|---|---|
| Eli turn (iMessage / in-app) | `assistant.run` | system prompt + context block + history + message text + tool results | link codes in `log_link` / `vitals_link` / `class_log_link` / `challenge_link` results (`assistant_tools.py:1323–1402`); meal ids in `get_logged_day` (`log_writer.py:1069`); `event_id` (`assistant_tools.py:1205`); draft `ref`s; free text as typed |
| Eli photo / multi-photo | `assistant.run` (`assistant.py:1165–1169`), `eli_media.py:132`, `photo_reader.py:173` | image bytes as received | EXIF GPS, device model, capture time; faces/screens in shot |
| Meal photo estimate | `log_writer.py:581`, `media_routes.py:540–785` | image bytes | EXIF as above |
| Personal care label | `pc_extract.py:115` | image bytes | EXIF as above |
| Voice notes | `media_routes.py:411` | audio bytes | voice is biometric; container metadata |
| Sunshine media | `sunshine_webhook.py:103` | media bytes | EXIF as above |
| Nightly memory summary | `archive_service._summarise_transcript` | last 60 turns, 500 chars each | anything the member typed; output is stored and fed back every turn |
| Intent routing, reminders, group chats, cart, scan | `intent_router.py`, `reminder_scheduler.py`, `eli_groups.py`, `cart_handler.py`, `eli_scan.py` | message text, task text | free text as typed |

Already right and to keep:
- The member's name is excluded from the prompt (`build_memory`, `assistant.py:596`).
- Message text is not logged.
- Link codes ride in the URL fragment so they never hit a server log (`_short_url`).
- Group chats share health only for members with `share_health` / `eli_share_health`
  on (`docs/2026-10-22-eli-group-chats.md`).

---

## 3. Requirements and where each is met

| # | Requirement | Source | Met by |
|---|---|---|---|
| R1 | AI services never receive name, email, phone or any detail that identifies the member; metrics only, under a random id | Privacy policy §5.5, §5.6 | §5.1 handles, §5.3 scrubbing, §5.4 allowlists, §5.7 tripwire |
| R2 | AI features only with consent; `AI OFF` stops all sending | Privacy policy §5.6 | §5.5 consent at the gateway |
| R3 | No precise geolocation | Privacy policy §2 | §5.2 EXIF strip; no routes or start points in allowlists |
| R4 | Minimum necessary data | Privacy policy §3 | §5.4 allowlists, rounding, relative dates |
| R5 | Garmin data: assistant use only with AI on; never used to train, test, evaluate or benchmark AI or to build an AI knowledge base; deleted within 30 days of disconnect | Privacy policy §7 (Garmin) | §5.8 memory rule; §8 synthetic test account; §6 retention |
| R6 | Accounting of health-data disclosures on request | Privacy policy §10 | §5.6 `ai_egress_log` |
| R7 | Processing under the Google Cloud BAA, no training, no retention beyond the request | Privacy policy §5.5, §6.4 | §7 Vertex only, zero data retention |
| R8 | No use of personal data without legally required consent; no tracking without consent | [Google Generative AI Prohibited Use Policy](https://policies.google.com/terms/generative-ai/use-policy) §1.6–1.7 | R2 |
| R9 | No misleading claims of health expertise; no automated decisions with material impact in healthcare without human supervision | Google policy §4.3, §1.8 | Prompt rules (unchanged): describe against the member's own baseline, never diagnose, never change a plan on a trend |
| R10 | Explicit permission before personal data goes to a third-party AI | [Apple App Review 5.1.2(i)](https://techcrunch.com/2025/11/13/apples-new-app-review-guidelines-clamp-down-on-apps-sharing-personal-data-with-third-party-ai) (Nov 2025) | Existing "Use AI features?" sheet + Eli first-reply disclosure; R2 |
| R11 | Consumer chatbots disclose they are AI; medical interpretation is high-risk | [Anthropic Usage Policy](https://www.anthropic.com/legal/aup) (for Claude paths; adopted as house rule) | Eli first-reply disclosure; R9 |

---

## 4. Architecture

```
member message / photo / voice
        │
        ▼
 ┌──────────────────────────── AI GATEWAY (app/services/ai_gateway.py) ───────────────────────────┐
 │ 1 consent    has_ai_consent(user_id) ── no ─▶ refuse (existing AI OFF reply)                   │
 │ 2 inbound    scrub text (§5.3) · strip media metadata (§5.2)                                    │
 │ 3 context    build prompt blocks from allowlisted fields only (§5.4)                            │
 │ 4 handles    UUIDs / link codes / meal ids ─▶ per-conversation handles (§5.1)                   │
 │ 5 tripwire   scan the outgoing payload (§5.7) ── hit ─▶ redact + log                            │
 │ 6 egress     write ai_egress_log row: categories, tools, model — no content (§5.6)              │
 └───────────────────────────────────────────────┬────────────────────────────────────────────────┘
                                                 ▼
                                Vertex AI Gemini (BAA, us-central1, ZDR)
                                                 │  reply + tool calls (args use handles)
                                                 ▼
 ┌──────────────────────────── AI GATEWAY, return path ───────────────────────────────────────────┐
 │ 7 tool calls  handle ─▶ real id; execute tool server-side with the real user_id                 │
 │ 8 tool result  allowlist (§5.4) ─▶ handles (§5.1) ─▶ tripwire ─▶ back to Gemini                 │
 │ 9 reply       {{link_n}} ─▶ real URL; [ME]/[PHONE]/… placeholders ─▶ restored where needed      │
 └───────────────────────────────────────────────┬────────────────────────────────────────────────┘
                                                 ▼
                                   SendBlue / in-app reply to the member
```

Rule: `gemini_client.get_client()` is imported only by `ai_gateway.py`. A unit test
fails if any other module imports it or calls `generate_content` directly.

---

## 5. Component specs

### 5.1 Handles for ids and links

**Problem.** Tool results carry database UUIDs (meal ids, event ids, draft refs) and
URLs whose fragment is a week-long access code. UUIDs are stable across requests, so
they can link requests to one person; a link code is a credential.

**Design.**
- `HandleRegistry` held per conversation (chat session), in memory for the turn and
  persisted in `chat_sessions.ai_handles` (jsonb) so a handle given in one turn still
  resolves the next.
- Kinds and formats: `meal_1`, `draft_1`, `event_1`, `contact_1`, `link_1`. Counters
  restart for every new chat session; handles never appear in another session.
- Outbound: every field on the per-tool allowlist marked `id` is replaced with
  `registry.handle(kind, real_id)`.
- Inbound: every tool argument declared as an id (`meal_id`, `draft_id`, `event_id`,
  `who`) is resolved with `registry.resolve(handle)`; an unknown handle returns the
  existing "no such X" error, never a guess.
- Links: tools return `{"link": "{{link_1}}", "what": "your vitals"}`. The model is
  told to place the token verbatim. After generation the gateway swaps tokens for real
  URLs. A token the model drops is appended on its own line (same rule as
  `_follow_up_link` today). A token the model invents (`{{link_9}}` not in the
  registry) is removed.

**Acceptance.**
- No 36-character UUID, and no `entropylifestyle.com/m…#` URL, in any captured
  Gemini request across the full test suite.
- Existing tests for remove-meal, log-saved-meal, approve/decline workouts still pass
  with handles in place.

### 5.2 Photo and audio metadata stripping

**Problem.** Image bytes go to Gemini as received. iPhone photos often carry GPS,
device model and capture time in EXIF.

**Design.** `strip_media(data, mime) -> (bytes, mime)` in `ai_gateway.py`, applied at
every call site in §2:
- Images: decode with Pillow, apply EXIF orientation (`ImageOps.exif_transpose`), then
  re-encode as JPEG quality 85 with no EXIF, XMP, ICC or IPTC data; longest side
  ≤ 1600 px. HEIC goes through `pillow-heif`.
- Audio: re-mux to Opus/OGG with no container tags (`ffmpeg -map_metadata -1`), or
  send transcription only if a transcript already exists.
- If decoding fails, the media is not sent; the member gets the existing
  "couldn't read that photo" reply.

**Acceptance.** A fixture JPEG with GPS EXIF comes out with no EXIF (checked by
reading it back with Pillow and `piexif`); the image still reads correctly (label and
meal-photo fixtures give the same parse).

### 5.3 Inbound text scrubbing

**Problem.** Whatever the member types goes to Gemini as typed.

**Design.** `scrub_text(text, known_names) -> (text, restore_map)`:

| Detects | Replaced with | Restored in the reply? |
|---|---|---|
| Phone numbers (E.164 and US formats) | `[PHONE]` | no |
| Email addresses | `[EMAIL]` | no |
| Street addresses (number + street suffix) | `[ADDRESS]` | no |
| Dates of birth ("born", "DOB" + a date) | `[DOB]` | no |
| Card / account numbers (Luhn-valid 13–19 digits) | `[NUMBER]` | no |
| The member's own first and last name from `messaging_onboarding` / profile | `[ME]` | yes, if the model writes `[ME]` |
| Full names of other people (two capitalised words) | left as is in v1 | — |

- v1: regex plus the known-name list. Cheap, deterministic, testable.
- v2 (optional): Google Cloud Sensitive Data Protection `deidentify_content`, same
  project, BAA-covered, for names and addresses the regexes miss. Measure latency first
  (budget: +150 ms p95).
- Meal descriptions, numbers with units ("2 eggs", "300ml"), times and dates without
  "born"/"DOB" must pass through untouched. The meal-logging test suite is the
  regression check.

### 5.4 Field allowlists and data minimisation

**Problem.** Tool results and the context block send whatever the backend returns.

**Design.** `ALLOW: dict[tool_name, Schema]` in `app/services/ai_allowlist.py`. Each
schema names the fields that may pass, their type, and a transform:

| Transform | Rule |
|---|---|
| `id` | replaced by a handle (§5.1) |
| `round(n)` | HRV and resting heart rate to whole numbers; weight to 0.5 kg; durations to 5 min; times to 15 min |
| `rel_date` | calendar dates become "today", "yesterday", "3 days ago", "last Tue" in the member's timezone |
| `tz_offset` | an IANA zone name becomes a UTC offset ("UTC−5") |
| `age_band` | age becomes a 5-year band |
| `drop` | default for anything not listed |

Never on any allowlist: routes, coordinates, start location, elevation tracks, device
serials, workout titles typed by the member, email, phone, raw time series (only daily
values), cycle data.

The context block (`qa_handler._build_context_block`) gets the same treatment via a
`context` schema.

**Acceptance.** For each tool, a test feeds a result containing every forbidden field
and asserts none survive.

### 5.5 Consent at the gateway

- `ai_gateway.call(...)` first runs `ai_consent.has_ai_consent(user_id)`. When it is not
  granted the call raises `AIConsentRequired`; callers already handle the webhook-level
  refusal, so behaviour is unchanged for the member.
- Background paths (reminder text, nightly summary, draft nudges, digests) call the
  same gateway and take their existing non-AI fallback.
- Consent is cached for 60 s per user (the same cache the webhook uses), so `AI OFF`
  takes effect within a minute everywhere.

### 5.6 Egress log

One row per Gemini request:

```
ai_egress_log(id, user_id, at, surface, model, categories text[], tools text[],
              media_kinds text[], bytes_sent int, tripwire_hits int)
```

- `categories` come from the allowlist schemas that contributed: `sleep`, `hrv`, `rhr`,
  `activity`, `workouts`, `nutrition`, `weight`, `water`, `sun`, `free_text`, `photo`,
  `audio`, `schedule`.
- No content, prompts or replies are stored.
- Used to answer §10 accounting requests and to prove which categories ever left.
- Retention: 6 years (policy §9), deleted with the account.

### 5.7 Tripwire

`tripwire(payload) -> (payload, hits)` runs on the fully built request after every
other step:

| Pattern | Action |
|---|---|
| UUID (8-4-4-4-12 hex) | replace with `[ID]`, hit |
| Email, phone | replace, hit |
| `entropylifestyle.com/m` or any `#` + 20+ char token | replace with `[LINK]`, hit |
| Decimal coordinate pairs (`-?\d{1,3}\.\d{4,}, -?\d{1,3}\.\d{4,}`) | replace with `[LOCATION]`, hit |
| The member's own known names | replace with `[ME]`, hit |

- In production: redact, count in `ai_egress_log.tripwire_hits`, log
  `ai_gateway.tripwire` with the pattern name (never the value).
- In tests: `AI_TRIPWIRE_STRICT=1` makes any hit raise, so a new tool that leaks a
  field fails CI.

### 5.8 Memory and summaries

- `_ARCHIVE_PROMPT` changes to keep topics, preferences and open questions, not
  wearable values ("talked about poor sleep this week", not "slept 5h12, HRV 38").
- After generation, a filter removes heart rate, HRV, sleep durations, SpO2,
  temperature and weight numbers from the summary before it is stored.
- Reason: R5 — the stored summary is fed back to the AI every turn, and must not
  become a store of Garmin-derived values.

### 5.9 Group chats

- Tools that return one member's health data stay gated by `share_health` /
  `eli_share_health` as today.
- The gateway also adds the rule to the allowlist: in a group surface, any schema
  tagged `health` is dropped unless the asking member has sharing on.

---

## 6. Supabase changes

Migration `supabase/migrations/<date>_ai_gateway.sql` (applied to flowly with approval):

```sql
-- 1. Egress log: categories only, never content.
create table public.ai_egress_log (
  id            bigint generated always as identity primary key,
  user_id       uuid not null references auth.users(id) on delete cascade,
  at            timestamptz not null default now(),
  surface       text not null,            -- imessage | app | group | background
  model         text not null,
  categories    text[] not null default '{}',
  tools         text[] not null default '{}',
  media_kinds   text[] not null default '{}',
  bytes_sent    integer,
  tripwire_hits integer not null default 0
);
create index ai_egress_log_user_at on public.ai_egress_log (user_id, at desc);
alter table public.ai_egress_log enable row level security;
-- No policies: service role only. Members get their accounting by request (policy §10).

-- 2. Per-conversation handles.
alter table public.chat_sessions add column if not exists ai_handles jsonb not null default '{}'::jsonb;

-- 3. Consent check the service can call from SQL-side jobs too.
create or replace function public.fn_ai_allowed(p_user uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select coalesce((select ai_consent = 'granted' from public.user_profiles
                   where user_id = p_user::text limit 1), false)
$$;
revoke all on function public.fn_ai_allowed(uuid) from public, anon, authenticated;
```

Related fixes (hos-personalization-api, tracked separately):
- `GET /api/v1/body-logs/{user_id}` has no auth — add `require_user_or_service`.
- `_supplement_from_snapshots` reads `source='demo'` rows into real trends — exclude them.

Retention:
- `chat_sessions.ai_handles` is cleared when the session archives.
- On a Garmin disconnect, re-summarise or blank `chat_history.summary` rows written
  after the connection date (decision needed, §10).

---

## 7. Vertex AI configuration

| Setting | Value | Why |
|---|---|---|
| Endpoint | Vertex AI only (`vertexai=True`), never the Gemini Developer API / AI Studio key | Only Vertex is under the Google Cloud BAA (R7) |
| Region | `us-central1` | Data residency as stated |
| Zero data retention | Request ZDR for project `your-gcp-project` and disable Vertex's 24 h prompt cache | Nothing kept by Google that could link two requests |
| Abuse-monitoring logging | Opt out where the ZDR approval allows | Same |
| Request labels | `surface`, `feature` only — never a user id | Billing labels are visible in billing exports |
| Grounding (Google Search, URL context) | Off; a test asserts no `tools=[GoogleSearch]` | Search is outside the BAA |
| Model | Unchanged (`FLASH`, `FLASH_LITE`) | — |

A startup check logs an error if `GEMINI_API_KEY` / `GOOGLE_API_KEY` is set in
production, so nobody switches to the consumer API by accident.

---

## 8. Testing

1. **Unit tests** (`tests/test_ai_gateway.py`):
   - handles round-trip;
   - unknown handles refused;
   - link tokens swapped, dropped tokens appended, invented tokens removed;
   - scrubbing table cases, including meal text that must survive;
   - EXIF strip on a GPS fixture;
   - each allowlist drops every forbidden field;
   - consent off → no client call;
   - an egress row is written with the right categories.
2. **Tripwire in CI.** Run the whole existing suite (1,001 tests) with
   `AI_TRIPWIRE_STRICT=1` and a capturing fake Gemini client. Any identifier in any
   captured request fails the build.
3. **Import guard.** A test fails if any module other than `ai_gateway.py` imports
   `get_client` or calls `generate_content`.
4. **Live conversation run.** Same approach as the saved-meals run: real Gemini on
   Vertex, nothing sent over SendBlue. It runs on a **new synthetic test account**,
   because the current test account (`2c646567…`) holds Garmin data, and evaluating AI
   on Garmin data is barred (R5). Every request in the run is captured and checked for
   leaks by the tripwire.
5. **Latency.** p95 added by the gateway ≤ 200 ms without the de-identification API.

---

## 9. Rollout

| Step | Work | Size | Unblocks |
|---|---|---|---|
| 1 | §5.1 links only (`{{link_n}}`) + §5.2 media metadata strip at all call sites | ½ day | closes the two real leaks |
| 2 | `ai_gateway.py` with consent, tripwire, egress log + migration + import guard; route every call site through it | 1 day | one place to enforce everything |
| 3 | §5.1 id handles for meals, drafts, events, contacts | ½ day | no stable ids leave |
| 4 | §5.4 allowlists for every tool and the context block | 1 day | deny-by-default |
| 5 | §5.3 scrubbing v1 + §5.8 summary rule | ½ day | free text and memory |
| 6 | §7 Vertex ZDR request + startup check | request + ¼ day | Google-side unlinkability |
| 7 | Synthetic account + live run + strict tripwire in CI | ½ day | proof |

Each step ships on its own (push to `master` deploys). Steps 1–2 come before the
Eli trends/workouts work, which adds new health categories.

---

## 10. Open questions

1. **GPS routes vs the policy.** The app already stores and shows workout routes
   (`hos-personalization-api/app/api/wearable_detail_routes.py`, up to 2,000 points),
   but the policy says "we do not collect precise geolocation" (§2). Change the policy
   or stop storing and showing routes? This holds whatever Eli does.
2. **Existing summaries.** Clean `chat_history.summary` rows that already hold wearable
   numbers, or only apply §5.8 going forward?
3. **Synthetic test account.** Approve creating one in flowly (a production write).
4. **Privacy policy text.** Update §5 to list the new categories Eli will use (weight,
   workouts, stress, Body Battery, respiration, skin temperature) and to mention the
   egress log. Who drafts and who approves?
5. **De-identification API (v2 scrubbing).** Worth the cost and latency, or is regex
   enough for v1?
6. **personalization-api.** Apply the same gateway pattern to its Gemini/Claude calls
   (plan generation, imports) as a follow-up?

---

## 11. Sources

- Entropy privacy policy — `entropy-website/src/app/privacy-policy/page.tsx`,
  live at <https://entropylifestyle.com/privacy-policy>
- [Google Generative AI Prohibited Use Policy](https://policies.google.com/terms/generative-ai/use-policy)
- [Anthropic Usage Policy](https://www.anthropic.com/legal/aup)
- [TechCrunch — Apple's guideline 5.1.2(i) update on third-party AI (2025-11-13)](https://techcrunch.com/2025/11/13/apples-new-app-review-guidelines-clamp-down-on-apps-sharing-personal-data-with-third-party-ai)
- Code references are to hos-messaging-service `master` at `bd9dfc2`.

---

## 12. Implementation notes (2026-10-24)

**Where it lives**
- `app/services/ai_gateway.py`: `GatewayClient` (what `gemini_client.get_client()` now
  returns), consent, tripwire, `DENY_KEYS`, media stripping, egress log.
- `app/services/ai_handles.py`: per-turn handles for ids and stand-in URLs for links.
- Member attribution: `use_subject` in `assistant.run`, `message_dispatch.dispatch`, the
  SendBlue answer path, reminders and nightly summaries; `bind_subject` beside every
  `ai_consent.refuse_if_declined` in the app routes.
- `archive_service.strip_wearable_numbers` (§5.8).
- `migrations/008_ai_egress_log.sql`. Writes are off until `AI_EGRESS_LOG=1`, so the
  code can ship before the migration is applied.
- `requirements.txt`: Pillow, pillow-heif. `Dockerfile`: ffmpeg.

**Changed from the spec, and why**

| Spec | Built | Why |
|---|---|---|
| `{{link_n}}` tokens (§5.1) | Stand-in URLs `https://entropylifestyle.com/l/<n>` | The model already handles URLs well: it phrases around them, and `_links_are_real` catches invented ones. Tokens would have reopened the problem the old docstring describes. Checked live: two links in one reply round-trip. |
| Handles persisted in `chat_sessions.ai_handles` | Per turn, in memory | Tool results are never replayed into later turns (history is text only), so a handle never outlives its turn. No column needed. |
| Per-tool field allowlists (§5.4) | Global `DENY_KEYS` plus the tripwire on every string | Allowlists for ~40 existing tools would change behaviour across the board in one go. The deny-list and tripwire cover the identifiers now. Per-tool allowlists come with the new trend and workout tools (each new tool declares one). |
| `fn_ai_allowed` SQL function | Consent read in Python, cached 60 s | One reader (`ai_consent.get_ai_consent`) instead of two definitions of consent. |
| Text scrubbing of names "First Last" | Full display name and own @handle; first names only after "my name is", "my name's", "I'm called" | A member called Rice, Basil or Ginger would otherwise lose their dinner. "This is Chobani" and "call me Monday at 9" are not introductions. |

**Consent rule at the gateway.** Interactive calls are refused only on an explicit
`declined`, because the webhook has already applied the full inbound rule. Background calls
(reminders, summaries) need an explicit `granted`.

**Still unattributed:** group-chat answers in `eli_groups` (several members per call; that
path has its own `share_health` gating), and intent classification called outside
`dispatch`. Both log `ai_gateway.unattributed_call`.

**Verified**
- 61 gateway tests.
- The full suite passes normally and with `AI_TRIPWIRE_STRICT=1`; the same 2 failures as
  before remain.
- Live on Vertex with a random, dataless user:
  - name, phone, email, address and DOB replaced;
  - photo GPS and device gone, and the label still read correctly;
  - link codes never sent, real links delivered.
