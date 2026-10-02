"""What is in this photo, and what can be read out of it.

ONE CALL, NOT TWO

The obvious shape is "classify, then extract" — a cheap call to decide what the
picture is, then a second one to read it. That doubles the cost of every food
photo, which is the common case, for no gain: the model that can tell a plate from
a screenshot is the same model that itemises the plate, and it is already looking.

So this is one call whose instructions branch. The reply always carries `kind`,
and the fields beside it depend on which kind was chosen — a meal comes back as
the same object `log_writer._parse_photo` has always returned, so the food path
downstream is unchanged, byte for byte.

WHAT THE KINDS ARE FOR

They are not a taxonomy for its own sake. Each one exists because it changes what
happens next:

    meal                the deterministic breakdown, then "what do you want to
                        do with it" — numbers that never pass through a chatty
                        model
    workout_screenshot  identify the session, then look it up in their account
                        and answer from the STORED event, not from the pixels
    menu                a dish list, so "what should I order" is answerable
                        against their goals
    ingredient_label    the panel, so "can I eat this" has something to read
    body               shown, never scored. No model opinion on a member's body.
    document           a lab slip or a prescription: say what it looks like and
                        point at the proper upload path, which is analysed and
                        stored as a lab document
    other              describe it and ask what they want to know

WHY THE SCREENSHOT CASE EXTRACTS DATES AND NOT NUMBERS

A Strava screenshot is almost always a run the webhook ALREADY ingested — same
member, same phone, minutes earlier. Reading "5.2 km" off the pixels when the real
row is one query away is how an assistant ends up contradicting the member's own
account. So the extraction here is for IDENTIFYING the session — what activity,
what day, what time, how long. The headline numbers come along as `as_shown`, to
be used only when no stored event matches, and labelled as read from the picture
when they are.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

#: Kinds the router can return. Mirrors member_photo_service.KINDS on the
#: personalization side — that service stores whatever it is given but normalises
#: anything unknown to "other", so a drift here degrades rather than breaks.
KINDS = ("meal", "workout_screenshot", "menu", "ingredient_label",
         "body", "document", "other")

#: Kinds whose reply is a conversation rather than a logged number.
CONVERSATIONAL = frozenset({"workout_screenshot", "menu", "ingredient_label",
                            "body", "document", "other"})

_GATE = """Decide what this photo IS, then read it. Return ONE JSON object, no markdown.

Start with "kind", exactly one of:

  "meal"               real food or drink, ready to eat or drink. A plated meal, a
                       cooked dish, a bowl, a snack in its wrapper, a piece of
                       fruit, a coffee. EDIBILITY is the test, not photo quality —
                       a badly lit curry is still a meal.
  "workout_screenshot" a screenshot from a fitness app or watch showing ONE
                       ACTIVITY that already happened: Strava, Garmin, WHOOP,
                       Oura, Apple Fitness, a treadmill display. It shows at
                       least one of time, distance, pace, elevation or heart rate.
                       A food or calorie log, a macro ring, a weight chart or a
                       step count for the day is NOT this — those are "other",
                       even though they are also app screens full of numbers.
  "menu"               a restaurant menu, a board, a printed list of dishes.
  "ingredient_label"   a nutrition panel or ingredients list on packaging.
  "body"               a photo of a person's body, a progress shot, a mirror
                       selfie.
  "document"           a lab report, blood results, a prescription, a doctor's
                       letter.
  "other"              anything else at all.

Then add the fields for that kind, and NOTHING for the others.

If kind is "meal", also set "is_food": true and return the full meal object
described below.

If kind is anything else, set "is_food": false, and add:
  "saw": "<3-6 words for what is actually in the frame>"
  "details": { ... as follows ... }

details for "workout_screenshot" — the point is to IDENTIFY the session so it can
be matched against the one already in their account, so prefer the labels over the
numbers:
  {"activity": "Running|Cycling|Pickleball|...  as the app names it",
   "date_text": "whatever date the screenshot shows, verbatim, or null",
   "time_text": "start or finish time as shown, verbatim, or null",
   "duration_text": "as shown, verbatim, or null",
   "as_shown": {"distance": "...", "pace": "...", "duration": "...",
                "avg_hr": "...", "max_hr": "...", "calories": "...",
                "elevation": "...", "any other headline number": "..."},
   "app": "Strava|Garmin|WHOOP|Apple|unknown"}
Copy as_shown values VERBATIM including units. Never convert, never round, never
compute a missing one.

details for "menu":
  {"restaurant": "name or null",
   "dishes": [{"name": "...", "description": "as printed or null",
               "price": "as printed or null"}],
   "cuisine": "short guess or null"}
List every dish you can read, up to 40.

details for "ingredient_label":
  {"product_name": "...", "serving_size": "...",
   "per_serving": {"calories": "...", "protein": "...", "carbs": "...",
                   "sugar": "...", "fat": "...", "sodium": "...", "fiber": "..."},
   "ingredients": ["in the order printed"],
   "flags": ["added sugar", "seed oil", "artificial sweetener", ...]}
Values verbatim with units. Omit anything not printed — never estimate a panel.

