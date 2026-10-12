# Companion: people in your challenges, and meals that never got logged

2026-10-12 · spec only, nothing implemented · spans hos-messaging-service,
hos-personalization-api, hos-energy-app

The Sendblue assistant is being positioned as an AI health companion. Two things
stand between what it is today and that:

1. It knows nothing about the member's challenges or the people in them, and has
   nowhere to remember who those people are to the member.
2. Meals described in a text are silently lost when the member moves on before
   saying "yes" — and members assume they were logged.

## Status (2026-10-12, end of build session)

Built on branches `companion-drafts` (hos-messaging-service) and
`companion-contacts` (hos-energy-app, off `feat/ux-redesign`). Not merged, not
deployed.

| Part | State |
|---|---|
| A0 draft events | built — `draft.created/revised/logged/discarded/expired/reminded/nudged/last_call` |
| A1 drafts list | built — `meal_drafts` table LIVE in flowly; UNLOGGED block; code guard; 30-min router window |
| A2 nudges | built behind `DRAFT_NUDGES_ENABLED` (default off) |
| B challenge context | built — every turn; "none" / "could not be read" said explicitly |
| C1 contacts table | LIVE in flowly (RLS verified as 7 cases in a rolled-back transaction) |
| C1b viewer names | LIVE — `resolve_nicknames` + `fn_cc_tell_teammates` rewrites, applied 2026-10-12 after re-checking the production definition was unchanged |
| C2 people functions | LIVE — `fn_challenge_people`, `fn_contact_progress` (service role), `fn_my_challenge_people` (member) |
| C3 assistant | built — 5 contact tools, PEOPLE block, once-a-day ask, "Your wife Sammy" moments |
| C4 app | built — Settings → People, name sheet, long-press in the challenge members sheet, "Name them" on a profile; self-nickname editing removed from 6 surfaces |

Departures from the plan below, and why:

* **No personalization-API endpoints for contacts.** The app reads and writes
  `member_contacts` directly under RLS, and the assistant calls two SQL
  functions with the service key. One place holds the "board facts only" rule
  instead of three.
* **No `get_my_challenges` tool.** The challenges are in the prompt every turn.
* **Found and fixed while testing:** breakdowns opened with "Logged …" for
  meals that were NOT logged (stripped in code now); the post-workout vitamin D
  estimate shared the meal's pending key and wiped meal drafts; a Gemini 429
  after the tools had written fell through to the shopping-cart handler (now
  retried once, then answered from the tool results); an empty challenge list
  made the model invent challenges with ranks.
* **Clubs are switched off in production**, so club challenges are hidden from
  the chat and from the people functions, same as the app.

`fn_cc_tell_teammates` is also touched by the live-challenges work (cc_c30+).
Whoever changes it next must keep the per-recipient name and relationship
lookup inside the recipient loop.

Double food entries (same day): hos-personalization-api `f5cc775` mirrored
every assistant meal into `user_daily_logs.food_entries` as one cumulative row
beside the per-item breakdown. Its revert sat unpushed since 2026-10-09; it is
now on master (`2613e8d`, revision 00237), and the 9 mirrored rows (2 members,
Oct 8–12) were deleted.

## Decisions taken (do not relitigate)

| Topic | Decision |
|---|---|
| Meal confirm step | **Kept.** Nothing is logged without the member seeing it and saying yes. |
| Abandoned drafts | **Proactive nudge**, at most one per draft, plus one end-of-day ask. |
| Names | **Viewer-assigned.** Each member names the people in their challenges; the name is private to them. |
| Self-nicknames | **Retired.** `user_nicknames` has 0 rows (2026-10-12), so nothing is lost. |
| Relationship | Optional label: `wife`, `husband`, `partner`, `girlfriend`, `boyfriend`, `other` (+ free text). |
| Changeability | Name and relationship can be set, changed or cleared **any time, from chat or the app**. |
| Proactive asking | Only for challenges with **≤ 6 members** for now. Larger ones: only when a person comes up. |
| Data a label unlocks | **Nothing.** The assistant may say only what the shared challenge board already shows. Never health data. |
| Username next to name | App lists show `Sammy · @sam_k`; iMessage shows the name alone. |

