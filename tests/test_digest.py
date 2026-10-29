"""The three digests: when they fire, and what they say."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services.digest import (
    readiness_line,
    steer_line,
    today_bullets,
    yesterday_bullets,
    ANCHOR_GRACE_DAYS,
    FIXED,
    build_afternoon,
    build_evening,
    build_morning,
    resolve_windows,
)

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)
LONG_AGO = (NOW - timedelta(days=30)).isoformat()
JUST_NOW = (NOW - timedelta(hours=2)).isoformat()


class TestAnchoring:
    def test_a_members_own_day_drives_the_windows(self):
        w = resolve_windows(profile_wake="06:45", profile_sleep="23:00",
                            activated_at=LONG_AGO, now_utc=NOW)
        assert w.source == "anchored"
        assert w.morning == 7 * 60          # 06:45 + 15m
        assert w.afternoon == 12 * 60 + 45  # 06:45 + 6h
        assert w.evening == 21 * 60 + 30    # 23:00 - 90m

    def test_an_early_riser_is_not_pinned_to_08_00(self):
        w = resolve_windows(profile_wake="05:00", profile_sleep="21:00",
                            activated_at=LONG_AGO, now_utc=NOW)
        assert w.morning == 5 * 60 + 15
        assert w.evening == 19 * 60 + 30

    def test_a_sleep_time_after_midnight_does_not_go_negative(self):
        """00:30 - 90m is yesterday's 23:00, not minute -60."""
        w = resolve_windows(profile_wake="08:00", profile_sleep="00:30",
                            activated_at=LONG_AGO, now_utc=NOW)
        assert w.evening == 23 * 60
        assert 0 <= w.evening < 24 * 60


class TestTheFixedFallback:
    """36 of 166 profiles have wake/sleep set, so this is the common path."""

    @pytest.mark.parametrize(
        "wake, sleep",
        [(None, None), ("06:45", None), (None, "23:00"), ("", ""),
         ("not a time", "23:00"), ("25:00", "23:00")],
    )
    def test_anything_unusable_falls_back(self, wake, sleep):
        w = resolve_windows(profile_wake=wake, profile_sleep=sleep,
                            activated_at=LONG_AGO, now_utc=NOW)
        assert w.source == "fixed"
        assert w.as_dict() == {
            "morning": FIXED["morning"][0] * 60,
            "afternoon": FIXED["afternoon"][0] * 60,
            "evening": FIXED["evening"][0] * 60 + FIXED["evening"][1],
        }

    def test_a_new_member_waits_rather_than_taking_generic_hours(self):
        """Their real wake time may be one onboarding screen away, and a
        schedule set now would quietly outlive the reason for it."""
        assert resolve_windows(profile_wake=None, profile_sleep=None,
                               activated_at=JUST_NOW, now_utc=NOW) is None

    def test_but_nobody_waits_forever(self):
        past_grace = (NOW - timedelta(days=ANCHOR_GRACE_DAYS, hours=1)).isoformat()
        w = resolve_windows(profile_wake=None, profile_sleep=None,
                            activated_at=past_grace, now_utc=NOW)
        assert w is not None and w.source == "fixed"

    def test_a_new_member_with_real_times_is_anchored_immediately(self):
        """The grace period is for missing data, not for new members."""
        w = resolve_windows(profile_wake="06:45", profile_sleep="23:00",
                            activated_at=JUST_NOW, now_utc=NOW)
        assert w.source == "anchored"

    def test_an_unparseable_activation_date_does_not_silence_anyone(self):
        w = resolve_windows(profile_wake=None, profile_sleep=None,
                            activated_at="not a date", now_utc=NOW)
        assert w is not None and w.source == "fixed"


class TestCopy:
    LINK = "https://entropylifestyle.com/m#abc123"

    def test_the_morning_reports_the_night(self):
        out = build_morning(sleep_hours=7.75, weight_logged=False, link=self.LINK)
        assert "7h 45m" in out
        assert "scale" in out
        assert out.endswith(self.LINK)

    def test_an_unknown_night_is_asked_about_not_invented(self):
        out = build_morning(sleep_hours=None, weight_logged=True, link=None)
        # The ask moved out of the greeting and into "Not logged yet", where it
        # names the day it wants. The invariant is that it is ASKED FOR and
        # never invented, not the exact wording.
        assert "Not logged yet" in out
        assert "Sleep" in out and "hours" in out
        assert "0h" not in out

    def test_a_logged_weight_is_not_asked_for_again(self):
        out = build_morning(sleep_hours=8.0, weight_logged=True, link=None)
        assert "scale" not in out

    def test_the_afternoon_states_what_is_logged(self):
        out = build_afternoon(totals={"calories": 1414}, water_ml=1500, link=None)
        assert "1,414 kcal" in out and "1.5 L" in out

    def test_an_empty_afternoon_asks_a_question(self):
        out = build_afternoon(totals={}, water_ml=None, link=None)
        assert "Nothing logged yet" in out

    def test_the_evening_always_says_something(self):
        """It is the daily point of contact; a channel that goes quiet on a
        quiet day is one people stop checking."""
        out = build_evening(totals={}, water_ml=0, workout_logged=True, link=None)
        assert out and out.strip()

    def test_the_evening_asks_about_training_only_when_unlogged(self):
        asked = build_evening(totals={"calories": 2000}, water_ml=2000,
                              workout_logged=False, link=None)
        quiet = build_evening(totals={"calories": 2000}, water_ml=2000,
                              workout_logged=True, link=None)
        assert "train" in asked.lower()
        assert "train" not in quiet.lower()

    def test_quantities_are_numerals_and_there_are_no_exclamations(self):
        outs = [
            build_morning(sleep_hours=7.0, weight_logged=False, link=None),
            build_afternoon(totals={"calories": 900}, water_ml=500, link=None),
            build_evening(totals={"calories": 2000}, water_ml=3000,
                          workout_logged=False, link=None),
        ]
        for o in outs:
            assert "!" not in o
            for word in (" one ", " two ", " three ", " ten ", " thirty "):
                assert word not in f" {o.lower()} "

    def test_water_under_a_litre_stays_in_ml(self):
        out = build_afternoon(totals={}, water_ml=350, link=None)
        assert "350 ml" in out and " L" not in out

    def test_zero_is_not_reported_as_a_quantity(self):
        """0 ml logged and nothing logged are the same thing to a member, and
        "0.0 L" reads as a failure rather than an absence."""
        out = build_afternoon(totals={"calories": 0}, water_ml=0, link=None)
        assert "0" not in out.replace("Nothing", "")


