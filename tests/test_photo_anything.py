"""Photos that are not food: what they are, and whose numbers get quoted.

The second half of this file matters more than the first.

Classification being wrong is cheap — a menu read as "other" still reaches the
assistant, which can see the menu. Matching being wrong is expensive: confirming
the WRONG stored session produces a confident, coherent, fully-sourced answer
about Tuesday's easy jog when the member asked about today's hard one, and nothing
in the reply gives them a way to notice.

So the matcher is tested for what it REFUSES, not only for what it finds.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services import photo_reader as pr
from app.services import screenshot_match as sm


# ── what the photo is ─────────────────────────────────────────────────────────


class TestTheKindDecides:
    def test_a_meal_keeps_the_old_food_flag(self):
        """The food path branches on is_food and must keep working untouched."""
        out = pr.normalise({"kind": "meal", "items": [{"name": "rice"}]})
        assert out["is_food"] is True

    def test_every_other_kind_is_not_food(self):
        for kind in ("workout_screenshot", "menu", "ingredient_label",
                     "body", "document", "other"):
            assert pr.normalise({"kind": kind})["is_food"] is False, kind

    def test_kind_wins_when_the_two_fields_disagree(self):
        """They encode one decision twice, so one has to win. `kind` has the
        explicit definitions; is_food is a derived convenience."""
        out = pr.normalise({"kind": "workout_screenshot", "is_food": True})
        assert out["kind"] == "workout_screenshot"
        assert out["is_food"] is False

    def test_an_unknown_kind_becomes_other_not_food(self):
        """Misreading a screenshot as a meal invents calories. Misreading a meal
        as 'other' asks the member a question. Only one of those is recoverable."""
        assert pr.normalise({"kind": "receipt"})["kind"] == "other"
        assert pr.normalise({})["kind"] == "other"

    def test_the_previous_response_format_still_logs_food(self):
        """A model answering in the old shape — is_food with no kind — must not
        have its meal silently dropped on the floor."""
        out = pr.normalise({"is_food": True, "items": [{"name": "eggs"}]})
        assert out["kind"] == "meal"

    def test_a_body_photo_gets_no_commentary_whatever_the_model_said(self):
        out = pr.normalise({
            "kind": "body",
            "details": {"view": "front", "note": "visible abs, around 12% body fat"},
        })
        assert out["details"] == {"view": "front", "note": None}

    def test_saw_is_always_populated(self):
        """The reply opens with what was seen, so this cannot be empty."""
        for kind in ("workout_screenshot", "menu", "ingredient_label", "other"):
            assert pr.normalise({"kind": kind})["saw"], kind

    def test_saw_uses_the_details_when_it_can(self):
        out = pr.normalise({"kind": "workout_screenshot",
                            "details": {"activity": "Pickleball"}})
        assert "Pickleball" in out["saw"]


# ── reading what a fitness app printed ────────────────────────────────────────


class TestDurations:
    @pytest.mark.parametrize("text,secs", [
        ("1:23:45", 5025), ("42:30", 2550), ("7:34", 454),
        ("42 min", 2520), ("35 mins", 2100), ("1 hour 5 minutes", 3900),
        ("1h 23m", 4980), ("90m", 5400), ("42m 30s", 2550), ("2 hrs", 7200),
        ("45", 2700),
    ])
    def test_the_forms_apps_actually_print(self, text, secs):
        assert sm.parse_duration(text) == secs

    def test_an_hour_glued_to_the_minutes(self):
        """"1h23m" has no word boundary between the h and the 2. With \\b that
        parsed as 23 minutes and threw the hour away silently — and a duration
        wrong by an hour is exactly what confirms the wrong session."""
        assert sm.parse_duration("1h23m") == 4980

    def test_nothing_readable_is_none_not_zero(self):
        """A zero would be compared against a real duration and could match."""
        for bad in (None, "", "garbage", "--:--"):
            assert sm.parse_duration(bad) is None


class TestSports:
    @pytest.mark.parametrize("name,sport", [
        ("Running", "run"), ("Morning Run", "run"), ("Trail Run", "run"),
        ("Cycling", "cycle"), ("Ride", "cycle"), ("Peloton Ride", "cycle"),
        ("Hiking", "hike"), ("Pickleball", "pickleball"),
        ("Strength Training", "strength"),
    ])
    def test_provider_labels(self, name, sport):
        assert sm.sport_of(name) == sport

    def test_a_generic_label_has_no_opinion(self):
        """"Workout" matches every sport, so it must match none — otherwise it
        confirms whatever session happens to be first."""
        assert sm.sport_of("Workout") is None
        assert sm.sport_of("Activity") is None
        assert sm.sport_of(None) is None


# ── whose numbers get quoted ──────────────────────────────────────────────────


def _event(name="Running", minutes=42, ended_min_ago=30, **raw):
    end = datetime.now(timezone.utc) - timedelta(minutes=ended_min_ago)
    return {
        "id": f"ev-{name}-{minutes}",
        "name": name,
        "duration_seconds": minutes * 60,
        "start_time": (end - timedelta(minutes=minutes)).isoformat(),
        "end_time": end.isoformat(),
        "raw": {"name": name, **raw},
    }


class TestMatching:
    def test_sport_and_duration_agreeing_is_a_match(self):
        ev, why = sm.match({"activity": "Running", "duration_text": "42:00"},
                           [_event("Running", 42)])
        assert ev is not None
        assert "42 minutes" in why

    def test_a_screenshot_showing_moving_time_still_matches(self):
        """The row holds elapsed time and the screenshot often shows moving time.
        They differ by however long they stood at a crossing."""
        ev, _ = sm.match({"activity": "Running", "duration_text": "40:30"},
                         [_event("Running", 42)])
        assert ev is not None

    def test_the_wrong_session_of_the_same_sport_is_refused(self):
        """Two runs this week. Picking the wrong one produces a confident answer
        about the wrong day, which the member cannot detect."""
        events = [_event("Running", 28, ended_min_ago=40),
                  _event("Running", 95, ended_min_ago=60 * 30)]
        ev, why = sm.match({"activity": "Running", "duration_text": "62:00"}, events)
        assert ev is None
        assert "no run" in why

    def test_a_different_sport_never_matches(self):
        ev, _ = sm.match({"activity": "Cycling", "duration_text": "42:00"},
                         [_event("Running", 42)])
        assert ev is None

    def test_the_only_session_of_that_sport_matches_without_a_duration(self):
        ev, why = sm.match({"activity": "Pickleball"}, [_event("Pickleball", 89)])
        assert ev is not None
        assert "only recent pickleball" in why

    def test_two_of_that_sport_and_no_duration_is_refused(self):
        ev, _ = sm.match({"activity": "Running"},
                         [_event("Running", 28), _event("Running", 95)])
        assert ev is None

    def test_an_unreadable_sport_falls_back_to_the_only_recent_session(self):
        """A real workout screenshot whose TITLE did not parse still matches, as
        long as the screen shows something only a workout screen shows."""
        ev, why = sm.match(
            {"as_shown": {"distance": "7.4 km", "avg_hr": "148 bpm"}},
            [_event("Running", 42, ended_min_ago=30)])
        assert ev is not None
        assert "last few hours" in why

    def test_a_food_log_screenshot_is_never_matched_to_a_workout(self):
        """The failure this guard exists for, found by running the real model.

        A screenshot of a food log classifies as `workout_screenshot` — it is an
        app screen full of numbers — and `sport_of("Food Log")` is None. Without
        the workout-evidence check, a member sharing their calorie total got told
        about their run, with the run's real figures attached: an answer that is
        coherent, sourced, and about something they did not ask about.
        """
        food_log = {
            "activity": "Food Log",
            "duration_text": None,
            "as_shown": {"calories": "1755 kcal", "target_calories": "2000 kcal",
                         "protein": "140/150g", "carbs": "138/250g"},
        }
        ev, why = sm.match(food_log, [_event("Running", 42, ended_min_ago=30)])
        assert ev is None
        assert "could not tell" in why

    def test_calories_alone_are_not_evidence_of_a_workout(self):
        """Counting calories as workout evidence is precisely how a nutrition
        screen gets mistaken for a run — a macro screen is mostly calories."""
        assert sm._looks_like_a_workout({"as_shown": {"calories": "612"}}) is False
        assert sm._looks_like_a_workout({"as_shown": {"duration": "42:18"}}) is True
        assert sm._looks_like_a_workout({"duration_text": "42:18"}) is True
        assert sm._looks_like_a_workout({}) is False

    def test_empty_values_do_not_count_as_evidence(self):
        assert sm._looks_like_a_workout(
            {"as_shown": {"distance": None, "pace": ""}}) is False

    def test_an_unreadable_sport_with_an_old_session_is_refused(self):
        """A screenshot of something from three days ago is not identified by
        "they have exactly one workout"."""
        ev, _ = sm.match({}, [_event("Running", 42, ended_min_ago=60 * 40)])
        assert ev is None

    def test_an_empty_account_is_refused_not_guessed(self):
        ev, why = sm.match({"activity": "Running", "duration_text": "42:00"}, [])
        assert ev is None
        assert "no recent sessions" in why

    def test_a_garbage_duration_on_the_row_does_not_crash(self):
        bad = _event("Running", 42)
        bad["duration_seconds"] = "about forty"
        ev, _ = sm.match({"activity": "Running", "duration_text": "42:00"}, [bad])
        # Falls through to "only run in the window", which is still correct here.
        assert ev is bad


class TestDescribingTheStoredEvent:
    def test_every_key_says_it_came_from_their_account(self):
        """The model receives the screenshot's numbers AND these. Without a label
        on the source it mixes them."""
        out = sm.describe(_event("Running", 42, distance_meters=7400,
                                 average_heart_rate=148))
        assert "their account" in out["source"]
        assert out["duration_minutes"] == 42
        assert out["distance_meters"] == 7400.0
        assert out["average_heart_rate"] == 148.0

    def test_missing_numbers_are_absent_not_zero(self):
        """A zero heart rate presented as data is worse than no heart rate."""
        out = sm.describe(_event("Walking", 20))
        assert "average_heart_rate" not in out
        assert "distance_meters" not in out

    def test_unparseable_values_are_dropped(self):
        out = sm.describe(_event("Running", 30, distance_meters="a few km"))
        assert "distance_meters" not in out


# ── the briefing the assistant receives ───────────────────────────────────────


class TestTheBriefing:
    def test_a_matched_session_tells_the_model_to_ignore_the_pixels(self):
        from app.api.sendblue_webhook import _photo_question

        q = _photo_question(
            "workout_screenshot", "a Running screenshot", "why was this so slow?",
            {"event": sm.describe(_event("Running", 42, average_heart_rate=150)),
             "why": "run of about 42 minutes"},
        )
        assert "IS in their account" in q
        assert "not the ones in the picture" in q
        assert "why was this so slow?" in q

    def test_an_unmatched_session_says_the_numbers_came_from_the_picture(self):
        from app.api.sendblue_webhook import _photo_question

        q = _photo_question("workout_screenshot", "a Rowing screenshot", None,
                            {"event": None, "why": "no row in their account"})
        assert "NOT in their account" in q
        assert "comes from the picture" in q
        assert "offer to log it" in q

    def test_no_caption_asks_rather_than_assuming(self):
        from app.api.sendblue_webhook import _photo_question

        q = _photo_question("menu", "a menu", None, {})
        assert "wrote nothing" in q
        assert "ask" in q

    def test_the_briefing_is_one_block_not_a_bare_caption(self):
        """The model needs what kind of photo this is and what was read out of it.
        A bare caption carries neither."""
        from app.api.sendblue_webhook import _photo_question

        q = _photo_question("ingredient_label", "the label on Oatly",
                            "can I drink this?", {})
        assert "nutrition label" in q
        assert "Oatly" in q


# ── the tools ─────────────────────────────────────────────────────────────────


class TestTheToolSplit:
    def test_keeping_a_photo_is_a_write_and_finding_one_is_not(self):
        from app.services.assistant_tools import _WRITE_TOOLS, tools_for

        assert "save_photo" in _WRITE_TOOLS
        assert "find_my_photos" not in _WRITE_TOOLS

        read_only = {d.name for d in tools_for(False)[0].function_declarations}
        assert "save_photo" not in read_only
        assert "find_my_photos" in read_only

    def test_both_are_declared(self):
        from app.services.assistant_tools import DECLARATIONS

        names = {d.name for d in DECLARATIONS}
        assert {"save_photo", "find_my_photos"} <= names


class TestRecallViews:
    def test_a_meal_comes_back_as_dishes_and_calories(self):
        from app.services.assistant_tools import _recall_view

        view = _recall_view({
            "kind": "meal", "created_at": "2026-09-20T12:00:00+00:00",
            "caption": "lunch at Nobu", "pinned": True,
            "extraction": {
                "title": "Black cod with rice",
                "items": [{"name": "black cod", "portion": "6 oz", "calories": 380,
                           "protein_g": 34.2},
                          {"name": "rice", "portion": "1 cup", "calories": 205}],
                "total": {"calories": 585, "protein_g": 40},
            },
        })
        assert view["when"] == "2026-09-20"
        assert view["meal"] == "Black cod with rice"
        assert view["total_calories"] == 585
        assert view["they_said"] == "lunch at Nobu"
        assert view["kept"] is True
        # Trimmed to what a reply uses — the full macro set of every item is most
        # of a context window across twelve photos.
        assert view["items"][0] == {"name": "black cod", "portion": "6 oz",
                                    "calories": 380}

    def test_a_long_meal_is_capped_and_says_so(self):
        from app.services.assistant_tools import _RECALL_ITEM_CAP, _recall_view

        view = _recall_view({
            "kind": "meal", "created_at": "2026-09-20T12:00:00+00:00",
            "extraction": {"items": [{"name": f"item {i}", "calories": 10}
                                     for i in range(12)]},
        })
        assert len(view["items"]) == _RECALL_ITEM_CAP
        assert view["more_items"] == 12 - _RECALL_ITEM_CAP

    def test_a_menu_comes_back_as_dish_names(self):
        from app.services.assistant_tools import _recall_view

        view = _recall_view({
            "kind": "menu", "created_at": "2026-09-21T19:00:00+00:00",
            "extraction": {"saw": "a menu from Gjelina",
                           "details": {"restaurant": "Gjelina",
                                       "dishes": [{"name": "Kale salad"},
                                                  {"name": "Margherita"}]}},
        })
        assert view["restaurant"] == "Gjelina"
        assert view["dishes"] == ["Kale salad", "Margherita"]

    def test_a_screenshot_carries_the_matched_event_through(self):
        """The stored reading keeps which real session it was, so recall does not
        have to match it a second time."""
        from app.services.assistant_tools import _recall_view

        view = _recall_view({
            "kind": "workout_screenshot", "created_at": "2026-09-22T08:00:00+00:00",
            "extraction": {"saw": "a Running screenshot",
                           "details": {"activity": "Running",
                                       "as_shown": {"distance": "5.2 km"}},
                           "matched_event": {"activity": "Running",
                                             "duration_minutes": 42}},
        })
        assert view["activity"] == "Running"
        assert view["as_shown"] == {"distance": "5.2 km"}
        assert view["from_their_account"]["duration_minutes"] == 42

    def test_empty_fields_are_dropped_not_sent_as_null(self):
        from app.services.assistant_tools import _recall_view

        view = _recall_view({"kind": "other",
                             "created_at": "2026-09-22T08:00:00+00:00",
                             "extraction": {}})
        assert "saw" not in view
        assert view["kind"] == "other"


# ── the routing decision ──────────────────────────────────────────────────────


class TestDispatchSendsPhotosToTheAssistant:
    def test_a_photo_bypasses_the_regex_intent_router(self):
        """"done" under a picture of lunch is not a task completion, and the regex
        router only ever sees the caption."""
        import inspect

        from app.services import message_dispatch

        src = inspect.getsource(message_dispatch._dispatch)
        assert "if image is not None:" in src
        assert "intent = Intent.QUESTION" in src

    def test_the_image_reaches_the_model(self):
        import inspect

        from app.services import message_dispatch

        src = inspect.getsource(message_dispatch._dispatch)
        assert "image=image" in src

    def test_a_failed_read_does_not_fall_through_to_a_blind_handler(self):
        """handle_qa cannot see images. Answering a photo it cannot see reads as
        the assistant confidently discussing something else."""
        import inspect

        from app.services import message_dispatch

        src = inspect.getsource(message_dispatch._dispatch)
        assert "if not reply and image is not None:" in src


class TestTheAssistantAttachesTheImageLast:
    def test_the_question_precedes_the_picture(self):
        """A model that reads the image before the question tends to answer the
        photo instead of the member."""
        import inspect

        from app.services import assistant

        src = inspect.getsource(assistant._run)
        text_at = src.index("types.Part(text=handles.hide_people(text))")
        image_at = src.index("types.Part.from_bytes")
        assert text_at < image_at


class TestThePromptSeparatesWorkoutScreensFromOtherAppScreens:
    def test_a_food_log_is_explicitly_not_a_workout_screenshot(self):
        """Belt and braces with the matcher guard above: the classifier is told
        not to make this mistake, and the matcher does not trust that it won't."""
        from app.services.photo_reader import _GATE

        assert "food or calorie log" in _GATE
        assert "NOT this" in _GATE


