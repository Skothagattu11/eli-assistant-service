# Assistant Hardening — spec

**Date:** 2026-10-02
**Status:** Phase 0 and Phase 1 DEPLOYED, and `ENABLE_AUTH=true` is live as of
2026-10-02 16:18:48 UTC — see §0.0 for what was verified against production.
Two new findings there: 45 endpoints with no auth dependency that the flip does
not reach, and two stale copies of `get_user_id_from_auth`. Phases 2–5 and §3e
are still spec.
**Owner service:** `hos-messaging-service`
**Spans:** `hos-messaging-service`, `hos-personalization-api`, `hos-energy-app` (migrations only)

Source of truth for each repo, because both have more than one checkout on this
machine:

| Repo | Use | Do not use |
|---|---|---|
| messaging | `hos-mvp\hos-messaging-service` (master @ `29794ab`) | — |
| personalization | `hos\hos-personalization-api` (master @ `ae75488`) | `hos-mvp\hos-personalization-api` — Sept-18, missing all of this (delete, §5e) |

---

## 0.0 FLIPPED — 2026-10-02 16:18:48 UTC

`ENABLE_AUTH=true` on `hos-personalization-api`, revision
`hos-personalization-api-00208-2wd`, 100% of traffic. Verified against the live
service, not inferred.

Rollback, effective in ~30s:
`gcloud run services update hos-personalization-api --region=us-central1 --project=your-gcp-project --update-env-vars ENABLE_AUTH=false`

### Verified after the flip

| Check | Result |
|---|---|
| Anonymous on 6 sampled gated endpoints | **401** (all answered 200 before) |
| Service key on the same | **passes** — 200, or 404/500 from the fake UUID *past* the gate |
| `/health` | 200 — Cloud Run probes still fine |
| **Flutter app** | **3 requests, all 200, zero failures** |
| **Crons** (Google-Cloud-Scheduler) | 2 × 200 |
| **Messaging → personalization**, traced end to end | one `/api/chat` produced `daily-plan` 404, `context/snapshot` 200, `sc/profile` 404, `vitals/link` 500 — every one *past* auth; the 404/500s are the synthetic UUID having no rows |
| Real members served through the assistant path | `sc/profile` and `context/snapshot` **200** for live user ids at 16:27 |

The two `500`s are a foreign-key violation — `Key (user_id)=(00000000-…) is not
present in table "users"` — from probing with a synthetic id. Not a regression.

### One false alarm, corrected

Two Flutter 401s (`apply-pending-grants`, `consistency/app-open`) looked like
breakage caused by the flip. They were at **16:17:03**; the revision began
serving at **16:18:48** — so they pre-date it, and are an expired bearer being
correctly refused by branch 2, which never consults `ENABLE_AUTH`. Post-flip
Flutter traffic is clean.

### NEW FINDING — 45 endpoints the flip does not reach

My audit inventoried the 91 endpoints behind `require_user_or_service`. There is
a second category it missed: **endpoints with no auth dependency at all**, which
`ENABLE_AUTH` never governed and which are still open.

45 of them take a `user_id`. Confirmed reachable anonymously after the flip —
`GET /api/v1/dashboard/{user_id}/metrics` returns **200**; `journey/stats`,
`journey/heatmap`, `checkins/recent`, `checkins/weekly-stats` and
`personalization/daily-plan/{user_id}/{date}` all answer with data-level codes
(400/404/422/500), never 401.

| File | Count | Examples |
|---|---|---|
| `calendar_routes.py` | 8 | `GET /api/calendars/google/{user_id}/events` |
| `learning_routes.py` | 7 | `GET /{user_id}/tasks`, `DELETE /{user_id}/tasks/{id}` |
| `journey_routes.py` | 6 | `GET /{user_id}/heatmap`, `/stats`, `/analytics` |
| `plan_retrieval_routes.py` | 4 | `GET /daily-plan/{user_id}/{date}`, `PATCH .../swap-task` |
| `checkin_routes.py` | 3 | `GET /{user_id}/{date}`, `/recent`, `/weekly-stats` |
| `dashboard_routes.py` | 3 | `GET /{user_id}/metrics` — **200 anonymous** |
| `weekly_review_routes.py` | 3 | `GET /{user_id}`, `/history`, `POST /generate` |
| `dev_routes.py` | 3 | `POST /setup-test-state/{user_id}` |
| `cron_routes.py` | 2 | `POST /generate-first-plan/{user_id}` |
| + 6 more files | 6 | |

`delete_meal` was one of this category and is fixed. The rest are not. **This is
the next piece of work, and it is larger than the flip was** — these need a
dependency added one at a time, with each caller checked, exactly as §3.0a did.

### A third auth pattern, two copies still stale

`get_user_id_from_auth` exists in four files. `sc_routes.py` has the correct
version — `Depends(require_user_or_service)`, so a service key works and names
the member via the query param. `checkin_routes.py`, `task_feedback_routes.py`
and `personalization_routes.py` still have the old shape: a member JWT when
`ENABLE_AUTH` is true, **rejecting service keys outright**.

6 endpoints (5 in `task_feedback_routes`, 1 in `personalization_routes`) are
therefore now closed to service callers. Checked: no service calls them — they
are Flutter-only, and Flutter sends a bearer — so nothing is broken today. Worth
converging on the `sc_routes` shape before something does call them.

---

## 0.1 Implemented 2026-10-02 — the flip-blockers

Written and tested. **Not deployed, and `ENABLE_AUTH` is still `False`.**

| Fix | File | What changed |
|---|---|---|
| Plan fetch had no credential | `message_dispatch.py` `_fetch_plan`, `_patch_checkin_rating` | `headers=get_p_headers()`; import updated |
| Meal helpers downgraded the member | `meal_routes.py` | New `_p_headers_for()` — member bearer **alone** when present, service key only when there is no session. 4 call sites |
| Coach dashboard sent the wrong header | `hos-coach-dashboard/lib/api/client.ts` | `AUTH_HEADERS` sends `X-Admin-Key` **and** `X-Service-Key`; dead `onrender.com` fallback replaced with the Cloud Run URL |
| Website called the API from the browser | `entropy/website` | New `src/app/api/protocol-complete/route.ts` server proxy; `journey/graduation/page.tsx` calls it and no longer swallows the failure |
| Empty bearer burned brute-force budget | `hos-personalization-api/app/core/auth.py` | `verify_jwt_token` refuses a blank token as *missing* credentials, before the counter |
| `delete_meal` had no gate | `hos-personalization-api/app/api/checkin_routes.py` | `require_user_or_service` + `verify_user_authorization`, matching its siblings |
| App sent `Bearer ` when signed out | `task_reminder_api_service.dart`, `lab_document_service.dart` | Header omitted when the token is null, matching the other two services |

