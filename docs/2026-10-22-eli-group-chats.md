# Eli group chats

An iMessage group with Eli's number in it, for a couple, a family, friends or
one club. A Plus feature. Built 2026-10-22 on `feat/eli-groups` in three places:

| Piece | Where |
|---|---|
| Schema + RPCs | hos-energy-app `supabase/migrations/20261108_eg1_eli_groups.sql`, `20261108_eg2_eli_group_sharing.sql` (both APPLIED to flowly 2026-10-22) |
| Group routing, joining, Eli's group answers | this repo, `app/services/eli_groups.py`, `app/api/sendblue_webhook.py` |
| Start / invite / join UI | hos-energy-app `lib/core/services/eli_groups_service.dart`, `lib/presentation/screens/eli/eli_groups_screen.dart` |

## What a member gets

- **Personal chat stays as it was.** The 1:1 thread with Eli is untouched.
- **Any number of group chats.** Couple, family, friends, and one per club.
- **Anyone in the group can talk to anyone.** Eli reads everything and replies
  when someone says its name, or follows up right after Eli answered them.
- **Personal questions go to the personal thread.** "Eli, how did I sleep?" asked
  in a group gets the full answer in the asker's own thread. The group sees only
  "Answered you in our own thread, sam."

## Who can do what

| Action | Who |
|---|---|
| Start a group | Plus (`fn_can_create_club()`). A club group also needs club membership. One open group per club. Up to 10 open groups per owner. |
| Invite | A Plus member who is already in the group. The invite is a code: the invitee texts `JOIN K7Q2XA` to Eli. |
| Join | Anyone who has the code, guests with no account included. Club groups are club members only, from a handset linked to their account. |
| Pause | The owner's Plus lapses → Eli stays quiet in the group (one notice a day at most) and codes stop working. |
| Leave | `STOP` in the group (Eli ignores that person from then on) or Leave in the app. The owner leaving closes the group. |

**Why a code and not "Eli texts your mum":** texting the code is the invitee's
own consent. Eli never sends a message to a number that didn't ask for it,
which matters more on Sendblue than anywhere else (spam reports put the number
at risk).

## What Eli knows in a group

Two tiers (migration eg2, `eli_group_members.share_health`, per member per group):

| Tier | What | Who |
|---|---|---|
| Everyone | username; clubs two or more people here share; challenges two or more share, with the rules in words ("water every day; ends 2026-10-27"), done today, days counted, rank | always: the people in those clubs and challenges already see it |
| By choice | goals, today's plan progress, today's sleep/recovery/HRV/RHR/steps/strain, and the last 7 days from `trends.summarise` (with coverage and "vs their usual") | only members who switched it on for THIS group |

- Switch: the app's group card ("Share my health here", `fn_eli_group_set_sharing`),
  or "Eli, share my stats here" / "Eli, stop sharing my stats" in the group.
  Guests (no account) have nothing to share.
- Routing (`route()`, flash-lite): `write` (log, remind, change) always goes to
  the sender's own thread through the normal 1:1 dispatch; `own` (their own
  data) is answered in the group only if they share, otherwise in their own
  thread; `group` is answered in the group. If routing fails, it falls back to
  `own`.
- Names are `user_profiles.username`. Eli never uses `display_name` (that column
  holds real legal names) and never shows phone numbers. Eli has no tools in a
  group.

## Testing locally: scripts/simulate_eli_group.py

The simulator runs a real `eli_groups` row (`sendblue_group_id` 'sim-...') with
real accounts, clubs, challenges and health, and nothing is texted. Members get
stand-in numbers that only the script resolves.

    python scripts/simulate_eli_group.py --env ../hos-messaging-service/.env         --a <owner uuid, Plus> --b <member uuid> --share a,b
    > a: Eli who's ahead on Water?
    > b: Eli, share my stats here
    > /context

- **Offline (default):** no model call. The reply is replaced by the context Eli
  would answer from.
- **`--live`:** real Gemini routing and replies, and the real 1:1 assistant for
  personal questions (writes refused unless `--allow-writes`).
- **`--reset`:** deletes the simulated group.
- **The local .env needs `PERSONALIZATION_SERVICE_KEY`**, or the 7-day trends
  return 401.
- **Git Bash:** prefix with `MSYS_NO_PATHCONV=1`, or `/context` passed with
  `--say` becomes a Windows path.

Pair used on 2026-10-22: `thoughtful_summit` (2c646567…, Plus, Home Team) and the
App Review demo account `hardy_guardian` (1b912632…). They share the Water challenge.

## Sendblue: two ways the iMessage thread comes to exist