---

## Part A — Meals that never got logged

### What is wrong today

- **One slot.** `log_writer.estimate_meal` → `sessions.set_pending()` replaces the
  draft. "Eggs and toast" → "Good to log?" → member texts about lunch → the eggs
  draft is overwritten and never logged.
- **Invisible to the model.** The draft is not in the prompt. The model knows it
  exists only by reading the transcript.
- **Prompt bias.** `SYSTEM` says the next message after a breakdown "is an ANSWER
  to that", so a new meal is read as a correction or the old one is dropped.
- **Dies at midnight.** Drafts live in `chat_sessions.last_context`; the session
  is archived at the member's midnight and nobody follows up.
- **Hijacks the router.** While `pending_meal` is set, `intent_router.py:78`
  suppresses every regex intent but STOP, all day — "done" for a task becomes a
  meal confirmation.
- **Unmeasurable.** Overwrites and expiries leave no trace.

### A0 — Instrument (ships first, alone)

- Log a structured event for every draft transition: `draft.created`,
  `draft.confirmed`, `draft.discarded`, `draft.overwritten`, `draft.expired`, with
  `user_id`, `age_seconds`, `kcal`.
- Gives the baseline: what share of drafts are abandoned today.

### A1 — Drafts are a list, and always in view

**Storage.** New table `meal_drafts` (hos-energy-app migration):

| column | notes |
|---|---|
| `id` uuid | |
| `user_id` | |
| `log_date` | the member's day it belongs to |
| `meal_type` | |
| `meal` jsonb | the built meal, exactly what `_build_meal` returns today |
| `replace_id` | as today |
| `status` | `open` / `logged` / `discarded` / `expired` |
| `nudged_at`, `last_call_at` | for A2 |
| `created_at`, `updated_at` | |

Service role only. Independent of `chat_sessions`, so a draft survives midnight
rollover and instance restarts.

**Prompt.** `_system_for` gets an `UNLOGGED MEALS` block every turn, built from
open drafts, newest last:

    UNLOGGED MEALS (shown to them, not yet logged)
    • d1 breakfast — eggs and toast, 420 kcal, 2h ago
    • d2 lunch — chicken wrap, 520 kcal, just now

**Tools** (`assistant_tools.py`):

- `estimate_meal(description, meal_type?, day?, replace_id?, draft_id?)` — adds a
  new draft; with `draft_id`, revises that draft in place.
- `confirm_meal(draft_id? | all?)` — no argument = the most recently shown draft.
- `discard_meal(draft_id? | all?)`.

**Prompt rules** (replacing "FOOD: ESTIMATE, CONFIRM, THEN LOG" step 4 and the
"next message is an ANSWER" lines):

- A message that is a new meal is a new draft, not a correction of the old one.
- Handle the new message fully, then one line about the older open draft:

      Lunch: chicken wrap, 520 kcal, 34g protein. Good to log?
      Your eggs and toast from this morning aren't logged yet — log both?

- "yes" / "both" → confirm all shown; "just lunch" → that one; "no, skip the
  eggs" → discard that one.
- Never more than one line about older drafts, never pushy.

**Deterministic guard.** After the reply is composed (alongside
`_follow_up_link`): if an open draft created before this turn exists and the
reply names neither it nor its food, append the one-liner in code. The model
forgetting cannot lose a meal.

**Router.** `pending_meal` suppression applies only while the newest open draft
is < 30 min old. After that, "done" is a task again.

### A2 — One proactive nudge

In the 5-minute scheduler tick, next to `challenge_moments.run`:

- Open draft, `nudged_at` null, older than **45 min**, member in waking hours
  (06–23 local), member not mid-conversation (no inbound in the last 10 min) →
  one text, then set `nudged_at`:

      Your eggs and toast (420 kcal) from earlier isn't logged. Want me to log it?

- At **21:30 local**, any draft still open from today, `last_call_at` null → one
  combined last call, then set `last_call_at`:

      2 meals from today aren't logged: eggs and toast, chicken wrap. Log them?

- At the member's midnight, open drafts → `expired` (event logged). Never logged
  silently, never carried into tomorrow's day.
