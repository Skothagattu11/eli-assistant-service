# Reminders on iMessage, and the loggable/non-loggable channel split

Status: **spec**. Phase 0 is shipped (`hos-notification-system` 281f39a, inert
behind a flag). Everything else is unimplemented.

Date: 2026-10-02

---

## Constraint: Sendblue is the only channel

Sinch and Sunshine are **not** extended, repaired, or routed to by any of this.
Their clients, webhooks and activation route stay on disk and stay registered —
nothing is deleted — but no work here touches them and nothing new sends
through them.

What that means concretely:

- `reminder_scheduler` is the only live outbound path still importing
  `get_sinch_client`. Phase 4 replaces that import and its 3 call sites with
  `get_sendblue_client().send_message(phone_number, text)`. Nothing else in
  the repo changes channel.
- `activation_routes./activate/sunshine`, `sunshine_webhook`, `sinch_webhook`
  and both clients are left exactly as they are.
- A member is iMessage-reachable only on `channel='sendblue'`. A `sunshine` or
  `twilio` activation is not a Sendblue opt-in and must never be sent to.

### Which rows are actually reachable

4 active `imessage_activations`, and only **2** are Sendblue:

| channel | rows | phone_number | conversation_sid | reachable |
|---|---|---|---|---|
| `sendblue` | 2 | yes | **no** | yes |
| `sunshine` | 1 | yes | yes | no |
| `twilio` | 1 | yes | yes | no |

Two consequences, both already bitten:

1. **`has_active_imessage` had no channel filter** (shipped that way in
   281f39a). It returned True for the sunshine and twilio rows, so flipping
   `route_loggable_to_imessage` would have withheld their push and left them
   with nothing — no push, and no Sendblue path to deliver the replacement on.
   Fixed: the lookup now requires `channel='sendblue'`.
2. **The scheduler skips Sendblue members entirely.** `_run_reminders` does
   `if not conversation_sid: continue`, and Sendblue rows have no
   `conversation_sid` — it is a Sinch concept. So even with `SINCH_APP_ID` set,
   the 2 real Sendblue members would never have received a reminder. Phase 4
   must select on `channel='sendblue'` and address by `phone_number`.

## The problem, in numbers

Every figure here was measured against production, not estimated.

**Push volume is six types.** 76% of all push — ~3.2 of ~4.2 sends per user per
day — comes from the six protocol types, each on its own clock:

| type | users | sends/user/day |
|---|---|---|
| `weight_log` | 93 | 0.56 |
| `evening_movement` | 92 | 0.56 |
| `winddown` | 91 | 0.55 |
| `meal_log` | 92 | 0.52 |
| `workout` | 84 | 0.50 |
| `morning_reminder` | 90 | 0.49 |

**Reminders are for supplements, and they die.** Every member-created reminder
in `user_task_reminders` is a supplement or medication — `Vitamond`,
`Vitamind3`, `D3 and K2`, `Finastride`, `Zinc`, `Zinc supplement` — all with
`apply_to_recurring = true`. **1 of 21 is active.** The 14 bound to a plan task
(`CPT_` prefix) are excluded from `rearm_recurring_reminders` by design, because
plan generation is supposed to own them; so they only survive while that
supplement is in that day's generated plan. Three were attached to task ids
whose name has never appeared in any plan, so they could never re-arm at all.

Nobody who typed "Zinc, 9pm, every day" meant "every day the protocol engine
happens to schedule zinc".

**Free-text health data is full of phone-keyboard typos.** `Vitamond`,
`Vitamind3`, `Finastride`, and in `workout_events`: `Strength trainy`,
`Walkinh`. The push title is the raw task name, so a real notification said
"Vitamond". Nothing reads these back to the member.

**iMessage reach is 2.** 4 active `imessage_activations`, of which 2 are
`channel='sendblue'`, against 93 push-reachable members. Any routing rule must
treat push as the default and iMessage as the upgrade, not the reverse.

---

## Taxonomy

Three categories. Two is not enough, and the difference between the first two
is structural rather than cosmetic.

### 1. Loggable metric — iMessage, reply is a **value**

The member reports a number and it lands in the vitals tables and on the
flower. The vitals contract already decides membership via `editable`:

```
sleep      editable=True     loggable
nutrition  editable=True     loggable (meals)
water      editable=True     loggable
weight     editable=True     loggable
activity   editable=False    NOT loggable — device steps
sunlight   editable=False    NOT loggable — measured session
```

**Activity is not loggable and should not be made so.** Steps come from the
phone or a strap; there is no write path, and a typed step count would fight
the wearable reading. A manual *workout* is a different thing and is covered in
category 2 — the distinction is that a workout is an event the member performed
and the wearable may have missed, where steps are a continuous measurement the
device owns.

### 2. Reminder / task — iMessage, reply is **done**

A time and a done-flag. No value, nothing on the flower. Three kinds, and the
third needs a hard boundary:

| kind | examples | may touch protocol/goals? |
|---|---|---|
| `metric` | "log your weight at 7am" | yes — it produces a metric |
| `health_task` | supplements, medication, stretching | yes |
| `personal` | "send that email", "do the laundry" | **no** |

A `personal` reminder must not become a protocol task, must not affect
readiness, and must not appear in vitals. If it leaks into the app's task model
the protocol engine starts scheduling the member's day around their laundry.

**This leak already exists.** `POST /api/v2/entropy/manual-activity` ends with
`classify_activity_name(body.activity_name) or "strength_sessions"`, and
`classify_activity_name("laundry")` returns `None` — so an unrecognised
activity is credited as a strength session and moves a protocol goal. See
Phase 1.

### 3. Non-loggable — push

Not a consolation prize; these are genuinely worse as text. A UV window opening
wants a glance, not a conversation. A badge, a leaderboard move, a club post
are app-world things whose point is the screen they deep-link to.

`activity`, `sunlight`, `spike_activity` readings, `evening_movement`,
`winddown`, achievements, levels, streaks, challenges, club, social,
`weekly_review`, `new_week`.

---

## Design: three digests, not N prompts

Replace per-type scheduling with **one text per window, three windows a day**,
each carrying a log link.

```
Morning     last night's sleep · weight · morning supplements     + log link
Afternoon   meals so far · water · afternoon reminders            + log link
Evening     meals · "did you train?" · evening reminders          + log link
```

**Why this is the whole point:** message count stops scaling with reminder
count. A sixth supplement adds a *line* to the morning text, not a sixth text.
The per-member cap on reminders becomes unnecessary because the budget is
structural — three sends a day, fixed, whatever the member has configured.

It also suits the channel. One text inviting one reply — "182, slept 7h,
chicken and rice" — and the assistant already handles multi-tool turns in a
single round.

The link is already solved: `log_link` and `vitals_link` mint real tokenised
URLs today, and `/v` renders them.

---

## Custom task reminders go to Sendblue, never push

The reminder table already distinguishes member-created reminders from
plan-driven ones:

```python
_NON_PLAN_TASK_PREFIXES = ("custom_", "sun_window_", "meal_", "foundation_", "SUPP_")
_is_plan_task(task_id) -> not task_id.startswith(_NON_PLAN_TASK_PREFIXES)
```

So `custom_`, `foundation_` and `SUPP_` reminders are already a distinct class
that survives plan regeneration, via `rearm_recurring_reminders`. The only gap
is delivery: `fire_due_reminders` posts them to
`hos-notification-system /api/v1/notifications/send`, which pushes.

**Rule:** a reminder whose `current_task_id` carries a non-plan prefix is
delivered on iMessage when the member has an active activation, and is folded
into the digest for its window rather than sent as its own message. It never
pushes for those members.

Plan-driven reminders (`CPT_`) keep their current push behaviour — they belong
to the app's generated day and deep-link into it.

### The app bridge

`/api/v2/entropy/foundation-tasks/{user_id}` (CRUD on `user_foundation_tasks`)
is the app's custom-task concept. An iMessage reminder stays iMessage-only by
default; "promote to an app task" is one POST when the member asks. A
`promoted_task_id` column on the reminder row keeps the link so the two do not
fight.

---

## Phases

### Phase 0 — channel policy *(shipped, inert: 281f39a)*

`notification_policy.py` gained `DeliveryChannel`, `LOGGABLE_TYPES`,
`channel_for`, `push_is_suppressed`; `has_active_imessage` on the Supabase
client, failing closed to `False`. Suppression checked at both the protocol job
and `POST /send`. Gated on `route_loggable_to_imessage`, default `False`.

`LOGGABLE_TYPES` is `{weight_log, meal_log, meal_log_reminder}` — bounded by
the tools that exist, with a test asserting it stays at three so it cannot
drift ahead of them.

### Phase 1 — stop miscrediting activities *(small, independent, do first)*

`entropy_routes.log_manual_activity`: replace
`classify_activity_name(...) or "strength_sessions"` with an explicit
unclassified path. An activity we cannot classify is stored with a null
`goal_id` and credited to nothing, or rejected with a message asking what kind
of training it was. It must not become strength training by default.

No backfill needed: all 4 existing `manual_entry` rows classified correctly —
`Strength trainy → strength_sessions`, `Walkinh → aerobic_minutes` — because the
classifier substring-matches. The fallback has not bitten yet; it is a trap
waiting for the first activity nobody thought of, which is exactly what
"remind me to do the laundry" will be once Phase 3 lands.

### Phase 2 — two tools for endpoints that already exist

Both wrap live endpoints, so this is declaration plus handler:

- `log_sleep` → `POST /api/v1/vitals/{date}/sleep` (`bedtime`, `wakeTime`)
- `log_workout` → `POST /api/v2/entropy/manual-activity`
  (`activity_name`, `duration_minutes`) — which already runs
  `dedup_workout_events`, so a manual run merges with the wearable's rather
  than double-counting. This is the "on top of the device" requirement, and it
  is already satisfied by the endpoint.