## 0.2 Also implemented — Phase 0 and §3b–3d

**Phase 0 — the suite now runs.** On this working copy it went from *aborting at
collection, zero tests executed* to green. On a clean checkout it was collecting
but failing: 125 passed, 14 failed. Either way it is now **222 passed, 0 failed,
8 deselected**.

| Change | Why |
|---|---|
| Deleted `test_twilio_client.py`, `test_twilio_webhook.py` | Imported deleted modules and aborted collection. **Correction:** these were never tracked in git — they were local-only files, so the total collection failure was specific to this working copy, not to a fresh clone or CI. The four failures below were tracked and genuinely broken for everyone |
| `test_intent_router.py` | Asserted `Intent.MEAL_LOG`, which does not exist — food goes to the assistant now. Rewritten to assert those texts produce *no* regex intent, which is the design |
| `test_reminder_scheduler.py` | Tested `_format_*` functions deleted long ago (flat kwargs → string). Rewritten against the real `_task_reminder_content`; the two async builders are deferred to §3e, where the scheduler is being touched anyway |
| `test_crud.py` | `make_supabase` stubbed `.select().eq().execute()` while `get_active_session` chains `.eq().eq().gt().order().limit()`, so "returns None when missing" was asserting against a truthy Mock. Now a properly chainable double — which immediately exposed `test_save_session_upserts` passing only because the old Mock accepted any key |
| `test_scan_routes.py` | Asserted consent-stripping on the kwargs passed *into* `insert_scan_event`, but the rule lives inside it, where the row is built — so it could only ever fail. Re-pointed at the row that reaches BigQuery, and split into three: personal fields stripped, non-personal analytics preserved, consent-true records |
| `pytest.ini` | `test_chat_sessions.py` needs a live server; marked `integration` and deselected by default so `pytest` means something |

**The scan-consent control is real** — `bq_client` nulls `barcode`, `food_name`
and `brand_name` when `tracking_consented` is false. Only the test was wrong.

**§3b — every endpoint that was handed a `user_id` now verifies it.** New
`app/core/auth.py`: `member_or_service` (Supabase bearer → user_id, or service
key → None, 401 otherwise), `assert_own`, `service_only`. Deliberately no
"auth disabled" branch, which is the mistake being cleaned up on the other
service. Applied to all ten user-scoped session/history/context handlers (bearer
*and* ownership check), `/api/chat` (`user_id = caller or body`), and the three
activation writers. `/api/link-sunshine` and `DELETE /activate/{user_id}` are
`service_only` / owner-only — they write `imessage_activations`, which is
Sendblue's trust root.

Clients updated to present what they already had: `chat.html` (it signs in at
line 826 and simply was not sending the token), `scripts/assistant_e2e.py` and
`tests/test_chat_sessions.py` (service key from env).

**§3c — `can_write` is a parameter, default False.** The three webhooks pass
True because they resolved an activation row; `/api/chat` passes True only
because §3b means its caller is verified. Behaviour for a real member texting in
is unchanged — their `True` was always justified by the activation row, not by
the hardcode.

**§3d — the invariant is tested, both layers.** `tools_for(False)` is disjoint
from `_WRITE_TOOLS`, and `execute()` refuses every write tool, parametrised over
the set so a tool added later is covered automatically. Writing it surfaced a
real subtlety worth keeping: `log_meal` is retired as a declaration but
deliberately *stays* in `_WRITE_TOOLS` so a stale call is still refused — so the
invariant is "nothing offered is missing", not "`_WRITE_TOOLS` ⊆ declared".

Tests added: `tests/test_service_credentials.py` (10),
`tests/test_auth_gate.py` (24), `tests/test_activation_routes.py` rewritten (5),
and `hos-personalization-api/tests/test_auth_gate.py` (9). Personalization's
vitals suite still 32/32.

`test_auth_gate.py::test_auth_disabled_still_opens_the_door` documents the hole
deliberately. **When branch 3 is deleted (§3.0 step 4), delete that test with
it** — it failing means the fix landed, not that something broke.

## 0.3 Key rotation is now safe — and the key needs rotating

The shared secret is `hos_sub_api`: 13 characters, no randomness, and guessable
from the service naming convention. That has not mattered so far, because
`ENABLE_AUTH=False` means the key protects nothing. **After the flip it is the
credential standing between the open internet and 91 endpoints on an
`allUsers`-invokable service.** Rotate it once the flip is stable.

Rotation used to be a flag day: both repos compared against a single value, four
services share the secret, and no ordering avoids a window where one side refuses
the other. Both now accept a **comma-separated list**, and every sender takes
only the **first** entry.

| Repo | Verify (accepts any entry) | Send (first entry only) |
|---|---|---|
| personalization | `service_key_matches()` — used by `require_user_or_service`, and the `_service_only` in `action_routes`, `vitals_routes`, `story_routes`, both checks in `assessment_routes` | `primary_service_key()` — `vitals_routes._messaging`, `health_data_resolver`, `spike_data_service`, `whoop_data_service`, `subscription_guard` |
| messaging | `_service_key_matches()` — `member_or_service`, `service_only` (now shared; `messaging_admin_routes` imports it instead of defining its own) | `primary_service_key()` — `get_p_headers`, three senders in `assistant_tools` |

Note that `SERVICE_API_KEY` is overloaded on the personalization side: it is both
the inbound shared secret **and** an outbound `X-API-Key` to the WHOOP and Spike
services. That is why every sender had to be found — a list would otherwise have
broken wearable data silently.

**The procedure:**

1. `SERVICE_API_KEY="<new>,hos_sub_api"` on personalization. Both now work.
2. Roll each caller to `<new>` alone — messaging (`PERSONALIZATION_SERVICE_KEY`),
   coach dashboard, Vercel. Order does not matter.
3. `SERVICE_API_KEY="<new>"` on personalization. Old key dead.

Generate one with `openssl rand -hex 32`.

Two fixes fell out of touching every comparison site:

- `assessment_routes.py:1067` **failed open** — `if expected and x_service_key != expected`, so an unset key skipped the check entirely, on an endpoint that resolves a user_id from an assignment and writes on their behalf. `service_key_matches` fails closed.
- `assessment_routes.py:766` compared with `!=`, not constant-time.

Tests: 6 rotation cases in each repo's `test_auth_gate.py`.

## 0.4 What has and has not been verified

