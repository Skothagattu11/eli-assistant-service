"""The three digests: when they fire, and what they say."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services.digest import (
    readiness_line,
    steer_line,
    today_line,
    yesterday_line,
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
        assert "How did you sleep" in out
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
        assert "How did you sleep" in out
        assert "score your readiness" in out      # says WHY it is asking
        assert "Readiness" not in out             # and never invents one
        assert "0" not in out.split("\n")[0]
        assert "3 meals" in out and "1.8 L" in out
        assert "Foundation" in out and "5 tasks" in out

    def test_a_scored_morning_leads_with_the_number(self):
        out = build_morning(
            sleep_hours=7.5, weight_logged=True, link=None,
            readiness=self.SCORED, yesterday=self.DAY,
            protocol_name="Foundation", task_count=5, total_minutes=45,
        )
        assert out.startswith("Morning. Readiness 78, up 6")

    def test_the_ceiling_holds(self):
        out = build_morning(
            sleep_hours=7.5, weight_logged=False, link="https://x/m#a",
            readiness=self.SCORED, yesterday=self.DAY, classes_this_week=3,
            protocol_name="Foundation", task_count=5, total_minutes=45,
            petals=[{"id": "water", "progress": 0.3}],
        )
        prose = [l for l in out.split("\n") if not l.startswith("http")]
        assert len(prose) <= 4, prose

    def test_a_reminder_takes_the_steers_place(self):
        """A reminder is a concrete instruction the member chose; a steer is
        advice we chose. When both want the last line, advice goes."""
        kw = dict(sleep_hours=7.5, weight_logged=True, link=None,
                  readiness=self.SCORED, yesterday=self.DAY)
        with_steer = build_morning(**kw)
        with_reminder = build_morning(**kw, reminders=[{"what": "Zinc", "at": "07:30"}])
        assert "hardest thing" in with_steer
        assert "hardest thing" not in with_reminder
        assert "Reminder: Zinc" in with_reminder

    def test_an_unwired_caller_gets_the_old_message(self):
        """Enrichment arrives one source at a time; a caller that passes none of
        it must degrade to the original text, not to an exception."""
        out = build_morning(sleep_hours=7.0, weight_logged=False, link=None)
        assert out == "Morning. You slept 7h 00m.\nWeight too, if you are near the scale."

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
        assert "class this week" not in (yesterday_line(self.DAY, 2) or "")
        assert "Third class this week" in yesterday_line(self.DAY, 3)

    def test_no_plan_means_no_today_line(self):
        assert today_line() is None
        assert "Today:" in today_line(protocol_name="Foundation", task_count=2)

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