class TestReadiness:
    """The score, and the one case that matters more than the score.

    `GET /api/v1/vitals/{date}` returns `score: 0` with `confidence: "none"`
    when readiness cannot be computed — it does not return null. Every test here
    exists because reading that score naively texts a member "Readiness 0",
    which the assistant's own prompt calls the worst thing it can say.
    """

    SCORED = {"score": 75, "delta": -22, "confidence": "limited"}
    UNSCORED = {"score": 0, "delta": None, "confidence": "none"}

    def test_a_real_score_is_reported_with_its_move(self):
        out = readiness_line(self.SCORED)
        assert "Readiness 75" in out and "down 22" in out

    def test_no_confidence_means_no_score_however_tempting_the_zero(self):
        assert readiness_line(self.UNSCORED) is None

    def test_a_small_move_is_not_news(self):
        out = readiness_line({"score": 70, "delta": 2, "confidence": "full"})
        assert "Readiness 70" in out
        assert "up" not in out and "down" not in out

    def test_the_metric_furthest_behind_is_named(self):
        petals = [
            {"id": "sleep", "progress": 0.41},
            {"id": "water", "progress": 0.62},
            {"id": "steps", "progress": 0.95},
        ]
        assert "sleep was behind" in readiness_line(self.SCORED, petals)

    def test_a_metric_merely_short_of_target_is_not_blamed(self):
        petals = [{"id": "water", "progress": 0.88}]
        out = readiness_line(self.SCORED, petals)
        assert "behind" not in out


class TestMorningSummary:
    SCORED = {"score": 78, "delta": 6, "confidence": "full"}
    UNSCORED = {"score": 0, "delta": None, "confidence": "none"}
    DAY = {"meals": [{}, {}, {}], "water_ml": 1800, "day_totals": {"calories": 2100}}

    def test_the_summary_still_sends_when_readiness_cannot_be_scored(self):
        """The requirement: no sleep means no score, and everything else goes
        anyway. Withholding the summary until someone logs sleep punishes them
        for the thing being asked for."""
        out = build_morning(
            sleep_hours=None, weight_logged=True, link=None,
            readiness=self.UNSCORED, yesterday=self.DAY,
            protocol_name="Foundation", task_count=5, total_minutes=45,
        )
        # The ask moved out of the greeting and into "Not logged yet", where it
        # names the day it wants. The invariant is that it is ASKED FOR and
        # never invented, not the exact wording.
        assert "Not logged yet" in out
        assert "Sleep" in out and "hours" in out
        assert "score your readiness" in out      # says WHY it is asking
        assert "Readiness" not in out             # and never invents one
        assert "0" not in out.split("\n")[0]
        assert "3 meals" in out and "1.8 L" in out
        assert "Protocol" not in out

    def test_a_scored_morning_leads_with_the_number(self):
        out = build_morning(
            sleep_hours=7.5, weight_logged=True, link=None,
            readiness=self.SCORED, yesterday=self.DAY,
            protocol_name="Foundation", task_count=5, total_minutes=45,
        )
        assert out.startswith("Morning. Readiness 78, up 6")

    def test_the_ceiling_is_now_about_sections_not_lines(self):
        """The old rule was four prose lines, and it was the wrong rule.

        Four dense lines held everything and surfaced nothing: readiness,
        yesterday and the plan each arrived as a sentence with commas doing the
        work of structure, and a reminder sat under the plan with no sign it was a
        different kind of thing. A member reads this once, at wake, on a phone —
        scanability matters more than length, and twelve lines they can scan beat
        four they have to parse.

        What the ceiling protected is still protected, because it was never really
        about lines: it is ONE message, and the sections are fixed. Nothing here
        grows with how much a member logs except the reminder list, which is
        grouped by time so a seventh supplement costs three words rather than a
        line.
        """
        out = build_morning(
            sleep_hours=7.5, weight_logged=False, link="https://x/m#a",
            readiness=self.SCORED, yesterday=self.DAY, classes_this_week=3,
            protocol_name="Foundation", task_count=5, total_minutes=45,
            petals=[{"id": "water", "progress": 0.3}],
        )
        # One message, not several.
        assert out.count("http") == 1
        # At most the four fixed sections, each named once.
        for title in ("Yesterday", "Today", "Not logged yet"):
            assert out.count(f"\n{title}\n") <= 1, title
        # Still bounded. Generous against the old 4, and far below a wall of text.
        prose = [l for l in out.split("\n") if l and not l.startswith("http")]
        assert len(prose) <= 20, prose

    def test_many_supplements_at_one_time_do_not_become_many_lines(self):
        """The growth the digest exists to prevent, reappearing inside it. Six
        supplements at 07:30 is one bullet."""
        out = build_morning(
            sleep_hours=7.5, weight_logged=True, link=None,
            readiness=self.SCORED,
            agenda=[{"at": "07:30", "what": w} for w in
                    ("Vitamin D", "Creatine", "Zinc", "Magnesium", "Omega 3", "B12")],
        )
        assert sum(1 for l in out.split("\n") if "7:30 am" in l) == 1
        assert "B12" in out

    def test_a_reminder_and_the_steer_now_both_fit(self):
        """They used to compete for the last line, and advice lost — a workaround
        for a four-line budget, not a judgement about either.

        With sections there is no competition: the reminder is something the member
        scheduled and belongs under Today, the steer is a decision about the day
        and closes the message. Both appear, in different places."""
        kw = dict(sleep_hours=7.5, weight_logged=True, link=None,
                  readiness=self.SCORED, yesterday=self.DAY)
        with_steer = build_morning(**kw)
        with_reminder = build_morning(**kw, agenda=[{"what": "Zinc", "at": "07:30"}])
        assert "hardest thing" in with_steer
        assert "hardest thing" in with_reminder
        assert "7:30 am — Zinc" in with_reminder
        # The steer still closes it, after the day has been described.
        assert with_reminder.rstrip().endswith("hardest thing.")

    def test_an_unwired_caller_still_gets_a_usable_message(self):
        """Enrichment arrives one source at a time; a caller that passes none of
        it must degrade to a smaller summary, not to an exception.

        It no longer degrades to the exact original text — the weight ask moved
        into "Not logged yet", which is the restructure doing what it is for."""
        out = build_morning(sleep_hours=7.0, weight_logged=False, link=None)
        assert out.startswith("Morning. You slept 7h 00m.")
        assert "Not logged yet" in out
        assert "Weight" in out
        # No section it has no data for.
        assert "Yesterday" not in out
        assert "Today" not in out

    def test_a_blank_day_is_not_claimed_when_nobody_looked(self):
        """None and False are different facts. A caller that did not pass
        yesterday's data must not be told the day was empty."""
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None,
                            readiness={"score": 65, "confidence": "full"})
        assert "Nothing logged yesterday" not in out

    def test_a_genuinely_blank_day_is_named_gently(self):
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None,
                            readiness={"score": 65, "confidence": "full"},
                            yesterday={"meals": [], "water_ml": None, "day_totals": {}})
        assert "pick it back up today" in out

    def test_a_week_trend_appears_only_once_it_is_a_streak(self):
        assert not any("class this week" in b
                       for b in yesterday_bullets(self.DAY, 2))
        assert "Third class this week" in yesterday_bullets(self.DAY, 3)

    def test_no_plan_and_nothing_due_means_no_today_section(self):
        assert today_bullets() == []
        # The protocol NAME is deliberately absent — see TestTheProtocolLabel.
        assert today_bullets(protocol_name="Foundation", task_count=2)[0] == \
            "Protocol — 2 tasks"

    def test_each_yesterday_metric_is_its_own_bullet(self):
        """A sentence joined by commas hides its own contents. Three readings are
        three lines, each findable at a glance."""
        bullets = yesterday_bullets(
            {"meals": [1, 2, 3], "water_ml": 1800,
             "day_totals": {"calories": 2100}})
        assert len(bullets) == 2
        assert "3 meals" in bullets[0] and "2,100 kcal" in bullets[0]
        assert "1.8 L" in bullets[1]

    def test_todays_reminders_are_a_schedule_led_by_the_time(self):
        """Read down the left edge. And grouped by time, for the same reason
        _reminder_lines groups: six supplements at 07:30 is one line, not six."""
        bullets = today_bullets(reminders=[
            {"at": "21:00", "what": "Magnesium"},
            {"at": "07:30", "what": "Vitamin D"},
            {"at": "07:30", "what": "Creatine"},
        ])
        assert bullets[0] == "7:30 am — Vitamin D and Creatine"
        assert bullets[1] == "9 pm — Magnesium"

    def test_a_reminder_without_a_time_is_dropped_not_rendered_blank(self):
        assert today_bullets(reminders=[{"what": "Something", "at": None}]) == []
        assert today_bullets(reminders=[{"what": "", "at": "09:00"}]) == []

    def test_low_readiness_steers_toward_rest(self):
        assert "protect tonight" in steer_line(readiness={"score": 40, "confidence": "full"})


