"""
The assistant's tools.

WHAT A "TOOL" IS HERE, AND WHAT IT IS NOT

The obvious reading of "make the log routes tools" is that the model calls
`/v/water` and the water gets logged. It cannot, and it must not.

`POST /api/v1/actions/{token}/perform` requires a bearer token whose user
matches the one the action was minted for. That is the whole security model of
the action layer: the token says WHAT, the session says WHO. These links travel
through iMessage, where forwarding a thread is one tap — if holding a token were
enough to write, a forwarded screenshot would be a write capability on someone
else's account.

So the assistant never logs anything. Its tools come in two kinds:

  LINK TOOLS hand the member a one-tap URL. The model decides *which* log is
  wanted and for *which day*; the member taps; the write happens in their own
  session, as them. This is not a limitation to work around — it is the reason
  a stranger who intercepts the thread gets nothing.

  READ TOOLS answer questions from real data, so the assistant can say "you're
  third on the board" instead of guessing.

WHAT THE ASSISTANT CANNOT READ YET

There is no vitals endpoint. `/v/*` is served from mock data in the browser,
and `hos-personalization-api` has no `GET /vitals/{date}`. So there is no read
tool for water, sleep, weight or nutrition, and the system prompt says so
plainly: the assistant must hand over a link rather than claim to know a number
it has no way of knowing. An assistant that invents "you're at 1.2 L" is worse
than one that says "here's your water log" — the first teaches the member that
the numbers are fiction.

Challenges, the leaderboard and the class schedule DO have real endpoints, so
those are genuine reads.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional

import re

import httpx
import structlog
from google.genai import types

from app.core.auth import primary_service_key
from app.core.config import settings, get_p_headers
from app.services import log_writer, workout_sports

logger = structlog.get_logger(__name__)

# Where the member lands. The vitals pages are on the marketing host; action
# tokens are on the app host, which claims /a/* in its AASA so an installed app
# opens itself.
VITALS_BASE = "https://entropylifestyle.com"
ACTION_BASE = "https://app.entropylifestyle.com"

# The five metrics that have a page. `food` takes ?scan=1 to open the camera
# directly, which is what "scan" in a message should mean.
METRICS = ("water", "sleep", "food", "weight", "sunlight")


def _iso(d: date) -> str:
    return d.isoformat()


def _log_day(day: str | None, user_id: str | None = None) -> str:
    """An ISO date, always. `_resolve_day` returns None for today on purpose —
    it builds URLs, where a bare /v/water beats /v/water?d=2026-10-02 — but a
    write needs the date in the path or the body, and "None" is not one.

    The fallback is the MEMBER's today, not the server's: this is a write path,
    and on Cloud Run `date.today()` has already rolled over by 8pm Eastern."""
    return _resolve_day(day, user_id) or _iso(log_writer._member_today(user_id))


def _resolve_day(day: str | None, user_id: str | None = None) -> str | None:
    """`today` / `yesterday` / an ISO date → an ISO date, or None for today.

    Returning None rather than today's date keeps the URL clean: `/v/water` is
    a nicer thing to receive in a text than `/v/water?d=2026-10-01`, and the
    page already defaults to today.

    `user_id` makes "yesterday" the MEMBER's yesterday. Cloud Run is UTC, so
    without it a link minted at 9pm Eastern pointed at the wrong day — and the
    "today" comparison on the last branch decided a date was today when it was
    already tomorrow for the server, leaving `?d=` on a link that did not need it.
    """
    today = log_writer._member_today(user_id) if user_id else date.today()
    if not day or day == "today":
        return None
    if day == "yesterday":
        return _iso(today - timedelta(days=1))
    try:
        datetime.strptime(day, "%Y-%m-%d")
        return None if day == _iso(today) else day
    except ValueError:
        return None


# ── declarations ──────────────────────────────────────────────────────────────

DECLARATIONS = [
    types.FunctionDeclaration(
        name="log_link",
        description=(
            "Get a one-tap link for the member to log one of their vitals. Use this "
            "whenever they want to record water, sleep, food, weight or sun, or when "
            "you are nudging them to. You cannot log it for them - they tap the link "
            "and it saves in their account. For food, set scan=true when they want to "
            "scan a barcode or photograph a meal, which opens the camera directly."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "metric": types.Schema(
                    type=types.Type.STRING,
                    enum=list(METRICS),
                    description="Which vital to log.",
                ),
                "day": types.Schema(
                    type=types.Type.STRING,
                    description="'today', 'yesterday', or YYYY-MM-DD. Defaults to today.",
                ),
                "scan": types.Schema(
                    type=types.Type.BOOLEAN,
                    description="Food only: open the camera for a barcode or meal photo.",
                ),
            },
            required=["metric"],
        ),
    ),
    types.FunctionDeclaration(
        name="vitals_link",
        description=(
            "A link to the member's whole day — readiness, sleep, steps, food, water, "
            "sun and weight on one page. Use it when they ask to see their vitals, how "
            "their day looks, or where they stand overall, rather than for logging one "
            "thing. The link is personal and expires, and links earlier in the "
            "conversation are hidden from you, so always call this and send the one it "
            "returns."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "day": types.Schema(
                    type=types.Type.STRING,
                    description="'today', 'yesterday' or YYYY-MM-DD. Defaults to today.",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="get_trends",
        description=(
            "How a metric has been going over days or weeks, against the member's OWN "
            "usual. Use it for 'how has my sleep been', 'am I improving', 'how was my "
            "week', 'what's my average', 'is my resting heart rate up' - anything about "
            "a stretch of time rather than one day. Covers sleep, hrv, rhr (resting "
            "heart rate), activity (steps), water, food and sun, plus the readiness "
            "score. Returns real averages against their own baseline, the direction of "
            "travel, and HOW MANY DAYS actually have a reading - say that number "
            "whenever it is less than the window, because a 30-day average over 9 days "
            "is not a 30-day average. Leave metric out to get all of them."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "metric": types.Schema(
                    type=types.Type.STRING,
                    enum=["sleep", "hrv", "rhr", "activity", "water", "food", "sun"],
                    description="One metric, or omit for all of them plus readiness.",
                ),
                "days": types.Schema(
                    type=types.Type.INTEGER,
                    description="Window. 7 for 'this week', 30 for 'this month'. 7-30.",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="compare_metrics",
        description=(
            "Whether two metrics moved together on the days the member logged both - "
            "for 'does my sleep affect my steps', 'do I eat more when I sleep badly', "
            "'is there a link between X and Y'. It compares only days that have BOTH, "
            "and REFUSES when there are too few, which is common because water and food "
            "are logged on about a third of days. When it refuses, tell them which one "
            "needs logging more often and describe no pattern at all. When it answers, "
            "you may describe what the days show and must give the number of days - but "
            "never say one causes, drives, improves or affects the other, and never turn "
            "it into advice."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "metric_a": types.Schema(
                    type=types.Type.STRING,
                    enum=["sleep", "hrv", "rhr", "activity", "water", "food", "sun"],
                ),
                "metric_b": types.Schema(
                    type=types.Type.STRING,
                    enum=["sleep", "hrv", "rhr", "activity", "water", "food", "sun"],
                ),
                "days": types.Schema(
                    type=types.Type.INTEGER,
                    description="Window to compare over. Default 30, which gives the "
                                "best chance of clearing the minimum.",
                ),
            },
            required=["metric_a", "metric_b"],
        ),
    ),
    types.FunctionDeclaration(
        name="activity_vitamin_d",
        description=(
            "Estimate the vitamin D a member synthesised during an outdoor activity, "
            "and show it for confirmation. Use it when they confirm a workout was "
            "OUTSIDE, or ask what vitamin D they got from one. It logs nothing - it "
            "returns the estimate so you can show it and ask. Only for outdoor "
            "sessions: indoors synthesises nothing, so do not call it for one."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "activity": types.Schema(
                    type=types.Type.STRING,
                    description=("Which session. 'last' for the most recent one, which "
                                 "is almost always what they mean after being asked "
                                 "about it. Or its name, e.g. 'run'."),
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="log_sun_from_activity",
        description=(
            "Save the vitamin D from an outdoor activity to their sun log, after they "
            "have SEEN the estimate from activity_vitamin_d and said yes. Never call it "
            "before showing them the number, and never for an indoor session."
        ),
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
    ),
    types.FunctionDeclaration(
        name="save_photo",
        description=(
            "Keep the photo they just sent, permanently. Photos are kept for 90 days "
            "on their own; this is for when the member asks to save, keep, remember or "
            "hold on to one - 'save this', 'keep that for me', 'remember this label'. "
            "Only ever applies to the most recent photo in the conversation. Do NOT "
            "call it for a photo they have not asked you to keep, and do not offer to "
            "save every photo - say it is saved only after this succeeds."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "note": types.Schema(
                    type=types.Type.STRING,
                    description="Optional few words on why they are keeping it, in "
                                "their own terms. Helps them find it again later.",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="find_my_photos",
        description=(
            "Look back through photos the member sent before, and what was read out of "
            "them at the time. Use it for 'what did I eat at that restaurant', 'what "
            "was that label I showed you', 'show me my run screenshots', or whenever "
            "answering needs something from a photo earlier than this conversation. "
            "Returns the READINGS, not the pictures - the food items and calories for a "
            "meal, the dishes for a menu, the panel for a label. If it comes back empty "
            "say you do not have it; never describe a photo this did not return."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "kind": types.Schema(
                    type=types.Type.STRING,
                    enum=["meal", "workout_screenshot", "menu", "ingredient_label",
                          "body", "document", "other"],
                    description="Narrow to one kind. Omit to search everything.",
                ),
                "days": types.Schema(
                    type=types.Type.INTEGER,
                    description="How far back to look. 7 for 'this week', 30 for 'last "
                                "month'. Omit for everything still kept.",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="share_card",
        description=(
            "Get a link to the member's shareable card for today - an image they can "
            "save to their photos or share. Use it when they ask for their card, ask to "
            "share their day, say yes to being offered one, or ask how to share (or post) their "
            "progress. Pick the kind from what the day holds: 'nutrition' when the "
            "conversation is about food they logged, 'sunlight' for a sun session, "
            "'weight' for a weigh-in, and 'day' for everything else - the whole day on "
            "one card; 'workout' when they ask for the card of a workout they did. The "
            "link opens the card ready to save or share, so do not explain how; just "
            "send it."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "kind": types.Schema(
                    type=types.Type.STRING,
                    enum=["day", "nutrition", "sunlight", "weight", "workout"],
                    description="Which card. 'day' is the whole day and the safe default.",
                ),
                "day": types.Schema(
                    type=types.Type.STRING,
                    description="'today', 'yesterday' or YYYY-MM-DD. Defaults to today.",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="class_log_link",
        description=(
            "Get a one-tap link for the member to log a class they attended at their "
            "club. The link asks them which club and which class from the last week, "
            "so you do NOT need to know either - never ask them to name the class "
            "first, just send the link."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "club_slug": types.Schema(
                    type=types.Type.STRING,
                    description=(
                        "Optional. Only set this if the member clearly named one club. "
                        "Leaving it out lets them choose, which is usually right."
                    ),
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="challenge_link",
        description=(
            "Get a link to a club's challenge leaderboard or a specific challenge. "
            "Use it when the member asks where they stand or how a challenge is going."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "club_slug": types.Schema(type=types.Type.STRING, description="The club's slug."),
                "goal_id": types.Schema(
                    type=types.Type.STRING,
                    description="Optional challenge id, from get_challenges.",
                ),
            },
            required=["club_slug"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_clubs",
        description=(
            "List the clubs this member belongs to, with slugs. Call this before any "
            "tool that needs a club_slug, and to answer 'which clubs am I in'."
        ),
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
    ),
    types.FunctionDeclaration(
        name="get_challenges",
        description=(
            "The live challenges at one club, with each one's id, name and dates, "
            "including ones the member has not joined. The member's OWN challenges, "
            "with today and standing, are already in THEIR CHALLENGES — use this only "
            "for what else a club is running, or for an id to link."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"club_slug": types.Schema(type=types.Type.STRING)},
            required=["club_slug"],
        ),
    ),
    types.FunctionDeclaration(
        name="log_water",
        description=(
            "Record water the member says they drank. ADDS to the day's total, because "
            "'I had two glasses' means two more. Give glasses OR ml, not both. Returns "
            "the new total so you can tell them where they are. Use set=true ONLY to "
            "correct a wrong total they are replacing."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "glasses": types.Schema(type=types.Type.NUMBER, description="Glasses, 250ml each."),
                "ml": types.Schema(type=types.Type.INTEGER, description="Millilitres."),
                "day": types.Schema(type=types.Type.STRING, description="'today', 'yesterday' or YYYY-MM-DD."),
                "set": types.Schema(type=types.Type.BOOLEAN, description="Replace the total instead of adding."),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="log_weight",
        description=(
            "Record a weight the member tells you. Always pass the unit they used. "
            "If they did not say one, ask before calling this - guessing between kg "
            "and lbs writes a wrong number into their history."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "value": types.Schema(type=types.Type.NUMBER),
                "unit": types.Schema(type=types.Type.STRING, enum=["lbs", "kg"]),
                "day": types.Schema(type=types.Type.STRING),
            },
            required=["value", "unit"],
        ),
    ),
    types.FunctionDeclaration(
        name="log_sleep",
        description=(
            "Record last night's sleep from what the member tells you. Pass the clock "
            "times they went to bed and woke up - 'half eleven to seven' is bedtime "
            "23:30 and wake 07:00. If they give a duration instead ('I got about 7 "
            "hours'), work the times back from their usual wake time and say what you "
            "assumed, so they can correct it. A night that ends after midnight is "
            "normal: a wake time earlier on the clock than the bedtime means the next "
            "morning. A BROKEN night is still ONE call: 'slept at 10:30, woke at 5:15, "
            "back asleep, up at 7:15' is bedtime 22:30, wake_time 07:15 and the time "
            "they were up as awake_minutes (ask how long if they didn't say). Never "
            "log the two halves separately - a second call replaces the first."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "bedtime": types.Schema(type=types.Type.STRING, description="HH:MM, 24h"),
                "wake_time": types.Schema(type=types.Type.STRING, description="HH:MM, 24h"),
                "awake_minutes": types.Schema(
                    type=types.Type.INTEGER,
                    description="Minutes awake in the middle of the night, if they woke up and went back to sleep."),
                "day": types.Schema(type=types.Type.STRING),
            },
            required=["bedtime", "wake_time"],
        ),
    ),
    types.FunctionDeclaration(
        name="log_workout",
        description=(
            "Record a workout, run, class or any training the member did - in their own "
            "words, with the minutes if they said any. Use this for exercise they DID; "
            "it adds to whatever their watch already recorded rather than replacing it, "
            "and duplicates of the same session are merged. Do not use it for steps: "
            "those come from the phone and cannot be typed in. Repeat the activity name "
            "back in your reply - phone keyboards produce 'Walkinh' and 'Strength "
            "trainy', and the member is the only one who can catch it. "
            "It also goes to their workout challenges by itself. The result says "
            "where it counts now, where it is waiting for a teammate to approve, and "
            "why it doesn't count anywhere else: tell them that in one short line. "
            "If it asks for minutes, ask how long it was and call again with them; "
            "nothing was logged yet. "
            "Set `sport` from what they MEANT, not how they spelled it: 'pickle ball', "
            "'played some dinks' -> Pickleball; 'lifted', 'leg day' -> Strength training. "
            "THEIR CHALLENGES lists 'workouts that count' for each challenge; a workout "
            "counts toward a challenge when its sport is one listed there and it is long "
            "enough, so choose the sport that matches what they did and that challenge. "
            "If it could be either of two sports their challenges count differently, ask. "
            "Never pick a sport they did not do to make it count."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "activity": types.Schema(
                    type=types.Type.STRING,
                    description="What they did, their words: '45 min run', 'yoga', 'upper body'",
                ),
                "sport": types.Schema(
                    type=types.Type.STRING,
                    enum=workout_sports.SPORTS,
                    description="The sport it was, by meaning. 'Other' keeps their words.",
                ),
                "duration_minutes": types.Schema(type=types.Type.INTEGER),
                "day": types.Schema(type=types.Type.STRING),
            },
            required=["activity", "sport"],
        ),
    ),
    types.FunctionDeclaration(
        name="log_sun",
        description=(
            "Record time the member ALREADY spent in the sun, from what they say: 'I was "
            "out 10 to 10:30', 'sat in the sun for 20 minutes at lunch', 'walked outside "
            "from 7 to 7:45 yesterday'. Pass the times on a 24h clock as they said them; "
            "any two of start, end and minutes are enough. It saves to their sun log and, "
            "in a Sunlight challenge, counts at once or goes to a teammate to approve "
            "(that challenge's rule) - the result says which: tell them in one short "
            "line. If it asks for the times, ask and call again; nothing was logged yet. "
            "Not for a sun session happening now (the app's sun timer does that) and "
            "not for an outdoor workout their watch recorded (activity_vitamin_d)."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "start": types.Schema(type=types.Type.STRING, description="HH:MM, 24h"),
                "end": types.Schema(type=types.Type.STRING, description="HH:MM, 24h"),
                "minutes": types.Schema(type=types.Type.INTEGER),
                "day": types.Schema(type=types.Type.STRING,
                                    description="'today', 'yesterday', or YYYY-MM-DD. Defaults to today."),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="create_reminder",
        description=(
            "Set a reminder for something the member wants to be nudged about - a "
            "supplement, medication, stretching, or anything at all including things "
            "unrelated to health ('send that email', 'put the laundry on'). Pass the "
            "time as they said it, on a 24h clock. Say 'every day' as repeat=true only "
            "if they said something that means every day; a one-off is the default. "
            "Some days of the week only ('every Friday', 'weekdays', 'Mon and Thu') "
            "go in days, e.g. ['fri'] or ['mon','tue','wed','thu','fri']; days "
            "always repeats, so repeat is not needed with it.\n"
            "Set exactly what they asked or nothing. If what they asked cannot be "
            "set (a monthly reminder, every other week, a date months away), do not "
            "set the nearest thing and then ask - say what you can do and let them "
            "choose. A reminder set wrong fires before they have read your question.\n"
            "Repeat the name and time back in your reply so a mistyped 'Vitamond' is "
            "caught now rather than arriving in a reminder every morning.\n"
            "THIS IS ALSO HOW YOU EDIT ONE. Reminders are keyed on their name, so "
            "calling this again with the EXACT SAME name and a new time or repeat "
            "replaces it in place - there is no separate edit tool and no second "
            "copy is created. When they ask to move or change a reminder, call "
            "list_reminders yourself to get the exact stored name, then call this "
            "with that name. Do not ask them to tell you the name; you can look it "
            "up, and asking makes them do your work. A DIFFERENT name creates a "
            "second reminder, so match the stored one exactly - 'zinc' and 'Zinc "
            "supplement' are two reminders, not one."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "what": types.Schema(
                    type=types.Type.STRING,
                    description="What to remind them about, their words: 'Zinc', 'laundry'",
                ),
                "at_time": types.Schema(type=types.Type.STRING, description="HH:MM, 24h"),
                "repeat": types.Schema(type=types.Type.BOOLEAN),
                "days": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(type=types.Type.STRING),
                    description="Only these weekdays: mon tue wed thu fri sat sun. "
                                "Leave out for every day or a one-off.",
                ),
            },
            required=["what", "at_time"],
        ),
    ),
    types.FunctionDeclaration(
        name="list_reminders",
        description=(
            "Every reminder the member currently has set, with its time and whether it "
            "repeats. Call this whenever they ask what is set, and before cancelling "
            "anything so you can name the right one. Reminders set here do not appear "
            "in the app, so this is the only way they can see the list."
        ),
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
    ),
    types.FunctionDeclaration(
        name="cancel_reminder",
        description=(
            "Stop a reminder for good, repeats included. Pass the exact name "
            "list_reminders returned - call that first if you are not certain, because "
            "cancelling the wrong one is silent and they will only find out when the "
            "reminder they wanted does not arrive. When they say they DID the thing "
            "('vitamin D done', 'took my zinc'), that is mark_reminder_done, not this."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"what": types.Schema(type=types.Type.STRING)},
            required=["what"],
        ),
    ),
    types.FunctionDeclaration(
        name="mark_reminder_done",
        description=(
            "They did the thing a reminder is for: 'vitamin D done', 'took my zinc', "
            "'stretched'. Marks it done for today, so the reminder stops nagging "
            "today and a repeating one comes back on its next day. A task from their "
            "plan or protocol is also ticked off on their day. Pass their words; it "
            "is matched against what is set. Never answer 'done' for something that "
            "has a reminder with 'I can't log that' - this is how you log it."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"what": types.Schema(type=types.Type.STRING)},
            required=["what"],
        ),
    ),
    types.FunctionDeclaration(
        name="estimate_meal",
        description=(
            "Work out a meal from the member's own words - each item with its portion, and "
            "the total - WITHOUT logging it. Always the first step for food. Show them the "
            "result and ask 'Good to log?'; ask its questions first if it "
            "returns any. To change a meal, call this again with the WHOLE corrected meal "
            "in one description. Macros come from the food parser - never pass or invent "
            "numbers. To correct a meal that is already logged, pass its id as replace_id."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "description": types.Schema(
                    type=types.Type.STRING,
                    description="Everything they ate in this meal, in their words, with amounts "
                                "and any share of a recipe ('I had a third of it').",
                ),
                "meal_type": types.Schema(
                    type=types.Type.STRING,
                    enum=["breakfast", "lunch", "dinner", "snack"],
                ),
                "day": types.Schema(type=types.Type.STRING),
                "replace_id": types.Schema(
                    type=types.Type.STRING,
                    description="Id of an already-logged meal this one replaces (from get_logged_day).",
                ),
                "draft_id": types.Schema(
                    type=types.Type.STRING,
                    description="'new' for a different meal, or the ref of the UNLOGGED MEALS "
                                "draft this corrects. Required whenever UNLOGGED MEALS lists any.",
                ),
                "not_saved": types.Schema(
                    type=types.Type.BOOLEAN,
                    description="True after they said it is NOT the saved meal this "
                                "tool suggested.",
                ),
            },
            required=["description"],
        ),
    ),
    types.FunctionDeclaration(
        name="confirm_meal",
        description=(
            "Log a meal draft exactly as shown. Only after the member has said yes to "
            "that breakdown. No arguments logs the most recent draft; draft_id logs that "
            "one; all=true logs every draft in UNLOGGED MEALS ('log both', 'log them all')."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "draft_id": types.Schema(type=types.Type.STRING,
                                         description="Ref from UNLOGGED MEALS."),
                "all": types.Schema(type=types.Type.BOOLEAN),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="log_meal_for",
        description=(
            "Log a meal for OTHER people ('log it for Priya too', 'me, my wife and @sam had "
            "the same'), each with their own portion. Uses the meal draft just shown, or the "
            "meal they logged for themselves a moment ago. Call it as soon as they ask, with "
            "check_only=true: it says whether they can (logging for others needs Entropy "
            "Plus) and who it would go to. Then ask 'Log it for Priya and Sam?' and on yes "
            "call again without check_only. It never logs THEIR portion: if they ate it too, "
            "confirm_meal as usual."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "people": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "who": types.Schema(
                                type=types.Type.STRING,
                                description="Their words: a name they saved ('Sammy'), who "
                                            "they are ('my wife') or @username."),
                            "servings": types.Schema(
                                type=types.Type.NUMBER,
                                description="Their portion of the meal shown: 1 by default, "
                                            "0.5 for half, 2 for double."),
                        },
                        required=["who"],
                    ),
                ),
                "draft_id": types.Schema(type=types.Type.STRING,
                                         description="Ref from UNLOGGED MEALS, if not the latest."),
                "check_only": types.Schema(type=types.Type.BOOLEAN),
            },
            required=["people"],
        ),
    ),
    types.FunctionDeclaration(
        name="save_meal",
        description=(
            "Save a meal as the member's own shortcut, so next time its name alone logs it "
            "('daily lunch'). Saves the open draft named by draft_id, else the newest open "
            "draft, else the meal they most recently logged. Saving does NOT log a draft. "
            "No name from them? Suggest one ('daily lunch', 'usual breakfast') and save on yes."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "name": types.Schema(type=types.Type.STRING,
                                     description="The shortcut name, in their words."),
                "draft_id": types.Schema(type=types.Type.STRING,
                                         description="Ref of the draft to save, if not the latest."),
            },
            required=["name"],
        ),
    ),
    types.FunctionDeclaration(
        name="log_saved_meal",
        description=(
            "Log one of SAVED MEALS by name. Logs straight away with the saved numbers - "
            "they approved them when they saved it, so do not ask 'Good to log?'. Use when "
            "a message is (or contains) a saved meal's name: 'daily lunch', 'my usual "
            "breakfast', 'half the daily lunch', 'daily lunch x2'. Then give the numbers "
            "back and the day total, and that they can say undo."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "name": types.Schema(type=types.Type.STRING),
                "servings": types.Schema(type=types.Type.NUMBER,
                                         description="1 by default; 0.5 for half, 2 for double."),
                "meal_type": types.Schema(type=types.Type.STRING,
                                          enum=["breakfast", "lunch", "dinner", "snack"]),
                "day": types.Schema(type=types.Type.STRING),
                "remember_as": types.Schema(
                    type=types.Type.STRING,
                    description="What they called it, when it did not match and they then "
                                "confirmed which saved meal they meant."),
            },
            required=["name"],
        ),
    ),
    types.FunctionDeclaration(
        name="list_saved_meals",
        description="Their saved meal shortcuts with calories. For 'what are my shortcuts'.",
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
    ),
    types.FunctionDeclaration(
        name="edit_saved_meal",
        description="Rename a saved meal (old name keeps working) or delete it.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "name": types.Schema(type=types.Type.STRING),
                "new_name": types.Schema(type=types.Type.STRING),
                "delete": types.Schema(type=types.Type.BOOLEAN),
            },
            required=["name"],
        ),
    ),
    types.FunctionDeclaration(
        name="decline_save",
        description="They said no to saving a meal you offered to save. Stops that offer recurring.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"draft_id": types.Schema(type=types.Type.STRING)},
        ),
    ),
    types.FunctionDeclaration(
        name="discard_meal",
        description=(
            "Drop a meal draft when they say not to log it. No arguments drops the most "
            "recent; draft_id drops that one; all=true drops every open draft."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "draft_id": types.Schema(type=types.Type.STRING),
                "all": types.Schema(type=types.Type.BOOLEAN),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="remove_meal",
        description=(
            "Delete a meal the member logged, when they say it was wrong, a duplicate, "
            "or they did not eat it. You MUST call get_logged_day in the same turn "
            "first, to get the meal's id and to see what is actually there - what you "
            "said earlier in the conversation is not evidence, and you have claimed a "
            "meal was missing one message after logging it. Delete by id, never guess. "
            "If two meals could match what they said, name them and ask which."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "meal_id": types.Schema(
                    type=types.Type.STRING,
                    description="The meal's id from get_logged_day.",
                ),
                "day": types.Schema(type=types.Type.STRING),
            },
            required=["meal_id"],
        ),
    ),
    types.FunctionDeclaration(
        name="clear_log",
        description=(
            "Unset the water or weight they logged for a day - for something entered by "
            "mistake. This removes the record entirely; it does NOT set it to zero. To "
            "change a value to a different number, use log_water with set=true or "
            "log_weight instead."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "metric": types.Schema(type=types.Type.STRING, enum=["water", "weight"]),
                "day": types.Schema(type=types.Type.STRING),
            },
            required=["metric"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_logged_day",
        description=(
            "What the member has actually logged on a day: water, weight, and every "
            "meal with its own macros plus the day's totals. Use it before answering "
            "'how much water have I had', 'what have I eaten', or any question about a "
            "meal you logged earlier in the conversation - you do NOT remember the "
            "numbers from a previous turn, so look them up rather than guessing. "
            "A null means nothing was logged that day, not zero."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"day": types.Schema(type=types.Type.STRING)},
        ),
    ),
    types.FunctionDeclaration(
        name="get_my_history",
        description=(
            "The member's own recent activity: classes they have logged, at which club "
            "and on which dates. Use it for 'how many classes have I done', 'when did I "
            "last train', 'how's my week looking', or any question about their own past. "
            "This is the only record of what they have actually done - there is no "
            "history tool for water, sleep, weight or meals."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "days_back": types.Schema(
                    type=types.Type.INTEGER,
                    description="How far back to look. Default 30, max 120.",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="get_schedule",
        description=(
            "Classes at a club between two dates, with times and coaches. Use it to "
            "answer 'what's on tomorrow'. Do NOT use it to log a class - "
            "class_log_link handles that and asks the member which one."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "club_slug": types.Schema(type=types.Type.STRING),
                "days_ahead": types.Schema(
                    type=types.Type.INTEGER,
                    description="How many days forward to look. Default 7, max 31.",
                ),
            },
            required=["club_slug"],
        ),
    ),
    # ── the people in their challenges ──────────────────────────────────────
    types.FunctionDeclaration(
        name="find_challenge_people",
        description=(
            "Who is in the member's active challenges, with the name the member gave "
            "each and who they are to the member. Use for 'who's in my challenge', and "
            "before naming someone you are unsure of."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"who": types.Schema(type=types.Type.STRING,
                                            description="Optional: a username, name or 'my wife'.")},
        ),
    ),
    types.FunctionDeclaration(
        name="set_contact",
        description=(
            "Save what the member calls someone in their challenges, and/or who that "
            "person is to them. Use when they say 'call sam Sammy', 'sam is my wife', "
            "'actually she's my girlfriend', or answer your question about someone. "
            "Private to the member. Pass only what they said; leave the other field out."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "who": types.Schema(type=types.Type.STRING,
                                    description="Their username, or the name the member already uses."),
                "nickname": types.Schema(type=types.Type.STRING,
                                         description="The name to show instead of their username. Empty string clears it."),
                "relationship": types.Schema(
                    type=types.Type.STRING,
                    enum=["wife", "husband", "partner", "girlfriend", "boyfriend", "other", "none"],
                    description="'other' with relationship_other for anything else; 'none' clears it."),
                "relationship_other": types.Schema(type=types.Type.STRING,
                                                   description="Their words for it, e.g. 'gym buddy', 'sister'."),
            },
            required=["who"],
        ),
    ),
    types.FunctionDeclaration(
        name="forget_contact",
        description="Remove the name and relationship the member gave someone ('forget sam').",
        parameters=types.Schema(type=types.Type.OBJECT,
                                properties={"who": types.Schema(type=types.Type.STRING)},
                                required=["who"]),
    ),
    types.FunctionDeclaration(
        name="decline_contact",
        description=("The member does not want to say who someone is ('skip', 'don't ask'). "
                     "You will never ask about that person again."),
        parameters=types.Schema(type=types.Type.OBJECT,
                                properties={"who": types.Schema(type=types.Type.STRING)},
                                required=["who"]),
    ),
    types.FunctionDeclaration(
        name="poke",
        description=(
            "Poke someone in the member's challenges, exactly like the Poke button in "
            "the app: they get a notification to show up today. Use when the member asks "
            "you to poke, nudge or remind someone ('poke my husband', 'nudge sam to get "
            "his steps in'). Never poke on your own initiative."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "who": types.Schema(type=types.Type.STRING),
                "challenge": types.Schema(type=types.Type.STRING,
                                          description="Only when they share several and the member named one."),
                "anyway": types.Schema(type=types.Type.BOOLEAN,
                                       description="True only if the member insists after hearing they already did today."),
            },
            required=["who"],
        ),
    ),
    types.FunctionDeclaration(
        name="review_workouts",
        description=(
            "Workouts and sunlight teammates logged by hand that are waiting for the member "
            "to approve before they count in a shared challenge (sunlight shows as the "
            "workout 'Sunlight'). action='list' for 'what's waiting', "
            "'approve' or 'decline' for 'approve Sammy's run' / 'that wasn't a real "
            "workout, decline it'. Only approve or decline when the member says so, "
            "never on your own. If several are waiting, ask which. When they just reply "
            "'approve' or 'decline' to the approval text, call it without who: that works "
            "when one workout is waiting."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "action": types.Schema(type=types.Type.STRING, enum=["list", "approve", "decline"]),
                "who": types.Schema(type=types.Type.STRING,
                                    description="Whose workout: a username, the member's name for them, or 'my wife'."),
                "challenge": types.Schema(type=types.Type.STRING,
                                          description="Only when the member named one."),
                "workout": types.Schema(type=types.Type.STRING,
                                        description="Which workout, their words ('the run'), when several are waiting."),
            },
            required=["action"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_contact_progress",
        description=(
            "How someone in the member's challenges is doing IN THOSE CHALLENGES: done "
            "today, days counted, rank. 'How's my wife doing', 'did sam do it today'. "
            "This is the only thing you may say about another member."
        ),
        parameters=types.Schema(type=types.Type.OBJECT,
                                properties={"who": types.Schema(type=types.Type.STRING)},
                                required=["who"]),
    ),
]

# Tools that write. Withheld entirely when the caller cannot vouch for who it
# is talking to — a model cannot be trusted to decline on its own what it has
# been handed the ability to do.
_WRITE_TOOLS = {"log_water", "log_weight", "log_sleep", "log_workout",
                "create_reminder", "cancel_reminder", "mark_reminder_done",
                "log_meal", "estimate_meal", "confirm_meal", "log_meal_for",
                "discard_meal", "remove_meal", "clear_log",
                "save_meal", "log_saved_meal", "edit_saved_meal", "decline_save",
                # A read, but of one member's own meals, so it needs to know who.
                "list_saved_meals",
                # Writes a row to sun_exposure_sessions. activity_vitamin_d is
                # deliberately NOT here: it only estimates, the same split as
                # estimate_meal and confirm_meal.
                "log_sun_from_activity", "log_sun",
                # Moves an object out of the expiring prefix, so it changes stored
                # state. find_my_photos only reads and is deliberately not here.
                "save_photo",
                # Every contact tool speaks for one member about other members, so
                # even the reads need the caller to be that member.
                "find_challenge_people", "set_contact", "forget_contact",
                "decline_contact", "get_contact_progress", "poke",
                # Approves or declines a teammate's workout in a challenge.
                "review_workouts"}


def tools_for(can_write: bool) -> list:
    """The tool set for this caller.

    Writes are removed from the DECLARATIONS rather than refused at execution
    time, so a caller without an identity never even sees that logging exists
    and cannot be talked into attempting it.
    """
    decls = DECLARATIONS if can_write else [d for d in DECLARATIONS if d.name not in _WRITE_TOOLS]
    return [types.Tool(function_declarations=decls)]


# Back-compat for callers that predate the split; read-only is the safe default.
TOOLS = tools_for(False)


# ── executors ─────────────────────────────────────────────────────────────────

async def _mint(user_id: str, action: str, params: Dict[str, Any], ttl: int = 240) -> str | None:
    """Mint an action token. Service-key only, so this can never run client-side."""
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(
                f"{base}/api/v1/actions/mint",
                headers={"x-service-key": primary_service_key()},
                json={
                    "user_id": user_id,
                    "action": action,
                    "params": params,
                    "source": "message",
                    "channel": "sendblue",
                    "ttl_minutes": ttl,
                },
            )
            if r.status_code != 200:
                logger.warning("assistant.mint_failed", action=action, status=r.status_code)
                return None
            return r.json().get("token")
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.mint_error", action=action, error=str(exc))
        return None


def _short_url(code: str, metric: Optional[str], q: list[str]) -> str:
    """entropylifestyle.com/m[?d=…]#<code>[/<metric>]

    The website stores the code for the tab and forwards to /v, so the code is
    in the address bar for one redirect and never in a link the page builds. A
    bare URL with nothing after it reads as a link in a text, not as noise —
    and it is what iMessage turns into a preview card.
    """
    # The code goes in the fragment: the site serves /m as a single static page
    # (/m/<code> 404'd in production), and a fragment never reaches a server
    # log or a Referer. The query, if any, must come before it.
    return (f"{VITALS_BASE}/m" + (f"?{'&'.join(q)}" if q else "")
            + f"#{code}" + (f"/{metric}" if metric else ""))


#: The app's card page (hos-energy-app docs/share-cards/SPEC.md, D5). Opens the
#: card in the app, or on the website when the app is not installed.
CARD_LINK_BASE = "https://app.entropylifestyle.com/card/"

#: share_card tool kind -> share_templates.kind values that answer it.
CAMPAIGN_KINDS = {
    "day": ("daily", "vitals"),
    "nutrition": ("food",),
    "sunlight": ("sun",),
    "weight": ("weight",),
    "workout": ("workout",),
}

_CARD_TOKEN = re.compile(r"^[A-Za-z0-9_-]{24,128}$")


def _campaign_card_token(user_id: str, kind: str, day_iso: str) -> Optional[str]:
    """The token of a live share-card campaign delivery for this member, kind
    and day, or None.

    A campaign card (share_deliveries, minted by fn_share_campaign_materialize)
    is designed by hand and drawn by the render service, so when one exists for
    what the member is asking about it beats the generic /m card. Only an
    existing delivery is reused: minting one here would need a campaign to hang
    it on (campaign_id is NOT NULL), and a card nobody designed for this member
    is exactly what the fallback already does.

    Prefers the delivery that was sent by text (channel 'eli'), so opens and
    shares are counted against the channel the member is in. Never raises: a
    lookup that fails is the fallback, not an error.
    """
    kinds = CAMPAIGN_KINDS.get(kind)
    if not kinds:
        return None
    try:
        from app.core.database import get_supabase  # noqa: PLC0415

        now = datetime.now(timezone.utc).isoformat()
        res = (
            get_supabase().table("share_deliveries")
            .select("token, channel, created_at, "
                    "share_campaigns!inner(status, share_templates!inner(kind))")
            .eq("user_id", user_id)
            .eq("data_date", day_iso)
            .gt("expires_at", now)
            .order("created_at", desc=True)
            .limit(20)
            .execute()
        )
        rows = res.data or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.campaign_card_lookup_failed", error=str(exc)[:160])
        return None

    def live(r: dict) -> bool:
        camp = r.get("share_campaigns") or {}
        tpl = camp.get("share_templates") or {}
        return (camp.get("status") in ("sending", "sent")
                and tpl.get("kind") in kinds
                and bool(_CARD_TOKEN.match(r.get("token") or "")))

    usable = [r for r in rows if live(r)]
    if not usable:
        return None
    usable.sort(key=lambda r: r.get("channel") != "eli")  # stable: newest eli first
    return usable[0]["token"]


async def revoke_vitals_links(user_id: str) -> None:
    """Every vitals link this member has stops working. Best effort: STOP must
    complete even if the API is down, and the links expire on their own."""
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(
                f"{base}/api/v1/vitals/link/revoke",
                headers={"x-service-key": primary_service_key()},
                json={"user_id": user_id},
            )
        if r.status_code != 200:
            logger.warning("assistant.vitals_revoke_failed", status=r.status_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.vitals_revoke_error", error=str(exc)[:160])


async def _vitals_token(user_id: str) -> Optional[str]:
    """The member's current vitals link token.

    Every /v URL needs it. Without one the page has no session and falls back to
    demo data — so a link sent without a token shows the member someone else's
    day, which is worse than sending no link at all.

    A short code, valid for a week; earlier ones keep working until they
    expire, and STOP or deregister revokes them all (revoke_vitals_links).
    """
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(
                f"{base}/api/v1/vitals/link",
                headers={"x-service-key": primary_service_key()},
                json={"user_id": user_id},
            )
        if r.status_code != 200:
            logger.warning("assistant.vitals_link_failed", status=r.status_code)
            return None
        return r.json().get("token")
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.vitals_link_error", error=str(exc)[:160])
        return None


_WEEKDAYS = {"mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 7}
_DAY_NAMES = {v: k.capitalize() for k, v in _WEEKDAYS.items()}


def _parse_days(raw: Any) -> tuple[list[int] | None, list[str]]:
    """['fri'] / ['Friday', 'mon'] -> ([1, 5], []). Unknown words come back
    in the second list so the model is told, not silently ignored. All seven
    days is every day, returned as None."""
    if not raw:
        return None, []
    if isinstance(raw, str):
        raw = re.split(r"[\s,]+", raw)
    days, bad = set(), []
    for word in raw:
        key = str(word).strip().lower()[:3]
        if not key:
            continue
        if key in _WEEKDAYS:
            days.add(_WEEKDAYS[key])
        else:
            bad.append(str(word))
    if bad or not days:
        return None, bad
    return (None if len(days) == 7 else sorted(days)), []


def _repeats_words(recurring: bool, days: Any) -> str:
    if days:
        days = sorted(int(d) for d in days)
        if days == [1, 2, 3, 4, 5]:
            return "every weekday"
        if days == [6, 7]:
            return "every weekend"
        return "every " + ", ".join(_DAY_NAMES[d] for d in days)
    return "every day" if recurring else "once"


# Reminder ids the API's rearm pass brings back by itself (its
# _NON_PLAN_TASK_PREFIXES). Only these are safe to report as "back on its next
# day" while switched off: a plan-backed one that is off may have been retired
# by plan generation for good.
_SELF_REARMING = ("custom_", "sun_window_", "meal_", "foundation_", "SUPP_", "RUN_", "RUNH_")


def _resting_reminders(user_id: str) -> list:
    """Repeating reminders that are switched off for today only.

    "done" on a reminder switches it off until the 5-minute rearm pass sets
    up its next day, and the API's /active list leaves it out meanwhile. From
    a live thread (2026-11-03): "done" to "submit time approvals", then
    "can you update this reminder to only friday 3 pm?" a minute later, and
    Eli said twice that nothing was set, because for that minute nothing was.
    """
    try:
        from app.core.database import get_supabase  # noqa: PLC0415

        rows = (
            get_supabase().table("user_task_reminders")
            .select("current_task_id, task_name, remind_at_time, apply_to_recurring, "
                    "repeat_days, next_fire_at")
            .eq("user_id", user_id)
            .eq("is_active", False)
            .eq("apply_to_recurring", True)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        logger.info("reminders.resting_failed", error=str(exc)[:120])
        return []
    return [r for r in rows if (r.get("current_task_id") or "").startswith(_SELF_REARMING)]


async def _reminder_rows(user_id: str) -> Any:
    """Everything a member would call "my reminders": what is armed, plus the
    repeating ones resting until their next day, marked resting=True."""
    out = await _api_get(f"/api/v2/tasks/reminder/active/{user_id}")
    if isinstance(out, dict) and out.get("error"):
        return out
    rows = list((out or {}).get("reminders") or []) if isinstance(out, dict) else []
    armed = {r.get("current_task_id") for r in rows}
    rows += [dict(r, resting=True) for r in _resting_reminders(user_id)
             if r.get("current_task_id") not in armed]
    return {"reminders": rows}


def _match_reminder(rows: list, what: str) -> Optional[dict]:
    """The set reminder their words mean: exact name first, then either one
    containing the other ('zinc' / 'Zinc supplement'). Spaces are ignored
    ('vitamin d' / 'Vitamind')."""
    def norm(s: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())

    want = norm(what)
    if not want:
        return None
    exact = [r for r in rows if norm(r.get("task_name")) == want]
    if exact:
        return exact[0]
    return next(
        (r for r in rows
         if norm(r.get("task_name")) and (want in norm(r.get("task_name"))
                                          or norm(r.get("task_name")) in want)),
        None,
    )


#: Reminder ids with no task on the member's day behind them - stopping the
#: reminder is the whole of "done". Challenge sessions and habits (RUN_,
#: RUNH_, HAB_) count only when ticked in the challenge, which needs the app.
_REMINDER_ONLY_PREFIXES = ("custom_", "sun_window_", "meal_")
_CHALLENGE_PREFIXES = ("RUN_", "RUNH_", "HAB_")


async def mark_reminder_done(user_id: str, task_name: str, task_id: str) -> Dict[str, Any]:
    """Done for today: tick the task on their day when there is one, then
    switch the reminder off until its next day.

    The tick is the same write the app makes (POST checkins/.../task), and
    fn_task_reminder_done reads it, so the push ladder stops too. The reminder
    goes off through the API's "done" action, which only ends today; a
    repeating one is re-armed for its next day by the rearm pass."""
    from app.core.database import get_user_local_date  # noqa: PLC0415

    ticked = False
    if task_id and not task_id.startswith(_REMINDER_ONLY_PREFIXES + _CHALLENGE_PREFIXES):
        try:
            today, _tz = get_user_local_date(user_id)
        except Exception:  # noqa: BLE001
            today = None
        if today:
            out = await _api_post(
                f"/api/v1/checkins/{user_id}/{today}/task",
                {"task_id": task_id, "task_name": task_name, "completed": True},
            )
            ticked = not out.get("error")

    off = await _api_post(
        "/api/v2/tasks/reminder/action",
        {"user_id": user_id, "task_id": task_id, "action": "done"},
    )
    if off.get("error"):
        return {"error": f"could not mark {task_name} done right now"}
    result: Dict[str, Any] = {"done": task_name, "reminder": "off for today"}
    if ticked:
        result["ticked_on_their_day"] = True
    if task_id.startswith(_CHALLENGE_PREFIXES):
        result["note"] = ("reminder stopped for today; to count it in the challenge "
                          "they tick it on Today in the app")
    return result


async def _api_post(path: str, body: Dict[str, Any],
                    headers: Dict[str, str] | None = None) -> Dict[str, Any]:
    """POST to the personalization API as the service.

    Returns {"error": ...} rather than raising: a tool result goes back to the
    model, which needs something it can tell the member, not a traceback.
    """
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.post(
                f"{base}{path}",
                headers=headers or {"x-service-key": primary_service_key()},
                json=body,
            )
        if r.status_code >= 300:
            logger.warning("assistant.api_post_failed", path=path, status=r.status_code)
            return {"error": f"that did not save (status {r.status_code})"}
        return r.json() if r.content else {"ok": True}
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.api_post_error", path=path, error=str(exc)[:160])
        return {"error": "could not reach the log right now"}


async def _api_delete(path: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """DELETE on the personalization API as the service."""
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.delete(
                f"{base}{path}",
                headers={"x-service-key": primary_service_key()},
                params=params,
            )
        if r.status_code >= 300:
            logger.warning("assistant.api_delete_failed", path=path, status=r.status_code)
            return {"error": f"could not cancel that (status {r.status_code})"}
        return r.json() if r.content else {"ok": True}
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.api_delete_error", path=path, error=str(exc)[:160])
        return {"error": "could not reach the reminders right now"}


async def _api_get(path: str, params: Dict[str, Any] | None = None,
                   timeout: float = 10.0) -> Any:
    """GET from the personalization API as the service.

    The service key was missing here. It went unnoticed because the only two
    callers were public community reads, which ignore it — the first
    authenticated route to use this (reminder/active) returned 401.
    """
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.get(
                f"{base}{path}",
                params=params or {},
                headers={"x-service-key": primary_service_key()},
            )
            if r.status_code != 200:
                return {"error": f"HTTP {r.status_code}"}
            return r.json()
    except Exception as exc:  # noqa: BLE001
        # Never an empty error: httpx's ReadTimeout has no message, and
        # {"error": ""} passed every `not data.get("error")` check as a success -
        # the day outlook went out on an empty payload that way (2026-10-28).
        return {"error": str(exc)[:120] or type(exc).__name__}


#: The readiness detail reads every wearable day in the window from Open
#: Wearables before it answers, and measured 13 s and 32 s on 2026-10-28. Ten
#: seconds, the default for the other reads, cut it off every time.
READINESS_TIMEOUT_S = 40.0


async def _readiness_window(user_id: str, days: int,
                            timeout: float = None) -> Optional[Dict[str, Any]]:
    """The readiness detail payload: 30 days of score plus 7 metrics with the
    member's own baseline on each.

    One endpoint for every trend question, which is why the trend tools are cheap
    to add. `days` is clamped by the API to 7-30.
    """
    # Once more on failure: a cold or busy personalization API occasionally
    # drops one call, and the answer that follows a failure is "I can't load
    # that" - worse than the second or two a retry costs.
    for attempt in (1, 2):
        # The member's today, not the server's: Cloud Run is on UTC, so from
        # 19:00 Eastern date.today() is tomorrow and the window ends a day late.
        today = log_writer._member_today(user_id).isoformat()
        data = await _api_get(f"/api/v1/ow/readiness/{user_id}/{today}", {"days": days},
                              timeout=timeout or READINESS_TIMEOUT_S)
        if isinstance(data, dict) and "error" not in data and "metrics" in data:
            return data
        error = str((data or {}).get("error") or "no metrics in the reply")[:120]
        logger.warning("assistant.readiness_window_failed", attempt=attempt, error=error)
        if "Timeout" in error:
            break  # a second wait as long as the first helps nobody
    return None


# ── vitamin D from an outdoor session ────────────────────────────────────────
#
# The app does this on the workout detail screen: toggle outdoor, it computes the
# IU for that window and offers to add it to the sun log. Same two steps here,
# split across two tools because the member has to SEE the number before it is
# written — the same estimate-then-confirm the meal path uses, for the same
# reason.
#
# The estimate is held in the session's pending slot, so "yes" writes exactly the
# number they were shown. Recomputing on confirmation would let it drift between
# the question and the answer.

def _recent_activity(user_id: str, hint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Their most recent workout, or the most recent matching a name.

    Bounded to today and yesterday: "the run" means a run they remember, and
    silently reaching back a week would attach vitamin D to the wrong day.
    """
    from app.core.database import get_supabase  # noqa: PLC0415

    since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    try:
        rows = (
            get_supabase().table("user_detected_events")
            .select("id, name, start_time, end_time, duration_seconds, raw")
            .eq("user_id", user_id).eq("category", "workout")
            .gte("end_time", since)
            .order("end_time", desc=True).limit(10).execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.activity_lookup_failed", error=str(exc)[:160])
        return None

    if not rows:
        return None
    h = (hint or "").strip().lower()
    if h and h not in ("last", "latest", "that", "it"):
        for r in rows:
            if h in (r.get("name") or "").lower():
                return r
    return rows[0]


PENDING_SUN = "pending_sun"


async def _window_iu(user_id: str, started: datetime, ended: datetime) -> Optional[Dict[str, Any]]:
    """The personalization API's estimate for one window outdoors (home UV)."""
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    async with httpx.AsyncClient(timeout=20.0, headers=get_p_headers()) as c:
        r = await c.post(f"{base}/api/v1/vitamin-d/activity-iu", json={
            "user_id": user_id, "started_at": started.isoformat(), "ended_at": ended.isoformat()})
    return r.json() if r.status_code == 200 else None


async def _activity_vitamin_d(user_id: str, hint: Optional[str]) -> Dict[str, Any]:
    event = _recent_activity(user_id, hint)
    if not event:
        return {"error": "no workout in the last couple of days to work from"}

    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=20.0, headers=get_p_headers()) as c:
            r = await c.post(f"{base}/api/v1/vitamin-d/activity-iu", json={
                "user_id": user_id,
                "started_at": event["start_time"],
                "ended_at": event["end_time"],
            })
        if r.status_code != 200:
            logger.warning("assistant.activity_iu_failed", status=r.status_code)
            return {"error": "could not work out the vitamin D just now"}
        out = r.json() or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.activity_iu_error", error=str(exc)[:160])
        return {"error": "could not work out the vitamin D just now"}

    if not out.get("available"):
        # Every reason is something they can act on, so it is passed through
        # rather than flattened into a generic failure.
        return {"no_estimate": True, "reason": out.get("reason"),
                "message": out.get("message") or "No estimate available for that one."}

    # Held so the confirmation writes the number they were shown.
    try:
        from app.crud.sessions import set_pending  # noqa: PLC0415
        from app.core.database import get_supabase  # noqa: PLC0415

        # Its own key. It used to share the meal's, so estimating a run's
        # vitamin D silently threw away a meal waiting for "yes".
        set_pending(user_id, get_supabase(), {"sun": {
            "event_id": event["id"],
            "started_at": event["start_time"],
            "ended_at": event["end_time"],
            "iu": out["iu"],
            "avg_uv": out.get("avg_uv"),
            "minutes": out.get("minutes"),
        }}, key=PENDING_SUN)
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.sun_pending_failed", error=str(exc)[:160])
        return {"error": "could not hold that estimate — ask them to try again"}

    return {
        "pending": True,
        "not_logged_yet": "show this and ask whether to add it to their sun log",
        "activity": event.get("name") or "session",
        "minutes": out.get("minutes"),
        "iu": out["iu"],
        "avg_uv": out.get("avg_uv"),
        "note": ("Estimated from the UV at their saved home area, not measured where "
                 "they were — say it is an estimate, once. Then ask whether to add it."),
    }


