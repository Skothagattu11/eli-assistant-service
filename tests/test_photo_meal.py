"""A photo of a meal: is it food, what is in it, and is anything logged.

THE SHAPE THIS FOLLOWS

hos-energy-app runs an on-device ML Kit labeler before its Gemini call, purely so
the camera screen can route without waiting on the network. Its own docstring says
that is a coarse local signal and not a replacement for the vision call.

There is no on-device anything when the photo arrives from Sendblue, so the food
check moves into the same Gemini call as the breakdown. One call, two answers.

WHAT MUST HOLD

Nothing is logged by a photo. It produces the SAME pending draft a typed meal
does, so confirm_meal, discard_meal and the "Good to log?" turn are unchanged — a
photo is another way to describe a meal, not a second logging system.

And a photo that is not food must say so. The text parser once invented a 100 kcal
"photo of food" from a picture of a water bottle; that is the failure the is_food
gate exists to prevent, and it is the case most worth testing.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.api import sendblue_webhook as wh
from app.services import log_writer
from tests.fake_drafts import FakeDrafts

PLATE = {
    "is_food": True,
    "title": "Grilled chicken bowl",
    "meal_type": "lunch",
    "items": [
        {"name": "grilled chicken breast", "serving_description": "6 oz (170 g)",
         "calories": 280, "protein_g": 53, "carbs_g": 0, "fat_g": 6, "fiber_g": 0},
        {"name": "white rice", "serving_description": "1 cup cooked (200 g)",
         "calories": 205, "protein_g": 4, "carbs_g": 45, "fat_g": 0, "fiber_g": 1},
    ],
    "estimated_calories": 485,
}

NOT_FOOD = {"is_food": False, "saw": "a laptop on a desk"}


@pytest.fixture
def held():
    """Capture drafts in memory instead of writing them."""
    fake = FakeDrafts()
    with patch.object(log_writer, "meal_drafts", fake.module()), \
         patch.object(log_writer, "get_supabase", return_value=object()):
        yield fake


class TestTheFoodGate:
    async def test_a_photo_of_food_becomes_a_pending_draft(self, held):
        with patch.object(log_writer, "_parse_photo", AsyncMock(return_value=dict(PLATE))):
            out = await log_writer.estimate_meal_from_photo("u-1", b"\xff\xd8jpeg", "image/jpeg")
        assert out["pending"] is True
        assert out["from_photo"] is True
        assert out["total"]["calories"] == 485
        assert held.open_drafts("u-1")[-1]["meal"]["totals"]["calories"] == 485
        assert held.open_drafts("u-1")[-1]["source"] == "photo"

    async def test_a_photo_of_something_else_is_named_not_guessed(self, held):
        """The water-bottle case. No draft, no numbers, no log."""
        with patch.object(log_writer, "_parse_photo", AsyncMock(return_value=dict(NOT_FOOD))):
            out = await log_writer.estimate_meal_from_photo("u-1", b"x", "image/jpeg")
        assert out["not_food"] is True
        assert out["saw"] == "a laptop on a desk"
        assert "total" not in out and "items" not in out
        assert held.rows == []                  # nothing held for confirmation

    async def test_food_with_nothing_itemised_refuses(self, held):
        """is_food true and an empty plate. Refusing beats inventing a meal."""
        with patch.object(log_writer, "_parse_photo",
                          AsyncMock(return_value={"is_food": True, "items": []})):
            out = await log_writer.estimate_meal_from_photo("u-1", b"x", "image/jpeg")
        assert "error" in out
        assert held.rows == []

    async def test_an_unreadable_photo_is_an_error_not_a_meal(self, held):
        with patch.object(log_writer, "_parse_photo",
                          AsyncMock(side_effect=ValueError("could not read that photo"))):
            out = await log_writer.estimate_meal_from_photo("u-1", b"x", "image/jpeg")
        assert out["error"] == "could not read that photo"
        assert held.rows == []


class TestGuardsBeforeTheModel:
    async def test_an_empty_payload_never_reaches_the_model(self):
        with patch.object(log_writer, "_parse_photo", AsyncMock()) as parse:
            out = await log_writer.estimate_meal_from_photo("u-1", b"", "image/jpeg")
        assert "error" in out
        parse.assert_not_awaited()

    async def test_an_oversized_image_never_reaches_the_model(self):
        big = b"x" * (log_writer.PHOTO_MAX_BYTES + 1)
        with patch.object(log_writer, "_parse_photo", AsyncMock()) as parse:
            out = await log_writer.estimate_meal_from_photo("u-1", big, "image/jpeg")
        assert "too large" in out["error"]
        parse.assert_not_awaited()


class TestThePortionSurvives:
    def test_serving_description_becomes_portion(self):
        """The photo prompt returns serving_description; the text parser returns
        portion, and _draft_view reads portion. Without the mapping every item
        showed with no portion beside it — present in the data, invisible in the
        message."""
        out = log_writer._photo_items(
            {"items": [{"name": "rice", "serving_description": "1 cup (200 g)"}]})
        assert out[0]["portion"] == "1 cup (200 g)"

    def test_an_existing_portion_is_not_overwritten(self):
        out = log_writer._photo_items(
            {"items": [{"name": "rice", "portion": "half a cup",
                        "serving_description": "1 cup"}]})
        assert out[0]["portion"] == "half a cup"

    async def test_the_portion_reaches_the_breakdown(self, held):
        with patch.object(log_writer, "_parse_photo", AsyncMock(return_value=dict(PLATE))):
            out = await log_writer.estimate_meal_from_photo("u-1", b"x", "image/jpeg")
        assert out["items"][0]["portion"] == "6 oz (170 g)"


class TestTheAttachmentGuard:
    async def test_a_video_is_refused_by_name(self):
        """"That came through as a video" is a useful answer; "I cannot read that"
        is not."""
        class _R:
            status_code = 200
            headers = {"content-type": "video/mp4"}
            content = b"\x00" * 100

        class _C:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, *a, **kw): return _R()

        with patch.object(wh.httpx, "AsyncClient", _C):
            data, mime, refusal = await wh._fetch_media("https://x/v.mp4")
        assert data is None
        assert "video" in refusal

    async def test_a_jpeg_comes_through(self):
        class _R:
            status_code = 200
            headers = {"content-type": "image/jpeg"}
            content = b"\xff\xd8data"

        class _C:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, *a, **kw): return _R()

        with patch.object(wh.httpx, "AsyncClient", _C):
            data, mime, refusal = await wh._fetch_media("https://x/a.jpg")
        assert refusal is None and mime == "image/jpeg" and data == b"\xff\xd8data"

    async def test_a_failed_download_invites_a_retry(self):
        class _C:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, *a, **kw): raise RuntimeError("gone")

        with patch.object(wh.httpx, "AsyncClient", _C):
            data, _mime, refusal = await wh._fetch_media("https://x/a.jpg")
        assert data is None and "send it again" in refusal


class TestTheMessageTheMemberGets:
    def test_the_breakdown_itemises_and_asks(self):
        draft = {
            "title": "Grilled chicken bowl",
            "items": [{"name": "chicken", "portion": "6 oz", "calories": 280},
                      {"name": "rice", "portion": "1 cup", "calories": 205}],
            "total": {"calories": 485, "protein_g": 57},
        }
        out = wh._photo_breakdown(draft)
        assert "Grilled chicken bowl" in out
        assert "chicken, 6 oz" in out and "280 kcal" in out
        assert "485 kcal" in out and "57g protein" in out
        # The exact phrase the system prompt answers with confirm_meal. A photo
        # turn and a text turn must leave the conversation in the same place.
        assert "Good to log?" in out
        # It no longer ENDS there: logging is not the only thing a member wants
        # from a photo of their lunch, and a reply offering only log/do-not-log
        # teaches them that is all this can do.
        assert "fits today" in out
        # But there is still exactly ONE question, so "yes" is unambiguous. Two
        # real questions in a confirmation is how "yes" stops meaning "log it".
        assert out.count("?") == 1

    def test_it_says_the_numbers_came_from_a_photo(self):
        out = wh._photo_breakdown({"items": [], "total": {"calories": 400}})
        assert "Estimated from the photo" in out

    def test_a_missing_title_does_not_leave_a_dangling_dash(self):
        out = wh._photo_breakdown({"items": [], "total": {}})
        assert out.startswith("Here's what I can see:")


class TestThePromptKnows:
    def test_the_model_is_told_a_photo_already_produced_a_draft(self):
        from app.services.assistant import SYSTEM

        assert "A PHOTO OF A MEAL" in SYSTEM
        # The model CAN see photos now — but a photo of food still never reaches
        # it. The breakdown is formatted by hand precisely so that no model gets
        # to round, re-order or embellish a kcal figure on its way to the member,
        # and that invariant has to survive vision being switched on.
        assert "never reaches you" in SYSTEM
        # The whole point: their next message is an answer, not a new request.
        assert "confirm_meal" in SYSTEM

    def test_the_prompt_covers_the_photos_that_do_reach_the_model(self):
        """Every non-food kind needs its own instruction, because each one changes
        what happens next — and the two that can do harm need theirs most."""
        from app.services.assistant import SYSTEM

        assert "A PHOTO OF ANYTHING ELSE" in SYSTEM
        for section in ("A WORKOUT SCREENSHOT", "A MENU", "A NUTRITION LABEL",
                        "A PHOTO OF THEMSELVES", "A MEDICAL DOCUMENT"):
            assert section in SYSTEM, section

    def test_the_prompt_forbids_quoting_pixels_over_the_stored_event(self):
        """The one way this feature produces a confidently wrong answer: reading
        numbers off a screenshot while the real row sits in their account."""
        from app.services.assistant import SYSTEM

        assert "never the ones in the image" in SYSTEM
        assert "going by the screenshot" in SYSTEM

    def test_the_prompt_forbids_assessing_a_body(self):
        from app.services.assistant import SYSTEM

        assert "Never assess their body" in SYSTEM

    def test_the_old_placeholder_guard_is_still_in_place(self):
        """estimate_meal must keep refusing a "[photo" description. The photo path
        does not replace that guard — it is what protects the TEXT path, which is
        where the invented 100 kcal "photo of food" came from."""
        import inspect

        from app.services import assistant_tools

        src = inspect.getsource(assistant_tools.execute)
        assert '"[photo"' in src or "'[photo'" in src