Stated plainly, because "tested" and "tested end to end" are not the same claim
and the difference matters before a production flag flip.

### Verified

| Check | Result |
|---|---|
| Messaging suite | **222 passed**, 8 deselected (was: collection aborted, 0 run) |
| Personalization (touched suites) | **104 passed** |
| Gate as real HTTP through the app | 46 cases — every gated endpoint 401 anonymous, 403 for the wrong member, through with the service key, and **the database is never touched before the refusal** |
| `/api/chat` ignores a body `user_id` | Asserted at the request level: an authenticated member naming someone else gets their own id used |
| **`ENABLE_AUTH=True` simulated** | 58 cases over 14 of the 91 affected endpoints: anonymous → 401, service key → through, rotation pair → through, empty bearer → 401 with no brute-force record |
| The hole, empirically | With `ENABLE_AUTH=False` those same 14 endpoints are confirmed reachable anonymously — observed, not inferred from reading the code |
| Both apps start | Lifespan runs, `/health` 200, with `ENABLE_AUTH=True` set |
| Dart | `dart analyze` on both changed files — no issues |
| TypeScript | `tsc --noEmit` clean on the coach dashboard and the website |

### NOT verified — and only a deploy can close these

- **Nothing is deployed.** Every result above is local.
- **No real iMessage has gone through the loop** since these changes. The
  Sendblue path is the one with no local equivalent: it needs a real inbound
  webhook from a real handset.
- **The website route handler has never executed.** It typechecks; it has not run
  against a Next server, and it depends on the Vercel `SERVICE_API_KEY` that was
  added by hand.
- **The coach dashboard's new header has never reached the API.** Its 15 call
  sites typecheck and the key is present in its deployed env; the request has not
  been made.
- **The Dart changes need an app release** to reach anyone.

So the right order is still: deploy, watch the two log counters, *then* flip. The
flip itself is now the best-evidenced part of this change set — it is the deployed
callers that remain unobserved.

### Still to do by hand, in this order

1. **Add `SERVICE_API_KEY` to the Vercel environment** for `entropy-website`,
   matching the personalization API's value. The new route handler returns 503
   without it. This is the only new env var any of this needs — verified by hash
   that `hos-personalization-api`, `hos-messaging-service` and
   `hos-coach-dashboard` already share the same key.
2. **Deploy all four** — merging to `master` auto-deploys the two Cloud Run
   services; the website and coach dashboard deploy on their own triggers.
3. **Put `auth.no_credentials` and `auth.service_key_mismatch` on a dashboard**
   and confirm they read zero under normal traffic. Two of the three breakages
   were silent, so this is the only trustworthy signal.
4. **Then** `ENABLE_AUTH=True` on `hos-personalization-api`. Watch those two
   counters.
5. **Then** delete branch 3 of `require_user_or_service` and its test.

The Dart changes ship with the next app release. They are not flip-blockers —
`verify_jwt_token` now refuses a blank token before the brute-force counter, so
an un-updated app is merely refused rather than rate-limiting its own IP.

---

## 0. Why this exists

A review of the Sendblue personal-assistant feature on 2026-10-02 found the
channel itself in good shape — 42 passing tests, dedupe, per-phone ordering, a
hallucinated-link guard, estimate-before-log — sitting next to a set of
endpoints that take a `user_id` as a parameter and trust it.

The feature is live: `ASSISTANT_ENABLED=true`, `SENDBLUE_ENABLED=true`, sending
from `+15555550142`, Cloud Run IAM granting `allUsers` → `roles/run.invoker` on
both services.

It is also effectively pre-launch: **2 active handsets**, 9 inbound messages, 3
vitals links, 0 access requests. That is the whole reason to do this now — every
item below is cheap at this volume and gets more expensive with every member
added.

### Scale of each finding

| # | Finding | Severity | Why |
|---|---|---|---|
| 0 | **`ENABLE_AUTH=False` in production** | **Critical** | ~94 endpoints treat an anonymous caller as a trusted internal service; `verify_user_authorization` never runs |
| 1 | Unauthenticated endpoints trust a body/path `user_id` | **High** | Cross-account read and write on two public services |
| 2 | `delete_meal` has no auth dependency at all | **High** | Its POST/PATCH siblings have one — but see #0: in production that difference currently buys nothing |
| 3 | `can_write=True` hardcoded in dispatch | **High** | Defeats the design's own stated gate |
| 4 | No test for the `can_write=False` invariant | Medium | The security model's load-bearing claim is untested |
| 5 | `confirm_meal` deletes before it inserts | Medium | Silent, unrecoverable loss of a logged meal |
| 6 | The OTP cap does not cap OTPs | Medium | Unbounded auth emails + `auth.users` rows to arbitrary addresses |
| 7 | `get_my_history` note lies to the model | Medium | A live prompt bug, not a comment |
| 8 | Schema drift: live has columns no migration creates | Medium | A rebuild from migrations breaks onboarding |
| 9 | Test suite cannot collect | Medium | Zero tests run today |
| 10 | Three unbounded growers, no retention | Low | Trivial now, not later |
| 11 | **Proactive reminders send nothing** | **High** | `reminder_scheduler` sends via Sinch only, and `SINCH_APP_ID` is unset in production |
| 12 | `relay_to_expert` is a stub that claims success | Low | Returns "Sent to expert." and sends nothing — currently uncalled |

---

## 1. Decisions taken

Recorded so the implementation does not relitigate them.

1. **The orphaned chat/session/history/context endpoints get a dual gate:
   Supabase JWT or service key** — whichever the caller has.

   This started as "service key only", and that was wrong. A service key cannot
   reach a browser without being visible in the page, so it does not actually
   gate a browser UI. It turns out not to matter: **`chat.html` already signs
   in.** `chat.html:826` calls `sb.auth.signInWithPassword`, keeps the token in
   `supabaseToken`, restores it from `sb.auth.getSession()` at line 1686, and
   already sends it as a bearer to `/api/context` (955), `/api/meal/analyze`
   (1130) and elsewhere (1283). The page has a real member credential and is
   simply not using it on the chat and session calls.

   So: accept a Supabase bearer **and derive `user_id` from the token, ignoring
   the body** — which is what actually closes the hole, since a gate that still
   trusts a body `user_id` only narrows who can forge it. Accept the service key
   as the alternative for `scripts/assistant_e2e.py` and the tests, which have
   no member session and legitimately act on behalf of one.

   This is exactly the `require_user_or_service` + `verify_user_authorization`
   pattern `hos-personalization-api` already uses. Port it rather than invent a
   second shape.

