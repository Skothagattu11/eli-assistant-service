import pytest
from app.services.intent_router import IntentRouter, Intent


@pytest.fixture
def router():
    return IntentRouter()


def test_done_variants(router):
    for text in ["done", "Done", "DONE", "finished", "completed", "✓", "👍"]:
        assert router.classify_regex(text, {}) == Intent.TASK_COMPLETE, f"Failed for: {text}"


def test_skip_variants(router):
    for text in ["skip", "Skip", "not today", "pass", "nope"]:
        assert router.classify_regex(text, {}) == Intent.TASK_SKIP


def test_swap_variants(router):
    for text in ["swap", "alternative", "different one", "another"]:
        assert router.classify_regex(text, {}) == Intent.TASK_SWAP


def test_why_variants(router):
    for text in ["why", "Why", "reason", "explain"]:
        assert router.classify_regex(text, {}) == Intent.TASK_WHY


def test_food_is_not_a_regex_intent(router):
    """There is no Intent.MEAL_LOG any more, and that is the design.

    Food used to be matched here and handed to a meal handler. It now goes to the
    assistant, which calls estimate_meal and asks "Good to log?" before anything
    is written — a regex cannot do the estimate-confirm round trip. So these must
    fall through (None) rather than being claimed by any intent.
    """
    for text in ["had oatmeal", "just ate eggs", "eating salad", "ate yogurt for breakfast"]:
        assert router.classify_regex(text, {}) is None, text


def test_relay_yes_when_pending(router):
    session = {"pending_relay": True}
    for text in ["yes", "yeah", "yep", "sure", "ok"]:
        assert router.classify_regex(text, session) == Intent.RELAY_CONFIRM


def test_relay_no_when_pending(router):
    session = {"pending_relay": True}
    for text in ["no", "nope", "nah"]:
        assert router.classify_regex(text, session) == Intent.RELAY_DENY


def test_swap_number_when_pending(router):
    session = {"pending_swap": True}
    for text in ["1", "2", "3"]:
        assert router.classify_regex(text, session) == Intent.TASK_SWAP_CONFIRM


def test_checkin_rating_when_pending(router):
    session = {"pending_checkin": True}
    for text in ["7", "8", "10"]:
        assert router.classify_regex(text, session) == Intent.CHECKIN_RATING


def test_unknown_returns_none(router):
    assert router.classify_regex("what is the meaning of life", {}) is None


def test_stop_deactivates(router):
    assert router.classify_regex("STOP", {}) == Intent.DEACTIVATE
    assert router.classify_regex("stop", {}) == Intent.DEACTIVATE