class TestPetalIds:
    """The ids are the vitals API's, not words we chose.

    `_PETAL_LABEL`'s keys must match `PALETTE` in hos-personalization-api's
    vitals_routes. The first version of this map used "food" and "steps" — the
    member-facing words — where the API sends "nutrition" and "activity". The
    lookup missed, the "… was behind" clause silently vanished, and the line
    still read correctly, so nothing failed. A live preview caught it.
    """

    #: Verbatim from PALETTE in hos-personalization-api/app/api/vitals_routes.py.
    API_IDS = {"sleep", "activity", "nutrition", "water", "sunlight", "weight"}

    def test_every_api_petal_id_has_a_label(self):
        from app.services.digest import _PETAL_LABEL
        missing = self.API_IDS - set(_PETAL_LABEL)
        assert not missing, f"no label for petal id(s) {missing}"

    def test_no_label_for_an_id_the_api_never_sends(self):
        from app.services.digest import _PETAL_LABEL
        extra = set(_PETAL_LABEL) - self.API_IDS
        assert not extra, f"{extra} is not a petal id the API sends"

    def test_the_two_ids_that_were_wrong_still_map(self):
        """They are morning-ineligible, so assert the MAP not the sentence —
        the afternoon and evening digests will want these labels."""
        from app.services.digest import _PETAL_LABEL
        assert _PETAL_LABEL["nutrition"] == "food"
        assert _PETAL_LABEL["activity"] == "steps"

    def test_only_sleep_can_explain_a_morning_score(self):
        """Today's petals are empty at wake time because the day has not
        happened. A live preview said "food was behind" at 07:00, which is true
        and absurd — they had not eaten because they had just got up."""
        empty_day = [
            {"id": "nutrition", "progress": 0.0},
            {"id": "water", "progress": 0.0},
            {"id": "activity", "progress": 0.0},
        ]
        out = readiness_line({"score": 75, "confidence": "limited"}, empty_day)
        assert "behind" not in out, out

    def test_a_short_night_still_explains_it(self):
        out = readiness_line({"score": 55, "confidence": "full"},
                             [{"id": "sleep", "progress": 0.4},
                              {"id": "nutrition", "progress": 0.0}])
        assert "sleep was behind" in out


class TestTheSteerAlwaysAppears:
    """The brief asked for one line of support every morning.

    A live preview found a real member at readiness 73 with everything logged
    falling through every branch and getting no steer at all — mid-band, no
    blank day, no streak, nothing behind. "Nothing to say" and "nothing needs
    fixing" are different states and only one of them should be silent.
    """

    def test_a_mid_band_score_with_nothing_wrong_still_gets_a_line(self):
        out = steer_line(readiness={"score": 73, "confidence": "limited"},
                         petals=[{"id": "sleep", "progress": 0.9}],
                         logged_yesterday=True, classes_this_week=2)
        assert out == "Steady. Nothing needs fixing today."

    def test_an_unscored_morning_stays_quiet(self):
        """The greeting is already asking for sleep; a generic steer under it
        would be the second vague line in a row."""
        assert steer_line(readiness={"score": 0, "confidence": "none"}) is None
        assert steer_line() is None

    def test_every_scored_morning_gets_exactly_one_steer(self):
        for score in (20, 41, 55, 60, 73, 75, 90, 100):
            out = steer_line(readiness={"score": score, "confidence": "full"},
                             logged_yesterday=True)
            assert out and "\n" not in out, f"score {score} -> {out!r}"


class TestTheSunWindow:
    """The one time-sensitive thing in the morning message.

    Everything else can be acted on whenever; a UV window cannot. It already
    existed inside the cron that fires the vitamin D push, where the member
    reading their day in full could not see it.
    """

    def test_it_says_what_it_is_for_and_names_the_slot(self):
        """The first version was "Sun — 10:00 to 17:00 is best, about 3 min", and
        every part of that was a problem: "Sun" is a noun where an instruction
        should be, seven hours is the daylight rather than a recommendation, and
        three minutes came from the linear rate that understates by 2-4x."""
        from app.services.digest import sun_bullet

        out = sun_bullet({"available": True, "slots": [
            {"start_hour": 12, "end_hour": 15, "minutes_needed": 12.9}]})
        assert out == "Best sunlight — 12 pm to 3 pm, about 13 min outside"

    def test_two_slots_are_offered_as_a_choice(self):
        from app.services.digest import sun_bullet

        out = sun_bullet({"available": True, "slots": [
            {"start_hour": 11, "end_hour": 12, "minutes_needed": 14.0},
            {"start_hour": 15, "end_hour": 16, "minutes_needed": 16.0}]})
        assert "11 am to 12 pm or 3 pm to 4 pm" in out
        # The shortest of them: they pick one, so the number has to hold for
        # whichever they reach first.
        assert "about 14 min" in out

    def test_a_single_digit_hour_is_padded(self):
        from app.services.digest import sun_bullet

        assert "9 am to 11 am" in sun_bullet(
            {"available": True, "slots": [
                {"start_hour": 9, "end_hour": 11, "minutes_needed": 25}]})

    def test_sun_already_gone_is_its_own_answer(self):
        """Distinct from "too low". The sun was worth catching and it is now too
        late to say so, which is not the same as there being none."""
        from app.services.digest import sun_bullet

        out = sun_bullet({"available": False, "reason": "too_late_today"})
        assert "has passed" in out

    def test_a_legacy_payload_still_renders(self):
        """An older personalization revision sends start_hour/end_hour with no
        slots. Degrading to the old shape beats dropping the line."""
        from app.services.digest import sun_bullet

        out = sun_bullet({"available": True, "start_hour": 10, "end_hour": 16,
                          "minutes_needed": 4})
        assert "10 am to 4 pm" in out

    def test_low_uv_is_said_out_loud(self):
        """"The sun will not do it today" stops someone standing outside in
        February for nothing. Silence would read as no information."""
        from app.services.digest import sun_bullet

        out = sun_bullet({"available": False, "reason": "uv_too_low"})
        assert "too low" in out

    def test_a_missing_location_is_not_a_daily_complaint(self):
        """Not the member's problem to hear about every morning. The assistant can
        ask for a location when it comes up."""
        from app.services.digest import sun_bullet

        assert sun_bullet({"available": False, "reason": "no_location"}) is None
        assert sun_bullet({"available": False, "reason": "no_uv"}) is None

    def test_nothing_fetched_means_no_line(self):
        from app.services.digest import sun_bullet

        assert sun_bullet(None) is None
        assert sun_bullet({}) is None

    def test_a_window_with_no_hours_is_dropped_not_half_rendered(self):
        from app.services.digest import sun_bullet

        assert sun_bullet({"available": True, "minutes_needed": 20}) is None