details for "body":
  {"view": "front|side|back|unclear", "note": null}
Describe NOTHING about the person. No body composition, no weight guess, no
assessment of their physique, no comment on how they look. "note" stays null.

details for "document":
  {"doc_kind": "blood panel|prescription|letter|other",
   "issuer": "lab or clinic name, or null",
   "date_text": "as printed, or null"}
Do NOT transcribe clinical values or interpret results here.

details for "other":
  {"description": "one plain sentence about what is in the frame"}

THE MEAL OBJECT, used only when kind is "meal":
"""

#: Caption is a hint and never an override: "my lunch" must not turn a photo of a
#: desk into lunch. Stated here because the same sentence has to hold for every
#: kind, not just food.
_CAPTION_RULE = ('\n\nThe member also wrote: "{caption}"\n'
                 "Treat that as a hint about what they want to know. It must NOT "
                 "change your decision about what the photo actually is.")


def _prompt(caption: Optional[str]) -> str:
    from app.api.media_routes import _PHOTO_MEAL_PROMPT  # noqa: PLC0415

    prompt = _GATE + _PHOTO_MEAL_PROMPT
    if caption:
        prompt += _CAPTION_RULE.format(caption=caption[:400])
    return prompt


async def read(image: bytes, mime: str, caption: Optional[str] = None) -> Dict[str, Any]:
    """Classify and extract in one call.

    Raises ValueError when the model cannot be read at all, which the caller turns
    into "I could not read that photo" rather than a guess.
    """
    from app.services.gemini_client import (  # noqa: PLC0415
        FLASH, extract_json, get_client, make_config,
    )
    from google.genai import types  # noqa: PLC0415

    try:
        resp = await get_client().aio.models.generate_content(
            model=FLASH,
            contents=[types.Content(role="user", parts=[
                types.Part(text=_prompt(caption)),
                types.Part.from_bytes(data=image, mime_type=mime),
            ])],
            # thinking_budget=0 is load-bearing, not a tuning choice.
            # gemini-2.5-flash thinks by default and those tokens are drawn from
            # max_output_tokens, so a photo that provokes a long deliberation runs
            # out part-way through the object and emits JSON cut off mid-string —
            # observed here on a Strava screenshot, 532 tokens of thinking, the
            # reply ending at `"activity": "M`. No parser recovers that, so a
            # photo that was read perfectly becomes "I could not read that photo".
            #
            # Nothing is lost: this is transcription against a fixed schema, which
            # is the one job thinking does not help with. meal_routes and
            # media_routes pass 0 for the same reason.
            config=make_config(json_mode=True, temperature=0, max_tokens=4096,
                               thinking_budget=0),
        )
        parsed = extract_json(resp.text) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("photo_reader.failed", error=str(exc)[:160])
        raise ValueError("could not read that photo") from exc

    if isinstance(parsed, list):
        parsed = {"items": parsed}
    return normalise(parsed)


def normalise(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """Make `kind` and `is_food` agree, whatever the model returned.

    They encode the same decision twice, which is deliberate — `is_food` is what
    the food path has always branched on and must keep working — but two fields
    for one fact can disagree. One of them has to win, and it is `kind`: it is the
    field with the explicit definitions above, while `is_food` is a derived
    convenience.

    An unrecognised or missing kind becomes "other" rather than a guess at food.
    Misreading a screenshot as a meal invents calories; misreading a meal as
    "other" asks the member a question.
    """
    kind = str(parsed.get("kind") or "").strip().lower()

    if kind not in KINDS:
        # Fall back to the older signal when the new one is unusable, so a model
        # that answers in the previous format still logs food correctly.
        if parsed.get("is_food") is True:
            kind = "meal"
        elif parsed.get("items"):
            kind = "meal"
        else:
            kind = "other"

    parsed["kind"] = kind
    parsed["is_food"] = kind == "meal"

    if kind != "meal":
        details = parsed.get("details")
        parsed["details"] = details if isinstance(details, dict) else {}
        if not (parsed.get("saw") or "").strip():
            parsed["saw"] = _saw_fallback(kind, parsed["details"])
        # A body photo gets no commentary, whatever the model felt like adding.
        if kind == "body":
            parsed["details"] = {"view": parsed["details"].get("view") or "unclear",
                                 "note": None}
    return parsed


_SAW_DEFAULT = {
    "workout_screenshot": "a workout screenshot",
    "menu": "a menu",
    "ingredient_label": "a nutrition label",
    "body": "a photo of you",
    "document": "a medical document",
    "other": "something I could not place",
}


def _saw_fallback(kind: str, details: Dict[str, Any]) -> str:
    if kind == "workout_screenshot" and details.get("activity"):
        return f"a {details['activity']} screenshot"
    if kind == "menu" and details.get("restaurant"):
        return f"a menu from {details['restaurant']}"
    if kind == "ingredient_label" and details.get("product_name"):
        return f"the label on {details['product_name']}"
    if kind == "other" and details.get("description"):
        return str(details["description"])[:80]
    return _SAW_DEFAULT.get(kind, "a photo")
