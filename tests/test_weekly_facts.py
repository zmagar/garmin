"""The week's facts: row -> phrases, and the delta rules that make them.

No database here: ``WeeklyFacts.from_row`` takes the row ``FACTS_SQL`` returns, so
the formatting rules can be pinned one by one. The real query runs in
``tests/test_weekly_live.py``.
"""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from collector.weekly import facts as facts_module
from collector.weekly.facts import WeeklyFacts, fmt_delta, week_bounds


def row(**overrides):
    """One facts row, as ``FACTS_SQL`` returns it, with everything present."""
    base = {
        "week_start": date(2026, 11, 16),
        "week_end": date(2026, 11, 22),
        "runs": 5,
        "distance_km": 32.4,
        "outdoor_km": 30.4,
        "treadmill_km": 2.0,
        "previous_4w_avg_km": Decimal("28.3"),
        "longest_activity_id": 25014881498,
        "longest_km": 12.0,
        "longest_pace_s_per_km": 365.0,
        "chronic_load": Decimal("41"),
        "acwr": Decimal("1.42"),
        "load_light": "green",
        "sleep_nights": 7,
        "avg_hours": 7.2888888,
        "avg_ratio": Decimal("0.96"),
        "bed_sd_min": Decimal("42.4"),
        "week_mean_ms": 41,
        "previous_week_ms": 39,
        "low_ms": Decimal("33.2"),
        "high_ms": Decimal("48.4"),
        "band": "green",
        "fitness_est": Decimal("52.4"),
        "fitness_4w_ago": Decimal("51.2"),
    }
    base.update(overrides)
    return base


THRESHOLDS = {"acwr_min_chronic": Decimal("15"),
              "acwr_yellow": Decimal("1.3"),
              "acwr_red": Decimal("1.5")}


def facts(**overrides) -> WeeklyFacts:
    merged = dict(THRESHOLDS)
    merged.update(overrides.pop("thresholds", {}))
    return WeeklyFacts.from_row(row(**overrides), **merged)


class WeekBoundsTests(unittest.TestCase):
    """Which week a day belongs to: Monday to Sunday, ISO."""

    def test_sunday_is_the_week_that_started_six_days_earlier(self):
        self.assertEqual(
            week_bounds(date(2026, 11, 22)), (date(2026, 11, 16), date(2026, 11, 22))
        )

    def test_monday_is_itself(self):
        self.assertEqual(
            week_bounds(date(2026, 11, 23)), (date(2026, 11, 23), date(2026, 11, 29))
        )

    def test_a_week_across_a_month_and_year_boundary(self):
        self.assertEqual(
            week_bounds(date(2027, 1, 1)), (date(2026, 12, 28), date(2027, 1, 3))
        )


class DeltaTests(unittest.TestCase):
    """``fmt_delta``: how the message says "up", "down" or "level"."""

    def test_up_and_down(self):
        self.assertEqual(fmt_delta(41, 39, places=0), "up 2")
        self.assertEqual(fmt_delta(39, 41, places=0), "down 2")

    def test_level_after_rounding(self):
        self.assertEqual(fmt_delta(Decimal("52.44"), Decimal("52.40"), places=1), "level")

    def test_one_decimal_for_an_estimate(self):
        self.assertEqual(fmt_delta(Decimal("52.4"), Decimal("51.2"), places=1), "up 1.2")

    def test_missing_either_side_is_no_sentence(self):
        self.assertIsNone(fmt_delta(None, 39, places=0))
        self.assertIsNone(fmt_delta(41, None, places=0))