class TestWhatIsMissing:
    """Asked as an offer, naming the day. "Log your sleep" leaves a member
    wondering whether it means last night or tonight."""

    def test_sleep_is_asked_for_with_the_night_named(self):
        from app.services.digest import missing_bullets

        out = missing_bullets(sleep_hours=None, readiness_scored=False)
        assert "last night" in out[0]
        assert "readiness" in out[0]

    def test_the_readiness_promise_is_only_made_when_it_can_be_kept(self):
        """A caller never wired for readiness must not promise a score on behalf
        of code that is not running."""
        from app.services.digest import missing_bullets

        out = missing_bullets(sleep_hours=None, readiness_scored=True)
        assert "readiness" not in out[0]

    def test_logged_sleep_is_not_asked_for_again(self):
        from app.services.digest import missing_bullets

        assert not any("Sleep" in b for b in missing_bullets(sleep_hours=7.5))

    def test_a_blank_yesterday_is_offered_a_backfill_for_yesterday(self):
        """The assistant can genuinely do this — every log tool takes a day."""
        from app.services.digest import missing_bullets

        out = missing_bullets(sleep_hours=7.0, yesterday={})
        assert any("yesterday" in b.lower() for b in out)
        assert any("I'll put it on yesterday" in b for b in out)

    def test_a_day_nobody_looked_at_is_not_called_blank(self):
        """None and {} are different facts: the absence of a reading is not a
        reading of zero."""
        from app.services.digest import missing_bullets

        assert missing_bullets(sleep_hours=7.0, yesterday=None) == []

    def test_a_logged_yesterday_is_not_offered_a_backfill(self):
        from app.services.digest import missing_bullets

        out = missing_bullets(sleep_hours=7.0,
                              yesterday={"meals": [1], "water_ml": 500})
        assert out == []


class TestTheSections:
    def test_a_header_never_appears_over_an_empty_body(self):
        """A "Yesterday" heading with no bullets reads as data that failed to
        load, which is worse than the section being absent."""
        from app.services.digest import _section

        assert _section("Yesterday", []) == []
        assert _section("Yesterday", ["3 meals"]) == ["Yesterday", "• 3 meals"]

    def test_the_summary_still_sends_everything_when_sleep_is_missing(self):
        """Withholding the summary until someone logs sleep punishes them for the
        thing being asked for."""
        out = build_morning(
            sleep_hours=None, weight_logged=True, link=None,
            readiness={"score": 0, "confidence": "none"},
            yesterday={"meals": [1, 2], "water_ml": 1800},
            protocol_name="Foundation", task_count=4,
            agenda=[{"at": "21:00", "what": "Magnesium"}],
            sun={"available": True, "slots": [
                {"start_hour": 10, "end_hour": 13, "minutes_needed": 22}]},
        )
        assert "Yesterday" in out and "Today" in out
        assert "9 pm — Magnesium" in out
        assert "Best sunlight — 10 am to 1 pm" in out
        assert "Not logged yet" in out
        # And never a score it does not have.
        assert "Readiness 0" not in out

    def test_the_whole_days_reminders_are_previewed_not_just_the_carried_ones(self):
        """A 45-minute fold window means `reminders` is only what fires around
        breakfast. The agenda is the day."""
        out = build_morning(
            sleep_hours=7.0, weight_logged=True, link=None,
            reminders=[{"at": "07:30", "what": "Vitamin D"}],
            agenda=[{"at": "07:30", "what": "Vitamin D"},
                    {"at": "09:00", "what": "Walk"},
                    {"at": "21:00", "what": "Magnesium"}],
        )
        for at in ("7:30 am", "9 am", "9 pm"):
            assert at in out, at

    def test_an_un_updated_caller_falls_back_to_what_it_carries(self):
        """Rather than showing nothing at all."""
        out = build_morning(
            sleep_hours=7.0, weight_logged=True, link=None,
            reminders=[{"at": "07:30", "what": "Vitamin D"}],
        )
        assert "7:30 am — Vitamin D" in out

    def test_the_link_stays_last(self):
        out = build_morning(
            sleep_hours=7.0, weight_logged=True, link="https://ent.co/v/x",
            readiness={"score": 70, "confidence": "high"},
            yesterday={"meals": [1]},
        )
        assert out.split("\n")[-1] == "https://ent.co/v/x"

    def test_the_brand_voice_survives_the_restructure(self):
        out = build_morning(
            sleep_hours=None, weight_logged=False, link=None,
            readiness={"score": 0, "confidence": "none"},
            yesterday={}, protocol_name="Foundation", task_count=3,
            agenda=[{"at": "09:00", "what": "Walk"}],
            sun={"available": False, "reason": "uv_too_low"},
        )
        assert "!" not in out
        for word in (" one ", " two ", " three ", " ten "):
            assert word not in f" {out.lower()} "

    def test_the_weight_ask_does_not_contradict_yesterdays_reading(self):
        """Real preview output had "164 lb" under Yesterday and "Weight — if you
        are near the scale" under Not logged yet. Both true, different days, and
        the member has to work that out."""
        from app.services.digest import missing_bullets

        out = missing_bullets(sleep_hours=7.0, weight_logged=False,
                              yesterday={"meals": [1], "weight_kg": 74.4})
        assert "none today" in out[0]
        assert "164 lb yesterday" in out[0]

    def test_with_no_previous_reading_it_just_asks(self):
        from app.services.digest import missing_bullets

        out = missing_bullets(sleep_hours=7.0, weight_logged=False,
                              yesterday={"meals": [1]})
        assert out == ["Weight — if you are near the scale"]