async def _log_sun_from_activity(user_id: str) -> Dict[str, Any]:
    from app.core.database import get_supabase  # noqa: PLC0415
    from app.crud.sessions import get_pending, set_pending  # noqa: PLC0415

    pending = (get_pending(user_id, get_supabase(), key=PENDING_SUN) or {}).get("sun")
    if not pending:
        return {"error": "there is no estimate waiting — work it out first"}

    db = get_supabase()
    try:
        # Same table and status the app writes from its workout detail screen, so
        # a session logged here and one logged there are the same row.
        db.table("sun_exposure_sessions").insert({
            "user_id": user_id,
            "started_at": pending["started_at"],
            "ended_at": pending["ended_at"],
            "duration_seconds": int((pending.get("minutes") or 0) * 60),
            "estimated_iu": pending["iu"],
            "avg_uv_index": pending.get("avg_uv"),
            "status": "completed",
        }).execute()
    except Exception as exc:  # noqa: BLE001
        logger.error("assistant.sun_log_failed", error=str(exc)[:200])
        return {"error": "could not save that to their sun log"}

    try:
        set_pending(user_id, db, None, key=PENDING_SUN)
    except Exception:  # noqa: BLE001
        pass

    logger.info("assistant.sun_logged_from_activity", iu=pending["iu"])
    return {"logged": True, "iu": pending["iu"], "minutes": pending.get("minutes")}


