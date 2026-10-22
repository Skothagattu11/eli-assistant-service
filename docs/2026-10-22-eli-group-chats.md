# Eli group chats

An iMessage group with Eli's number in it, for a couple, a family, friends or
one club. A Plus feature. Built 2026-10-22 on `feat/eli-groups` in three places:

| Piece | Where |
|---|---|
| Schema + RPCs | hos-energy-app `supabase/migrations/20261108_eg1_eli_groups.sql` |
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

## What Eli may say in a group

- General health and habit knowledge, ideas for the group.
- Challenges that at least two people in the group share, with only those
  people, and only "done today / not yet". These are facts the challenge board
  already shows its members.
- Never one person's own data: sleep, weight, meals, vitals, workouts, plans.
  A classifier (`ROUTER`, flash-lite) sends those to the personal thread. If it
  fails it counts the question as personal, so a wrong guess costs a private
  reply, never data said in front of the group.
- Names are `user_profiles.username`. It never uses `display_name` (that column
  holds real legal names) and never shows phone numbers.
- No tools in groups. Logging or reminders asked in a group go through the
  personal path, so `can_write` only ever runs for the sender's own account.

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
2. Apply the eg1 migration.
3. Set `ELI_GROUPS_ENABLED=true` on a test revision; walk the adoption flow with
   two phones.
4. App release with the Eli group chats screen.