Then `sleep` joins `LOGGABLE_TYPES`. Water and weight already have tools.

Both tools read back what they heard — "Vitamin D at 12:30, daily?" — which is
where `Vitamond` and `Walkinh` get caught, at the one moment the member is
still looking.

### Phase 3 — the reminder store

`user_task_reminders` gains:

- `kind text not null default 'health_task'` — `metric` | `health_task` | `personal`
- `channel text not null default 'push'` — `push` | `imessage`
- `promoted_task_id uuid null` — the app task, if the member promoted it

Member-created reminders from iMessage are written with a `custom_`-prefixed
`current_task_id`, which puts them in the path that already re-arms correctly.

Tools: `create_reminder`, `list_reminders`, `cancel_reminder`, `edit_reminder`.
`list` is load-bearing — iMessage reminders do not appear in the app by design,
so it is the member's only inventory.

`edit_reminder` must be able to **detach a plan-bound reminder**, which is the
fix for the 14 dead supplement reminders: moving `current_task_id` to a
`custom_` prefix stops the reminder dying when the supplement leaves the plan.

### Phase 4 — digests, and the repoint

The gate on everything above actually reaching a phone.
`reminder_scheduler._run_reminders` currently:

- builds every send against `sunshine = get_sinch_client() if settings.SINCH_APP_ID else None`,
  and `SINCH_APP_ID` is unset in production, so `sunshine` is `None`
- guards each send with `if sunshine:` but calls `save_session` and
  `update_last_reminder_sent` **unconditionally**

So it records morning briefs, evening check-ins and task reminders that were
never sent. Fixing this is not optional before any of the above ships.

1. `get_active_activations` must select `phone_number` and filter
   `channel='sendblue'`. It currently returns only
   `user_id, conversation_sid, twilio_identity` — so the scheduler has no way
   to address a Sendblue message, and the loop's `if not conversation_sid:
   continue` discards every Sendblue row before it gets near a send.
2. Send via `get_sendblue_client().send_message(phone_number, text)`.
3. Move `save_session` / `update_last_reminder_sent` **inside** the success
   branch.
4. Replace the per-task loop with three digest builders, each assembling what
   is outstanding in its window plus a log link.
5. Apply the same guards push has: waking window 06:00–23:00 local, one
   send per window per member, and a per-(digest, date) sent marker so an
   overlapping loop cannot send twice.

### Phase 5 — flip the switch

Only once a real Sendblue digest has been observed landing:

- `route_loggable_to_imessage = true`
- fold `evening_movement` and `winddown` into one evening push for members
  **without** iMessage (saves ~0.55/user/day across all 93); the digest already
  covers it for members with iMessage

Expected after: activated members go from ~4.2 push/day to ~1.5 push/day plus
3 texts they can act on by replying. Everyone else drops ~0.55/day from the
evening fold alone.

---

## Decisions taken

- **Push is the default, iMessage is the upgrade.** Loggable + no activation =
  push. 89 of 93 members have no activation; reading "loggable means iMessage"
  as an absolute would delete their prompts rather than move them.
- **`has_active_imessage` fails closed.** It decides whether to *withhold* a
  push, so a database error must leave the member with the push they would have
  had, never with nothing.
- **Activation means a verified `imessage_activations` row**, not
  `user_profiles.phone_number` — that column is filled by signup and never
  agreed to be messaged.
- **A type joins `LOGGABLE_TYPES` only after its tool exists.** `workout` and
  `sunlight` stay on push until Phase 2 lands; routing them first would ask a
  question on a channel that cannot take the answer.
- **Sendblue only.** Sinch and Sunshine stay on disk and stay registered;
  nothing here modifies or routes to them. `channel='sendblue'` is the test for
  reachability, because a sunshine or twilio registration never opted into
  Sendblue.
- **The digest replaces individual sends only for activated members.** The 89
  keep their push schedule until the digest has proven itself on the 4.

## Open questions

1. **Digest times.** Fixed local hours, or anchored to wake/sleep like the
   current scheduler? Anchoring is better and the data is already there
   (`ctx.wake_time`, `ctx.sleep_time`), but it means three sends whose times
   move per member.
2. **Empty digests.** If nothing is outstanding, send nothing or send a short
   confirmation? Sending nothing is quieter; sending something proves the
   channel is alive. Leaning toward: skip the morning and afternoon when empty,
   always send the evening.
3. **Reply attribution.** A member replying "182" to an evening digest that
   asked about meals, weight and training — the assistant has to infer which.
   It handles this today for single prompts; a digest widens the ambiguity.

## Not doing

- **Snooze over text.** Doubles the message count to achieve what "later"
  already achieves.
- **Re-nagging.** One text per digest, ever. The message stays in the thread —
  it *is* the persistent reminder. This is where the push pipeline reached 165
  sends of one reminder in 7 days.
- **Rich/interactive iMessage menus.** Sendblue supports some; it is fragile
  and plain text works.
- **Logging activity (steps) by reply.** Covered above — the device owns it.
