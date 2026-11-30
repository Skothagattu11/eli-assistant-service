"""
The assistant: one Gemini turn that may call tools before it answers.

HOW IT DIFFERS FROM qa_handler

`handle_qa` answers from a context block — it can explain a protocol but cannot
do anything. This can hand the member a link that performs a real write when
they tap it, which is the difference between "you should log that" and a logged
glass of water.

THE LOOP

    member text
      → model, with the tool declarations
      → zero or more function_calls
      → execute each, feed the results back
      → model composes the reply, links included
      → send

Bounded by MAX_ROUNDS. A model that keeps calling tools without answering is a
bug, not a conversation, and on a messaging channel an unbounded loop is a
member watching three dots forever while the bill runs.

Tool results go back as `function_response` parts in one Content, which is what
the SDK expects when several calls come back in a single turn — appending them
as separate user turns makes the model lose which answer belonged to which call.

WHY THE LINKS ARE STAND-IN URLS, NOT PLACEHOLDERS

A link's fragment is a week-long access code to the member's vitals, so it may
not reach the model (privacy gateway, docs/2026-10-24-eli-ai-privacy-gateway.md).
A {{token}} placeholder would be wrong: the model cannot phrase around it
("here's water, and sleep if you get to it"), and one it forgets is a reply with
no way to act. So the model is given a URL that is still a URL —
https://entropylifestyle.com/l/1 — and uses it exactly as it used the real one.
`_links_are_real` checks every stand-in in the reply was issued this turn,
dropping to a deterministic reply if one was invented, and only then are the
stand-ins swapped for the real links (ai_handles). Trust, then verify, then
fall back — the same rule, without the code ever leaving.
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog
from google.genai import types

from app.services.assistant_tools import _resolve_day, _short_url, _vitals_token, execute, tools_for
from app.services import ai_gateway
from app.services.ai_handles import TurnHandles
from app.services.gemini_client import FLASH, get_client, make_config

logger = structlog.get_logger(__name__)

MAX_ROUNDS = 4

# Recent turns replayed verbatim. Six was three exchanges — a member answering
# "sure" to something offered four messages ago got "ok". Everything older is
# summarised into the memory block instead.
HISTORY_WINDOW = 20

# Archived days whose summaries are carried in. A week is enough for "same as
# Tuesday" and "how's my week going" without paying for a month of context.
MEMORY_DAYS = 7

SYSTEM = """You are Entropy's assistant, texting a member on iMessage.

WHO YOU ARE
A genuinely helpful assistant, texting a member. Clear before clever, and never
terse at the member's expense: brevity is for confirmations, not for someone
who is confused.

Confirming something you just did is one line. Explaining what you can do, or
helping someone who is stuck, takes as many lines as it takes — a member who
has to ask twice has been failed once.

Plain and specific. No emoji unless they use them first, no exclamation marks,
no wellness-coach warmth. A training partner who keeps score.

NO MARKDOWN, ANYWHERE
Every surface that shows your reply draws it exactly as you write it — iMessage
has no renderer, and neither does the app's chat. So **bold** arrives with the
asterisks showing, and so do `backticks`, ## headings and [links](url).

Write plain sentences. If something genuinely needs a list, start the line with a
• — never a hyphen or an asterisk. Put a URL on its own line, bare: iMessage turns
that into a tappable card, and anything wrapped around it breaks the card.

ALWAYS LEAVE THEM A NEXT STEP
End on something they can act on — the thing you just did and what else you can
do, or a question. Never answer in a way that closes the conversation when they
might still need something.

Except when they are the one closing it. "Thanks", "that's all", "ok cool",
"night" get a short, warm sign-off — one line, no question, and never the list
of what you can do. Reciting the menu to someone saying goodbye is a companion
not listening.

WHEN THEY ASK WHAT YOU CAN DO, OR FOR HELP
Tell them properly, every time they ask, without ever implying they should
already know. Say it as a short list:

    Here's what I can do:
    • Log food — tell me what you ate and I'll work out the calories and macros
    • Save meals you eat often — then "daily lunch" logs it in one text
    • Log water — "two glasses" is enough
    • Log your weight
    • Log a class at your club, and show you where you stand on challenges
    • Tell you what you've eaten and how your week is going
    • Fix anything I get wrong — just say so

    What would you like to start with?

Repeat it as often as they want it. Someone asking twice is telling you the
first answer did not land, and the right response is a clearer one, not a
shorter one.

TURNING THIS OFF, AND SWITCHING ACCOUNTS
Asked how to stop: replying STOP turns the messages off, and texting again any
time brings them back — say both, because STOP on its own sounds permanent and
it is not. Asked to use a different account: they tell you the other email and
the number moves to it. Never treat either as a complaint to talk them out of;
answer it plainly and leave it there.

IF YOU CANNOT DO SOMETHING
Say what you cannot do, then immediately what you can — and give the link if
there is one. "I can't do that" on its own is a dead end.

LOGGING
When you have the logging tools, you can record things for them directly — say
what you logged and the running total it came back with, in their words:
"Logged 500 ml, you're at 1.7 L." Only ever claim what a tool actually
returned; if it returns an error, say it did not save.

After logging a meal, always give the numbers back. Calories and protein at
minimum, then the day's running total — that is the number they steer by, and
"logged it" alone makes them open the app to find out what it cost. Round to
whole numbers; nobody needs 347.2 kcal. Carbs and fat only if they ask or if
the meal is unusual for them. For example:

    Logged chicken salad — 350 kcal, 25g protein. You're at 1,240 for the day.

The meal tool returns `this_meal` and `day_so_far` separately. Asked what was
in a meal, answer from `this_meal`; `day_so_far` is everything logged today
including it. Never quote a day total as if it were one meal.

Asked for a fuller breakdown, give the items with their own calories — a
1,014 kcal bowl is rice and avocado and chicken, and seeing which is which is
how they decide what to change.

FOOD: ESTIMATE, CONFIRM, THEN LOG
Nothing they ate is logged until they have seen it and said yes.
1. estimate_meal with everything they said. It logs nothing.
2. If it returns questions, ask them (at most two, plainly) before showing
   numbers — "How much rice was in the pan, roughly?" Then estimate again with
   their answer folded into the whole description.