- Same claim-then-send pattern as `challenge_moments` so two instances never
  double-send.

### A acceptance

- Two meals texted back to back, neither confirmed → both in `meal_drafts`, reply
  to the second names the first, "yes" logs both, `get_logged_day` shows both.
- "done" 40 min after an unconfirmed breakdown completes a task, not the meal.
- A draft left alone gets exactly one nudge and one last call, then expires.
- Event counts let us read the abandon rate before and after.

---

## Part B — Challenge context in the chat

Today the digest has full challenge data and the chat has none: the context
block never mentions challenges, and `get_challenges` is club-scoped, so
standalone challenges (3 of 8 for one real member) are invisible.

### B1 — Context

- `context_service` fetches `GET /api/v1/community/challenges/active` (already
  used by the digest; participation-scoped, includes `standing` and
  `requirement`) and caches it with the rest of the context.
- `_build_context_block` adds ≤ 4 lines, e.g.
  `Challenges: Step Stampede — 2nd of 4, maya leads by 2 days, today needs 8,000 steps (not done)`.
  Names in it go through the viewer's contacts (Part C).

### B2 — Tools

- Replace `get_challenges` (club-scoped) with `get_my_challenges` reading the same
  participation-scoped endpoint. `challenge_link` unchanged.

### B3 — Gentle tie-in after a log

- After `confirm_meal` / `log_water` / `log_weight`, if the logged thing counts
  toward an active challenge (fibre, protein, logging days, water), the reply
  may add one factual line: "That's 3 of 5 logging days for Fiber Maxing."
- At most once per member per day. Never when the challenge does not count it.
  Never a nudge to do more.

---

## Part C — People in your challenges

### C1 — Data (hos-energy-app migration)

**`member_contacts`**

| column | notes |
|---|---|
| `owner_id` uuid | the viewer |
| `subject_id` uuid | the person being named |
| `nickname` text null | the owner's name for them, ≤ 40 chars, trimmed |
| `relationship` text null | check in (`wife`,`husband`,`partner`,`girlfriend`,`boyfriend`,`other`) |
| `relationship_other` text null | required when `other`, ≤ 40 chars |
| `declined` bool default false | they said skip — never ask again |
| `asked_at` timestamptz null | when the assistant last asked |
| `source` text | `assistant` / `app` |
| `created_at`, `updated_at` | |

Unique `(owner_id, subject_id)`. RLS: owner reads/writes own rows only. The
subject has no path to any row about them — not through RLS, RPCs, or the API.

**`resolve_nicknames(p_viewer, p_subjects)`** rewritten to
`FROM unnest(p_subjects) LEFT JOIN member_contacts ON owner = p_viewer` and return
the viewer's `nickname` or NULL. The self-nickname branch is removed. NULL means
the caller shows the username, as today. Every existing caller (club, invite,
goals services, profile, `community_identity.dart`) picks this up unchanged.

**Retire self-nicknames.** Remove the self-nickname editor from profile and
onboarding v2 (`onboarding_v2_flow.dart:880`), stop writing `user_nicknames`.
Drop the table in a later migration once nothing references it.

**Per-recipient names in teammate moments.** `fn_cc_tell_teammates`
(`20261013_cc_c29_done_today_and_chat.sql`) formats `v_title` once with the
sender's username for every recipient. Move the `format` inside the recipient
loop using `COALESCE(resolve_nickname(r.user_id, p_user), username)`, so both the
push and the text say "Sammy hit today's goal". The shared challenge chat line
(`fn_cc_post_moment`) is one row seen by everyone, so it keeps the username and
the app resolves the display name at render time.

### C2 — API (hos-personalization-api)