2. **Migrations stay in `hos-energy-app`.** Backend schema living in the
   Flutter repo is odd, but it is one ordered timeline and splitting it into
   three risks apply-order bugs for no gain this week. Noted, not fixed.

2b. **Sendblue is the only channel. The Sinch and Sunshine code stays on disk.**
   Twilio is already gone, and Sinch/Sunshine are unused — but they are not
   deleted. Unused files on disk cost nothing; removing a channel abstraction
   that `message_dispatch`, `activations` and the scheduler all touch is a
   cross-cutting change with no upside this week.

   What this does mean: every path that is *live* must actually run on Sendblue,
   and one does not — see §3e. "Keep the files" is not the same as "leave the
   routing alone."

3. **Phase 0 + Phase 1 ship as one PR**, reviewed and deployed on their own.
   Phases 2–5 follow. The authz fixes should not wait on docstring edits.

---

## 2. Phase 0 — make verification possible

No behaviour change. Everything after this depends on being able to run the
suite, and today `pytest` aborts during collection and runs **zero tests**.

| Change | File |
|---|---|
| Delete — imports `app.services.twilio_client`, removed | `tests/test_twilio_client.py` |
| Delete — imports `app.api.twilio_webhook`, removed | `tests/test_twilio_webhook.py` |
| Fix `Intent.MEAL_LOG` → the current enum member | `tests/test_intent_router.py::test_meal_variants` |
| Fix `_format_morning_brief` → current name | `tests/test_reminder_scheduler.py` (3 tests) |
| Fix the mock so a missing session returns `None` | `tests/test_crud.py::test_get_session_returns_none_when_missing` |
| Mark integration-only; needs a live server on :8004 | `tests/test_chat_sessions.py` (8 tests) |

Add to `pytest.ini`:

```ini
markers =
    integration: needs a live server; deselected by default
addopts = -m "not integration"
```

**Gate:** `pytest` green from a clean checkout, with a count. Today's baseline
for comparison: 125 passed, 16 failed, 2 collection errors.

---

## 3. Phase 1 — the authz holes

The only phase that can break live behaviour. Everything here is additive
(a dependency where there was none), so the risk is a caller that was relying
on the absence of a check.

### 3.0. `ENABLE_AUTH=False` on the personalization API — do this first

Everything else in Phase 1 is downstream of this. Fixing `delete_meal` while
this stands is painting a locked door onto an open wall.

`hos-personalization-api/app/core/auth.py:501` `require_user_or_service` ends:

```python
    # 3. Dev / local mode — auth disabled
    if not settings.ENABLE_AUTH:
        return None

    logger.warning("auth.no_credentials")
    raise HTTPException(status_code=401, detail="Authentication required")
```

`None` is this function's **"verified internal service call"** return value
(its own docstring, line 510). The production Cloud Run service has
`ENABLE_AUTH = False` as a literal env var. So a caller with no credentials at
all falls to branch 3, is handed `None`, and is indistinguishable from the
messaging service holding the shared secret.

Every route then reads:

```python
caller: Optional[str] = Depends(require_user_or_service),
...
if caller:
    verify_user_authorization(caller, user_id)
```

`caller` is `None`, so the guard is skipped. **`verify_user_authorization` is
unreachable in production** — it runs only for a JWT caller, and an attacker
simply does not send one.

**Blast radius:** 94 endpoints across 21 route files use
`Depends(require_user_or_service)`:

`checkin_routes` (7), `entropy_routes` (31), `ow_score_routes` (10),
`lab_documents_routes` (8), `meal_plan_routes` (6), `task_reminder_routes` (5),
`user_protocol_routes` (4), `marketplace_routes` (3), and 13 more with 1–2 each.

**What is NOT affected**, verified:

- The 21 endpoints on `Depends(get_current_user)` — it takes
  `authorization: str = Header(...)` (required) and never consults
  `ENABLE_AUTH`, so it still 401s. 
- `_service_only` (`action_routes.py:118`, `vitals_routes.py:896`) — its own
  strict compare, no `ENABLE_AUTH` branch. Minting and revoking are safe.
- `vitals_auth` (`vitals_routes.py:241`) — its own link-code/JWT check. The
  vitals surface is safe.

So the vitals and action layers this feature is built on are sound. It is the
wider API underneath them that is open.

**The fix is one env var, and that is exactly why it needs care.**
`ENABLE_AUTH=False` is almost certainly not an oversight — it is what someone
reached for to unblock a caller that was not sending credentials. Flipping it
without finding that caller turns a silent authorization gap into a loud
outage.

Sequence:

1. **Caller audit — done, 2026-10-02. Results in §3.0a.** Three callers break.
2. **Fix those three**, plus the two empty-bearer senders (§3.0a).
3. **Then flip it**, and watch `auth.no_credentials` and `auth.service_key_mismatch`
   in Cloud Logging. Those two log lines are already in the code and are the only
   reliable signal — see the warning about silent failure in §3.0a.
4. **Then delete branch 3.** A production-reachable "auth disabled" branch is a
   single env var away from being back. If local development needs it, gate it
   on something that cannot be true in production — an explicit
   `ENVIRONMENT == "local"` check, not a bare boolean.

Step 4 is the part that makes this not recur. Steps 2–3 are the work.

### 3.0a. Caller audit — results

Method: parsed all 91 `require_user_or_service` endpoints out of
`app/api/*.py`, reconstructed their real mounted paths, then matched those
literal path prefixes against every call site in seven repos (Dart, Python,
TS/TSX), excluding vendored, minified and build output. Scripts in the session
scratchpad; re-runnable.

#### Will break — fix before flipping

**1. `hos-messaging-service/app/services/message_dispatch.py:46` — `_fetch_plan`**

```python
async with httpx.AsyncClient(timeout=8.0) as client:
    r = await client.get(url)          # no headers at all
```

Hits `/api/v1/personalization/daily-plan/{user_id}/{date}` on **every inbound
message** — `dispatch` calls it before any handler runs. Fix:
`httpx.AsyncClient(timeout=8.0, headers=get_p_headers())`.

**This one fails silently**, which makes it the most dangerous of the three.
`_fetch_plan` catches the error and returns `None`, and `dispatch` then
substitutes an empty plan dict. So after the flip there is no 500, no alert and
no user-visible error — the assistant simply loses the member's plan, protocol
name and energy zone on every single message, and answers slightly worse
forever.

**2. `hos-coach-dashboard/lib/api/client.ts` — wrong header entirely**

```typescript
headers: { 'X-Admin-Key': ADMIN_KEY }
```

