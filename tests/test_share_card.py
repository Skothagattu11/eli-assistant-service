"""The card: offered in the evening, linked by the assistant.

The cards themselves are drawn on the website (src/lib/vitals/share-card.ts, a
canvas port of the app's share/cards/*). Nothing here draws anything — this
covers the two decisions the messaging side owns: WHETHER to offer one, and WHAT
URL opens it.
"""
from __future__ import annotations

import pytest

from app.services.digest import build_evening, card_offer


class TestWhenACardIsWorthOffering:
    """An empty card is worse than no card. A member who asks for one and gets a
    flower of unfilled petals will not ask again."""

    def test_a_day_with_meals_is_worth_it(self):
        assert card_offer(meals=2) == "Want today's card to share?"

    def test_a_day_with_real_calories_is_worth_it(self):
        assert card_offer(totals={"calories": 1800}) is not None

    def test_a_litre_of_water_is_enough_on_its_own(self):
        assert card_offer(water_ml=1500) is not None

    def test_a_sun_session_is_enough_on_its_own(self):
        assert card_offer(sun_logged=True) is not None

    def test_an_empty_day_is_not_offered(self):
        assert card_offer() is None
        assert card_offer(totals={}, water_ml=0, meals=0) is None

    def test_a_sip_of_water_is_not_a_day(self):
        assert card_offer(water_ml=200, totals={"calories": 90}) is None


class TestTheEveningOffer:
    def test_off_by_default_so_an_unwired_caller_is_unchanged(self):
        out = build_evening(totals={"calories": 2000}, water_ml=2000,
                            workout_logged=True, link=None)
        assert "card" not in out

    def test_offered_on_a_full_day(self):
        out = build_evening(totals={"calories": 2000}, water_ml=2000,
                            workout_logged=True, link=None,
                            offer_card=True, meals=3)
        assert "Want today's card to share?" in out

    def test_never_two_questions_in_one_text(self):
        """"Did you train?" is already an ask. A second one in the same message
        is the text becoming a form."""
        out = build_evening(totals={"calories": 2000}, water_ml=2000,
                            workout_logged=False, link=None,
                            offer_card=True, meals=3)
        assert "Did you train" in out
        assert "card" not in out

    def test_not_offered_on_an_empty_day(self):
        out = build_evening(totals={}, water_ml=None, workout_logged=True,
                            link=None, offer_card=True, meals=0)
        assert "card" not in out

    def test_the_offer_carries_no_link(self):
        """The link arrives when they say yes. A link nobody asked for is what
        makes a daily text feel like marketing."""
        out = build_evening(totals={"calories": 2000}, water_ml=2000,
                            workout_logged=True, link="https://x/m#code123",
                            offer_card=True, meals=3)
        assert out.count("http") == 1          # only the day link, not a card link
        assert "share=" not in out


class TestTheCardLink:
    """The URL has to open the sheet itself. `?share=` is read by the three
    website pages; the metric segment is what /m maps to a page."""

    async def _url(self, kind, monkeypatch, day=None):
        from app.services import assistant_tools as at

        async def _tok(_uid):
            return "abcdefghij"
        monkeypatch.setattr(at, "_vitals_token", _tok)
        args = {"kind": kind}
        if day:
            args["day"] = day
        return (await at.execute("share_card", args, "u-1", can_write=True))["url"]

    async def test_the_day_card_opens_the_vitals_page(self, monkeypatch):
        url = await self._url("day", monkeypatch)
        assert url == "https://entropylifestyle.com/m?share=vitals#abcdefghij"

    async def test_the_nutrition_card_opens_the_food_log(self, monkeypatch):
        url = await self._url("nutrition", monkeypatch)
        assert url.endswith("#abcdefghij/food")
        assert "share=nutrition" in url

    async def test_the_sunlight_card_opens_the_sun_page(self, monkeypatch):
        url = await self._url("sunlight", monkeypatch)
        assert url.endswith("#abcdefghij/sunlight")
        assert "share=sunlight" in url

    async def test_an_unknown_kind_falls_back_to_the_day(self, monkeypatch):
        url = await self._url("interpretive-dance", monkeypatch)
        assert "share=vitals" in url

    async def test_the_query_comes_before_the_fragment(self, monkeypatch):
        """/m is a static page: the code must be in the fragment and the params
        before it, or the forward drops them."""
        url = await self._url("day", monkeypatch, day="yesterday")
        assert url.index("?") < url.index("#")
        assert "share=vitals" in url and "d=" in url

    async def test_no_token_means_no_invented_link(self, monkeypatch):
        from app.services import assistant_tools as at

        async def _none(_uid):
            return None
        monkeypatch.setattr(at, "_vitals_token", _none)
        out = await at.execute("share_card", {"kind": "day"}, "u-1", can_write=True)
        assert "error" in out and "url" not in out

    async def test_a_read_only_caller_may_still_get_a_card(self, monkeypatch):
        """It writes nothing — it hands over a picture of what is already there.
        So it is not in _WRITE_TOOLS and must survive can_write=False."""
        from app.services import assistant_tools as at

        async def _tok(_uid):
            return "abcdefghij"
        monkeypatch.setattr(at, "_vitals_token", _tok)
        out = await at.execute("share_card", {"kind": "day"}, "u-1", can_write=False)
        assert "url" in out


class TestTheToolIsOffered:
    def test_both_callers_see_it(self):
        from app.services.assistant_tools import tools_for

        for can_write in (True, False):
            names = {d.name for t in tools_for(can_write) for d in t.function_declarations}
            assert "share_card" in names, f"can_write={can_write}"

    def test_the_prompt_tells_the_model_when_to_use_it(self):
        from app.services.assistant import SYSTEM

        assert "share_card" in SYSTEM
        assert "Want today's card to share?" in SYSTEM