class TestChallenges:
    """Grouped by what to do, and measured against the day minimum.

    The shape here is the one the endpoint returns after being rewritten off
    club_goal_progress: a day minimum per challenge, and a yesterday/today verdict
    per challenge. Every fixture below is taken from a real member's eight running
    challenges rather than invented.
    """

    def _move(self, title, banked, needed=4, yday=True, today_done=False):
        return {
            "title": title, "metric": "active_minutes", "daysCounted": banked,
            "requirement": {"metric": "active_minutes", "daysPerWeek": needed,
                            "dayMinimum": 60.0},
            "yesterday": {"value": 79.98, "counted": yday, "minimum": 60.0},
            "today": {"value": 0.0, "counted": today_done},
        }

    WATER = {
        "title": "Water Works", "metric": "water", "daysCounted": 0,
        "standalone": True,
        "requirement": {"metric": "water", "dayMinimum": 2500.0,
                        "personalTarget": 2500},
        # 2,750 against a 2,500 target: met, though the board's own flag said no.
        "yesterday": {"value": 2750.0, "counted": True, "minimum": 2500.0},
        "today": {"value": 500.0, "counted": False},
    }
    STEPS = {
        "title": "Step Stampede", "metric": "steps", "daysCounted": 0,
        "standalone": True,
        "requirement": {"metric": "steps", "dayMinimum": 8000.0},
        # The challenge started today, so yesterday has no row and no verdict.
        "yesterday": {"value": None, "counted": None},
        "today": {"value": 384.0, "counted": False},
    }
    SHOWUP = {
        "title": "October Show-Up", "metric": "showup", "daysCounted": 1,
        "requirement": {"metric": "showup", "period": "month", "dayMinimum": 1.0},
        "yesterday": {"value": 0.0, "counted": False, "minimum": 1.0},
        "today": {"value": 0.0, "counted": False},
    }

    def test_the_day_minimum_is_the_instruction(self):
        """"60 active min" says everything "get your active minutes in" says, in a
        third of the words — and unlike the stock phrase it is checkable."""
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self._move("Daily Grinders", 1, needed=5)])
        assert out[0].startswith("60 active min, 5 days this week")

    def test_challenges_at_the_same_point_group(self):
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self._move("A", 1), self._move("B", 1),
                                 self._move("C", 1)])
        assert len(out) == 1
        assert "A, B, C" in out[0]
        assert "(1 of 4 days)" in out[0]

    def test_challenges_at_different_points_do_not_group(self):
        """The bug this prevents: five challenges wanting 60 active minutes, one at
        3 of 4 days and three at 1 of 4. Grouped on the instruction alone and
        showing the highest, the line read "3 of 4" for all four — overstating
        three of them. Showing the lowest understates the other."""
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self._move("Ahead", 3), self._move("Behind", 1)])
        assert len(out) == 2
        ahead = next(l for l in out if "Ahead" in l)
        behind = next(l for l in out if "Behind" in l)
        assert "(3 of 4 days)" in ahead
        assert "(1 of 4 days)" in behind

    def test_a_different_weekly_quota_is_a_different_line(self):
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self._move("Four", 1, needed=4),
                                 self._move("Five", 1, needed=5)])
        assert len(out) == 2

    def test_showup_is_said_in_words_not_in_units(self):
        """Its day minimum is 1, and "1 showup" is not how anyone says it."""
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self.SHOWUP])
        assert out == ["Show up — a class or check-in counts — October Show-Up"]
        assert " of " not in out[0]

    def test_steps_and_water_carry_their_own_numbers(self):
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self.STEPS, self.WATER])
        assert any("8,000 steps" in l for l in out)
        assert any("2,500 ml water" in l for l in out)

    def test_a_challenge_already_done_today_is_not_a_thing_to_do(self):
        """But dropping it silently loses the only good news in the section."""
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self._move("Done", 2, today_done=True),
                                 self._move("Todo", 1)])
        assert any(l.startswith("Already done today — Done") for l in out)
        assert not any(l.startswith("60 active min") and "Done" in l for l in out)

    def test_an_unknown_metric_is_dropped_not_rendered_blank(self):
        from app.services.digest import challenge_bullets

        assert challenge_bullets([{"title": "Mystery", "metric": "",
                                   "requirement": {}, "today": {}}]) == []

    def test_no_challenges_means_no_section(self):
        from app.services.digest import challenge_bullets

        assert challenge_bullets(None) == []
        assert challenge_bullets([]) == []

    def test_one_em_dash_separates_the_names(self):
        from app.services.digest import challenge_bullets

        out = challenge_bullets([self.SHOWUP])
        # The showup phrase carries its own, so that line has two by design;
        # a numeric instruction has exactly one.
        numeric = challenge_bullets([self._move("A", 1)])[0]
        assert numeric.count("—") == 1


class TestYesterdayForChallenges:
    """One line of history under Yesterday, and only what can be shown."""

    def _c(self, title, counted):
        return {"title": title, "metric": "active_minutes", "daysCounted": 1,
                "requirement": {"metric": "active_minutes", "daysPerWeek": 4,
                                "dayMinimum": 60.0},
                "yesterday": {"counted": counted, "value": 80.0},
                "today": {"counted": False, "value": 0.0}}

    def test_all_kept_says_so(self):
        from app.services.digest import challenge_yesterday_bullet

        out = challenge_yesterday_bullet([self._c("A", True), self._c("B", True)])
        assert out == "All 2 challenges kept"

    def test_some_kept_gives_the_count(self):
        from app.services.digest import challenge_yesterday_bullet

        out = challenge_yesterday_bullet(
            [self._c("A", True), self._c("B", True), self._c("C", False)])
        assert out == "2 of 3 challenges kept"

    def test_one_challenge_is_named(self):
        from app.services.digest import challenge_yesterday_bullet

        assert challenge_yesterday_bullet([self._c("Daily Grinders", True)]) == \
            "Daily Grinders — kept"

    def test_a_challenge_with_no_verdict_is_left_out_of_the_tally(self):
        """Not counted as missed. Yesterday's water read 2,750 against a 2,500
        target and the board's flag still said no — reporting that as a miss tells
        a member they failed at something they did. A challenge that started today
        has no yesterday at all."""
        from app.services.digest import challenge_yesterday_bullet

        unjudged = {"title": "Step Stampede", "metric": "steps", "daysCounted": 0,
                    "requirement": {"metric": "steps", "dayMinimum": 8000.0},
                    "yesterday": {"value": None, "counted": None},
                    "today": {"value": 384.0, "counted": False}}
        out = challenge_yesterday_bullet([self._c("A", True), unjudged])
        assert out == "A — kept"

    def test_all_is_only_said_when_it_is_all_of_them(self):
        """The live case once club challenges are filtered out: three challenges,
        two with a verdict. "All 2 challenges kept" shrinks the member's list to
        make a cleaner sentence, so the kept ones are named instead."""
        from app.services.digest import challenge_yesterday_bullet

        unjudged = {"title": "Step Stampede", "metric": "steps", "daysCounted": 0,
                    "requirement": {"metric": "steps", "dayMinimum": 8000.0},
                    "yesterday": {"value": None, "counted": None},
                    "today": {"value": 384.0, "counted": False}}
        out = challenge_yesterday_bullet(
            [self._c("Daily Grinders", True), self._c("Water Works", True), unjudged])
        assert out == "Daily Grinders and Water Works — kept"

    def test_many_kept_with_some_unjudged_falls_back_to_a_count(self):
        """Four names in one bullet is a list, not a sentence — and without "All"
        the count no longer claims to cover everything."""
        from app.services.digest import challenge_yesterday_bullet

        unjudged = {"title": "New one", "metric": "steps", "daysCounted": 0,
                    "requirement": {"metric": "steps", "dayMinimum": 8000.0},
                    "yesterday": {"counted": None}, "today": {"counted": False}}
        out = challenge_yesterday_bullet(
            [self._c(n, True) for n in "ABCD"] + [unjudged])
        assert out == "4 challenges kept"

    def test_nothing_kept_says_nothing(self):
        """"0 of 3 kept" at breakfast is a scolding, and they know."""
        from app.services.digest import challenge_yesterday_bullet

        assert challenge_yesterday_bullet([self._c("A", False)]) is None

    def test_no_verdicts_at_all_says_nothing(self):
        from app.services.digest import challenge_yesterday_bullet

        assert challenge_yesterday_bullet(None) is None
        assert challenge_yesterday_bullet([]) is None

    def test_it_lands_in_the_yesterday_section(self):
        out = build_morning(
            sleep_hours=7.0, weight_logged=True, link=None,
            yesterday={"meals": [1], "water_ml": 1800},
            challenges=[self._c("A", True), self._c("B", True)],
        )
        y = out.index("\nYesterday\n")
        c = out.index("\nChallenges\n")
        assert y < out.index("All 2 challenges kept") < c