`require_user_or_service` reads only `x-service-key` and
`Authorization: Bearer`. `X-Admin-Key` is honoured **only** by the
`admin_*_routes.py` files, each doing its own local compare against
`ADMIN_API_KEY` — it is not a credential this dependency recognises. Every
coach-dashboard call through `apiGet`/`apiPost` (15 call sites across
`lib/api/*.ts`) 401s after the flip, including `getWeeklyGoals`,
`subscribeToProtocol` and `getProtocolGuidance`.

Fix: send `X-Service-Key: process.env.SERVICE_API_KEY` from these server-side
modules. Confirm first that every caller of `apiGet`/`apiPost` really is
server-side — a service key must never reach the browser bundle. Where a path
is genuinely per-coach rather than per-service, forward the coach's Supabase
bearer instead.

Separately, same file: `BASE_URL` falls back to
`https://hos-personalization-api.onrender.com` — a dead Render host. If
`PERSONALIZATION_API_URL` is ever unset, this fails against the wrong service
entirely. Make the fallback the Cloud Run URL or throw.

**3. `entropy/website/src/app/journey/graduation/page.tsx:45`**

Browser-side `fetch` POSTing to
`/api/v2/marketplace/protocol/{protocol_id}/complete` with only
`Content-Type`. 401s after the flip, and **also silently** — the call sits in a
`try { … } catch {}` with an empty handler, so protocol graduation just stops
recording with no sign.

Fix: proxy it through a Next route handler holding the service key, or attach
the member's Supabase bearer. Duplicated at
`entropy/website-origin/src/app/journey/graduation/page.tsx:45` — fix both or
confirm which tree deploys.

#### Verified safe

| Caller | Mechanism | Notes |
|---|---|---|
| Flutter app | Supabase bearer, central per-service helper | `entropy_service.dart:124`, `task_reminder_api_service.dart:27`, `lab_document_service.dart:15`, `consistency_service.dart:74`, `personalization_api_client.dart` |
| `hos-messaging-service`, rest | `get_p_headers()` | `log_writer`, `meal_routes`, `media_routes` |
| `hos-admin-dashboard` | — | **No call sites** to any of the 91 endpoints. Uses `admin_*` routes (own `X-Admin-Key` check) and Supabase directly |
| `hos-notification-system` | — | **No call sites.** Earlier apparent hits were vendored `site-packages` |
| Empty/garbage bearer | 401, not 500 | `verify_jwt_token` catches `InvalidTokenError` → clean 401 |

An earlier pass flagged ~85 "bare" Flutter call sites. Those were path
**constants** and doc comments, not requests; every real request goes through a
helper that attaches the bearer. Recorded here so the number is not
rediscovered and re-panicked over.

#### Two risks to plan for

**Brute-force lockout — WRONG, corrected 2026-10-02 by testing production.**

The risk below cannot occur. HTTP strips leading and trailing whitespace from
header values (RFC 7230), so `Authorization: Bearer ` arrives at the server as
`Bearer`. That fails `startswith("Bearer ")`, the JWT branch is skipped entirely,
and `verify_jwt_token` is never called — so no brute-force attempt is ever
recorded. Verified against the live API: `Bearer ` returns 200 (pre-flip),
`Bearer not.a.jwt` returns 401 and does count, which is correct.

Consequences: the Dart change is a tidiness fix, not a lockout fix, and does
**not** need to ship in the same release as the flip. The `verify_jwt_token`
empty-token guard stays — it is correct and cheap — but it is defensive, not
load-bearing, since the wire cannot deliver the input it guards against.

The original (incorrect) reasoning is kept below so the correction is legible.

~~**Brute-force lockout.** `task_reminder_api_service.dart:28` and
`lab_document_service.dart:15` build the header unconditionally:~~

```dart
'Authorization': 'Bearer ${_token ?? ''}'
```

Signed out, that sends a literal `Bearer ` with an empty token. Today it is
ignored. After the flip each one is a **recorded failed attempt** against the
client IP in `_brute_force_protection`, which escalates to 429 — and the 429
hits every request from that IP, including the legitimate signed-in traffic
behind the same NAT. Fix both to omit the header when the token is null, the way
`entropy_service.dart:125` and `consistency_service.dart:75` already do. Do this
**in the same release as the flip**, not after.

**The flip is quiet, so watch logs not error rates.** Two of the three breakages
above are swallowed by empty catch blocks, and the Flutter services mostly
degrade to a 401 the UI already tolerates. An error-rate dashboard will look
fine while behaviour quietly worsens. The signal is
`auth.no_credentials` and `auth.service_key_mismatch` in Cloud Logging — both
already emitted. Put a count of those on a dashboard **before** flipping, so
"zero" means something.

### 3a. `delete_meal` has no auth dependency

`hos-personalization-api/app/api/checkin_routes.py:502`

Still worth fixing, but understand what it is: with §3.0 outstanding this is a
**consistency** fix, not a security one — all three siblings are equally open in
production today. It becomes a security fix the moment `ENABLE_AUTH` is `True`,
which is why it ships in the same PR.

Its siblings both carry the gate; this one carries nothing:

| Line | Endpoint | Gate |
|---|---|---|
| 465 | `POST .../nutrition/meal` | `require_user_or_service` + `verify_user_authorization` |
| 484 | `PATCH .../nutrition/meal/{meal_id}` | `require_user_or_service` + `verify_user_authorization` |
| **502** | `DELETE .../nutrition/meal/{meal_id}` | **none** |

Add the same two lines, so it reads exactly like `patch_meal`:

```python
@router.delete("/{user_id}/{checkin_date}/nutrition/meal/{meal_id}", response_model=NutritionLog)
async def delete_meal(
    user_id: str,
    checkin_date: str,
    meal_id: str,
    caller: Optional[str] = Depends(require_user_or_service),
):
    """Remove a meal from nutrition_log. Recomputes daily_totals."""
    if caller:
        verify_user_authorization(caller, user_id)
    service = CheckinService()
    return await service.delete_meal(user_id, checkin_date, meal_id)
```

**This needs a paired change, in the same PR.**
`hos-messaging-service/app/api/meal_routes.py:159` `_delete_meal_from_api`
sends only the forwarded bearer and no service key:

```python
headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
```

It runs inside `_write_meal_background`, whose `except` only logs a warning. So
after 3a, an app request that arrives without a valid bearer would fail
**silently** on the replace path — the old meal stays and the new one is added,
double-counting the day. Change it to layer on top of the service key, the way
`log_writer.remove_meal` already does:

```python
headers = get_p_headers(auth_token)
```