async def _clubs(user_id: str) -> list[dict]:
    """The member's clubs, read with the service key.

    `GET /community/me/clubs` is bearer-authenticated and the assistant has no
    member session, so this goes to the database view the same way the
    scheduler does.
    """
    from app.core.database import get_supabase

    db = get_supabase()
    try:
        rows = (
            db.table("club_members")
            .select("club_id, clubs(name, slug)")
            .eq("user_id", user_id)
            .eq("status", "active")
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("assistant.clubs_failed", error=str(exc))
        return []

    out = []
    for r in rows:
        c = r.get("clubs") or {}
        # A club with no slug has no public page, so a link to it would 404.
        if c.get("slug"):
            out.append({"name": c.get("name") or "Club", "slug": c["slug"]})
    return out


async def execute(
    name: str, args: Dict[str, Any], user_id: str, can_write: bool = False
) -> Dict[str, Any]:
    """Run one tool. Always returns a dict — the model sees whatever this says,
    so an error has to be phrased as something it can act on.

    `can_write` is checked here as well as at declaration time. Withholding the
    declaration is what stops the model reaching for a write; this is what stops
    a write happening if a declaration ever leaks through a prompt-injected
    name, and the two together mean no single mistake is sufficient.
    """
    if name in _WRITE_TOOLS and not can_write:
        logger.warning("assistant.write_refused", tool=name)
        return {"error": "logging is not available here; offer the link instead"}

    if name == "log_link":
        metric = (args.get("metric") or "").strip()
        if metric not in METRICS:
            return {"error": f"unknown metric '{metric}'", "valid": list(METRICS)}
        q = []
        day = _resolve_day(args.get("day"), user_id)
        if day:
            q.append(f"d={day}")
        if metric == "food" and args.get("scan"):
            q.append("scan=1")
        # The code is what makes the page theirs. Without it they would open a
        # demo, so a link that cannot be signed is not worth sending.
        token = await _vitals_token(user_id)
        if not token:
            return {"error": "could not make a link for their vitals just now"}
        return {"url": _short_url(token, metric, q), "metric": metric,
                "for_day": day or "today"}

    if name == "vitals_link":
        token = await _vitals_token(user_id)
        if not token:
            return {"error": "could not make a link for their vitals just now"}
        day = _resolve_day(args.get("day"), user_id)
        return {
            "url": _short_url(token, None, [f"d={day}"] if day else []),
            "note": "Opens their whole day. The link works for a week.",
        }

    if name in ("get_trends", "compare_metrics"):
        from app.services import trends  # noqa: PLC0415

        from app.services import daily_outlook  # noqa: PLC0415

        days = max(7, min(int(args.get("days") or 30), 30))
        # Today's stored window when the morning build has run: the same numbers
        # in milliseconds instead of a 13-35 s read.
        stored = await daily_outlook.today(user_id)
        payload = (daily_outlook.window(stored["payload"], days) if stored and stored.get("payload")
                   else await _readiness_window(user_id, days))
        if payload is None:
            # Worded so it cannot be read as "they have no data": on 2026-10-22 a
            # dropped call became "I don't have any sleep data for you this week"
            # to a member with five nights logged.
            return {"error": "their history did not load just now - a temporary fault, NOT "
                             "missing data. Say you couldn't load it and to ask again in a "
                             "minute; never say they have no readings."}
        if name == "get_trends":
            return trends.summarise(payload, days, only=(args.get("metric") or None))
        return trends.correlate(payload, args.get("metric_a") or "",
                                args.get("metric_b") or "", days)

    if name == "activity_vitamin_d":
        return await _activity_vitamin_d(user_id, args.get("activity"))

    if name == "log_sun_from_activity":
        return await _log_sun_from_activity(user_id)

    if name == "save_photo":
        return await _save_photo(user_id, args.get("note"))

    if name == "find_my_photos":
        return await _find_my_photos(user_id, args.get("kind"), args.get("days"))

    if name == "share_card":
        # The card kinds the website draws, keyed by what the model may ask for.
        # "day" is the member-facing word for the vitals card; `?share=` is the
        # param the three pages read to open the share sheet themselves, and the
        # metric segment is what /m maps to a page.
        CARDS = {
            "day": (None, "vitals"),
            "nutrition": ("food", "nutrition"),
            "sunlight": ("sunlight", "sunlight"),
            "weight": ("weight", "weight"),
        }
        kind = (args.get("kind") or "day").strip().lower()
        day = _resolve_day(args.get("day"), user_id)
        # A campaign card for this kind and day, when the member has one: the
        # app's /card/<token> page. Otherwise the website card below, unchanged.
        card_token = _campaign_card_token(
            user_id, kind, day or _iso(log_writer._member_today(user_id)))
        if card_token:
            return {
                "url": CARD_LINK_BASE + card_token,
                "card": kind,
                "note": "Opens their card ready to save or share. Send the link on "
                        "its own and say nothing about how to save it.",
            }
        metric, share = CARDS.get(kind, CARDS["day"])
        token = await _vitals_token(user_id)
        if not token:
            return {"error": "could not make their card link just now"}
        q = [f"share={share}"]
        if day:
            q.append(f"d={day}")
        return {
            "url": _short_url(token, metric, q),
            "card": kind,
            "note": "Opens with the card drawn and the share button ready. Send the "
                    "link on its own and say nothing about how to save it.",
        }

    if name == "class_log_link":
        slug = (args.get("club_slug") or "").strip() or None
        token = await _mint(user_id, "log_class_pick", {"slug": slug} if slug else {})
        if not token:
            return {"error": "could not create the link"}
        return {
            "url": f"{ACTION_BASE}/a/{token}",
            "note": "The page asks which club and which class; nothing to ask first.",
        }

    if name == "challenge_link":
        slug = (args.get("club_slug") or "").strip()
        goal_id = (args.get("goal_id") or "").strip()
        if not slug:
            return {"error": "club_slug is required; call get_clubs first"}
        action = "view_challenge" if goal_id else "view_leaderboard"
        params = {"slug": slug, "goal_id": goal_id} if goal_id else {"slug": slug}
        token = await _mint(user_id, action, params)
        if not token:
            return {"error": "could not create the link"}
        return {"url": f"{ACTION_BASE}/a/{token}"}

    if name == "get_clubs":
        clubs = await _clubs(user_id)
        if not clubs:
            return {"clubs": [], "note": "This member is not in a club with a public page."}
        # A member in seventeen clubs would blow the context and help nobody.
        return {"clubs": clubs[:12], "total": len(clubs)}

    if name == "log_water":
        if args.get("set"):
            ml = int(args.get("ml") or round(float(args.get("glasses") or 0) * log_writer.GLASS_ML))
            return log_writer.set_water(user_id, ml, args.get("day"))
        return log_writer.add_water(
            user_id,
            ml=int(args["ml"]) if args.get("ml") is not None else None,
            glasses=float(args["glasses"]) if args.get("glasses") is not None else None,
            day=args.get("day"),
        )

    if name == "log_weight":
        return log_writer.set_weight(
            user_id, float(args.get("value") or 0), args.get("unit") or "lbs", args.get("day")
        )

    if name == "log_sleep":
        bed = (args.get("bedtime") or "").strip()
        wake = (args.get("wake_time") or "").strip()
        if not bed or not wake:
            return {"error": "need both a bedtime and a wake time"}
        day = _log_day(args.get("day"), user_id)
        # The vitals endpoint owns the night: it writes manual_health_entries in
        # the shape the resolver reads, so this shows up on the flower and in
        # the digest rather than in a table only this service knows about.
        #
        # It authenticates with a vitals token, not the service key —
        # `vitals_auth` takes x-vitals-token or a member bearer and nothing
        # else, so a service-key POST gets "Sign in, or open your vitals link".
        # Minting one here is the same call the links use.
        token = await _vitals_token(user_id)
        if not token:
            return {"error": "could not reach the log right now"}
        awake = max(0, int(args.get("awake_minutes") or 0))
        payload = {"bedtime": bed, "wakeTime": wake}
        if awake:
            payload["awakeMinutes"] = awake
        out = await _api_post(f"/api/v1/vitals/{day}/sleep", payload,
                              headers={"x-vitals-token": token})
        if out.get("error"):
            return out
        petal = next((p for p in (out.get("petals") or [])
                      if p.get("id") == "sleep"), {})
        return {"logged": "sleep", "day": day, "bedtime": bed, "wake_time": wake,
                "awake_minutes": awake, "duration": petal.get("value"),
                "note": "One night: this replaces anything logged for that night before."}

    if name == "log_workout":
        activity = (args.get("activity") or "").strip()
        if not activity:
            return {"error": "ask what they did before logging it"}
        day = _log_day(args.get("day"), user_id)
        minutes = args.get("duration_minutes")
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.services import workout_reviews  # noqa: PLC0415
        db = get_supabase()
        # Without minutes it can't count in a challenge, and logging it now then
        # again with the minutes would be two workouts: ask first.
        if not minutes and workout_reviews.in_workout_challenge(user_id, db):
            return {"logged": False, "ask": "how many minutes it was",
                    "why": "it counts in their challenge only with the minutes"}
        # Recorded under the canonical sport: challenges count a workout by
        # matching this name (fn_cc_route_workout), and "pickle ball" as typed
        # missed a pickleball challenge (2026-11-14).
        recorded = workout_sports.recorded_name(args.get("sport"), activity)
        out = await _api_post(
            "/api/v2/entropy/manual-activity",
            {"user_id": user_id, "date": day, "activity_name": recorded,
             "duration_minutes": int(minutes) if minutes else None},
        )
        if out.get("error"):
            return out
        # Echo the name back so the model repeats it: this is where "Walkinh"
        # and "Strength trainy" get caught, while the member is still looking.
        return {"logged": "workout", "day": day, "activity": activity, "recorded_as": recorded,
                "duration_minutes": minutes,
                "counted_toward": out.get("goal_id") or "nothing specific",
                "challenges": workout_reviews.routes(user_id, out.get("id"), db),
                "note": "merged with any matching session the watch recorded"}

    if name == "log_sun":
        from app.core.database import get_supabase, get_user_local_date  # noqa: PLC0415
        from app.services import past_sun  # noqa: PLC0415

        db = get_supabase()
        today, tz_name = get_user_local_date(user_id, db)
        return await past_sun.log(
            user_id, db, day=_log_day(args.get("day"), user_id), today=today, tz_name=tz_name,
            start=args.get("start"), end=args.get("end"), minutes=args.get("minutes"),
            estimate=lambda a, b: _window_iu(user_id, a, b))

    if name == "create_reminder":
        what = (args.get("what") or "").strip()
        at = (args.get("at_time") or "").strip()
        if not what or not at:
            return {"error": "need both what to remind them about and a time"}

        # The `custom_` prefix is what keeps this alive.
        #
        # user_task_reminders is shared with plan-driven reminders, and
        # rearm_recurring_reminders deliberately skips anything plan-backed
        # because plan generation owns those. A reminder created here has no
        # plan task behind it, so with a CPT_ id it would go inactive at the
        # first bedtime cutoff and never come back — which is exactly why 14 of
        # the 21 existing reminders are dead and only 1 is active. The prefix
        # puts it in the class that re-arms on its own, every day, whatever the
        # protocol engine schedules.
        task_id = "custom_" + re.sub(r"[^a-z0-9]+", "_", what.lower()).strip("_")[:40]

        days, bad = _parse_days(args.get("days"))
        if bad:
            return {"error": f"not a weekday: {', '.join(bad)} - use mon tue wed thu fri sat sun"}
        body = {
            "user_id": user_id,
            "task_id": task_id,
            "task_name": what,
            "anchor": "custom",
            "remind_at_time": at,
            "apply_to_recurring": bool(args.get("repeat")) or bool(days),
        }
        if days:
            body["repeat_days"] = days

        out = await _api_post("/api/v2/tasks/reminder/set", body)
        if out.get("error"):
            return out
        if days and out.get("repeat_days") != days:
            # An API without repeat_days drops the field and stores a DAILY
            # reminder - the exact bug this exists to fix. Take it back out.
            await _api_delete("/api/v2/tasks/reminder",
                              {"user_id": user_id, "task_id": task_id,
                               "stop_repeating": "true"})
            return {"error": "weekly reminders are not switched on yet - nothing was set; "
                             "offer every day or a one-off instead"}
        return {"created": what, "at": at,
                "repeats": _repeats_words(bool(body["apply_to_recurring"]), days),
                "note": "read the name, days and time back so a typo is caught now"}

    if name == "list_reminders":
        out = await _reminder_rows(user_id)
        if isinstance(out, dict) and out.get("error"):
            return out
        rows = (out or {}).get("reminders") or []
        if not rows:
            return {"reminders": [], "note": "nothing set"}
        # `next_fire_at` is NOT returned.
        #
        # It is a raw UTC timestamp, and the model read it out verbatim: a
        # member who set a reminder for 11:00 was told "2026-10-03T14:45:00Z".
        # Converting it would not fix it either — _compute_first_fire applies a
        # T-15 lead, so the stored instant is 10:45 local against a stated
        # 11:00, and a reminder that reports two different times is worse than
        # one that reports none.
        #
        # `at` is what the member set and what the reminder will say. The only
        # thing the timestamp adds is today-or-tomorrow, so that is computed in
        # their own timezone and said in words.
        from app.core.database import get_user_local_date  # noqa: PLC0415

        try:
            today_str, tz_name = get_user_local_date(user_id)
        except Exception:  # noqa: BLE001
            today_str, tz_name = None, None

        def _when(iso: Any) -> Optional[str]:
            if not iso or not today_str or not tz_name:
                return None
            try:
                from zoneinfo import ZoneInfo  # noqa: PLC0415

                local = datetime.fromisoformat(
                    str(iso).replace("Z", "+00:00")
                ).astimezone(ZoneInfo(tz_name))
            except Exception:  # noqa: BLE001
                return None
            d = local.date().isoformat()
            if d == today_str:
                return "today"
            if d < today_str:
                return None
            if d == (date.fromisoformat(today_str) + timedelta(days=1)).isoformat():
                return "tomorrow"
            # A weekly one can be days out; name the day rather than "tomorrow".
            return local.strftime("%A")

        return {
            "reminders": [
                {
                    "what": r.get("task_name"),
                    "at": r.get("remind_at_time"),
                    "repeats": _repeats_words(bool(r.get("apply_to_recurring")),
                                              r.get("repeat_days")),
                    "next": ("done for today - back on its next day" if r.get("resting")
                             else _when(r.get("next_fire_at"))),
                }
                for r in rows
            ],
            "note": "times are the member's own local times — say them as written. "
                    "One marked done for today is still set and can be changed or "
                    "cancelled like any other",
        }

    if name == "cancel_reminder":
        what = (args.get("what") or "").strip()
        if not what:
            return {"error": "which reminder? call list_reminders first"}

        # Matched by name against what is actually set, not by rebuilding the
        # id from their words. "cancel the zinc one" and the stored "Zinc
        # supplement" produce different slugs, and a DELETE on a guessed id
        # succeeds silently while the reminder keeps firing.
        listed = await _reminder_rows(user_id)
        rows = (listed or {}).get("reminders") or [] if isinstance(listed, dict) else []
        match = _match_reminder(rows, what)
        if not match:
            return {"error": f"nothing set matching '{what}'",
                    "currently_set": [r.get("task_name") for r in rows]}

        # stop_repeating: without it the API only switches the reminder off
        # for today, and the 5-minute rearm pass brings a repeating one back
        # for tomorrow - "cancel" that did not cancel.
        out = await _api_delete(
            "/api/v2/tasks/reminder",
            {"user_id": user_id, "task_id": match.get("current_task_id") or "",
             "stop_repeating": "true"},
        )
        if out.get("error"):
            return out
        return {"cancelled": match.get("task_name")}

    if name == "mark_reminder_done":
        what = (args.get("what") or "").strip()
        if not what:
            return {"error": "done with what? call list_reminders"}
        listed = await _reminder_rows(user_id)
        rows = (listed or {}).get("reminders") or [] if isinstance(listed, dict) else []
        match = _match_reminder(rows, what)
        if not match:
            return {"error": f"no reminder set matching '{what}'",
                    "currently_set": [r.get("task_name") for r in rows]}
        if match.get("resting"):
            return {"done": match.get("task_name"), "already": True,
                    "note": "it was already marked done today; it is back on its next day"}
        return await mark_reminder_done(user_id, match.get("task_name") or what,
                                        match.get("current_task_id") or "")

    if name in ("log_meal", "estimate_meal"):
        desc = (args.get("description") or "").strip()
        if not desc:
            return {"error": "nothing to estimate — ask what they ate"}
        # "[photo: …]" is the TRANSCRIPT line for a photo turn, not a description
        # of food. Estimating from it invented a 100 kcal "photo of food" from a
        # picture of a water bottle.
        #
        # Still refused now that photos are visible, and for a sharper reason: a
        # real food photo never reaches the model at all — it is read, estimated
        # and held as a pending draft before the model is asked anything. So a
        # model reaching for estimate_meal with "[photo" in hand is working from
        # history, not from an image, and the draft it wants already exists.
        if desc.lower().startswith("[photo"):
            return {"error": "that is a transcript line, not a meal. If a photo "
                             "was estimated, the draft is already pending — "
                             "confirm it. Otherwise ask what they ate, in words."}
        # log_meal is no longer offered; a stale call still only estimates, so
        # nothing reaches the log without a yes.
        return await log_writer.estimate_meal(
            user_id, desc, args.get("meal_type"), args.get("day"), args.get("replace_id"),
            args.get("draft_id"), bool(args.get("not_saved")))

    if name == "confirm_meal":
        return await log_writer.confirm_meal(user_id, args.get("draft_id"), bool(args.get("all")))

    if name == "log_meal_for":
        from app.services import log_for_others  # noqa: PLC0415

        try:
            return await log_for_others.log_meal_for(
                user_id, list(args.get("people") or []), args.get("draft_id"),
                bool(args.get("check_only")))
        except Exception as exc:  # noqa: BLE001
            logger.warning("assistant.log_meal_for_failed", error=str(exc)[:160])
            return {"error": "logging for others isn't available right now — try again soon"}

    if name in ("save_meal", "log_saved_meal", "list_saved_meals",
                "edit_saved_meal", "decline_save"):
        # A storage failure is an answer the model can relay, not a dead turn.
        try:
            if name == "save_meal":
                return log_writer.save_meal(user_id, args.get("name") or "", args.get("draft_id"))
            if name == "log_saved_meal":
                return await log_writer.log_saved_meal(
                    user_id, args.get("name") or "", args.get("servings") or 1,
                    args.get("meal_type"), args.get("day"), args.get("remember_as"))
            if name == "list_saved_meals":
                return log_writer.list_saved_meals(user_id)
            if name == "edit_saved_meal":
                return log_writer.edit_saved_meal(user_id, args.get("name") or "",
                                                  args.get("new_name"), bool(args.get("delete")))
            return log_writer.decline_save(user_id, args.get("draft_id"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("assistant.saved_meal_tool_failed", tool=name, error=str(exc)[:160])
            return {"error": "saved meals aren't available right now — log it the usual way"}

    if name == "discard_meal":
        return log_writer.discard_meal(user_id, args.get("draft_id"), bool(args.get("all")))

    if name == "remove_meal":
        mid = (args.get("meal_id") or "").strip()
        if not mid:
            return {"error": "need the meal id — call get_logged_day first"}
        return await log_writer.remove_meal(user_id, mid, args.get("day"))

    if name == "clear_log":
        return log_writer.clear_metric(user_id, args.get("metric") or "", args.get("day"))

    if name == "get_logged_day":
        return log_writer.get_day(user_id, args.get("day"))

    if name == "get_my_history":
        from app.core.database import get_supabase  # noqa: PLC0415

        back = min(int(args.get("days_back") or 30), 120)
        since = (date.today() - timedelta(days=back)).isoformat()
        db = get_supabase()
        try:
            rows = (
                db.table("club_class_logs")
                .select("log_date, club_id, clubs(name)")
                .eq("user_id", user_id)
                .gte("log_date", since)
                .order("log_date", desc=True)
                .limit(60)
                .execute()
            ).data or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("assistant.history_failed", error=str(exc))
            return {"error": "could not read the history"}

        logs = [
            {"date": r.get("log_date"), "club": (r.get("clubs") or {}).get("name") or "a club"}
            for r in rows
        ]
        # The count is what they asked for; the rows are so the model can say
        # "Tuesday and Thursday" rather than only a number.
        return {
            "classes_logged": len(logs),
            "since": since,
            "most_recent": logs[0] if logs else None,
            "log": logs[:20],
            "note": "Class logs only. There is no history for water, sleep, weight or meals.",
        }

    if name in ("find_challenge_people", "set_contact", "forget_contact",
                "decline_contact", "get_contact_progress", "poke"):
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.services import contacts  # noqa: PLC0415

        db, who = get_supabase(), (args.get("who") or "").strip()
        if name == "find_challenge_people":
            everyone = contacts.people(contacts.challenges(user_id, db))
            found = contacts.resolve(everyone, who) if who else everyone
            return {"people": [contacts.view(p) for p in found][:25]}
        if not who:
            return {"error": "say who — a username or the name they use"}
        if name == "set_contact":
            return contacts.set_contact(user_id, db, who, args.get("nickname"),
                                        args.get("relationship"), args.get("relationship_other"))
        if name == "forget_contact":
            return contacts.forget(user_id, db, who)
        if name == "decline_contact":
            return contacts.decline(user_id, db, who)
        if name == "poke":
            return await contacts.poke(user_id, db, who, args.get("challenge"), bool(args.get("anyway")))
        return contacts.progress(user_id, db, who)

    if name == "review_workouts":
        from app.core.database import get_supabase  # noqa: PLC0415
        from app.services import workout_reviews  # noqa: PLC0415

        return workout_reviews.review(user_id, get_supabase(), (args.get("action") or "list").strip(),
                                      args.get("who"), args.get("challenge"), args.get("workout"))

    if name == "get_challenges":
        slug = (args.get("club_slug") or "").strip()
        if not slug:
            return {"error": "club_slug is required"}
        data = await _api_get(f"/api/v1/community/{slug}")
        if isinstance(data, dict) and data.get("error"):
            return data
        items = (data or {}).get("challenges") or []
        return {
            "challenges": [
                {
                    "id": c.get("id"),
                    "name": c.get("name") or c.get("title"),
                    "status": c.get("status"),
                    "endsAt": c.get("endsAt") or c.get("ends_at"),
                }
                for c in items[:6]
            ]
        }

    if name == "get_schedule":
        slug = (args.get("club_slug") or "").strip()
        if not slug:
            return {"error": "club_slug is required"}
        ahead = min(int(args.get("days_ahead") or 7), 31)
        today = date.today()
        data = await _api_get(
            f"/api/v1/community/{slug}/schedule",
            {"from": _iso(today), "to": _iso(today + timedelta(days=ahead)), "kind": "class"},
        )
        if isinstance(data, dict) and data.get("error"):
            return data
        items = (data or {}).get("items") or []
        return {
            "classes": [
                {
                    "name": i.get("name"),
                    "date": i.get("date"),
                    "time": i.get("startTime"),
                    "coach": i.get("coachName"),
                    "going": i.get("goingCount"),
                }
                for i in items[:12]
            ]
        }

    return {"error": f"unknown tool '{name}'"}

# ── photos the member sent ────────────────────────────────────────────────────


async def _save_photo(user_id: str, note: str | None = None) -> Dict[str, Any]:
    """Keep the most recent photo past the 90-day expiry.

    WHY THE MOST RECENT AND NOT AN ID

    The member says "save that". They have no id and should never be asked for
    one, and the model cannot invent a correct one. The newest photo IS the one
    they mean — a photo is saved in the turn or two after it arrives, and if they
    meant an older one they will say which, at which point find_my_photos finds it
    and the conversation can be about that instead.
    """
    from app.services import photo_store  # noqa: PLC0415

    recent = await photo_store.recall(user_id, limit=1)
    if not recent:
        return {"error": "there is no photo to save — ask them to send it again"}

    photo = recent[0]
    if photo.get("pinned"):
        return {"saved": True, "already": True, "kind": photo.get("kind"),
                "note": "already kept — say so rather than claiming to save it again"}

    if not await photo_store.pin(user_id, photo["id"]):
        return {"error": "could not save that photo just now"}

    out = {"saved": True, "kind": photo.get("kind")}
    if note:
        out["their_note"] = note
    return out


#: Per-photo payload sent to the model. Twenty full readings would be most of the
#: context window, and a meal with eight itemised entries is the bulk of it, so
#: each record is cut to what a reply can actually use.
_RECALL_ITEM_CAP = 6


def _recall_view(photo: Dict[str, Any]) -> Dict[str, Any]:
    """One stored photo, trimmed for a reply.

    The whole extraction goes in for the small kinds and a summary for meals,
    because "what did I eat at that restaurant" needs the dish names and roughly
    what they cost, not every macro of every item.
    """
    kind = photo.get("kind") or "other"
    ex = photo.get("extraction") or {}
    view: Dict[str, Any] = {
        "when": (photo.get("created_at") or "")[:10],
        "kind": kind,
        "kept": bool(photo.get("pinned")),
    }
    if photo.get("caption"):
        view["they_said"] = photo["caption"]

    if kind == "meal":
        if ex.get("title"):
            view["meal"] = ex["title"]
        items = ex.get("items") or []
        if items:
            view["items"] = [
                {k: i.get(k) for k in ("name", "portion", "calories") if i.get(k) is not None}
                for i in items[:_RECALL_ITEM_CAP]
            ]
            if len(items) > _RECALL_ITEM_CAP:
                view["more_items"] = len(items) - _RECALL_ITEM_CAP
        total = ex.get("total") or {}
        if total.get("calories") is not None:
            view["total_calories"] = total["calories"]
        return view

    if ex.get("saw"):
        view["saw"] = ex["saw"]
    details = ex.get("details") or {}
    if kind == "menu":
        dishes = details.get("dishes") or []
        view["restaurant"] = details.get("restaurant")
        view["dishes"] = [d.get("name") for d in dishes[:12] if d.get("name")]
    elif kind == "ingredient_label":
        view["product"] = details.get("product_name")
        view["per_serving"] = details.get("per_serving")
        view["flags"] = details.get("flags")
    elif kind == "workout_screenshot":
        view["activity"] = details.get("activity")
        view["as_shown"] = details.get("as_shown")
        if ex.get("matched_event"):
            view["from_their_account"] = ex["matched_event"]
    elif details.get("description"):
        view["description"] = details["description"]

    return {k: v for k, v in view.items() if v not in (None, [], {})}


async def _find_my_photos(user_id: str, kind: str | None = None,
                          days: int | None = None) -> Dict[str, Any]:
    """What they sent before, and what was read out of it. Never the images."""
    from app.services import photo_store  # noqa: PLC0415

    photos = await photo_store.recall(
        user_id, kind=kind or None, days=days or None, limit=12)
    if not photos:
        return {
            "photos": [],
            "note": ("nothing stored matches. Say you do not have it — do not "
                     "describe a photo that is not here."),
        }
    return {"photos": [_recall_view(p) for p in photos], "count": len(photos)}