The groups API is beta. Creating a group from our side needs a higher Sendblue
plan. Responding in a group someone added the number to works on lower plans.
`SENDBLUE_GROUP_CREATE` picks the mode:

- **On:** when the first invitee joins, Eli calls `/api/send-group-message` with
  everyone's numbers and stores the returned `group_id`. Later joiners are added
  with `/api/modify-group`, which needs iMessage; an SMS number is told so and
  not added.
- **Off (default):** the owner gets a text "X joined, start a group in Messages
  with them and this number". The group's first message arrives with an unknown
  `group_id`. `adopt()` binds it to the owner's pending group whose joiners are
  all present. With no pending match, a Plus member in the thread gets a new
  'friends' group. With no Plus member, the group is marked 'unsupported' and Eli
  says so once.

## Switches

| Env (messaging) | Default | Effect |
|---|---|---|
| `ELI_GROUPS_ENABLED` | false | Off: group messages are ignored and JOIN codes fall through to onboarding. Before this change, a group message was answered privately as if it were 1:1. |
| `SENDBLUE_GROUP_CREATE` | false | See above. |
| `ELI_GROUP_DAILY` | 200 | Eli's replies per group per UTC day. |

## Open before turning it on

1. Ask Sendblue which plan the account is on and whether groups are enabled. Capture one
   real group webhook payload, because the docs show no group example (how
   `from_number` and `participants` look in a group).
2. ~~Apply the eg1 migration.~~ Done 2026-10-22, with eg2.
3. Set `ELI_GROUPS_ENABLED=true` on a test revision; walk the adoption flow with
   two phones.
4. App release with the Eli group chats screen.

## In the app: challenge chats, club chats, group chats, DMs (eg3)

The app's own chats are one model (`conversations`, `conversation_participants`,
`direct_messages`), drawn by `direct_message_screen.dart`. Eli joins them two ways:

| Way | What happens | Who |
|---|---|---|
| **Tag** `@Eli` in a message | Eli answers that one message, once, as a reply to it | Anyone in the chat, within their own Eli allowance (10 a day free, Plus unlimited) |
| **Add Eli** (chat menu, or the tip card) | Eli answers every message (not a bare "ok", "thanks", emoji) until removed; a system line says who added or removed it | Adding is Plus; anyone in the chat can remove. Paused while the adder's Plus is off. |

**Hints in the chat:**
- A one-time tip card above the composer: "Tag @Eli…, add Eli…", with "Try @Eli" and "Add Eli".
- The composer's placeholder says "Message, or @Eli to ask Eli".
- Typing "@", "@e" or "@el" offers "@Eli: ask Eli about this message".
- With Eli added, a line reads "Eli is in this chat and answers every message", with a Manage button.
- While Eli is working, the line reads "Eli is thinking…".

**Flow:** the app sends the message as always, then calls `POST /api/eli/chat-reply
{conversation_id, message_id}` (`eli_chats.py`). The server decides from the database:
- the message is the caller's own, text, and under 5 minutes old
- the caller is still in the chat
- the conversation is not a pending message request (Eli posting there would accept
  the request on the member's behalf)
- Eli was tagged, or added with the adder's Plus still on
- AI consent is on, and the allowance has room
- the message hasn't been answered already

Eli posts as its own account (`00000000-0000-4000-8000-0000000e1100`,
`fn_eli_user_id()`), with `reply_to_id` set to the message it answers and
`attachment_metadata` = `{kind: 'eli_reply', asked_by, mode: tag|added}`. The reply
reaches everyone through the existing realtime stream.

**Privacy:** the same rules as iMessage groups. Clubs and challenges people in the
chat share are always known (a challenge chat's own challenge included). Goals and
health only for someone with `conversation_participants.eli_share_health` on: the
"Share my health here" switch in the Eli sheet, or "@Eli share my stats here".
`write` questions, and `own` questions from someone not sharing, are answered in the
asker's own Eli chat (a new `eli_conversations` row, surface hub). The chat only sees
"Answered you in your Eli chat".

**Push:** an answer Eli posts in the chat pushes everyone in it except Eli
and the asker (who is watching "Eli is thinking"). It skips muted people and
`notification_preference = 'none'`; with `'mentions'`, a person only gets a push
when the answer names them. At most one push per person per chat per minute. It
uses the endpoint the app uses, `POST /api/v1/events/social/message` on
hos-notification-system, with title "Eli in <chat name>", and sends
`X-Service-Token` when `NOTIFICATION_SERVICE_TOKEN` is set (that service's CC-03
is in report mode, so set the token before it moves to enforce). Private answers
and sharing switches push nobody. Verified 2026-10-22: the endpoint answered
200 and returned "undelivered" for an account with no OneSignal device.
