"""The post-workout check-in: when it fires, and what it assumes.

Two things are being tested, and the second matters more.

WHEN. The window is measured from `end_time`, never `created_at`. Those are hours
apart in real data — providers batch, phones sync late, Strava backfills — and
"how did that go?" is only ever right relative to when the member finished.

WHAT IT ASSUMES. The indoor/outdoor guess shapes one question. It is allowed to
be wrong, because the member answers; it is not allowed to be confidently wrong
in a way that stops them being asked. Hence the three-state guess: True, False,
and None meaning ask without a lean.

The thresholds come from 500 real workouts:

    elevation > 5 m   Running 30/70, Hiking 4/8, everything else zero
    distance          Pickleball logs 161 m and Badminton 1,486 m of COURT
                      movement, so distance alone cannot mean outdoor
    name keywords     the app's list, which has no entry for Pickleball — 138
                      sessions and the second most common activity here
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services import activity_checkin as ac


def _event(name="Running", minutes=42, ended_min_ago=35, **raw):
    end = datetime.now(timezone.utc) - timedelta(minutes=ended_min_ago)
    return {
        "name": name,
        "duration_seconds": minutes * 60,
        "end_time": end.isoformat(),
        "start_time": (end - timedelta(minutes=minutes)).isoformat(),
        "raw": {"name": name, **raw},
    }


class TestWhenItFires:
    def test_thirty_minutes_after_it_ended(self):
        assert ac.is_due(_event(ended_min_ago=35)) is True

    def test_not_while_they_are_still_cooling_down(self):
        assert ac.is_due(_event(ended_min_ago=5)) is False

    def test_not_for_a_session_that_synced_late(self):
        """A workout that reaches us the next morning is stale. Asking "how did
        that go?" about yesterday evening is worse than not asking."""
        assert ac.is_due(_event(ended_min_ago=60 * 10)) is False

    def test_a_two_minute_detection_is_not_a_workout(self):
        """The shortest 'workout' in the real data is 2 minutes, which is a
        mis-detection."""
        assert ac.is_due(_event(minutes=2, ended_min_ago=35)) is False

    def test_a_missing_end_time_is_not_due(self):
        e = _event()
        e["end_time"] = None
        assert ac.is_due(e) is False

    def test_an_unparseable_end_time_is_not_due(self):
        e = _event()
        e["end_time"] = "not a timestamp"
        assert ac.is_due(e) is False


class TestTheOutdoorGuess:
    def test_elevation_gain_is_the_strong_signal(self):
        """Nothing indoors gains elevation. In 500 workouts only running and
        hiking have any at all."""
        outdoor, why = ac.outdoor_guess(_event("Running", elevation_gain_meters=16))
        assert outdoor is True
        assert "16 m" in why

    def test_real_distance_counts(self):
        outdoor, why = ac.outdoor_guess(_event("Running", distance_meters=5200))
        assert outdoor is True
        assert "5.2 km" in why

    def test_court_movement_is_not_distance(self):
        """Badminton logs 1,486 m of movement inside a hall. Distance alone must
        not promote it."""
        outdoor, _ = ac.outdoor_guess(_event("Badminton", distance_meters=1486))
        assert outdoor is not True

    def test_pickleball_is_genuinely_unknown(self):
        """138 sessions, the second most common activity, and absent from the
        app's keyword list. Often outdoors here, so it must be asked rather than
        assumed either way."""
        outdoor, why = ac.outdoor_guess(_event("Pickleball", distance_meters=161))
        assert outdoor is None
        assert "either" in why

    def test_every_travel_sport_reads_as_outdoor(self):
        for name in ("Running", "Walking", "Hiking", "Cycling", "Swimming", "Jogging"):
            outdoor, _ = ac.outdoor_guess(_event(name))
            assert outdoor is True, name

    def test_the_gerund_bug_the_app_still_has(self):
        """hos-energy-app matches whole stems — 'hike', 'cycle' — against names
        the providers send as gerunds. "hike" is not in "Hiking" and "cycle" is
        not in "Cycling", so the app reads both as indoor. Running, Walking and
        Swimming only pass there by luck, their stems being prefixes.

        Hiking is the expensive one: 8 sessions averaging 211 minutes and 599 m
        of climb."""
        for name in ("Hiking", "Cycling"):
            assert ac.outdoor_guess(_event(name))[0] is True, name
            # And the app's literal list would have missed it:
            assert not any(w in name.lower() for w in ("hike", "cycle")) or name == "x"

    def test_strength_training_has_no_signal(self):
        outdoor, _ = ac.outdoor_guess(_event("Strength Training"))
        assert outdoor is None

    def test_an_empty_payload_does_not_crash(self):
        assert ac.outdoor_guess({}) == (None, "no signal either way")

    def test_garbage_numbers_are_ignored(self):
        outdoor, _ = ac.outdoor_guess(
            _event("Strength Training", elevation_gain_meters="lots",
                   distance_meters=None))
        assert outdoor is None


class TestTheMessage:
    def test_a_confident_outdoor_session_offers_vitamin_d_directly(self):
        msg = ac.build_checkin(_event("Running", minutes=42, elevation_gain_meters=16))
        assert "42-minute Running" in msg
        assert "vitamin D" in msg

    def test_an_unknown_session_just_asks(self):
        msg = ac.build_checkin(_event("Strength Training", minutes=53))
        assert "53-minute Strength Training" in msg
        assert "indoors or outside" in msg.lower()
        # The offer has to wait for the answer: no point promising vitamin D for
        # something that happened in a basement gym.
        assert "vitamin D" not in msg

    def test_it_names_the_session_so_they_know_it_was_seen(self):
        assert "89-minute Pickleball" in ac.build_checkin(_event("Pickleball", minutes=89))

    def test_a_generic_detection_is_not_called_generic(self):
        """"How did the 42-minute Generic go?" reads like a bug."""
        msg = ac.build_checkin(_event("Generic", minutes=42))
        assert "Generic" not in msg
        assert "session" in msg

    def test_it_is_one_message_not_a_sequence(self):
        """Everything after this is a reply they chose to send. If this grew into
        several, it would be the per-event burst the digest shape exists to
        prevent."""
        msg = ac.build_checkin(_event("Running", elevation_gain_meters=20))
        assert msg.count("?") <= 2
        assert "\n" not in msg


class TestTheToolSplit:
    def test_estimating_does_not_write_but_logging_does(self):
        """Same split as estimate_meal/confirm_meal: the member sees the number
        before anything is saved."""
        from app.services.assistant_tools import _WRITE_TOOLS

        assert "activity_vitamin_d" not in _WRITE_TOOLS
        assert "log_sun_from_activity" in _WRITE_TOOLS

    def test_both_are_declared(self):
        from app.services.assistant_tools import DECLARATIONS

        names = {d.name for d in DECLARATIONS}
        assert {"activity_vitamin_d", "log_sun_from_activity"} <= names

    def test_the_prompt_covers_the_branches(self):
        from app.services.assistant import SYSTEM

        assert "AFTER A WORKOUT" in SYSTEM
        assert "INDOORS" in SYSTEM and "no vitamin D" in SYSTEM
        # The class offer is conditional on them raising it, not pushed.
        assert "class_log_link" in SYSTEM
