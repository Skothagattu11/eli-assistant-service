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
    MEAL_LOG = "meal_log"
    MEAL_FETCH = "meal_fetch"     # "what have I eaten", "show my meals", "my meals today"
    RELAY_CONFIRM = "relay_confirm"
    RELAY_DENY = "relay_deny"
    CHECKIN_RATING = "checkin_rating"
    DEACTIVATE = "deactivate"
    QUESTION = "question"
    CART_CHECK = "cart_check"
    CHITCHAT = "chitchat"


_PATTERNS: list[tuple[re.Pattern, Intent]] = [
    (re.compile(r"^stop$", re.I), Intent.DEACTIVATE),
    (re.compile(r"^(done|finished|completed|✓|👍)$", re.I), Intent.TASK_COMPLETE),
    (re.compile(r"^(skip|not today|pass|nope)$", re.I), Intent.TASK_SKIP),
    (re.compile(r"^(swap|alternative|different|another)", re.I), Intent.TASK_SWAP),
    (re.compile(r"^(why|reason|explain)\??\s*$", re.I), Intent.TASK_WHY),
    # Meal fetch — "what have I eaten", "my meals", "show meals", "food log"
    (re.compile(r"\b(what (have|did) i (eat|ate|have)|my meals|show meals|food log|what i('ve)? eaten|nutrition today)\b", re.I), Intent.MEAL_FETCH),
    (re.compile(r"\b(had|ate|just had|just ate|eating)\b", re.I), Intent.MEAL_LOG),
]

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

        for pattern, intent in _PATTERNS:
            if pattern.search(text):
                # Don't classify as MEAL_LOG if the message is a question
                if intent == Intent.MEAL_LOG and "?" in text:
                    continue
                return intent

        return None

    async def classify_with_llm(self, text: str) -> Intent:
        """Gemini Flash Lite classification for messages that don't match regex."""
        from app.services.gemini_client import get_client, make_config, FLASH_LITE

        prompt = f"""Classify this message from a health app user into exactly one category.

Message: "{text}"

Categories:
- CART_CHECK: User is listing multiple grocery/store items to check alignment with their diet (must have 2+ items separated by commas or line breaks, e.g. "almond butter, eggs, white bread")
- MEAL_LOG: User is REPORTING food they actually consumed — past or present tense (e.g. "had oatmeal", "just ate a banana", "ate junk food today"). NOT a question about food.
- QUESTION: User is asking anything — including questions that mention food (e.g. "is almond butter good for me?", "should I eat before my workout?", "what should I have for lunch?")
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
            "MEAL_LOG": Intent.MEAL_LOG,
            "QUESTION": Intent.QUESTION,
            "CHITCHAT": Intent.CHITCHAT,
        }
        return intent_map.get(label, Intent.QUESTION)
