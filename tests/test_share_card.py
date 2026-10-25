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
        monkeypatch.setattr(at, "_campaign_card_token", lambda *a: None)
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


class TestTheCampaignCard:
    """A share-card campaign delivery (hos-energy-app docs/share-cards/SPEC.md)
    beats the website card when the member has one for that kind and day; with
    none, the website /m link is exactly what it was."""

    TOKEN = "Abc_def-ghijklmnopqrstuvwx12"

    def _db(self, monkeypatch, rows):
        from unittest.mock import MagicMock

        seen = {}

        class Q:
            def __getattr__(self, name):
                def f(*a, **k):
                    seen.setdefault(name, []).append(a)
                    return self
                return f

            def execute(self):
                return MagicMock(data=rows)

        db = MagicMock()
        db.table = lambda name: (seen.setdefault("table", []).append(name), Q())[1]
        monkeypatch.setattr("app.core.database.get_supabase", lambda: db)
        return seen

    def _row(self, kind="workout", status="sent", channel="push", token=None):
        return {"token": token or self.TOKEN, "channel": channel,
                "share_campaigns": {"status": status, "share_templates": {"kind": kind}}}

    async def _run(self, monkeypatch, kind, rows, day=None):
        from app.services import assistant_tools as at

        async def _tok(_uid):
            return "abcdefghij"
        monkeypatch.setattr(at, "_vitals_token", _tok)
        monkeypatch.setattr(at.log_writer, "_member_today",
                            lambda _u: __import__("datetime").date(2026, 10, 24))
        seen = self._db(monkeypatch, rows)
        args = {"kind": kind}
        if day:
            args["day"] = day
        out = await at.execute("share_card", args, "u-1", can_write=False)
        return out, seen

    async def test_a_live_campaign_card_is_the_app_link(self, monkeypatch):
        out, seen = await self._run(monkeypatch, "workout", [self._row()])
        assert out["url"] == f"https://app.entropylifestyle.com/card/{self.TOKEN}"
        assert seen["table"] == ["share_deliveries"]
        assert ("user_id", "u-1") in seen["eq"]
        assert ("data_date", "2026-10-24") in seen["eq"]   # the member's today

    async def test_yesterday_looks_up_yesterday(self, monkeypatch):
        _, seen = await self._run(monkeypatch, "workout", [], day="yesterday")
        assert ("data_date", "2026-10-23") in seen["eq"]

    async def test_the_kind_maps_to_template_kinds(self, monkeypatch):
        out, _ = await self._run(monkeypatch, "nutrition", [self._row(kind="food")])
        assert out["url"].startswith("https://app.entropylifestyle.com/card/")
        out, _ = await self._run(monkeypatch, "nutrition", [self._row(kind="workout")])
        assert out["url"].startswith("https://entropylifestyle.com/m")

    async def test_the_text_delivery_is_preferred(self, monkeypatch):
        eli = "E" * 30
        out, _ = await self._run(monkeypatch, "day", [
            self._row(kind="daily", channel="push"),
            self._row(kind="daily", channel="eli", token=eli)])
        assert out["url"].endswith(eli)

    async def test_a_draft_or_cancelled_campaign_is_not_used(self, monkeypatch):
        for status in ("draft", "scheduled", "cancelled"):
            out, _ = await self._run(monkeypatch, "workout", [self._row(status=status)])
            assert out["url"].startswith("https://entropylifestyle.com/m"), status

    async def test_no_campaign_keeps_the_website_card_unchanged(self, monkeypatch):
        out, _ = await self._run(monkeypatch, "sunlight", [])
        assert out["url"] == "https://entropylifestyle.com/m?share=sunlight#abcdefghij/sunlight"

    async def test_a_workout_with_no_campaign_falls_back_to_the_day_card(self, monkeypatch):
        out, _ = await self._run(monkeypatch, "workout", [])
        assert out["url"] == "https://entropylifestyle.com/m?share=vitals#abcdefghij"

    async def test_a_failed_lookup_is_the_fallback_not_an_error(self, monkeypatch):
        from app.services import assistant_tools as at

        def boom():
            raise RuntimeError("db down")
        monkeypatch.setattr("app.core.database.get_supabase", boom)
        assert at._campaign_card_token("u-1", "workout", "2026-10-24") is None

    def test_a_malformed_token_is_never_linked(self, monkeypatch):
        from app.services import assistant_tools as at

        self._db(monkeypatch, [self._row(token="short")])
        assert at._campaign_card_token("u-1", "workout", "2026-10-24") is None
