"""Trends and correlation: the arithmetic, and the refusals.

The refusals matter more than the arithmetic. A mean that is off by one is a
cosmetic bug; a correlation reported from 7 overlapping days is a finding a member
will act on, and the real coverage on this product makes that the common case
rather than the edge one.

Real coverage for one real member over 30 days, which is what the thresholds here
are set against:

    rhr 30/30   activity 30/30   sleep 19/30   sun 11/30
    water 9/30   food 9/30   hrv 0/30

On that member not one pair cleared both the sample gate and the strength gate.
That is the honest answer, and it is what a model left to do this itself would
never have produced.
"""
from __future__ import annotations

from app.services import trends
from app.services.trends import MIN_PAIRS, correlate, summarise_metric


def _metric(key, unit, values, usual=None, goal=None, lower_is_better=False):
    return {"key": key, "unit": unit, "usual": usual, "goal": goal,
            "lower_is_better": lower_is_better,
            "values": [{"date": f"2026-09-{i + 1:02d}", "value": v}
                       for i, v in enumerate(values)]}


class TestNullsAreNotZeros:
    """A day with no reading is not a day with a reading of nothing. Averaging
    nulls as zeros is how an app tells someone who logged twice that they drink
    300 ml a day."""

    def test_nulls_are_dropped_from_the_average(self):
        out = summarise_metric(_metric("water", "ml", [2000, None, None, 1000, None]), 5)
        assert out["average"] == 1500          # not 600
        assert out["days_with_data"] == 2

    def test_coverage_is_always_reported(self):
        out = summarise_metric(_metric("water", "ml", [2000, None, None, 1000, None]), 5)
        assert "2 of the last 5 days" in out["coverage_note"]

    def test_full_coverage_needs_no_note(self):
        assert "coverage_note" not in summarise_metric(_metric("rhr", "bpm", [55, 56, 54]), 3)


class TestNoDataIsNotALowNumber:
    """The hrv case: 0 of 30 readings must never surface as a figure."""

    def test_an_empty_metric_says_so(self):
        out = summarise_metric(_metric("hrv", "ms", [None] * 30), 30)
        assert out["no_data"] is True
        assert "not coming through" in out["note"]
        assert "average" not in out and "average_text" not in out

    def test_the_note_distinguishes_absent_from_low(self):
        out = summarise_metric(_metric("hrv", "ms", [None] * 10), 10)
        assert "different from it being low" in out["note"]


class TestTheirOwnBaseline:
    """Personal deltas, never population thresholds. The product rule is explicit:
    a low number only matters relative to the member's own trend."""

    def test_above_their_usual(self):
        out = summarise_metric(_metric("sleep", "min", [480] * 10, usual=420), 10)
        assert out["vs_usual"] == "above"
        assert out["vs_usual_is_better"] is True
        assert out["their_usual"] == "7h 00m"

    def test_lower_is_better_inverts_the_verdict(self):
        out = summarise_metric(
            _metric("rhr", "bpm", [50] * 10, usual=58, lower_is_better=True), 10)
        assert out["vs_usual"] == "below"
        assert out["vs_usual_is_better"] is True      # a lower resting HR is good

    def test_a_difference_that_rounds_away_is_not_a_move(self):
        """The first version produced "55 bpm, above your usual 55 bpm" on real
        data: the average was 55.4 against a baseline of 55, so the direction was
        real and invisible. A direction the member cannot see in the numbers
        printed beside it reads as a mistake, because it is one."""
        out = summarise_metric(
            _metric("rhr", "bpm", [55, 55, 56, 55, 56], usual=55, lower_is_better=True), 5)
        assert out["vs_usual"] == "same"
        assert "do not call it a move" in out["vs_usual_note"]

    def test_a_sub_two_percent_gap_is_noise(self):
        out = summarise_metric(_metric("activity", "steps", [7400] * 10, usual=7352), 10)
        assert out["vs_usual"] == "same"

    def test_a_real_gap_survives(self):
        out = summarise_metric(_metric("activity", "steps", [11000] * 10, usual=7352), 10)
        assert out["vs_usual"] == "above"


class TestUnitsAreMemberReadable:
    def test_sleep_minutes_become_hours(self):
        assert summarise_metric(_metric("sleep", "min", [445] * 5), 5)["average_text"] == "7h 25m"

    def test_water_over_a_litre(self):
        assert summarise_metric(_metric("water", "ml", [1800] * 5), 5)["average_text"] == "1.8 L"

    def test_water_under_a_litre_stays_ml(self):
        assert summarise_metric(_metric("water", "ml", [600] * 5), 5)["average_text"] == "600 ml"


class TestDirection:
    def test_rising(self):
        out = summarise_metric(_metric("sleep", "min", [360, 370, 380, 460, 470, 480]), 6)
        assert out["direction"] == "up"

    def test_falling(self):
        out = summarise_metric(_metric("sleep", "min", [480, 470, 460, 380, 370, 360]), 6)
        assert out["direction"] == "down"

    def test_too_few_points_has_no_direction(self):
        assert summarise_metric(_metric("sleep", "min", [400, 450]), 2)["direction"] is None