class TestWhatGoesInTheTranscript:
    def test_a_photo_turn_is_recorded_as_the_member_not_as_a_briefing(self):
        """The model is handed a paragraph describing the photo. Recording THAT as
        the member's turn puts a third-person narration of them into their own side
        of the transcript, which the next twenty turns read back as something they
        said — and it costs most of the history window."""
        from app.api.sendblue_webhook import _photo_history_line

        line = _photo_history_line("a Strava run screenshot", "why was this so slow?")
        assert line == "[photo: a Strava run screenshot] why was this so slow?"
        assert "They sent" not in line

    def test_no_caption_still_records_what_arrived(self):
        from app.api.sendblue_webhook import _photo_history_line

        assert _photo_history_line("a menu from Gjelina", None) == \
            "[photo: a menu from Gjelina]"

    def test_dispatch_writes_the_history_line_not_the_briefing(self):
        import inspect

        from app.services import message_dispatch

        src = inspect.getsource(message_dispatch._dispatch)
        assert "history_text or text" in src

    def test_the_transcript_line_cannot_be_mistaken_for_a_meal_description(self):
        """estimate_meal refuses any description starting with "[photo" — the guard
        that stopped the text parser inventing a 100 kcal "photo of food". The
        transcript line keeps that prefix, so if it ever reaches the parser it is
        refused rather than estimated."""
        import inspect

        from app.api.sendblue_webhook import _photo_history_line
        from app.services import assistant_tools

        assert _photo_history_line("a plate of pasta", None).startswith("[photo")
        # The guard lives in execute(), ahead of log_writer.
        src = inspect.getsource(assistant_tools.execute)
        assert '"[photo"' in src or "'[photo'" in src