class WeeklyFactsTests(unittest.TestCase):
    """The whole row -> the whole sentence, under every shape of the data."""

    def test_the_worked_example_of_the_plan(self):
        week = facts()
        self.assertEqual(week.iso_week, 47)
        self.assertEqual(week.runs, 5)
        self.assertEqual(week.distance_km, "32.4")
        self.assertEqual(week.vs_average, "+4.1 on your 4-week average")
        self.assertEqual(week.split, "30.4 km outdoor, 2.0 km treadmill")
        self.assertEqual(week.longest_km, "12.0")
        self.assertEqual(week.longest_pace, "6:05")
        self.assertEqual(week.load_state, "rated")
        self.assertEqual(week.acwr, "1.42")
        self.assertEqual(week.acwr_yellow, "1.3")
        self.assertEqual(week.acwr_red, "1.5")
        self.assertTrue(week.acwr_above_yellow)
        self.assertFalse(week.acwr_above_red)
        self.assertEqual(week.sleep_hours, "7.3 h")
        self.assertEqual(week.sleep_pct, "96%")
        self.assertEqual(week.bed_sd, "42 min")
        self.assertEqual(week.hrv_ms, "41")
        self.assertEqual(week.hrv_delta, "up 2")
        self.assertEqual(week.hrv_range, "33–48")
        self.assertEqual(week.hrv_band, "green")
        self.assertEqual(week.fitness_est, "52.4")
        self.assertEqual(week.fitness_delta, "up 1.2")

    def test_a_smaller_week_reads_as_a_minus(self):
        week = facts(distance_km=28.3 - 0.8, previous_4w_avg_km=Decimal("28.3"))
        self.assertEqual(week.vs_average, "−0.8 on your 4-week average")

    def test_a_week_at_the_average_says_so(self):
        week = facts(distance_km=28.3, previous_4w_avg_km=Decimal("28.3"))
        self.assertEqual(week.vs_average, "level with your 4-week average")

    def test_the_first_week_on_record_has_no_average(self):
        week = facts(previous_4w_avg_km=None)
        self.assertEqual(week.vs_average, "first week on record")

    def test_no_runs_drops_the_split(self):
        week = facts(runs=0, distance_km=0, outdoor_km=0, treadmill_km=0,
                     longest_km=None, longest_pace_s_per_km=None)
        self.assertEqual(week.runs, 0)
        self.assertIsNone(week.split)
        self.assertIsNone(week.longest_km)

    def test_the_load_guard_marks_a_small_base_as_not_rated(self):
        # The Phase 4.1 guard: the readiness view says unknown, so the week does too.
        week = facts(load_light="unknown")
        self.assertEqual(week.load_state, "guarded")

    def test_a_chronic_load_under_the_floor_is_guarded_even_when_the_view_rated_it(self):
        week = facts(chronic_load=Decimal("9"))
        self.assertEqual(week.load_state, "guarded")

    def test_no_load_row_at_all_is_missing(self):
        week = facts(acwr=None, chronic_load=None)
        self.assertEqual(week.load_state, "missing")
        self.assertEqual(week.acwr, "?")

    def test_a_red_week_flags_both_lines(self):
        week = facts(acwr=Decimal("1.62"))
        self.assertTrue(week.acwr_above_red)
        self.assertTrue(week.acwr_above_yellow)

    def test_no_sleep_nights(self):
        week = facts(sleep_nights=0, avg_hours=None, avg_ratio=None, bed_sd_min=None)
        self.assertIsNone(week.sleep_hours)
        self.assertIsNone(week.sleep_pct)
        self.assertIsNone(week.bed_sd)

    def test_sleep_without_a_baseline_has_no_percentage(self):
        week = facts(avg_ratio=None)
        self.assertEqual(week.sleep_hours, "7.3 h")
        self.assertIsNone(week.sleep_pct)

    def test_whole_hours_lose_the_decimal(self):
        week = facts(avg_hours=7.0)
        self.assertEqual(week.sleep_hours, "7 h")

    def test_no_hrv(self):
        week = facts(week_mean_ms=None, previous_week_ms=None, low_ms=None,
                     high_ms=None, band=None)
        self.assertIsNone(week.hrv_ms)
        self.assertIsNone(week.hrv_range)

    def test_hrv_without_last_week_has_no_delta(self):
        week = facts(previous_week_ms=None)
        self.assertIsNone(week.hrv_delta)
        self.assertEqual(week.hrv_range, "33–48")

    def test_no_fitness_estimate(self):
        week = facts(fitness_est=None, fitness_4w_ago=None)
        self.assertIsNone(week.fitness_est)
        self.assertIsNone(week.fitness_delta)

    def test_fitness_without_the_old_week_has_no_delta(self):
        week = facts(fitness_4w_ago=None)
        self.assertEqual(week.fitness_est, "52.4")
        self.assertIsNone(week.fitness_delta)

    def test_as_dict_is_flat_and_json_safe(self):
        payload = facts().as_dict()
        self.assertEqual(payload["week_start"], "2026-11-16")
        self.assertEqual(payload["iso_week"], 47)
        self.assertEqual(payload["load_state"], "rated")
        self.assertNotIn("acwr_red", payload)   # the thresholds stay out of the dump

    def test_nothing_is_none_in_the_required_fields(self):
        # A row with every optional column null must still produce usable facts.
        week = facts(
            runs=0, distance_km=0, outdoor_km=0, treadmill_km=0,
            previous_4w_avg_km=None, longest_km=None, longest_pace_s_per_km=None,
            chronic_load=None, acwr=None, load_light=None, sleep_nights=0,
            avg_hours=None, avg_ratio=None, bed_sd_min=None, week_mean_ms=None,
            previous_week_ms=None, low_ms=None, high_ms=None, band=None,
            fitness_est=None, fitness_4w_ago=None,
        )
        for name, value in week.as_dict().items():
            if name in ("week_start", "week_end", "vs_average", "split", "longest_km",
                        "longest_pace", "sleep_hours", "sleep_pct", "bed_sd",
                        "hrv_ms", "hrv_delta", "hrv_range", "hrv_band",
                        "fitness_est", "fitness_delta"):
                continue
            self.assertIsNotNone(value, name)
        self.assertEqual(week.distance_km, "0.0")
        self.assertEqual(week.load_state, "missing")


class FmtTests(unittest.TestCase):
    """The small formatters, including the two that bit Phase 4."""

    def test_one_place_keeps_the_decimal(self):
        self.assertEqual(facts_module._one_place(Decimal("32.40")), "32.4")
        self.assertEqual(facts_module._one_place(Decimal("12.00")), "12.0")
        self.assertEqual(facts_module._one_place(Decimal("12.34")), "12.3")

    def test_range_is_whole_numbers_with_an_en_dash(self):
        self.assertEqual(facts_module._range(33.2, 48.4), "33–48")
        self.assertIsNone(facts_module._range(None, 48))

    def test_pace_rounds_before_the_split(self):
        # 359.6 s is 6:00, never 5:60 -- the Phase 6 bug, kept fixed here.
        self.assertEqual(facts_module.fmt_pace(359.6), "6:00")
        self.assertEqual(facts_module.fmt_pace(365), "6:05")