`get_p_headers` (`app/core/config.py`) already sets `X-Service-Key` and adds
the bearer when given one, which is exactly the required semantics.

**Tests (personalization repo):** delete with no credentials → 401; with a
bearer belonging to another user → 403; with the service key → 200. The third
is the one that proves the messaging service still works.

### 3b. Gate every endpoint that trusts a `user_id` it was handed

Build one dependency in a new `app/core/auth.py`, modelled on
`hos-personalization-api/app/core/auth.py:501` `require_user_or_service`:

```python
def member_or_service(
    authorization: Optional[str] = Header(None),
    x_service_key: Optional[str] = Header(None, alias="x-service-key"),
) -> Optional[str]:
    """Returns a verified user_id (member bearer), or None (trusted service).
    Raises 401 with neither. Never trusts a user_id from the body."""
```

Then each route resolves the subject the same way, and **a member bearer wins
over whatever the body said**:

```python
user_id = caller if caller else payload["user_id"]
```

The constant-time service-key compare already exists at
`app/api/messaging_admin_routes.py:41` (`_service_only`) — move it into the new
module rather than writing a second one, and leave `messaging_admin_routes`
using it from there.

| Line | Endpoint | What an anonymous caller can do today |
|---|---|---|
| `main.py:72` | `GET /api/history/{user_id}` | Read any member's conversation |
| `main.py:86` | `GET /api/sessions/{user_id}/active` | Read/create a session for anyone |
| `main.py:103` | `POST /api/sessions/{user_id}/new` | Start a session for anyone |
| `main.py:122` | `GET /api/sessions/{user_id}` | List anyone's sessions |
| `main.py:131` | `GET /api/sessions/{user_id}/chat/{chat_id}/messages` | Read a full transcript |
| `main.py:152` | `GET /api/history/{user_id}/date/{date_str}` | Read archived days |
| `main.py:160` | `GET /api/history/{user_id}/chat/{chat_id}` | Read an archived transcript |
| `main.py:172` | `GET /api/history/{user_id}/all` | Read every archived session |
| `main.py:180` | `POST /api/context/{user_id}/refresh` | Bust anyone's cache |
| `main.py:188` | `GET /api/context/{user_id}` | Read health, plan, tasks, timezone, meals |
| `main.py:258` | `POST /api/chat` | **Write to any account — see below** |
| `main.py:299` | `GET /chat` | Serve the UI that drives the above |
| `main.py:331` | `POST /api/link-sunshine` | **Delete activations and bind a conversation to any user_id** |
| `activation_routes.py` | `POST /activate/sunshine` | Register any user_id for iMessage |

`POST /api/chat` is the worst of them because `dispatch` hardcodes
`can_write=True` (§3c). An anonymous caller with a user id can log and delete
that member's meals, set their weight and water, read the day back — and ask
for a vitals link, which comes back **working** in the JSON response and is
then full read/write on that member's vitals page for seven days.

`/api/link-sunshine` and `/activate/sunshine` get gated too — **and this is not
because Sunshine matters.** It does not; nothing uses it. They get gated because
both write and delete `imessage_activations` rows for an arbitrary `user_id`,
and that table is the single thing the **Sendblue** path treats as proof of
identity (`sendblue_webhook._get_activation_by_phone`). An unauthenticated write
into it is an unauthenticated write into Sendblue's trust root, whatever the
endpoint is named. Gate them; do not delete them (§1.2b).

Callers afterwards, and what each presents:

| Caller | Credential | Change needed |
|---|---|---|
| `chat.html` | the Supabase bearer it already holds (`supabaseToken`) | send it on the chat/session/history/context calls too — it already sends it elsewhere |
| `scripts/assistant_e2e.py` | service key from env | add the header; `--user` stays, since a service caller may name a member |
| `tests/test_chat_sessions.py` | service key fixture | add the header |

**Not in scope, deliberately:** `/api/meal/*` and `/api/media/*` are used by the
shipped app and take the same shape. They forward a bearer to the
personalization API, which does enforce `require_user_or_service` on the
endpoints they hit — so the gate exists one layer down. Tightening them means
an app release, which is a separate piece of work. Record it; do not start it
here.

### 3c. Stop hardcoding `can_write=True`

`app/services/message_dispatch.py:199`

```python
reply, _urls = await assistant.run(
    user_id, text, history,
    ctx=user_ctx, can_write=True,
```

`log_writer.py`'s module docstring states the rule this breaks:

> any future caller that cannot establish identity from its channel must pass
> False and get the link tools instead

`dispatch` is called by `sendblue_webhook` (which did resolve an activation),
`sinch_webhook`, `sunshine_webhook`, and `/api/chat` (which resolved nothing).
It passes `True` for all four.

Add `can_write: bool = False` to `dispatch`'s signature and thread it to
`assistant.run`. Who passes `True`:

| Caller | `can_write` | Why |
|---|---|---|
| `sendblue_webhook` | `True` | Resolved `from_number` → an active activation row, which exists only because an emailed OTP was proven |
| `/api/chat`, member bearer | `True` | The token *is* the member, and `user_id` comes from it (§3b) — stronger than the handset |
| `/api/chat`, service key | `True` | A caller holding a server secret is not a forwarded link; this is what lets `assistant_e2e.py` test the write path |
| `sinch_webhook`, `sunshine_webhook` | `True` | Unused in production, but they do resolve an activation; keep them honest rather than special-cased |
| anything else | `False` | Link tools only |

Note what this means in practice: **the change does not alter behaviour for a
real member texting in.** Their `True` was always justified — by the activation
row, not by the hardcode. What it removes is `True` for a caller that
established nothing, which after §3b cannot reach `dispatch` at all. The value
is in making the rule explicit so the next caller has to state its case.

### 3d. Test the `can_write=False` invariant

There is no test for it today. The design's claim is that two independent
layers must both fail before a write escapes, so test both:

1. `tools_for(False)` contains none of `_WRITE_TOOLS` — assert against the set,
   not a hardcoded list, so a tool added later is covered automatically.
2. `execute(name, …, can_write=False)` returns an `error` for **every** member
   of `_WRITE_TOOLS`, parametrised over the set, and writes nothing.
3. `dispatch(..., can_write=False)` reaches `assistant.run` with `False`.

### 3e. Proactive reminders send nothing in production

Not a cleanup. A feature that is off and does not say so.

`app/services/reminder_scheduler.py:15` imports `get_sinch_client`, and line 416
is the only client it ever builds:

```python
sunshine = get_sinch_client() if settings.SINCH_APP_ID else None
```