All behind `require_user_or_service` + `verify_user_authorization`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/contacts/{user_id}` | the owner's contacts |
| PUT | `/api/v1/contacts/{user_id}/{subject_id}` | set / change nickname and/or relationship |
| DELETE | `/api/v1/contacts/{user_id}/{subject_id}` | forget (clears name, relationship and `declined`) |
| GET | `/api/v1/community/challenges/{goal_id}/people?user_id=` | co-participants of a challenge the caller is **actively in**: subject id, username, viewer's name, relationship, done today, rank. 403 otherwise. |
| GET | `/api/v1/contacts/{user_id}/{subject_id}/progress` | the subject's progress **only** in challenges both are active in, from the board: done today, days counted, rank, gap. Empty once no shared challenge is live. |

PUT validates: the subject shares (or shared) a challenge with the owner — you
cannot label arbitrary user ids.

### C3 — Assistant (hos-messaging-service)

**Tools**

- `find_challenge_people(query?)` — people in the member's active challenges,
  matched on username or the member's own name for them. Needed to turn "sam"
  into a subject id.
- `set_contact(subject_id, nickname?, relationship?, relationship_other?)`.
- `forget_contact(subject_id)`.
- `decline_contact(subject_id)` — "skip" / "don't ask".
- `get_contact_progress(subject_id)` — wraps C2's progress endpoint.

**When it asks**

- Only for active challenges with ≤ 6 members, or when an unlabelled person comes
  up (a teammate moment about them, or the member mentions them).
- One person per message, at most one ask per member per day, never about
  someone with `declined = true` or a non-null name/relationship.
- Appended to a reply that is already going out (a moment, a digest, a normal
  answer) — never a standalone "who is this" text.

      @sam_k is in Step Stampede with you. Want to tell me who they are to you?
      wife · husband · partner · girlfriend · boyfriend · other
      You can also give them a name you'd like to see instead of their username — or just skip.

- Any reply that does not answer it counts as skip for that ask; `asked_at`
  stops a re-ask for 30 days. An explicit "skip" / "don't ask" sets `declined`.

**Changing it any time, in words**

- "call sam Sammy", "sam is my wife", "actually she's my girlfriend", "remove
  sam's nickname", "forget sam" → `find_challenge_people` then `set_contact` /
  `forget_contact`, confirmed in one line ("Done — Sam shows as Sammy now.").
- Ambiguous match → name the candidates by username and ask which.

**What it may say about a contact**

- Only what `get_contact_progress` returns: done today, days counted, rank, gap,
  in challenges both are active in.
- Never vitals, sleep, weight, food, water, location, check-in times or anything
  from their profile — even when asked directly ("how did my wife sleep?" → "I
  can only see how she's doing in Step Stampede: done today, 2nd place.").
- A relationship label adds tone ("Your wife (Sammy) hit today's goal"), never
  access.
- Context block and memory may carry the member's labels for people they share
  a challenge with, so "how's my wife doing" resolves without a tool round.

**Prompt section** `PEOPLE IN THEIR CHALLENGES` covers all of the above.

### C4 — App (hos-energy-app, Flutter)

- Challenge member list and member sheet: "Name them" and "Relationship"
  (the 6 options, `other` opens a text field), editable and clearable any time.
- Lists show `Sammy · @sam_k`; unnamed members show `@sam_k`.
- Settings → "People": every contact with edit / forget.
- Remove self-nickname editing (C1).

### C acceptance

- A labels B "Sammy / wife". A sees "Sammy · @sam_k" everywhere B appears; B and
  C see no change; no query as B or C returns A's row.
- "how did my wife sleep" returns only shared-challenge progress, no sleep data.
- After the shared challenge ends, `get_contact_progress` returns nothing.
- PUT for a user id with no shared challenge → 403.
- Name and relationship changed from chat show up in the app, and vice versa.
- A 21-member challenge produces no proactive asks; a 4-member one produces at
  most one per day.
- "skip" means that person is never asked about again.

---

## Order

1. **A0** — instrumentation (messaging only).
2. **A1 + A2** — drafts (one migration in hos-energy-app, then messaging).
3. **B** — challenge context (messaging; endpoint already exists).
4. **C1 + C2** — contacts data and API (hos-energy-app migration, personalization API).
5. **C3** — assistant asks / changes / reads contacts.
6. **C4** — app UI; self-nickname retirement lands with it.

Migrations stay in hos-energy-app (existing rule). Each phase is its own PR;
merging to master auto-deploys, so A1 and C3 ship behind flags
(`MEAL_DRAFTS_V2`, `ASSISTANT_CONTACTS`).
