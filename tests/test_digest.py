"""The three digests: when they fire, and what they say."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services.digest import (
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