class TestCorrelationRefuses:
    """The part that matters. With water and food at 9 days in 30, most pairs
    cannot clear the gate, and an r from 7 points swings on one bad night."""

    def _payload(self, a_vals, b_vals):
        return {"metrics": [_metric("sleep", "min", a_vals),
                            _metric("water", "ml", b_vals)], "history": []}

    def test_too_few_paired_days_is_refused(self):
        out = correlate(self._payload([400] * 30, [1500] * 9 + [None] * 21),
                        "sleep", "water", 30)
        assert out["enough_data"] is False
        assert out["pairs"] == 9 and out["needed"] == MIN_PAIRS

    def test_the_refusal_forbids_describing_a_pattern(self):
        note = correlate(self._payload([400] * 30, [1500] * 9 + [None] * 21),
                         "sleep", "water", 30)["note"]
        assert "too few to say anything" in note
        assert "Do NOT" in note and "pattern" in note

    def test_a_flat_series_has_nothing_to_compare(self):
        """Constant values give a zero denominator. "Did not vary" is a different
        statement from "no relationship"."""
        out = correlate(self._payload([400] * 20, [1500] * 20), "sleep", "water", 30)
        assert out["enough_data"] is False
        assert "did not vary" in out["note"]

    def test_hrv_with_no_readings_refuses_at_zero_pairs(self):
        p = {"metrics": [_metric("sleep", "min", [400] * 30),
                         _metric("hrv", "ms", [None] * 30)], "history": []}
        out = correlate(p, "sleep", "hrv", 30)
        assert out["enough_data"] is False and out["pairs"] == 0

    def test_the_same_metric_twice_is_refused(self):
        assert "error" in correlate(self._payload([400] * 30, [1500] * 30),
                                    "sleep", "sleep", 30)

    def test_an_unknown_metric_is_refused(self):
        assert "error" in correlate(self._payload([400] * 30, [1500] * 30),
                                    "sleep", "vibes", 30)


class TestCorrelationWhenItAnswers:
    def _paired(self, xs, ys):
        return {"metrics": [_metric("sleep", "min", xs), _metric("water", "ml", ys)],
                "history": []}

    def test_a_perfect_positive_is_reported_with_its_n(self):
        xs = list(range(400, 400 + 20 * 5, 5))
        out = correlate(self._paired(xs, [x * 3 for x in xs]), "sleep", "water", 30)
        assert out["enough_data"] is True
        assert out["r"] == 1.0 and out["pairs"] == 20
        assert out["reads_as"] == "they move together"

    def test_a_perfect_negative_reads_as_opposite(self):
        xs = list(range(400, 400 + 20 * 5, 5))
        out = correlate(self._paired(xs, [5000 - x for x in xs]), "sleep", "water", 30)
        assert out["r"] == -1.0
        assert out["reads_as"] == "they move opposite"

    def test_a_weak_r_is_named_as_nothing_worth_mentioning(self):
        """r = 0.2 is not a finding and must not be dressed as a faint one."""
        xs = [400 + (i % 7) * 20 for i in range(20)]
        ys = [1500 - (i % 5) * 90 for i in range(20)]
        out = correlate(self._paired(xs, ys), "sleep", "water", 30)
        assert out["enough_data"] is True
        if abs(out["r"]) < trends.R_WORTH_MENTIONING:
            assert out["reads_as"] == "no relationship worth mentioning"

    def test_every_answer_carries_the_describe_only_warning(self):
        xs = list(range(400, 400 + 20 * 5, 5))
        note = correlate(self._paired(xs, [x * 3 for x in xs]),
                         "sleep", "water", 30)["note"]
        assert "DESCRIBE ONLY" in note
        # Each causal verb is named so the model sees it listed as forbidden.
        for banned in ("improves", "drives", "boosts", "helps", "affects"):
            assert banned in note
        assert "not evidence that one causes the other" in note


class TestThePromptEnforcesIt:
    """The statistics are gated in Python; the LANGUAGE is gated in the prompt.
    Both halves are load-bearing — a correct r described as a cause is still a
    health claim."""

    def test_the_model_is_told_the_rules(self):
        from app.services.assistant import SYSTEM

        assert "get_trends" in SYSTEM and "compare_metrics" in SYSTEM
        assert "ALWAYS SAY HOW MANY DAYS HAVE DATA" in SYSTEM
        assert "NO DATA IS NOT A LOW NUMBER" in SYSTEM
        assert "CORRELATION IS A DESCRIPTION, NEVER A CAUSE" in SYSTEM

    def test_neither_tool_can_write(self):
        from app.services.assistant_tools import _WRITE_TOOLS

        assert "get_trends" not in _WRITE_TOOLS
        assert "compare_metrics" not in _WRITE_TOOLS