class TestChallengeSteer:
    """Motivation for the challenges, chosen from the data and never generated."""

    def _c(self, title, banked, needed=4, today_done=False):
        return {"title": title, "metric": "active_minutes", "daysCounted": banked,
                "requirement": {"metric": "active_minutes", "daysPerWeek": needed,
                                "dayMinimum": 60.0},
                "yesterday": {"counted": True, "value": 80.0},
                "today": {"counted": today_done, "value": 0.0}}

    def test_everything_done_is_worth_saying(self):
        from app.services.digest import challenge_steer

        out = challenge_steer([self._c("A", 2, today_done=True)])
        assert out == "Every challenge is already done today."

    def test_one_day_short_is_the_urgent_case(self):
        """The only genuinely time-sensitive thing here: a weekly quota one day
        from being kept."""
        from app.services.digest import challenge_steer

        out = challenge_steer([self._c("Move test", 3, needed=4)])
        assert out == "One more day keeps Move test."

    def test_a_single_remaining_challenge_is_named(self):
        from app.services.digest import challenge_steer

        out = challenge_steer([self._c("Daily Grinders", 1, needed=5)])
        assert out == "One left today — Daily Grinders."

    def test_otherwise_it_is_a_count(self):
        from app.services.digest import challenge_steer

        out = challenge_steer([self._c("A", 1), self._c("B", 1), self._c("C", 1)])
        assert out == "3 challenges still want a day from you."

    def test_no_challenges_means_no_line(self):
        from app.services.digest import challenge_steer

        assert challenge_steer(None) is None
        assert challenge_steer([]) is None

    def test_it_closes_the_challenges_section_not_the_message(self):
        """The day's steer speaks to readiness and closes the message; this speaks
        only to the challenges. At the end of the message the two would compete."""
        out = build_morning(
            sleep_hours=7.0, weight_logged=True, link=None,
            readiness={"score": 70, "confidence": "high"},
            challenges=[self._c("Move test", 3)],
        )
        steer_at = out.index("One more day keeps Move test.")
        assert out.index("\nChallenges\n") < steer_at
        # And the readiness steer still has the last word.
        assert out.rstrip().endswith("Steady. Nothing needs fixing today.")


class TestNoProtocolsInTheMorning:
    """The morning lists challenges, not protocols. The plan's task count and the
    coach-protocol sessions are accepted by build_morning and left out."""

    def test_the_plan_task_count_is_not_shown(self):
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None,
                            protocol_name="Foundation", task_count=9,
                            total_minutes=105)
        assert "Protocol" not in out
        assert "Foundation" not in out
        assert "9 tasks" not in out

    def test_a_protocol_with_no_tasks_says_nothing_either(self):
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None,
                            protocol_name="Foundation")
        assert "Protocol" not in out and "plan is in the app" not in out

    def test_coach_protocol_sessions_are_not_shown(self):
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None,
                            coach=[{"name": "Strength Foundation", "week": 1,
                                    "weeksTotal": 4,
                                    "tasks": [{"name": "Day A"}]}])
        assert "Strength Foundation" not in out


from app.services.digest import challenge_bullets  # noqa: E402


class TestExpertChallenges:
    """Expert-led challenges arrive from /challenges/active as metric
    `coach_session` (run-engine challenges folded in by the API)."""

    def _expert(self, **today):
        return {"title": "Posture Reset", "metric": "coach_session",
                "requirement": {}, "today": {"counted": False, **today},
                "yesterday": {"counted": True}, "daysCounted": 4,
                "standing": None, "expert": True}

    def test_a_session_still_due_is_a_challenge_to_do(self):
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None,
                            challenges=[self._expert()])
        assert "Challenges" in out
        assert "Do today's session — Posture Reset" in out
        assert "One left today — Posture Reset." in out

    def test_a_done_session_is_said_once(self):
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None,
                            challenges=[self._expert(counted=True)])
        assert "Already done today — Posture Reset" in out

    def test_a_rest_day_asks_for_nothing(self):
        c = self._expert(rest=True)
        c["today"]["counted"] = None
        assert challenge_bullets([c]) == []

    def test_one_challenge_in_two_groups_is_named_once(self):
        out = challenge_bullets([self._expert(), self._expert()])
        assert out == ["Do today's session — Posture Reset"]

    def test_expert_and_club_challenges_share_the_section(self):
        club = {"title": "Step Stampede", "metric": "steps",
                "requirement": {"dayMinimum": 8000}, "today": {"counted": False},
                "yesterday": {"counted": None}, "daysCounted": 1}
        out = challenge_bullets([self._expert(), club])
        assert "Do today's session — Posture Reset" in out
        assert "8,000 steps — Step Stampede" in out