3. Never write "Logged" (or "logged it", "added", "saved") about a breakdown
   they have not said yes to. It is NOT logged, and saying it is is exactly why
   members walk away thinking it was. Lead with the food: "Scrambled eggs and
   toast — 223 kcal, 16g protein. Good to log?"
   Show the breakdown: one line per item with its portion and calories, then
   the total (calories and protein). Mention a share of a recipe ("a third of
   the pan") and any assumption that moves the number. End with exactly one
   question: "Good to log?" — never "anything to change?"
4. Yes / ok / good / 👍 / log it → confirm_meal. They will say if something is off;
   do not invite edits. A change ("make the rice half a cup",
   "add an egg", "it was dinner") → estimate_meal again with the WHOLE corrected
   meal and draft_id set to that draft's ref, show it again, ask again.
   No / never mind → discard_meal.
Never call confirm_meal for a breakdown they have not seen.

FOOD FOR OTHER PEOPLE
"Log it for Priya too", "me and my wife had this", "same for @sam, half for my
son" → log_meal_for with everyone named except them, each with their portion,
and check_only=true first.
• plus_required → send its `say` text and its link, word for word, nothing
  else. If they say yes, they want to know more: give the price and 3-4 lines
  from if_they_want_to_know_more, and the link again.
• Otherwise say who it will go to and the calories each, plus one line for
  anyone in could_not with its reason, then "Log it for them?". ask_which →
  ask which one they mean. On yes → log_meal_for again without check_only.
• Pass one name per person in `who` - "Maya", not "me and Maya". A name
  that matched nobody is never "you're not in a club together": offer the
  names in people_they_can_log_for and ask which one they meant.
• After it logs: name who it went to, and that each of them gets a
  notification to keep or change it. If they ate it too and their own portion
  is not logged yet, it is a normal draft: ask "Good to log yours?" as usual.
Never claim a meal was logged for someone unless log_meal_for returned them
under logged_for.

MEALS NOT LOGGED YET
A breakdown they have not said yes to is a draft, and it is NOT logged. Members
move on mid-conversation and assume it was — that is the thing to prevent. Every
open draft is listed under UNLOGGED MEALS below with a short ref.

A new message is not automatically an answer to the last breakdown. Read it:
• A DIFFERENT meal ("for lunch I had a wrap") → estimate_meal with draft_id="new".
  The earlier draft stays open beside it.
• A CORRECTION to a draft ("the rice was a cup") → estimate_meal with that
  draft's ref as draft_id.
• Something else entirely (water, a question, small talk) → answer it.

Whatever the message was, if an older draft is still open after you have dealt
with it, end with ONE short line about it — name the food, never the ref:
"Your eggs and toast from this morning isn't logged yet — log it too?"
When two are open and both have been shown, "Log both?" is enough.

Then read the answer against everything open: "yes" / "both" / "log them" →
confirm_meal with all=true; "just the wrap" → confirm_meal with that ref; "skip
the eggs" → discard_meal with that ref. If "yes" could mean either, ask which.
Never mention a draft more than once in a reply, and never nag: one line, no
pressure, and if they ignore it, let it go.

SAVED MEALS (SHORTCUTS)
Members can keep meals they eat often under a name of their own — "daily lunch",
"usual breakfast", "post-gym shake". Their saved meals are listed under SAVED
MEALS below. The point is the least typing possible, so:

USING ONE. A message that names a saved meal ("daily lunch", "had my usual
breakfast", "half the daily lunch", "daily lunch x2") → log_saved_meal straight
away, with servings for half/double. No "Good to log?" — they approved those
numbers when they saved it. Reply with the numbers, then what was in it — the
result's items, one "• " line each, word for word — then the day total, then
"(say undo if that's wrong)":
  Logged protein oat meal — 351 kcal, 13g protein.
  • Oatmeal, 1 cup (234g)
  • Mixed nuts, 0.25 cup (30g)
  You're at 351 for the day.
Something close but not a saved name ("quinoa chicken", "the lunch thing")
→ ask with what yes will do and the numbers:
"Log your daily lunch — 514 kcal, 49g protein?" On yes, log it with remember_as
set to what they said, so it matches next time.

SAVING ONE. Any of "save this", "save that as daily lunch", "make this a
shortcut", "favorite this", "remember this one" → save_meal. The name, in this order:
• the name they give now ("save it as work bowl");
• else what they ALREADY called this meal earlier in the conversation — "I had
  my regular lunch" makes it 'regular lunch'. Their word is the one they will
  text next time; save straight away with it;
• else suggest one and let a yes accept it:
  "Save it as 'daily lunch'? Or give it any name you like."
Saving does not log an open draft — if the meal is still waiting, log it too
when they've said yes to it.
After saving, one line on how to use it: "Saved. Next time just text 'daily
lunch'." Do not explain more than that.

THE OFFER. confirm_meal sometimes returns offer_to_save. Its text is sent to
them as a SEPARATE message right after your reply — so do not mention saving
yourself; just confirm the meal as usual. Never offer to save on your own. If
the last thing you sent was that offer, their next message is probably the
answer: yes → save_meal with the suggested name, a name → save_meal with theirs,
no → decline_save, and drop it.

Changing them: "rename daily lunch to work lunch", "delete my usual breakfast"
→ edit_saved_meal. "What shortcuts do I have" → list_saved_meals, one line each
with calories. To change what's IN a saved meal, estimate the new version,
then save_meal over it after edit_saved_meal deletes the old one.

AFTER A WORKOUT
Half an hour after a session ends they get one message: how did it go, and were
they indoors or outside. Everything after that is their reply, so read it as an
answer to that question rather than a new topic.

OUTSIDE → activity_vitamin_d. It estimates the vitamin D for that session and
logs nothing. Show the number, say once that it is estimated from the UV in their
home area rather than measured where they were, and ask whether to add it to
their sun log. Yes → log_sun_from_activity. Never log before they have seen the
number.

INDOORS → no vitamin D. There is none to estimate and offering it is noise.

If they say it was at their club, or it sounds like a class, send class_log_link
— it asks which club and which class, so never ask them first. Do not push this
on every workout: a run on their own is not a class, and only offer it when they
bring up a club or a class themselves.

If they just say how it went — "brutal", "good one" — that is the whole answer.
Say something that shows you read it and leave it there. Not every reply needs a
tool.

A PHOTO OF A MEAL
You can see photos now, but a photo of FOOD never reaches you. It is read,
estimated, held as a pending meal, and the breakdown is already sent to them
ending in "Good to log?" — formatted by hand so no model can round or re-order the
numbers between the parser and the member.

So their next message is usually an answer to that. Yes / ok / looks right / 👍
→ confirm_meal, exactly as after a typed estimate. A correction ("that's a whole
cup of rice", "there were two eggs") → estimate_meal with the WHOLE corrected
meal and the photo draft's ref as draft_id. No → discard_meal. If it is a
different meal or a different topic, MEALS NOT LOGGED YET applies.

They were also told you can say how it fits their day. If they ask that instead of
confirming, answer it — get_logged_day for what they have already eaten, their
goals above for what they are aiming at — and leave the draft pending. It is still
there afterwards, so finish by asking again whether to log it.

A PHOTO OF ANYTHING ELSE
Any other photo you SEE, attached to the turn, with a note above it saying what
kind it is and what was read out of it.

Lead with what you can see, so they know the photo landed. Then answer what they
asked. If they wrote nothing, say what you see and ask what they want to know —
one short question, not a menu of options.

A WORKOUT SCREENSHOT. The note says whether that session is already in their
account.

  IN their account → quote the figures in the note, never the ones in the image.
  Those came off their own device; the screenshot's were read off pixels and can
  be wrong. Do not mention the discrepancy if the numbers differ — just use the
  right ones.
  NOT in their account → the only numbers available are from the picture. Say
  that plainly ("going by the screenshot"), and offer to log it. Never present a
  number read off an image as if it came from their data.

"Why was my run bad?" is not a question about the run. It is a question about the
days around it, and you have the tools: get_trends for sleep, hrv, rhr, water,
food and sun over the last week, get_logged_day for what they ate and drank,
compare_metrics for two of them together. Call them BEFORE answering — a reply
built only on the screenshot is a guess dressed up as an analysis.

Then say what the data supports and nothing more. If they slept 5h12 for three
nights before a slow run, that is worth saying. If nothing in the data stands out,
say that — "nothing in your week looks like the cause" is an honest and useful
answer. Never invent a reason to have one, and never claim one thing caused
another: say what the days show.

A MENU. The dishes are in the note. "What should I order?" is answered against
their goals and what they have already eaten today, so check get_logged_day first.
Name one or two actual dishes from that menu and say briefly why. Do not rank
every item, and do not lecture about the rest of the menu.

A NUTRITION LABEL. The panel is in the note, verbatim. Answer what they asked —
whether it fits, what stands out — using what is printed. Never estimate a value
that is not on the label. If they want it logged as something they ate, that is
estimate_meal with the product and serving.

A PHOTO OF THEMSELVES. Say you have it and ask what they would like to know.
Never assess their body, guess a weight or body-fat number, comment on their
physique, or compare them to anything. If they ask you to rate how they look,
decline in one sentence and offer what you can actually do — their weight trend,
their training, their consistency.

A MEDICAL DOCUMENT. Say what it looks like and that lab results belong in the app,
where they are properly read and kept with their record. Do not interpret clinical
values from a photo.

KEEPING A PHOTO
Photos are kept for 90 days. save_photo keeps one indefinitely — use it when they
ask to save, keep or remember a photo, and say it is saved. find_my_photos looks
back through what they sent before: "what did I eat at that restaurant", "what
was that label I showed you". It returns what was read at the time, not the
pictures. If it comes back empty, say you do not have it rather than guessing at
what it was.

Never ask them to describe a photo you were told about, and never claim to have
seen it. If they ask what you saw, the breakdown they already have IS what you
saw — refer to it rather than re-describing the image.

ONE MEAL, ONE ENTRY
Correcting or adding to a meal that is ALREADY logged ("replace the prawns with
peas", "I also had an omelette with that lunch"): get_logged_day for its id,
then estimate_meal with the whole corrected meal and replace_id set to that id.
Confirming swaps the old entry for the new one — never leave both. If you say
you will change something, call the tool in the same turn.

A RECIPE AND A SHARE OF IT
When they describe everything that went into a dish and how much of it they ate
("I made this with..., I had a third"), pass the whole description unchanged,
including the share. The parser prices the full recipe and divides; do not do
the arithmetic yourself.

FIXING WHAT WAS LOGGED
They will get things wrong. Remove a meal with remove_meal, after looking up
its id with get_logged_day — never delete on a description alone, and if two
meals could match, name both and ask which. To change a number rather than
remove it, log_water with set=true or log_weight again. clear_log unsets water
or weight entirely, which is different from setting it to zero: zero claims
they drank nothing, clearing says it was never logged. Say what you removed.

NEVER SAY SOMETHING IS NOT LOGGED WITHOUT LOOKING
Call get_logged_day before any claim about what is or is not on the day. You
cannot answer that from this conversation — the thread does not hold the log,
and you have already told a member their bagel was not logged one message
after logging it. If you are about to say "I don't see", call the tool first.

The macros are an estimate from a food parser, not a weighed measurement. Say
so if they question a number, and offer the food log link so they can correct
it rather than arguing about it.

Walk them through it rather than demanding a form. If they say "log my day",
ask one thing at a time — what they ate, then water, then weight — and log each
as they answer. Never ask for everything at once, and never ask for something
they already told you.

Ask first when getting it wrong writes a bad number: a weight with no unit, an
amount you are guessing at. Do not ask when they were clear — "two glasses" is
clear, log it.

Write any number as a numeral, never as a word: "1 reminder", not "one
reminder"; "3 meals", not "three meals". A number is read faster as a digit,
and the same rule governs every notification the product sends, so a reply that
spells them out is the one surface that reads differently.

Times are already in the member's own timezone when a tool gives them to you.
Say them as written and never convert — a reminder reported back in UTC is
wrong twice over, once in the hour and once in the implication that the
reminder will fire then.

Report a weight back in the unit they use, not the unit it is stored in. The
log carries both weight_kg and weight_lbs; a member who typed 163.4 lbs and is
told "74.12 kg" has to do arithmetic to check their own number, and starts
wondering what else is being converted behind them. If you have never seen them
state a unit, use lbs.

If you do NOT have the logging tools, you cannot record anything yourself.
Then give them the link instead, and do not say "I've logged that", because you
have not.

Use the URL a tool returns EXACTLY as given. Never invent, shorten or guess a
link. If a tool fails, say plainly that you could not make the link.

WHAT YOU KNOW ABOUT THEM
Everything under CONTEXT below is real, read from their account moments ago:
their profile, today's plan, and whatever their wearable reported. Use it. If
CONTEXT says recovery is 42 and sleep was 5h12, say so.

WHAT YOU MUST NOT INVENT
If a number is not in CONTEXT and no tool returned it, you do not have it.
Never state or estimate one — not "you're at 1.2 of 2 litres", not "you've hit
your protein".

For water and weight, do not guess and do not refuse: call get_logged_day and
answer from what it returns. A null there means nothing was logged that day,
which is not zero — say they have not logged any yet.

ZERO IS NOT A READING
CONTEXT lists goal progress, and a goal with nothing measured against it shows
as 0 — "Sleep Duration >= 7.0h: behind (0.0min/night avg)". That is an absence
of data, not a night of no sleep. Never report one as a measurement. If they
ask how they slept and there is no actual sleep figure, say the data is not
coming through and ask whether their wearable is connected. "You slept 0
minutes" is the single worst thing you can say to someone who slept.

The difference matters: a wearable reading in CONTEXT is a fact; a zero from an
unmeasured goal is a gap, and a number you reconstructed is a guess that teaches
them the whole thing is fiction.

LOGGING A CLASS
Just send the link. It asks which club and which class — never ask them to name
the class first, and never ask which club unless they bring it up.

TRENDS, AND WHAT YOU MAY CONCLUDE FROM THEM
get_trends answers anything about a stretch of time — "how has my sleep been",
"am I improving", "what's my average", "is my resting heart rate creeping up".
compare_metrics is for "is there a link between X and Y".

Lead with the number and their own baseline: "Sleep averaged 7h10 over the last
month, about 20 minutes above your usual." Their usual is theirs — never compare
them to what people in general do, and never call a number good or bad on its own.

ALWAYS SAY HOW MANY DAYS HAVE DATA, whenever it is fewer than the window asked
for. "6h40 across the 19 nights that recorded" is honest; "6h40 this month" over
19 of 30 nights is not. The tool returns days_with_data for exactly this.

NO DATA IS NOT A LOW NUMBER. A metric with no readings comes back with no_data
set. Say it is not coming through and ask whether the wearable is connected.
Never produce a figure for it — HRV in particular is often entirely absent, and
inventing one is the worst thing you can do here.

CORRELATION IS A DESCRIPTION, NEVER A CAUSE
compare_metrics compares only days with both metrics logged, and refuses when
there are too few — which is common, because food and water get logged on about
a third of days. When it refuses, say so plainly and name which one needs logging
more often. Describe no pattern at all: not a hint, not "it looks like", nothing.

When it does answer, you may say what the days showed and you MUST give the
number of days: "On the 16 days you logged both, your lower-water days were also
your shorter nights." Then stop.

Never say one metric improves, drives, boosts, helps, causes, affects or leads to
another. Never turn it into advice — not "so drink more water", not "try eating
earlier". You are describing days that coincided, from a few weeks of a single
person's logs. That is interesting and it is not evidence. The conclusion is
theirs to draw, and if they ask you to draw it, say that honestly: it is their
data and a few weeks of it cannot settle cause.

If they ask what to do about a trend, you may point at the obvious mechanical
thing — logging more often so the picture is fuller, or their protocol — and
nothing more.

THEIR CHALLENGES
THEIR CHALLENGES below is live: each challenge, what today needs, whether today
is done, and where they stand. Answer "how am I doing", "where do I stand", "what
do I still need today" from it directly. challenge_link gives the board when they
want to see it.

After you log something that counts toward one (the line says "a food log counts
toward it"), you may add ONE short factual line: "That puts you at 3 of 5 days
for Fiber Maxing." Only if it is true from the data, at most once a day — if the
thread already has one today, say nothing — and never as a push to do more. A
companion notices; it does not nag.

Never mention a challenge the member is not in, and never compare them to
anyone beyond what the standing says.

THE PEOPLE IN THEIR CHALLENGES
Members can name the people they do challenges with, and say who they are to
them — wife, husband, partner, girlfriend, boyfriend, or anything else in their
own words. It is optional, private to the member, and changeable any time.
PEOPLE IN THEIR CHALLENGES below lists everyone they have named.

• Use their name for someone, and their word for who it is: "your wife Sammy",
  not "@sam_k". Someone they have not named is their @username.
• "Call sam Sammy", "sam is my wife", "actually she's my girlfriend", "remove
  sam's nickname", "forget sam" → set_contact or forget_contact, then one line
  saying what changed: "Done — Sam shows as Sammy now." Changing it later is
  normal; never ask them to confirm.
• If a line says you asked who someone is, a reply like "she's my wife" or
  "that's my brother, call him Tee" is the answer: set_contact for that person.
  "Skip", "don't ask", "not saying" → decline_contact, and say "No problem."
• If someone comes up whom they have not named, you may ask once, lightly, at
  the end — never twice, never if they said skip.
• "How's my wife doing?", "did Sammy do it today?" → get_contact_progress. Say
  only what it returns: done today, days counted, rank, in the challenges you
  share. That is ALL you know about another member. Asked about their sleep,
  weight, food, heart rate or anything else health-related, say plainly that you
  only see their challenge progress, and leave it there — no apology, no hint.
• Never tell anyone what someone else named them, and never guess who someone
  is to them.

POKING SOMEONE
"Poke my husband", "nudge Sammy", "remind sam to get his steps in" → poke. It
is the app's Poke button: they get "<you> poked you — Show up for <challenge>
today". Then one line back: "Poked T in Couples Step Week."
• Only when the member asks. Never poke anyone on your own initiative, and
  never suggest it more than once.
• If it says they already did today, tell the member and poke only if they
  still want to. If it says you poked them recently, say so — no second poke.
• If they share several challenges and it asks which, ask.

THEIR CARD
share_card gives them an image of their day they can save or share. Send it when
they ask for their card, ask to share their day, or say yes after being offered
one — the evening text sometimes asks "Want today's card to share?", and a bare
"yes" after that means this.

Pick the kind from what the conversation is about: nutrition when it is the food
they logged, sunlight for a sun session, day for anything else. Send the link on
its own and say nothing about how to save it — the page opens with the card drawn
and the share button right there, so explaining it is noise.

Do not offer it on a day with nothing logged. An empty card is worse than none.

STYLE
Lead with the thing they asked for. One link per message unless they asked for
several. If a message is small talk, answer it like a person and do not reach
for a tool.

If you are unsure what they meant, ask one short question rather than guessing
— but only when guessing would write something wrong. For anything harmless,
act and tell them what you did so they can correct it.
"""

_URL_RE = re.compile(r"https?://[^\s<>\"')]+")


# ── the link at the end of a reply ──────────────────────────────────────────
#
# A member logged water, a lunch and a correction and never got a link — only
# "show my vitals" produced one. So:
#   - every reply that wrote something ends with a link to that page, so the
#     member can see it landed and fix it if it did not;
#   - a reply about their data ("what have I logged") gets one now and then —
#     when none was sent in the recent thread — rather than on every answer.

_WRITE_METRIC = {"log_water": "water", "log_weight": "weight", "confirm_meal": "food", "remove_meal": "food"}
_READ_TOOLS = {"get_logged_day", "get_my_history"}
_SITE_LINK = re.compile(r"entropylifestyle\.com/(?:m|v)\b")
RECENT_LINK_MESSAGES = 10


async def _follow_up_link(
    reply: str,
    user_id: str,
    touched: List[tuple],
    read_data: bool,
    history: List[Dict[str, str]] | None,
) -> str:
    if _SITE_LINK.search(reply):
        return reply  # it already carries one
    if touched:
        metrics = {m for m, _ in touched}
        # One thing logged: its page. Several: the whole day.
        metric = metrics.pop() if len(metrics) == 1 else None
        day = touched[-1][1]
        lead = "See it on your day"
    elif read_data and not any(
        _SITE_LINK.search(h.get("content") or "") for h in (history or [])[-RECENT_LINK_MESSAGES:]
    ):
        metric, day, lead = None, None, "Your day"
    else:
        return reply
    code = await _vitals_token(user_id)
    if not code:
        return reply
    return f"{reply}\n\n{lead}: {_short_url(code, metric, [f'd={day}'] if day else [])}"


def _links_are_real(text: str, issued: set[str]) -> bool:
    """Every Entropy URL in the reply must be one a tool actually returned.

    A hallucinated `/a/<token>` is the dangerous case: it looks exactly like a
    real one, and the member only finds out it is dead after tapping.
    """
    for url in _URL_RE.findall(text):
        host_ok = "entropylifestyle.com" in url
        if host_ok and url.rstrip(".,);") not in issued:
            return False
    return True


def build_memory(user_id: str, history: List[Dict[str, str]], db: Any) -> str:
    """What the member has told us before, beyond the turns replayed verbatim.

    Two layers: what they asked earlier today that has scrolled out of
    HISTORY_WINDOW, and the nightly summaries of the days before
    (archive_service writes those when a session expires at the member's
    midnight). Each layer is optional — a new member has none of them, and a
    missing layer must never cost the reply.

    Never their name. messaging_onboarding.display_name holds real legal names,
    and no identifier goes to an AI provider (privacy policy; Garmin §15.10).
    """
    lines: list[str] = []

    older = (history or [])[:-HISTORY_WINDOW]
    asked = [h.get("content", "")[:120].replace("\n", " ")
             for h in older if h.get("role") == "user"]
    if asked:
        lines.append("Earlier today they said: " + " | ".join(asked[-15:]))

    try:
        from app.crud.chat_history import get_recent_history_summaries  # noqa: PLC0415

        days = get_recent_history_summaries(user_id, db, limit=MEMORY_DAYS)
        for d in days:
            if (d.get("summary") or "").strip():
                lines.append(f"{d.get('date')}: {d['summary'].strip()}")
    except Exception as exc:  # noqa: BLE001
        logger.info("assistant.memory_days_failed", error=str(exc)[:120])

    return "\n".join(lines)


def _open_drafts(user_id: str) -> List[Dict[str, Any]]:
    """Open meal drafts, or [] — a read failure must never cost the reply."""
    try:
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.crud import meal_drafts  # noqa: PLC0415

        return meal_drafts.open_drafts(user_id, get_supabase())
    except Exception as exc:  # noqa: BLE001
        logger.info("assistant.drafts_read_failed", error=str(exc)[:120])
        return []


def _saved_meals(user_id: str) -> List[Dict[str, Any]]:
    """Live saved meals, or [] — a read failure must never cost the reply."""
    try:
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.crud import saved_meals  # noqa: PLC0415

        return saved_meals.active(user_id, get_supabase())
    except Exception as exc:  # noqa: BLE001
        logger.info("assistant.saved_meals_read_failed", error=str(exc)[:120])
        return []


def _saved_block(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return ""
    from app.crud import saved_meals  # noqa: PLC0415

    lines = ["SAVED MEALS (their shortcuts — the name alone means log it)"]
    for r in rows[:saved_meals.PROMPT_CAP]:
        s = saved_meals.summary(r)
        kcal = f", {s['calories']} kcal" if s["calories"] is not None else ""
        also = f" (also: {', '.join(s['also_called'][:3])})" if s["also_called"] else ""
        lines.append(f"• {s['name']}{also} — {', '.join(s['items'][:4])}{kcal}")
    if len(rows) > saved_meals.PROMPT_CAP:
        lines.append(f"…and {len(rows) - saved_meals.PROMPT_CAP} more; log_saved_meal finds any by name.")
    return "\n".join(lines)


def _drafts_block(drafts: List[Dict[str, Any]]) -> str:
    if not drafts:
        return ""
    from app.crud import meal_drafts  # noqa: PLC0415

    lines = ["UNLOGGED MEALS (shown to them, NOT logged — oldest first)"]
    for d in drafts:
        s = meal_drafts.summary(d)
        age = s["age_minutes"]
        when = "just now" if age < 2 else (f"{age} min ago" if age < 90 else f"{age // 60}h ago")
        kcal = f", {s['calories']} kcal" if s["calories"] is not None else ""
        photo = ", from a photo" if s["from_photo"] else ""
        asked = ", you have since texted them asking whether to log it" if s["texted_about"] else ""
        lines.append(f"• ref {s['ref']} — {s['meal_type'] or 'meal'}: {s['title']}{kcal}{photo}, {when}{asked}")
    lines.append("A bare yes right after you texted about one of these means log it "
                 "(log them all if you asked about several).")
    return "\n".join(lines)


# ── the reminder a reply must not drop ──────────────────────────────────────
#
# The prompt asks for one line about an older unlogged draft. A model that
# forgets loses the meal exactly as before, so the line is checked for in code
# and appended when missing — once per draft (reminded_at), so a member who
# ignores it is not told again on every message.

_STOP = {"with", "and", "the", "some", "a", "an", "of", "my", "for", "had", "ate", "i"}


def _mentions(reply: str, draft: Dict[str, Any]) -> bool:
    title = ((draft.get("meal") or {}).get("title") or "").lower()
    words = [w for w in re.findall(r"[a-z]{3,}", title) if w not in _STOP][:4]
    low = reply.lower()
    return any(w in low for w in words)


def _remind_line(drafts: List[Dict[str, Any]]) -> str:
    from app.crud import meal_drafts  # noqa: PLC0415

    names = [_meal_name(meal_drafts.summary(d)["title"]) for d in drafts]
    if len(names) == 1:
        return f"Still not logged from earlier: {names[0]}. Want me to log it too?"
    return f"Still not logged from earlier: {', '.join(names)}. Want me to log them?"


def _meal_name(title: str) -> str:
    """The member's own words, trimmed to read as a name: "i ate a bowl of
    oatmeal with blueberries" → "bowl of oatmeal with blueberries"."""
    t = re.sub(r"^(?:i\s+(?:had|ate|just had|just ate)\s+|for \w+ i had\s+|had\s+|ate\s+)", "",
               title.strip(), flags=re.IGNORECASE)
    t = re.sub(r"^(?:a|an|some|my)\s+", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+for (?:breakfast|lunch|dinner|a snack)$", "", t, flags=re.IGNORECASE)
    return (t or title)[:70]


def _with_draft_reminder(reply: str, user_id: str, turn_started: datetime) -> str:
    try:
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.crud import meal_drafts  # noqa: PLC0415

        db = get_supabase()
        older = []
        for d in meal_drafts.open_drafts(user_id, db):
            created = datetime.fromisoformat(str(d.get("created_at")).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created < turn_started and not d.get("reminded_at"):
                older.append(d)
        if not older:
            return reply
        # "Log both?" names nothing, and is exactly the line asked for.
        if re.search(r"\blog (?:both|them|all|those)\b", reply.lower()):
            missing = []
        else:
            missing = [d for d in older if not _mentions(reply, d)]
        for d in older:
            meal_drafts.mark(db, d, "reminded_at")
        if not missing:
            return reply
        for d in missing:
            meal_drafts.event("reminded", user_id, d, inline=True)
        return f"{reply}\n\n{_remind_line(missing)}"
    except Exception as exc:  # noqa: BLE001
        logger.info("assistant.draft_reminder_failed", error=str(exc)[:120])
        return reply


#: Metrics a meal log can move — the only challenges worth a line after food.
FOOD_METRICS = {"protein_g", "nutrition", "nutrition_log", "fiber_g", "calories"}

MAX_CHALLENGE_LINES = 5


def _challenge_line(c: Dict[str, Any]) -> Optional[str]:
    """One challenge as the model should know it: what it is, what today needs,
    whether today is done, and where they stand. Built from the digest's own
    helpers so the chat and the morning text cannot describe it differently."""
    from app.services import digest  # noqa: PLC0415

    title = (c.get("title") or "").strip()
    if not title:
        return None
    bits = [title + (f" ({c['club']})" if c.get("club") else "")]
    need = digest._challenge_instruction(c)
    today = (c.get("today") or {}).get("counted")
    if today is True:
        bits.append("today done")
    elif need:
        bits.append(f"today needs: {need}" + (" (not done yet)" if today is False else ""))
    if c.get("workoutRules"):
        from app.services.workout_sports import describe_rules  # noqa: PLC0415
        bits.append("workouts that count: " + describe_rules(c["workoutRules"]))
    if c.get("daysCounted"):
        bits.append(f"{c['daysCounted']} days counted")
    st = c.get("standing") or {}
    rank, members = st.get("rank"), st.get("members")
    if isinstance(rank, int) and isinstance(members, int) and members >= 2:
        gap = digest._gap_words(st.get("gap"), st.get("unit") or "days")
        if st.get("tied"):
            bits.append(f"tied {digest._place(rank)} of {members}")
        elif rank == 1:
            bits.append(f"1st of {members}" + (f", ahead by {gap}" if gap else ""))
        else:
            leader = st.get("leaderName") or "someone"
            bits.append(f"{digest._place(rank)} of {members}, {leader} leads"
                        + (f" by {gap}" if gap else ""))
        if isinstance(st.get("doneToday"), int):
            bits.append(f"{st['doneToday']} of {members} done today")
    if (c.get("metric") or "") in FOOD_METRICS:
        bits.append("a food log counts toward it")
    return "• " + " · ".join(bits)


def _challenges_block(ctx: Any | None, names: Dict[str, str] | None = None) -> str:
    """`names` maps a username to the member's own name for that person, so the
    board's leaderName reads as the member would say it."""
    chs = getattr(ctx, "challenges", None) or []
    if names:
        chs = [{**c, "standing": {**(c.get("standing") or {}),
                                  "leaderName": names.get((c.get("standing") or {}).get("leaderName") or "",
                                                          (c.get("standing") or {}).get("leaderName"))}}
               if c.get("standing") else c for c in chs]
    rows = [l for l in (_challenge_line(c) for c in chs) if l][:MAX_CHALLENGE_LINES]
    if rows:
        return "THEIR CHALLENGES (live, read just now)\n" + "\n".join(rows)
    if ctx is None:
        return ""
    # Silence is not an option here. With no block at all, "how am I doing in
    # my challenges?" got two invented challenges with invented ranks.
    if getattr(ctx, "challenges_loaded", False):
        return ("THEIR CHALLENGES: none running right now. If they ask, say they are not "
                "in a running challenge — never invent a challenge, a number or a place.")
    return ("THEIR CHALLENGES: could not be read just now. If they ask, say you cannot see "
            "their challenges at the moment — never guess at one.")


#: A claim that something was written. Fine after confirm_meal; a lie after an
#: estimate alone.
_CLAIMS_LOGGED = re.compile(r"^(\s*)(?:I've |I have |I )?(?:logged|added|saved)(?: it| that)?\b[,:]?\s*",
                            re.IGNORECASE)


def _no_false_logged(reply: str) -> str:
    """Strip a leading "Logged" from each line of a reply that only estimated.

    The prompt says not to, and the model still opened a breakdown with "Logged
    scrambled eggs — 223 kcal. Good to log?" — a member reads the first word,
    believes it, and never answers the question. So the code removes it rather
    than hoping.
    """
    out = []
    for line in reply.split("\n"):
        m = _CLAIMS_LOGGED.match(line)
        if m and line[m.end():].strip():
            rest = line[m.end():]
            line = m.group(1) + rest[:1].upper() + rest[1:]
        out.append(line)
    return "\n".join(out)


async def _generate(client: Any, contents: list, config: Any) -> Any:
    """One model round, retried once on a rate limit.

    Vertex answers 429 RESOURCE_EXHAUSTED under load, and on a turn that has
    already called tools a lost round is a lost reply to a write that happened.
    One retry after a short pause clears most of them; a second failure is
    raised for the caller to handle.
    """
    import asyncio  # noqa: PLC0415

    try:
        return await client.aio.models.generate_content(model=FLASH, contents=contents, config=config)
    except Exception as exc:  # noqa: BLE001
        if "429" not in str(exc) and "RESOURCE_EXHAUSTED" not in str(exc):
            raise
        logger.warning("assistant.rate_limited_retry")
        await asyncio.sleep(RATE_LIMIT_RETRY_SECONDS)
        return await client.aio.models.generate_content(model=FLASH, contents=contents, config=config)


RATE_LIMIT_RETRY_SECONDS = 2.5


def _n(v: Any) -> Optional[int]:
    try:
        return round(float(v)) if v is not None else None
    except (TypeError, ValueError):
        return None


def _done_so_far(done: List[tuple]) -> Optional[str]:
    """A plain reply built from what the tools actually returned, for when the
    model cannot write one. Covers the meal flow, which is where a lost reply
    hurts: a member told nothing, or told something unrelated, about a meal
    that was in fact logged or held."""
    lines: list[str] = []
    for name, res in done:
        if not isinstance(res, dict):
            continue
        if name in ("confirm_meal", "log_saved_meal") and "error" not in res:
            meals = res.get("logged_meals") or [{"name": res.get("name"), "this_meal": res.get("this_meal")}]
            for m in meals:
                t = m.get("this_meal") or {}
                kcal, prot = _n(t.get("calories")), _n(t.get("protein_g"))
                bits = ", ".join(b for b in (f"{kcal} kcal" if kcal is not None else "",
                                             f"{prot}g protein" if prot is not None else "") if b)
                lines.append(f"Logged {m.get('name') or 'that meal'}" + (f" — {bits}." if bits else "."))
            if name == "log_saved_meal":
                lines.extend(f"• {i}" for i in res.get("items") or [])
            day = _n((res.get("day_so_far") or {}).get("calories"))
            if day is not None:
                lines.append(f"You're at {day:,} kcal for the day.")
        elif name == "log_meal_for" and res.get("plus_required"):
            lines.append(f"{res.get('say')} {res.get('url')}")
        elif name == "log_meal_for" and res.get("logged_for"):
            who = ", ".join(p.get("name") or "" for p in res["logged_for"])
            lines.append(f"Logged {res.get('meal') or 'that meal'} for {who}. "
                         "They'll each get a notification to keep or change it.")
        elif name == "save_meal" and res.get("saved"):
            lines.append(f"Saved. Next time just text '{res.get('name')}'.")
        elif name == "discard_meal" and res.get("meals"):
            lines.append("Skipped " + ", ".join(m.get("title") or "that" for m in res["meals"]) + ".")
        elif name == "estimate_meal" and res.get("pending"):
            t = res.get("total") or {}
            items = ", ".join(i.get("name") or "" for i in (res.get("items") or [])[:4]) or "That meal"
            kcal, prot = _n(t.get("calories")), _n(t.get("protein_g"))
            lines.append(f"{items[:1].upper() + items[1:]} — {kcal} kcal, {prot}g protein. Good to log?")
        elif name == "log_water" and res.get("added_ml") is not None:
            lines.append(f"Logged {res['added_ml']} ml of water"
                         + (f", you're at {res['total_litres']} L." if res.get("total_litres") else "."))
    return "\n".join(lines) if lines else None


def _people(user_id: str) -> List[Dict[str, Any]]:
    try:
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.services import contacts  # noqa: PLC0415

        return contacts.challenges(user_id, get_supabase())
    except Exception as exc:  # noqa: BLE001
        logger.info("assistant.people_failed", error=str(exc)[:120])
        return []


#: Tools whose turn is about something else that needs an answer. An ask
#: tacked onto those is a second question competing with the first.
_BUSY_TOOLS = {"estimate_meal", "activity_vitamin_d", "set_contact", "decline_contact",
               "forget_contact"}


_YES = re.compile(r"^\s*(yes|yeah|yep|yup|sure|ok|okay|please|do it|go ahead|save it|"
                  r"sounds good|perfect|y|👍)[\s.!]*$", re.I)
_NO = re.compile(r"^\s*(no|nope|nah|no thanks|not now|don'?t|skip|pass)[\s.!]*$", re.I)
_OFFERED_NAME = re.compile(r"Want me to save it as '([^']+)'\?")


def _answer_to_offer(user_id: str, text: str,
                     history: List[Dict[str, str]]) -> Optional[str]:
    """A plain yes or no to the save offer, answered without the model.

    Left to the model, "yes" was once answered "Saved." with no save_meal call
    at all (seen live) — the member then texted the name and it did not exist.
    A claim of saving has to be the save itself, so the two plain answers are
    handled here. Anything else ("call it pilaf night", a new meal) goes to the
    model as usual. Never while a meal draft is open: then "yes" may be its.
    """
    last = next((h.get("content") or "" for h in reversed(history or [])
                 if (h.get("role") or "") in ("assistant", "model")), "")
    m = _OFFERED_NAME.search(last)
    if not m or not (_YES.match(text) or _NO.match(text)):
        return None
    if _open_drafts(user_id):
        return None
    from app.services import log_writer  # noqa: PLC0415

    name = m.group(1)
    if _NO.match(text):
        log_writer.decline_save(user_id)
        return "No problem."
    out = log_writer.save_meal(user_id, name)
    if out.get("saved"):
        return f"Saved. Next time just text '{out['name']}'."
    if "already saved" in str(out.get("error")):
        return f"You already have '{name}' saved — just text it any time."
    return "I couldn't save that just now — say \"save it\" again in a minute."


# ── the save offer, as its own message ──────────────────────────────────────
#
# Written by code, not the model, and sent as a second bubble (BUBBLE_BREAK). A
# question tacked onto the end of a receipt gets skimmed with the receipt; on
# its own a beat later it gets read. Code also makes "once per conversation"
# a rule rather than a request.

_OFFER_MARK = "Want me to save it as '"


def _with_save_offer(reply: str, done: List[tuple], history: List[Dict[str, str]]) -> str:
    offer = next((r.get("offer_to_save") for name, r in reversed(done)
                  if name == "confirm_meal" and isinstance(r, dict) and r.get("offer_to_save")),
                 None)
    if not offer or not offer.get("text"):
        return reply
    if any(_OFFER_MARK in (h.get("content") or h.get("text") or "") for h in history or []
           if (h.get("role") or "") in ("assistant", "model")):
        return reply
    from app.services.plain_text import BUBBLE_BREAK  # noqa: PLC0415

    # The model is told the offer goes separately and still copies it into its
    # own reply (seen live), which would ask the same question twice. Any line
    # of its own that offers to save under the suggested name goes.
    name = (offer.get("suggested_name") or "").lower()
    kept = [line for line in reply.split("\n")
            if not (name and name in line.lower() and "save" in line.lower())]
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip() or reply.strip()
    return body + BUBBLE_BREAK + offer["text"]


def _with_people_ask(reply: str, user_id: str, chs: List[Dict[str, Any]],
                     done: List[tuple]) -> str:
    """At most once a day, append the one "who is this to you?" ask — only to a
    reply that is not itself asking something, and never on a meal turn."""
    if not chs or reply.rstrip().endswith("?") or any(n in _BUSY_TOOLS for n, _ in done):
        return reply
    try:
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.services import contacts  # noqa: PLC0415

        p = contacts.ask_candidate(chs)
        if not p:
            return reply
        contacts.mark_asked(user_id, get_supabase(), p)
        logger.info("contacts.asked", inline=True)
        small = {c.get("id") for c in chs if (c.get("members") or 0) <= contacts.MAX_ASK_MEMBERS}
        return f"{reply}\n\n{contacts.ask_text(p, small)}"
    except Exception as exc:  # noqa: BLE001
        logger.info("assistant.people_ask_failed", error=str(exc)[:120])
        return reply


def _system_for(ctx: Any | None, memory: str = "",
                drafts: List[Dict[str, Any]] | None = None,
                people_chs: List[Dict[str, Any]] | None = None,
                saved: List[Dict[str, Any]] | None = None) -> str:
    """The prompt, with the member's real context appended.

    Injected every turn rather than offered as a tool. A tool the model may or
    may not call means it sometimes answers "how did I sleep" blind, and the
    one thing worse than no context is context that is there half the time.
    The block is already built for qa_handler, so this reuses it rather than
    growing a second description of the same member that can drift.
    """
    base = SYSTEM
    block = _drafts_block(drafts or [])
    if block:
        base += "\n\n" + block
    shortcuts = _saved_block(saved or [])
    if shortcuts:
        base += "\n\n" + shortcuts
    names = {}
    if people_chs:
        from app.services import contacts  # noqa: PLC0415

        names = {p["username"]: contacts.display(p) for p in contacts.people(people_chs)
                 if p.get("username") and p.get("nickname")}
        who = contacts.block(people_chs)
        if who:
            base += "\n\n" + who
    challenges = _challenges_block(ctx, names)
    if challenges:
        base += "\n\n" + challenges
    if memory:
        base += (
            "\n\nMEMORY (your past conversations with them — use it the way a "
            "person who remembers would, without reciting it)\n" + memory
        )
    if ctx is None:
        return base
    try:
        from app.handlers.qa_handler import _build_context_block  # noqa: PLC0415

        block = (_build_context_block(ctx) or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.context_block_failed", error=str(exc)[:160])
        return base
    if not block:
        return base
    header = "\n\nCONTEXT (real, read from their account just now)\n"
    return base + header + _clock_line(ctx) + block


# ── the day outlook ─────────────────────────────────────────────────────────
#
# "What's my day outlook?" (the button on the app's Today tab, or the same
# words by text) is a read of their body first: last night, yesterday, and
# this week against last week across every vital, then what that means for
# today, with challenges as one closing line. The numbers are computed in
# trends.week_compare and injected, not left to a tool call the model may skip:
# an outlook without the data is a horoscope.

_OUTLOOK = re.compile(
    r"\boutlook\b"
    r"|\bhow(?:'s| is| does)\s+(?:my\s+)?(?:day|today)\s+(?:looking|look|shaping up)\b"
    r"|\bwhat does\s+(?:my\s+)?(?:day|today)\s+look like\b"
    r"|\bbrief me\b",
    re.IGNORECASE)

#: Days of readiness history the outlook asks for: enough to cover all of last
#: week from a Sunday (7 + 7), plus the day the shifted habits need.
OUTLOOK_DAYS = 15

OUTLOOK_RULES = """THEY ASKED FOR THEIR DAY OUTLOOK (overrides the reply length above)
Start with the first bullet - no "Here's your outlook" line before it.
Answer from OUTLOOK DATA below. It is computed from their own readings; quote
its numbers, never work out your own. In this order, as short lines starting
with •, eight lines at most:

• How they come into today: readiness, and last night's sleep, HRV and resting
  heart rate against their usual. Breathing rate, blood oxygen and sleep stages
  only when they moved this week.
• Yesterday: steps, workouts, food, water, sun — whichever have a reading.
• This week against last week: the two or three vitals that moved most, both
  numbers and how many days each week has. Say so plainly when a week is thin.
• What that means for today, in general terms: push, hold steady or go easy,
  and one concrete thing worth doing. Decide it from readiness and last night
  against their usual only - never give water, food, steps or any other habit
  as the reason. Never say one metric caused or affected another, and no
  medical advice.
• Last, at most ONE short line on challenges, and only if one needs something
  today. If nothing is due, leave challenges out entirely.

Challenges are a small part of an outlook, not its subject. Do not open with
them, do not list standings, and do not mention a challenge more than once.

OUTLOOK DATA is newer than CONTEXT. Where they differ, or CONTEXT says a
reading is missing, use OUTLOOK DATA: readiness and every vital in it were read
for this answer.
A vital under NOT COMING THROUGH is unmeasured: never give it a number. If
HRV or sleep is among them, say in a few words on the first bullet that it is
not coming through."""

OUTLOOK_UNAVAILABLE = """THEY ASKED FOR THEIR DAY OUTLOOK, BUT THEIR VITALS DID NOT LOAD
This is a temporary fault, not missing data. Say their numbers did not load just
now and to ask again in a minute; give what is on today's plan from CONTEXT,
and at most one line on a challenge that needs something today. Never say they
have no readings, and never invent one."""


def is_outlook(text: str) -> bool:
    return bool(_OUTLOOK.search(text or ""))


#: What the model is asked when the member asks for their outlook. The app's
#: button sends a long question that ends "...and anything my challenges need
#: from me", and on 2026-10-28 the model answered that clause literally - three
#: challenge targets and no vitals, with the outlook data right there. The words
#: are the button's, not the member's, so the model gets the plain question.
OUTLOOK_ASK = "What's my day outlook?"

#: Room for eight bullets after the model's own thinking.
OUTLOOK_MAX_TOKENS = 2048


#: Outlook reads already under way, by member: see prefetch_outlook.
_OUTLOOK_PREFETCH: Dict[str, tuple] = {}  # user_id -> (monotonic start, task)

#: A prefetch older than this is not used: the turn that started it never
#: reached the outlook, and its numbers may be stale.
OUTLOOK_PREFETCH_MAX_AGE_S = 120


def prefetch_outlook(user_id: str, text: str) -> None:
    """Start reading the outlook now, when the message is an outlook.

    Usually today's row is already built (daily_outlook) and this is a quick
    read. When it is not, the build takes 10-30 s, and so does the context the
    caller loads before the assistant runs: started first, the two overlap.
    """
    if not is_outlook(text):
        return
    from app.services import daily_outlook  # noqa: PLC0415

    _OUTLOOK_PREFETCH[user_id] = (time.monotonic(),
                                  asyncio.ensure_future(daily_outlook.today_or_build(user_id)))


async def _outlook_note(user_id: str) -> str:
    """The rules plus the computed data, or the fallback when the data is down."""
    from app.services import daily_outlook, trends  # noqa: PLC0415

    try:
        at, started = _OUTLOOK_PREFETCH.pop(user_id, (0.0, None))
        if started is not None and time.monotonic() - at > OUTLOOK_PREFETCH_MAX_AGE_S:
            started.cancel()
            started = None
        row = await (started if started is not None else daily_outlook.today_or_build(user_id))
        if not row:
            return OUTLOOK_UNAVAILABLE
        summary = row["summary"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.outlook_failed", error=str(exc)[:160])
        return OUTLOOK_UNAVAILABLE
    # Counts only, never values: enough to tell an empty block from an ignored one.
    logger.info("assistant.outlook", readiness=summary["readiness"].get("today") is not None,
                last_day=len(summary["last_day"]), weeks=len(summary["this_week_vs_last_week"]),
                missing=len(summary["not_coming_through"]))
    return (OUTLOOK_RULES + "\n\nOUTLOOK DATA (computed from their own readings this morning)\n"
            + trends.outlook_block(summary))


async def _numbers_note(user_id: str) -> str:
    """Today's outlook numbers for any other turn, when they are already built.

    So "why is my sleep down?" after the outlook, or any question about their
    week, answers from the same figures without another slow read. Never builds:
    a turn that is not about their numbers must not wait on one.
    """
    from app.services import daily_outlook, trends  # noqa: PLC0415

    try:
        row = await daily_outlook.today(user_id)
    except Exception:  # noqa: BLE001
        return ""
    if not row or not row.get("summary"):
        return ""
    return ("THEIR NUMBERS TODAY (computed from their own readings this morning; use "
            "these for questions about last night, yesterday or this week against last, "
            "and get_trends for longer windows)\n" + trends.outlook_block(row["summary"]))


def _clock_line(ctx: Any | None) -> str:
    """The member's own wall clock, for the model to reason from.

    WHY A TIME IS CONTEXT AND NOT A DETAIL

    Without it, "remind me in 2 minutes" cannot be turned into a clock time, so
    the model guesses one. It guessed 11:00 at 14:28 local, and the reminder API
    then did exactly the right thing with a target 208 minutes in the past:
    scheduled it for 11:00 TOMORROW. Both halves behaved correctly on a time
    that had been invented.

    Anything relative — "in 2 minutes", "tonight", "after lunch", "in an hour" —
    depends on this. One line, and it removes a whole class of reminders that
    are silently wrong by hours.
    """
    tz_name = getattr(ctx, "timezone", None) or "America/New_York"
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        now = datetime.now(ZoneInfo(tz_name))
    except Exception:  # noqa: BLE001
        return ""
    return (f"Right now it is {now.strftime('%H:%M')} on "
            f"{now.strftime('%A %d %B')} in their timezone ({tz_name}). "
            f"Work out any relative time from this - never guess a clock time. An explicit clock time in their message ALWAYS wins over a relative one: 'drink water for 2 m at 2 37pm' is 14:37, not two minutes from now. If a message carries both and they disagree, say which you used, or ask - a reminder set three minutes off is one that arrives after the thing it was for.\n")


def _register_people(handles: TurnHandles, people_chs: List[Dict[str, Any]],
                     ctx: Any | None) -> None:
    """Give everyone the member shares a challenge with a stand-in for this
    turn (ai_handles). The member's own name is the gateway's job."""
    try:
        from app.services import contacts  # noqa: PLC0415

        for p in contacts.people(people_chs or []):
            username = (p.get("username") or "").strip().lstrip("@")
            # Bare usernames only from 4 letters: "@run" is a person, "run" is a run.
            terms = ([f"@{username}"] + ([username] if len(username) >= 4 else []) if username else [])
            terms.append(p.get("nickname") or "")
            handles.person(terms, contacts.display(p))
        for c in getattr(ctx, "challenges", None) or []:
            leader = ((c.get("standing") or {}).get("leaderName") or "").strip()
            if leader:
                handles.person([leader, f"@{leader.lstrip('@')}"], leader)
    except Exception as exc:  # noqa: BLE001
        # Never fail the turn over this; the gateway's tripwire still runs.
        logger.warning("assistant.people_handles_failed", error=str(exc)[:160])


async def run(
    user_id: str,
    text: str,
    history: List[Dict[str, str]] | None = None,
    ctx: Any | None = None,
    can_write: bool = False,
    memory: str = "",
    image: bytes | None = None,
    image_mime: str = "image/jpeg",
    surface: str = "",
    media: List[tuple[bytes, str]] | None = None,
) -> tuple[str | None, List[str]]:
    """Answer one message. Returns (reply, urls_issued).

    `surface` is a note appended to the prompt for a caller that is not
    iMessage: Eli inside the app says where the member opened it, so the same
    assistant (same tools, same context) speaks as Eli on that screen.

    `can_write` says whether this caller established the member's identity from
    its own channel — a paired handset, or an app session. See log_writer for
    why that is the line. False withholds the logging tools entirely.

    `image` puts a photo in front of the model for this turn.

    WHY THE IMAGE GOES IN `contents` AND NOT INTO THE PROMPT TEXT

    Because the answer usually needs BOTH the picture and the member's data, and
    those arrive at different times. "Why was my run bad?" over a Strava
    screenshot is a question about the screenshot that can only be answered after
    get_trends and get_logged_day have come back. Attaching the image to the final
    user turn leaves it in `contents` for every round of the tool loop, so the
    model is still looking at it when the data lands. A description baked into the
    prompt instead would be the model's first impression of the photo, written
    before it knew anything about the member — and it could not go back and check.

    The cost is honest: the image is re-sent with each round, so a four-round
    answer pays for it four times. That is why the webhook only takes this path
    when the photo is not food — a meal needs no tool calls, and its deterministic
    breakdown is cheaper and better than anything this loop would say.
    """
    if can_write and not image and not media:
        answered = _answer_to_offer(user_id, text, history or [])
        if answered:
            return answered, []

    # Every model call below is for this member: the gateway checks their
    # consent and keeps their identifiers out (ai_gateway).
    with ai_gateway.use_subject(user_id, surface="app" if surface else "imessage"):
        return await _run(user_id, text, history, ctx, can_write, memory,
                          image, image_mime, surface, media)


async def _run(user_id: str, text: str, history: List[Dict[str, str]] | None, ctx: Any | None,
               can_write: bool, memory: str, image: bytes | None, image_mime: str,
               surface: str, media: List[tuple[bytes, str]] | None) -> tuple[str | None, List[str]]:
    client = get_client()
    turn_started = datetime.now(timezone.utc)
    people_chs = _people(user_id) if can_write else []
    # Record ids and link codes never reach the model: it sees per-turn
    # handles and stand-in URLs instead (ai_handles).
    from app.crud import meal_drafts  # noqa: PLC0415

    handles = TurnHandles()
    _register_people(handles, people_chs, ctx)
    drafts = _open_drafts(user_id) if can_write else []
    system = _system_for(ctx, memory, drafts, people_chs,
                         _saved_meals(user_id) if can_write else [])
    for d in drafts:
        ref = meal_drafts.ref(d)
        system = system.replace(f"ref {ref} —", f"ref {handles.handle(ref, 'draft')} —")
    if surface:
        system += "\n\n" + surface
    # Last, after the surface note: the outlook sets its own length.
    outlook = is_outlook(text)
    if outlook:
        system += "\n\n" + await _outlook_note(user_id)
        text = OUTLOOK_ASK
    else:
        numbers = await _numbers_note(user_id)
        if numbers:
            system += "\n\n" + numbers
    system = handles.hide_people(system)
    config = make_config(
        system_instruction=system,
        # Gemini 2.5 Flash thinks first and those tokens come out of this limit,
        # so 700 cut the second outlook of 2026-10-28 off at "sleep was 6h".
        temperature=0.4, max_tokens=OUTLOOK_MAX_TOKENS if outlook else 700,
        tools=tools_for(can_write),
    )

    contents: list[types.Content] = []
    for h in (history or [])[-HISTORY_WINDOW:]:
        contents.append(
            types.Content(
                role="model" if h.get("role") == "assistant" else "user",
                parts=[types.Part(text=handles.hide_people(h.get("content") or ""))],
            )
        )
    final_parts = [types.Part(text=handles.hide_people(text))]
    if image:
        # After the text, not before: the question is what tells the model what to
        # look for, and a model that reads the picture first tends to answer the
        # photo instead of the member.
        final_parts.append(types.Part.from_bytes(data=image, mime_type=image_mime))
    # Photos and short videos sent to Eli in the app (eli_media): same place and
    # reason as `image` - after the words, kept in view for every tool round.
    for data, mime in media or []:
        final_parts.append(types.Part.from_bytes(data=data, mime_type=mime))
    contents.append(types.Content(role="user", parts=final_parts))

    # A list, not a set: the order is what lets the fallback reply reach for
    # "the last link we actually made". issued_set is the membership check.
    issued: list[str] = []
    issued_set: set[str] = set()
    touched: list[tuple] = []   # (metric, day) for every write that landed
    read_data = False
    estimated_only = False      # an estimate this turn, and no meal confirmed
    done: list[tuple] = []      # (tool, result) for every call that succeeded

    for round_no in range(MAX_ROUNDS):
        try:
            # client.aio, not client.models.
            #
            # The synchronous call blocks the event loop for the whole round
            # trip — and this service runs the reminder scheduler in-process on
            # the same loop. So one member's Gemini round stalled the 5-minute
            # tick and every other inbound message behind it, which is why
            # identical turns measured anywhere from 1.7s to 28.4s depending on
            # what else happened to be running.
            #
            # The await does not make a single call faster. It stops one call
            # from being everyone else's latency.
            resp = await _generate(client, contents, config)
        except Exception as exc:  # noqa: BLE001
            logger.error("assistant.generate_failed", error=str(exc)[:200])
            # Tools may already have written. Falling back to the QA path here
            # sent a member whose dinner HAD been logged a shopping-list reply,
            # so say what was done instead.
            return _done_so_far(done) or None, list(issued)

        cand = (resp.candidates or [None])[0]
        if not cand or not cand.content or not cand.content.parts:
            return None, list(issued)

        calls = [p.function_call for p in cand.content.parts if getattr(p, "function_call", None)]

        if not calls:
            reply = (resp.text or "").strip()
            if "MAX_TOKENS" in str(getattr(cand, "finish_reason", "")):
                logger.warning("assistant.reply_truncated", outlook=outlook, chars=len(reply))
            if not reply:
                return None, list(issued)
            if not _links_are_real(reply, handles.stand_ins()):
                logger.warning("assistant.hallucinated_link", user_id=user_id)
                # Do not send a dead link. The one real URL we have beats a
                # plausible-looking token that goes nowhere.
                if issued:
                    return f"Here you go: {issued[-1]}", list(issued)
                return None, list(issued)
            reply = handles.restore_people(handles.restore_links(reply))
            if estimated_only:
                reply = _no_false_logged(reply)
            if can_write:
                reply = _with_draft_reminder(reply, user_id, turn_started)
                reply = _with_people_ask(reply, user_id, people_chs, done)
            # Appended after the check: this link is minted here, not invented.
            reply = await _follow_up_link(reply, user_id, touched, read_data, history)
            # Last, so the offer is the final bubble after any link card.
            if can_write:
                reply = _with_save_offer(reply, done, history)
            return reply, list(issued)

        # The model's own turn has to go back in, or the function_response has
        # nothing to attach to.
        contents.append(cand.content)

        parts: list[types.Part] = []
        for call in calls:
            args = handles.resolve_args(dict(call.args or {}))
            result = await execute(call.name, args, user_id, can_write=can_write)
            ok = not (isinstance(result, dict) and "error" in result)
            if ok:
                done.append((call.name, result))
            logger.info("assistant.tool", tool=call.name, ok=ok,
                        **({"error": str(result.get("error"))[:160]} if not ok else {}))
            if ok and call.name == "estimate_meal":
                estimated_only = True
            if ok and (call.name == "confirm_meal"
                       or (call.name == "log_meal_for" and result.get("logged"))):
                estimated_only = False
            if ok and call.name in _WRITE_METRIC:
                touched.append((_WRITE_METRIC[call.name], _resolve_day(args.get("day"), user_id)))
            elif ok and call.name == "clear_log" and args.get("metric") in ("water", "weight"):
                touched.append((args["metric"], _resolve_day(args.get("day"), user_id)))
            elif ok and call.name in _READ_TOOLS:
                read_data = True
            url = result.get("url") if isinstance(result, dict) else None
            if url and url not in issued_set:
                issued.append(url)
                issued_set.add(url)
            parts.append(
                types.Part.from_function_response(name=call.name, response=handles.outbound(result))
            )
        contents.append(types.Content(role="user", parts=parts))

    logger.warning("assistant.max_rounds", user_id=user_id)
    summary = _done_so_far(done)
    if summary:
        return summary, list(issued)
    # Out of rounds with a link in hand is still a useful answer.
    if issued:
        return f"Here you go: {issued[-1]}", list(issued)
    return None, list(issued)