`SINCH_APP_ID` is **not set in the production Cloud Run service** — the env has
`SUNSHINE_*` and `SENDBLUE_*`, no `SINCH_*` at all. So `sunshine is None`, and
all three send sites (lines 464, 482, 501) are skipped. The morning brief, the
task reminder and the evening check-in compute their content, write their
session rows, and send nothing.

This is the premise Sendblue was adopted for. From `sendblue_client.py`'s own
docstring:

> Sendblue inverts that — it sends from a number we own to any number that has
> consented, so Entropy can start the conversation. **That is the entire premise
> of the proactive nudge layer.**

The scheduler never got repointed. Changes:

1. Build the Sendblue client when `SENDBLUE_ENABLED`, and resolve the
   destination with `get_or_create_conversation(user_id)` — which for Sendblue
   returns the member's E.164 and **already enforces consent and opt-out**
   (`sendblue_client.py`, the `messaging_consent_at` / `messaging_opted_out_at`
   checks). Do not bypass it.
2. The three send sites call `send_rich(number, content)`. Sendblue's
   `send_rich` already flattens the same `content` dict the AMB clients take, so
   the content builders do not change.
3. Rename the local `sunshine` variable. It is the one-word reason this went
   unnoticed: the variable says Sunshine, the function says Sinch, and the
   channel is neither.
4. Leave the Sinch fallback in place behind `SINCH_APP_ID` (§1.2b) — unused, but
   it costs one branch.

**Do this behind a flag and send to one number first.** This is the only change
in the whole spec that starts sending messages that are not being sent today; a
scheduler bug here reaches every consented member at once, unprompted. A dry-run
mode that logs the recipient and body without sending is worth the half hour.

**Also:** `app/services/expert_relay_service.py` is a three-line stub that
returns `"Sent to expert."` and sends nothing, with `EXPERT_RELAY_ENABLED=true`
in production. Nothing calls `relay_to_expert` today, so it is harmless — but it
is a function whose only behaviour is to claim success. Either implement it on
Sendblue or make it raise, so wiring it up later cannot silently lie to a
member.

**Phase 1 gate:** the three §3d tests green, the three §3a tests green, a manual
check that a real text from a bound handset still logs a meal end to end, and —
for 3e — one scheduled reminder observed arriving on a real handset.

---

## 4. Phase 2 — correctness

### 4a. `confirm_meal` deletes before it inserts

`app/services/log_writer.py:377`

```python
if pending.get("replace_id"):
    gone = await remove_meal(...)      # destructive, first
    ...
out = await _post_meal(...)            # additive, second
```

If `_post_meal` fails, the old meal is gone and nothing replaced it. The member
is told only "could not save the meal" — nothing says their existing entry has
already been deleted. A retry does recover (the pending draft survives and
`delete_meal` is idempotent), but a `discard_meal` at that point loses the meal
permanently with no record that it existed.

Invert the order: post the new meal, then remove the old one.

- A failed post now loses nothing and the draft still stands.
- A failed remove leaves a duplicate — visible to the member, fixable by
  `remove_meal`, and reported as such — instead of a hole, which is neither.

Return a distinct shape for the duplicate case so the model tells the truth:
`{"logged": True, "replaced": None, "warning": "the old entry is still there"}`.

**Tests:** post fails → old meal intact, pending intact, error returned; remove
fails → new meal logged, warning returned, both entries present.

### 4b. The OTP cap does not cap OTPs

`app/services/onboarding.py:588`

The wall sits *below* the email branch:

```
count += 1
if stage == "awaiting_code":  ... new email → _send_code → return   # no cap
e = _EMAIL_RE.search(text)
if e:                          _send_code(email) → return           # no cap
if count > MAX_UNVERIFIED:     wall                                 # only reached with no email
```

So a number that includes an email address in every message never hits the
wall. `_send_code` uses `should_create_user: True`, so each send also creates an
`auth.users` row. The module docstring promises "five messages before
verification, then one message explaining the wall, then silence"; a caller who
always sends an address gets neither the wall nor the silence. Supabase's own
rate limit is the only brake today.

Two changes:

1. Move the `count > MAX_UNVERIFIED` check **above** the `awaiting_code` branch,
   so it governs every path.
2. Add a resend cooldown keyed on `code_sent_at` (60s is enough) so a single
   number cannot drive repeated sends inside the cap either.

**Tests:** a 6th message containing an email gets the wall, not a code; a
resend inside the cooldown is refused with a message that says why; a legitimate
first email still gets a code.

---

## 5. Phase 3 — documentation that is wrong

One of these is a live prompt bug and is the reason this phase is not last.

### 5a. `get_my_history`'s note ships to Gemini and is false

`app/services/assistant_tools.py:673`

```python
"note": "Class logs only. There is no history for water, sleep, weight or meals.",
```

This goes into the model's context as a tool result. `get_logged_day` accepts
any day, so the assistant *does* have history for water, weight and meals, and
this note actively discourages it from looking. Fix the text to point at
`get_logged_day` for any past day. Same for the parallel claim in the
`get_my_history` **declaration** description.

### 5b. `assistant_tools.py` module docstring

Written before the write tools existed and now contradicts the file beneath it:

- "So the assistant never logs anything" — it does, via seven write tools.
- "There is no vitals endpoint" / "`hos-personalization-api` has no
  `GET /vitals/{date}`" — `vitals_routes.py:933` is exactly that.
- "there is no read tool for water, sleep, weight or nutrition" — `get_logged_day`.

Rewrite to describe the three kinds of tool that exist (link, read, write) and
keep the one part that is still true and still load-bearing: why a link cannot
carry authority, and why writes are gated on `can_write`.

### 5c. `log_writer.py` module docstring

Grounds the entire `can_write` security argument in a mechanism deleted in
`dd084e3` ("sendblue: drop the pairing shortcut, one way in"):

> that row exists only because the member, signed in on the web, was shown a
> pairing code and chose to text it from that handset

Identity now rests on an emailed OTP proving control of the address, with the
handset proving itself by returning the code. Reground the argument there. The
conclusion does not change; the reason does, and a security argument citing a
removed mechanism is worse than none.

### 5d. The rest

| What | Where | Says | Should say |
|---|---|---|---|
| Module docstring | `message_dispatch.py:1` | "used by both Twilio and Sunshine webhook handlers" | Sendblue, Sinch, Sunshine, and the chat endpoint |
| Channel table | `CLAUDE.md` | "chat UI + Sunshine are the active channels"; SendBlue listed for expert relay only | **Sendblue is the only channel.** Sinch/Sunshine retained but unused; Twilio gone |
| Channel rationale | `sendblue_client.py:1` | "gated behind `SENDBLUE_ENABLED` and is a test channel … not a declared replacement for Sinch" | It is the replacement. The kill switch no longer falls back to anything — say so |
| Opt-out copy | `message_dispatch.py` DEACTIVATE | "unsubscribed from HolisticOS reminders" | Entropy wording, matching the Sendblue webhook's |