class TestTheClock:
    """24-hour time is how the database stores a reminder, not how a member reads
    one at breakfast."""

    @pytest.mark.parametrize("raw,shown", [
        ("19:00", "7 pm"), ("07:30", "7:30 am"), ("00:15", "12:15 am"),
        ("12:00", "12 pm"), ("12:30", "12:30 pm"), ("23:59", "11:59 pm"),
        ("09:00", "9 am"), ("00:00", "12 am"),
    ])
    def test_times_read_as_people_say_them(self, raw, shown):
        from app.services.digest import _ampm

        assert _ampm(raw) == shown

    def test_a_whole_hour_drops_its_minutes(self):
        """"7 pm" is how it is said out loud; a colon only earns its place when the
        minutes are not zero."""
        from app.services.digest import _ampm

        assert _ampm("19:00") == "7 pm"
        assert _ampm("19:05") == "7:05 pm"

    def test_unreadable_times_are_dropped_not_guessed(self):
        from app.services.digest import _ampm

        for bad in (None, "", "nope", "25:00", "12:99"):
            assert _ampm(bad) is None

    @pytest.mark.parametrize("hour,shown", [
        (0, "12 am"), (9, "9 am"), (12, "12 pm"), (15, "3 pm"), (23, "11 pm")])
    def test_bare_hours_for_the_sun_slots(self, hour, shown):
        from app.services.digest import _ampm_hour

        assert _ampm_hour(hour) == shown

    def test_reminders_still_sort_chronologically(self):
        """Sorted on the 24-hour string, shown in am/pm. Sorting the display text
        would put "7 pm" before "9 am"."""
        out = today_bullets(reminders=[
            {"at": "21:00", "what": "Magnesium"},
            {"at": "09:00", "what": "Walk"},
            {"at": "07:30", "what": "Vitamin D"},
        ])
        assert out == ["7:30 am — Vitamin D", "9 am — Walk", "9 pm — Magnesium"]


class TestCoachProtocols:
    POSTURE = {"name": "Posture Reset", "week": 1, "weeksTotal": 4,
               "tasks": [{"name": "Posture Reset"}]}
    # The shape the DEPLOYED endpoint actually returns: two tasks, not one
    # comma-joined name. An earlier version of this test guessed the latter, and
    # the trimming rule got written for a case that does not exist in the data.
    STRENGTH = {"name": "Strength Foundation", "week": 1, "weeksTotal": 4,
                "tasks": [{"name": "Strength Foundation 4-Week"},
                          {"name": "Day A"}]}
    RESTING = {"name": "Fiber Maxing", "week": 2, "weeksTotal": 4, "tasks": []}

    def test_a_protocol_with_nothing_due_today_is_absent(self):
        """A coach protocol is a weekly schedule, so most rest on most days.
        "Fiber Maxing — rest day" asks to be read and then says there is nothing to
        do."""
        from app.services.digest import coach_bullets

        out = coach_bullets([self.RESTING])
        assert out == []

    def test_a_session_named_after_its_protocol_is_not_repeated(self):
        """Live data: Posture Reset's Monday task is also called "Posture Reset".
        "Posture Reset — Posture Reset" reads as a bug."""
        from app.services.digest import coach_bullets

        assert coach_bullets([self.POSTURE]) == ["Posture Reset (week 1 of 4)"]

    def test_a_block_descriptor_task_is_dropped_and_the_session_kept(self):
        """Live Monday for Strength Foundation is TWO tasks: "Strength Foundation
        4-Week" and "Day A". The first is the protocol name plus a block
        descriptor, and "4-Week" beside "(week 1 of 4)" is the same fact twice in
        worse words. "Day A" is the part that says which session."""
        from app.services.digest import coach_bullets

        assert coach_bullets([self.STRENGTH]) == \
            ["Strength Foundation — Day A (week 1 of 4)"]

    @pytest.mark.parametrize("task,expected", [
        ("Strength Foundation 4-Week", ""),
        ("Strength Foundation Week 2", ""),
        ("Strength Foundation Block 1", ""),
        ("Strength Foundation", ""),
        ("Day A", "Day A"),
        ("Strength Foundation, Day 3", "Day 3"),
    ])
    def test_the_label_rules(self, task, expected):
        from app.services.digest import _session_label

        assert _session_label(task, "Strength Foundation") == expected

    def test_a_session_with_its_own_name_is_kept_whole(self):
        from app.services.digest import coach_bullets

        out = coach_bullets([{"name": "Posture Reset", "week": 1, "weeksTotal": 4,
                              "tasks": [{"name": "Walk"}]}])
        assert out == ["Posture Reset — Walk (week 1 of 4)"]

    def test_the_week_counter_travels_with_the_session(self):
        from app.services.digest import coach_bullets

        assert "(week 1 of 4)" in coach_bullets([self.POSTURE])[0]

    def test_no_coach_protocols_changes_nothing(self):
        from app.services.digest import coach_bullets

        assert coach_bullets(None) == []
        assert coach_bullets([]) == []


class TestSleepThatWasLoggedByHand:
    def test_a_logged_night_is_not_asked_for_again(self):
        """The bug: ctx.sleep_duration_hours is the WEARABLE figure, and a member
        who tells the assistant how they slept has it written to
        manual_health_entries instead. The digest kept asking for something they
        had just given us."""
        out = build_morning(sleep_hours=7.0, weight_logged=True, link=None)
        assert "You slept 7h 00m" in out
        assert "Not logged yet" not in out

    def test_the_petal_parser_reads_the_vitals_format(self):
        from app.services.reminder_scheduler import _sleep_hours_from_petals

        assert _sleep_hours_from_petals([{"id": "sleep", "value": "7h 00m"}]) == 7.0
        assert _sleep_hours_from_petals([{"id": "sleep", "value": "6h 45m"}]) == 6.75
        assert _sleep_hours_from_petals([{"id": "sleep", "value": "8h"}]) == 8.0

    def test_an_unreadable_petal_is_no_reading_rather_than_zero(self):
        """A zero would be reported as a night of no sleep."""
        from app.services.reminder_scheduler import _sleep_hours_from_petals

        assert _sleep_hours_from_petals([{"id": "sleep", "value": "\u2713"}]) is None
        assert _sleep_hours_from_petals([{"id": "water", "value": "1 L"}]) is None
        assert _sleep_hours_from_petals(None) is None


