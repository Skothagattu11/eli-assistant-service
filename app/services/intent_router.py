import re
from enum import Enum
from typing import Optional
import structlog

logger = structlog.get_logger(__name__)


class Intent(str, Enum):
    TASK_COMPLETE = "task_complete"
    TASK_SKIP = "task_skip"
    TASK_SWAP = "task_swap"
    TASK_SWAP_CONFIRM = "task_swap_confirm"
    TASK_WHY = "task_why"
    RELAY_CONFIRM = "relay_confirm"
    RELAY_DENY = "relay_deny"
    CHECKIN_RATING = "checkin_rating"
    DEACTIVATE = "deactivate"
    QUESTION = "question"
    CART_CHECK = "cart_check"
    REHAB_LOOKUP = "rehab_lookup" # injury/pain → fetch rehab protocol + deep link
    CHITCHAT = "chitchat"


_PATTERNS: list[tuple[re.Pattern, Intent]] = [
    (re.compile(r"^stop$", re.I), Intent.DEACTIVATE),
    (re.compile(r"^(done|finished|completed|✓|👍)$", re.I), Intent.TASK_COMPLETE),
    (re.compile(r"^(skip|not today|pass|nope)$", re.I), Intent.TASK_SKIP),
    (re.compile(r"^(swap|alternative|different|another)", re.I), Intent.TASK_SWAP),
    (re.compile(r"^(why|reason|explain)\??\s*$", re.I), Intent.TASK_WHY),
]

# Rehab detection — body part + symptom (both must be present), or direct rehab keywords
_REHAB_BODY = re.compile(
    r"\b(calf|calves|achilles|heel|plantar|arch|knee|kneecap|patella|ankle|"
    r"elbow|tennis elbow|shin|tibial|hamstring|quad|quadricep|glute|hip flexor|"
    r"shoulder|rotator|wrist|lower back|back)\b",
    re.I,
)
_REHAB_SYMPTOM = re.compile(
    r"\b(pain|painful|sore|soreness|ache|aching|stiff|stiffness|tight|tightness|"
    r"hurt|hurts|hurting|strain|strained|sprain|sprained|swollen|inflammation|"
    r"inflamed|DOMS|tender|throbbing|burning|weak|weakness)\b",
    re.I,
)
_REHAB_DIRECT = re.compile(
    r"\b(rehab|prehab|rehabilitation|injury protocol|recovery protocol|"
    r"exercises? for (my )?\w+|sport.specific workout|pre-?hab|injury exercises?)\b",
    re.I,
)

_RELAY_YES = re.compile(r"^(yes|yeah|yep|sure|ok|okay)$", re.I)
_RELAY_NO = re.compile(r"^(no|nope|nah)$", re.I)
_SWAP_NUM = re.compile(r"^[123]$")
_CHECKIN_RATING = re.compile(r"^\d+$")


class IntentRouter:
    def classify_regex(self, text: str, session: dict) -> Optional[Intent]:
        text = text.strip()

        if session.get("pending_relay"):
            if _RELAY_YES.match(text):
                return Intent.RELAY_CONFIRM
            if _RELAY_NO.match(text):
                return Intent.RELAY_DENY

        if session.get("pending_swap") and _SWAP_NUM.match(text):
            return Intent.TASK_SWAP_CONFIRM

        if session.get("pending_checkin") and _CHECKIN_RATING.match(text):
            val = int(text)
            if 1 <= val <= 10:
                return Intent.CHECKIN_RATING

        # A meal is waiting for "yes". "done", "👍" and "ok" are answers to it,
        # not task completions — only STOP keeps its meaning.
        if session.get("pending_meal"):
            for pattern, intent in _PATTERNS:
                if intent == Intent.DEACTIVATE and pattern.search(text):
                    return intent
            return None

        for pattern, intent in _PATTERNS:
            if pattern.search(text):
                return intent

        # Rehab/injury detection — body part + symptom, or direct rehab keyword
        if _REHAB_DIRECT.search(text) or (
            _REHAB_BODY.search(text) and _REHAB_SYMPTOM.search(text)
        ):
            return Intent.REHAB_LOOKUP

        return None

    async def classify_with_llm(self, text: str) -> Intent:
        """Gemini Flash Lite classification for messages that don't match regex."""
        from app.services.gemini_client import get_client, make_config, FLASH_LITE

        prompt = f"""Classify this message from a health app user into exactly one category.

Message: "{text}"

Categories:
- CART_CHECK: User is listing multiple grocery/store items to check alignment with their diet (must have 2+ items separated by commas or line breaks, e.g. "almond butter, eggs, white bread")
- QUESTION: User is asking anything — including food, nutrition, workouts, health, or lifestyle questions
- CHITCHAT: Greeting, acknowledgement, or off-topic

Reply with ONLY the category name."""

        client = get_client()
        config = make_config(temperature=0, max_tokens=20)
        response = await client.aio.models.generate_content(
            model=FLASH_LITE,
            contents=prompt,
            config=config,
        )
        label = response.text.strip().upper()

        intent_map = {
            "CART_CHECK": Intent.CART_CHECK,
            "QUESTION": Intent.QUESTION,
            "CHITCHAT": Intent.CHITCHAT,
        }
        return intent_map.get(label, Intent.QUESTION)