Two of these are the ones that cost real time on this review: `CLAUDE.md` sent
me looking for an active Sunshine channel, and `sendblue_client.py`'s "not a
replacement for Sinch" is why the scheduler still pointing at Sinch (§3e) read
as deliberate rather than as a gap.

The DEACTIVATE copy is unreachable in practice — the Sendblue webhook intercepts
STOP before dispatch sees it — so fix the wording and leave the path.

---

## 6. Phase 4 — schema reconciliation

The live database has two things no migration creates. Both are written by
`onboarding.py`, so a fresh environment rebuilt from `hos-energy-app/supabase/migrations/`
breaks at the name step.

| Object | Live | In a migration |
|---|---|---|
| `messaging_onboarding.display_name` | present (`text`) | **no** |
| `stage` CHECK includes `'awaiting_name'` | yes | **no** — the file's CHECK omits it |

New file, `hos-energy-app/supabase/migrations/20261002_messaging_onboarding_name.sql`,
idempotent and matching live exactly:

```sql
ALTER TABLE public.messaging_onboarding
  ADD COLUMN IF NOT EXISTS display_name text;

ALTER TABLE public.messaging_onboarding
  DROP CONSTRAINT IF EXISTS messaging_onboarding_stage_check;

ALTER TABLE public.messaging_onboarding
  ADD CONSTRAINT messaging_onboarding_stage_check CHECK (
    stage IN ('new','awaiting_name','awaiting_email','awaiting_code','verified','blocked'));
```

Then **do not assume those were the only two.** Diff `information_schema.columns`
and `pg_constraint` against the migration files for every table this feature
touches, and add catch-ups for anything else that drifted:

`messaging_onboarding`, `imessage_activations`, `vitals_links`, `action_tokens`,
`assistant_access_requests`, `sendblue_inbound_handles`, `user_daily_logs`,
`user_profiles` (the `messaging_consent_at`, `messaging_consent_source`,
`messaging_opted_out_at`, `phone_number`, `vitals_token`, `vitals_token_at`
columns), `daily_checkins.nutrition_log`.

Record the result in this document even where nothing drifted, so the next
person does not repeat the diff.

---

## 7. Phase 5 — housekeeping

### 7a. Retention

Nothing deletes from either table. Both are tiny today (9 and 3 rows) and both
grow per-message or per-link forever.

| Table | Growth | Rule |
|---|---|---|
| `sendblue_inbound_handles` | one row per inbound message | delete `created_at < now() - interval '2 days'` — the migration's own comment says one day; two is safer against a long redelivery window |
| `vitals_links` | one row per mint, and `_follow_up_link` mints on nearly every write turn | delete where `expires_at < now() - interval '30 days'` or `revoked_at` is older than that |

Prefer `pg_cron` in Supabase over a new endpoint: both tables are server-only
with no policies, and a cron job needs no auth surface. Failing that, add to the
personalization API's existing `cron_routes.py`, which is already
`CRON_SECRET`-protected.

### 7b. `_PHONE_LOCKS` grows without bound

`app/api/sendblue_webhook.py` — one `asyncio.Lock` per phone number, never
removed. `_SEEN_LOCAL` immediately above it already runs a TTL sweep; prune
`_PHONE_LOCKS` in the same pass, skipping any lock that is currently held.

### 7c. A crashed turn is permanent silence

`_first_delivery` inserts the `message_handle` *before* processing, so a turn
that raises is never retried — Sendblue's redelivery is discarded as a
duplicate and the member gets nothing, with no record of why. `_process_in_order`
already catches and logs the exception; have it also delete the handle row (and
drop it from `_SEEN_LOCAL`) so the redelivery can land.

Keep the current behaviour for a turn that *completed* — that is the bug the
dedupe exists to fix, and it must not regress.

### 7d. Small

- `assistant_access_routes.py` — `TEAM_INBOX = "owner@example.com"` is
  hardcoded. Move to an env var with that as the default.
- Delete the `hos-mvp\hos-personalization-api` checkout (Sept-18 @ `7d6aab8`,
  missing `action_routes.py`, `vitals_routes.py` and
  `assistant_access_routes.py` entirely). Two trees for one repo is how a fix
  gets written against the wrong one.

---

## 8. What is explicitly not in this spec

- **Tightening `/api/meal/*` and `/api/media/*`.** Used by the shipped app, and
  the personalization API enforces authorization one layer down. Needs an app
  release; separate work.
- **Moving migrations to the owning services.** Decided against (§1.2).
- **Deleting the Sinch and Sunshine code.** Decided against (§1.2b). The files
  stay; only the live routing moves to Sendblue (§3e). Revisit if a second
  channel is ever genuinely ruled out — at which point `message_dispatch`'s
  `send_fn` indirection, `activations.channel`, and three clients collapse into
  one, which is a real simplification but not this week's.
- **Anything about Sendblue's sandbox or the manual access-request flow.** The
  waitlist in `assistant_access_routes.py` is a correct response to a real
  platform limit; it changes when the line moves to a paid plan, not before.
- **The `/a/` deep-link gap** from `2026-09-30-messaging-action-layer.md` §Known
  gaps. Still open, still the largest product gap, and unrelated to this work.

---

## 9. Order of work

```
PR 0  (personalization)               Phase 1 §3.0 — ENABLE_AUTH
      └─ audit callers FIRST (no-traffic revision), fix each gap,
         then flip, then delete the branch. Nothing else matters
         until this lands: 94 endpoints are open without it.
PR 1  (messaging + personalization)   Phase 0 + Phase 1 (3a–3d)
      └─ 3a and its paired meal_routes change MUST land together
PR 1b (messaging)                     Phase 1 §3e — scheduler onto Sendblue
      └─ separate, flagged, one number first: the only change that
         starts sending messages nobody is receiving today
PR 2  (messaging)                     Phase 2
PR 3  (messaging)                     Phase 3
PR 4  (hos-energy-app)                Phase 4
PR 5  (messaging + supabase)          Phase 5
```

Both services auto-deploy on merge to `master` (regional Cloud Build triggers in
`us-central1`), so each PR reaches production on merge. PR 1 should be merged
when someone can watch a real text through the loop afterwards.