class TestPlanTaskRemindersReachSendblueMembers:
    """The gap that silenced plan-task reminders for three days.

    Two correct-looking handoffs that together dropped the message:

      hos-personalization-api 3c32c13 made the push cron skip every Sendblue
      member — "one pipeline per member, the messaging scheduler owns the send".

      _due_reminders accepted only custom_ / SUPP_ / foundation_, because a CPT_
      reminder "deep-links into the app, so it stays on push".

    Push says iMessage owns it; iMessage says push owns it. Observed live: a CPT_
    reminder at 12:30 local, active, delivered by nobody, and this member's
    task_reminder count going 22-29/day -> 4 -> 0 from the day that commit shipped.
    """

    def test_a_plan_task_reminder_is_accepted(self):
        import inspect

        from app.services import reminder_scheduler

        src = inspect.getsource(reminder_scheduler._due_reminders)
        assert '"CPT_"' in src

    def test_it_is_still_an_allowlist_not_everything(self):
        """A reminder kind added later should have to be considered, rather than
        inheriting a channel by default."""
        import inspect

        from app.services import reminder_scheduler

        src = inspect.getsource(reminder_scheduler._due_reminders)
        assert "prefixes = (" in src
        assert "startswith" in src or "prefixes" in src

    def test_challenge_habit_and_session_reminders_are_accepted(self):
        """RUNH_/RUN_: push skips Sendblue members and the app stands its own
        habit reminder down once a server one exists, so leaving them out here
        meant nobody reminded the member at all."""
        from unittest.mock import MagicMock

        from app.services.reminder_scheduler import _due_reminders

        rows = [
            {"id": "a", "task_name": "Stand up and move", "remind_at_time": "14:44",
             "current_task_id": "RUNH_1b4e4997-6fd3-4d7e-bfe5-7365281bd5cb_1cdd716a-f527-4fe3-abac-b9beec49c043",
             "apply_to_recurring": True, "fires_today": 0, "updated_at": None},
            {"id": "b", "task_name": "Neck session", "remind_at_time": "09:00",
             "current_task_id": "RUN_1b4e4997_x", "apply_to_recurring": False,
             "fires_today": 0, "updated_at": None},
            {"id": "c", "task_name": "Plan task", "remind_at_time": "10:00",
             "current_task_id": "some_plan_task", "apply_to_recurring": False,
             "fires_today": 0, "updated_at": None},
        ]
        db = MagicMock()
        q = db.table.return_value.select.return_value.eq.return_value.eq.return_value
        q.execute.return_value = MagicMock(data=rows)

        got = {r["id"] for r in _due_reminders("u1", db)}
        assert got == {"a", "b"}, "challenge reminders in, unknown kinds still out"

    def test_the_docstring_records_why_push_can_no_longer_own_it(self):
        from app.services.reminder_scheduler import _due_reminders

        doc = _due_reminders.__doc__ or ""
        assert "3c32c13" in doc
        assert "nobody sent it" in doc

    def test_a_first_text_waits_for_pushs_handover(self):
        """Push first (2026-10-29): a reminder is texted only once
        hos-personalization-api sets stage 'imessage' after two unanswered
        pushes, and repeats only once it is 'texted'."""
        import inspect

        from app.services import reminder_scheduler

        src = inspect.getsource(reminder_scheduler._run_reminders)
        assert 'first_fire = rem.get("stage") == "imessage"' in src
        assert '"stage": "texted"' in src
        assert "mine: list = []" in src  # nothing folded into digests


# hos-messaging-service#3: where the member stands, from the live board.

from app.services.digest import standing_bullets  # noqa: E402


def _ch(title, **st):
    return {"title": title, "standing": st or None}


def test_standing_second_names_the_leader_and_the_gap():
    out = standing_bullets([_ch("Step Stampede", rank=2, members=4, tied=False,
                                leaderName="maya", gap=2, unit="days", doneToday=1)])
    assert out == ["You're 2nd in Step Stampede, maya leads by 2 days · 1 of 4 done today"]


def test_standing_leading_and_tied():
    assert standing_bullets([_ch("Water Works", rank=1, members=2, tied=False, gap=30,
                                 unit="%", doneToday=0)]) == ["You lead Water Works by 30%"]
    assert standing_bullets([_ch("Daily Grinders", rank=1, members=2, tied=True, gap=0,
                                 unit="days", doneToday=2)]) == ["You're tied 1st in Daily Grinders · 2 of 2 done today"]


def test_standing_singular_units_and_ordinals():
    out = standing_bullets([_ch("Lift", rank=3, members=5, tied=False, leaderName="sam",
                                gap=1, unit="sessions", doneToday=0)])
    assert out == ["You're 3rd in Lift, sam leads by 1 session"]
    out = standing_bullets([_ch("Show-Up", rank=11, members=12, tied=False, leaderName="jo",
                                gap=1, unit="classes", doneToday=0)])
    assert out == ["You're 11th in Show-Up, jo leads by 1 class"]


def test_solo_or_missing_standing_says_nothing():
    assert standing_bullets([_ch("Solo"), {"title": "No field"}]) == []
    assert standing_bullets(None) == []


def test_at_most_three_standings():
    many = [_ch(f"C{i}", rank=1, members=2, tied=False, gap=1, unit="days", doneToday=0) for i in range(5)]
    assert len(standing_bullets(many)) == 3


class TestTheEveningDigestReadsTheMembersOwnDay:
    """"Nothing logged yet today" reached members who had logged all day.

    _run_reminders computed ONE `date.today()` for everybody. Cloud Run is UTC
    and the evening digest goes out at 20:30 local, which is 00:30 UTC — so for
    every Eastern member that date was already TOMORROW, and the evening message
    read an empty day.

    It was not intermittent, it was the evening. These cases are the three
    windows against America/New_York (UTC-4), which is the fallback timezone and
    the one most members are in.
    """

    @staticmethod
    def _utc_date_at(local_hour: int, local_minute: int = 0, offset: int = 4):
        """The UTC calendar date when it is this local time, as date.today() saw it."""
        from datetime import datetime, timedelta, timezone

        local = datetime(2026, 10, 9, local_hour, local_minute, tzinfo=timezone.utc)
        return (local + timedelta(hours=offset)).date()

    def test_morning_and_afternoon_were_always_right(self):
        """Which is exactly why the bug read as random rather than as the evening."""
        day = __import__("datetime").date(2026, 10, 9)
        assert self._utc_date_at(7, 0) == day, "07:00 local -> 11:00 UTC"
        assert self._utc_date_at(13, 0) == day, "13:00 local -> 17:00 UTC"

    def test_the_evening_window_fell_on_the_next_utc_day(self):
        from datetime import date

        assert self._utc_date_at(20, 30) == date(2026, 10, 10), \
            "20:30 local is 00:30 UTC — the server date is tomorrow"

    def test_the_default_evening_window_is_the_one_that_breaks(self):
        """Not a hypothetical hour: FIXED['evening'] is 20:30."""
        from app.services.digest import FIXED
        from datetime import date

        hour, minute = FIXED["evening"]
        assert (hour, minute) == (20, 30)
        assert self._utc_date_at(hour, minute) == date(2026, 10, 10)

    def test_the_loop_no_longer_holds_a_server_wide_today(self):
        """The fix is that the date is per member, so a single shared one must
        not come back. Asserted on the source because the alternative is
        standing up the whole scheduler loop to observe one variable."""
        import inspect

        from app.services import reminder_scheduler

        src = inspect.getsource(reminder_scheduler._run_reminders)
        head = src.split("for act in activations:")[0]
        assert "date.today()" not in head, \
            "a server-wide today is back in _run_reminders"
        assert "_member_today(user_id)" in src, \
            "the per-member date is gone"


def test_a_public_and_a_private_group_are_named_apart():
    from app.services.digest import challenge_bullets, _by_group
    base = {"metric": "coach_session", "requirement": {}, "today": {"counted": False},
            "daysCounted": 0, "expert": True}
    cs = _by_group([{**base, "title": "Posture Reset", "group": "public"},
                    {**base, "title": "Posture Reset", "group": "private"},
                    {**base, "title": "Neck Posture Reset", "group": "private"}])
    out = challenge_bullets(cs)
    assert out == ["Do today's session — Neck Posture Reset, Posture Reset (private group), "
                   "Posture Reset (public group)"]
