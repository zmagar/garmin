"""The weekly template: five lines, every combination of present and missing.

The template is the source of truth -- the model may only reword it -- so this
module walks the matrix: runs present or not, load rated / guarded / missing, sleep
present or not, HRV present or not, the fitness estimate present or not. Every
produced line must fit, carry no ``None``, and be buildable from the facts alone.
"""

from __future__ import annotations

import itertools
import unittest
from datetime import date
from decimal import Decimal

from collector.weekly import message as message_module
from collector.weekly.facts import WeeklyFacts
from collector.weekly.message import FITNESS_MISSING, MAX_LINES, TITLE_LIMIT, render

from .test_weekly_facts import facts


class TitleTests(unittest.TestCase):
    def test_a_normal_week(self):
        self.assertEqual(render(facts()).title, "Week 47 · 32.4 km")

    def test_a_week_with_no_runs(self):
        title = render(facts(runs=0, distance_km=0, outdoor_km=0, treadmill_km=0)).title
        self.assertEqual(title, "Week 47 · no runs")

    def test_the_title_fits_a_lock_screen(self):
        week = facts(distance_km=Decimal("999999.9"))
        self.assertLessEqual(len(render(week).title), TITLE_LIMIT)


class LineTests(unittest.TestCase):
    """One line at a time, so a failure names the line."""

    def setUp(self) -> None:
        self.message = render(facts())

    def test_the_worked_example_of_the_plan(self):
        self.assertEqual(
            self.message.lines,
            (
                "5 runs, 32.4 km (+4.1 on your 4-week average).",
                "30.4 km outdoor, 2.0 km treadmill; longest 12.0 km at 6:05/km.",
                "Load 1.42 at week end — above your 1.3 line.",
                "Sleep 7.3 h a night (96% of usual), bedtime SD 42 min.",
                "HRV 41 ms (inside 33–48); fitness est. 52.4 (up 1.2 in four weeks).",
            ),
        )

    def test_every_line_fits_and_nothing_is_none(self):
        message = render(facts())
        self.assertLessEqual(len(message.lines), MAX_LINES)
        for line in message.lines:
            self.assertLessEqual(len(line), message_module.LINE_LIMIT, line)
            self.assertNotIn("None", line, line)

    def test_the_verdict_word_is_week(self):
        self.assertEqual(message_module.VERDICT_WORD, "Week")
        self.assertTrue(render(facts()).title.startswith("Week "))

    def test_the_body_never_says_a_readiness_verdict(self):
        body = render(facts()).body.lower()
        for word in ("ready", "caution", "rest", "unknown"):
            self.assertNotIn(word, body)


class RunsLineTests(unittest.TestCase):
    def test_a_week_with_no_runs_says_so(self):
        message = render(facts(runs=0, distance_km=0, outdoor_km=0, treadmill_km=0))
        self.assertEqual(message.lines[0], "No runs this week.")
        # and the split line disappears rather than saying "0 km outdoor"
        self.assertFalse(any("outdoor" in line for line in message.lines), message.lines)

    def test_a_week_on_the_average(self):
        week = facts(distance_km=28.3, previous_4w_avg_km=Decimal("28.3"))
        self.assertEqual(
            render(week).lines[0], "5 runs, 28.3 km (level with your 4-week average)."
        )

    def test_the_first_week_on_record(self):
        week = facts(previous_4w_avg_km=None)
        self.assertEqual(
            render(week).lines[0], "5 runs, 32.4 km (first week on record)."
        )

    def test_all_treadmill(self):
        week = facts(distance_km=5.0, outdoor_km=0, treadmill_km=5.0, longest_km=5.0)
        line = render(week).lines[1]
        self.assertIn("5.0 km treadmill", line)
        self.assertNotIn("outdoor", line)          # no "0.0 km outdoor" half

    def test_one_run_is_singular(self):
        # the .227 dry run on 2026-11-27 printed "1 runs"
        week = facts(runs=1, distance_km=5.5, outdoor_km=5.5, treadmill_km=0, longest_km=5.5)
        self.assertTrue(render(week).lines[0].startswith("1 run, 5.5 km"))
        self.assertNotIn("treadmill", render(week).lines[1])

    def test_no_longest_run_drops_the_clause(self):
        week = facts(longest_km=None, longest_pace_s_per_km=None)
        self.assertEqual(render(week).lines[1], "30.4 km outdoor, 2.0 km treadmill.")


class LoadLineTests(unittest.TestCase):
    def test_under_the_yellow_line(self):
        week = facts(acwr=Decimal("1.05"))
        self.assertEqual(
            render(week).lines[2], "Load 1.05 at week end — comfortably under 1.3."
        )

    def test_above_yellow(self):
        self.assertEqual(
            render(facts(acwr=Decimal("1.42"))).lines[2],
            "Load 1.42 at week end — above your 1.3 line.",
        )

    def test_above_red(self):
        self.assertEqual(
            render(facts(acwr=Decimal("1.62"))).lines[2],
            "Load 1.62 at week end — above your 1.5 red line.",
        )

    def test_guarded(self):
        self.assertEqual(
            render(facts(load_light="unknown")).lines[2],
            "Load not rated: too little recent training.",
        )

    def test_missing(self):
        self.assertEqual(
            render(facts(acwr=None, chronic_load=None)).lines[2],
            "Load not rated: no data yet.",
        )


class SleepLineTests(unittest.TestCase):
    def test_with_everything(self):
        self.assertEqual(
            render(facts()).lines[3],
            "Sleep 7.3 h a night (96% of usual), bedtime SD 42 min.",
        )

    def test_without_the_bedtime_spread(self):
        self.assertEqual(
            render(facts(bed_sd_min=None)).lines[3],
            "Sleep 7.3 h a night (96% of usual).",
        )

    def test_without_a_baseline(self):
        self.assertEqual(
            render(facts(avg_ratio=None)).lines[3],
            "Sleep 7.3 h a night, no baseline yet.",
        )

    def test_no_sleep_at_all(self):
        self.assertEqual(
            render(facts(sleep_nights=0, avg_hours=None, avg_ratio=None)).lines[3],
            "No sleep recorded this week.",
        )


class HrvFitnessLineTests(unittest.TestCase):
    def test_the_fitting_form_is_chosen_and_the_longer_ones_are_not(self):
        line = render(facts()).lines[4]
        self.assertEqual(
            line, "HRV 41 ms (inside 33–48); fitness est. 52.4 (up 1.2 in four weeks)."
        )
        # Both longer forms carry the "up 2", and both are over the limit: 86 and 73
        # characters. The one that fits drops the smallest fact, not a number.
        self.assertGreater(
            len("HRV 41 ms (up 2 on last week, inside 33–48); "
                "fitness est. 52.4 (up 1.2 in four weeks)."),
            message_module.LINE_LIMIT,
        )
        self.assertGreater(
            len("HRV 41 ms (up 2, inside 33–48); "
                "fitness est. 52.4 (up 1.2 in four weeks)."),
            message_module.LINE_LIMIT,
        )

    def test_the_band_word_follows_the_view(self):
        for band, word in (("green", "inside"), ("yellow", "below"), ("red", "well below")):
            line = render(facts(band=band)).lines[4]
            self.assertIn(f"{word} 33–48", line, band)

    def test_no_band_claims_no_verdict(self):
        line = render(facts(band=None)).lines[4]
        self.assertIn("against 33–48", line)
        for word in ("inside", "below"):
            self.assertNotIn(word, line.split(";")[0])

    def test_fewer_than_three_runs_says_so_instead_of_a_number(self):
        line = render(facts(fitness_est=None, fitness_4w_ago=None)).lines[4]
        self.assertIn(FITNESS_MISSING, line)
        self.assertNotIn("fitness est. 5", line)

    def test_no_hrv_but_a_fitness_estimate(self):
        week = facts(week_mean_ms=None, previous_week_ms=None, low_ms=None,
                     high_ms=None, band=None)
        self.assertEqual(
            render(week).lines[4],
            "No HRV; fitness est. 52.4 (up 1.2 in four weeks).",
        )

    def test_neither(self):
        week = facts(week_mean_ms=None, previous_week_ms=None, low_ms=None,
                     high_ms=None, band=None, fitness_est=None, fitness_4w_ago=None)
        self.assertEqual(render(week).lines[4], "No HRV; fitness est.: too few runs.")

    def test_a_long_hrv_line_drops_the_deltas_rather_than_a_number(self):
        week = facts(
            week_mean_ms=Decimal("123.4"), previous_week_ms=Decimal("99.9"),
            low_ms=Decimal("100.2"), high_ms=Decimal("150.8"),
            fitness_est=Decimal("88.8"), fitness_4w_ago=Decimal("70.1"),
        )
        line = render(week).lines[4]
        self.assertLessEqual(len(line), message_module.LINE_LIMIT, line)
        self.assertIn("88.8", line)          # the estimate itself survives
        self.assertIn("123", line)


class MatrixTests(unittest.TestCase):
    """Every combination produces a sendable message."""

    def test_all_combinations(self):
        runs = [{"runs": 3, "distance_km": 20.0}, {"runs": 0, "distance_km": 0}]
        load = [
            {"acwr": Decimal("1.42"), "load_light": "green"},
            {"load_light": "unknown"},
            {"acwr": None, "chronic_load": None},
        ]
        sleep = [{"sleep_nights": 7, "avg_hours": 7.2}, {"sleep_nights": 0, "avg_hours": None}]
        hrv = [{"week_mean_ms": 41}, {"week_mean_ms": None}]
        fitness = [{"fitness_est": Decimal("52.4")}, {"fitness_est": None}]
        checked = 0
        for run, ld, sl, hr, ft in itertools.product(runs, load, sleep, hrv, fitness):
            week = facts(**{**run, **ld, **sl, **hr, **ft})
            message = render(week)
            checked += 1
            self.assertLessEqual(len(message.title), TITLE_LIMIT)
            self.assertGreaterEqual(len(message.lines), 3, message.lines)
            self.assertLessEqual(len(message.lines), MAX_LINES, message.lines)
            for line in message.lines:
                self.assertTrue(line, message.lines)
                self.assertLessEqual(len(line), message_module.LINE_LIMIT, (line, week))
                self.assertNotIn("None", line, line)
                self.assertNotIn("nan", line, line)
        self.assertEqual(checked, 48)


class FrozenTests(unittest.TestCase):
    """The dataclass is frozen: built, fields read back, never mutated."""

    def test_a_weekly_facts_instance_refuses_assignment(self):
        week = facts()
        with self.assertRaises(Exception):
            week.runs = 9  # type: ignore[misc]
        self.assertEqual(week.runs, 5)

    def test_a_message_instance_refuses_assignment(self):
        message = render(facts())
        with self.assertRaises(Exception):
            message.title = "Week 48"  # type: ignore[misc]
        self.assertEqual(message.title, "Week 47 · 32.4 km")

    def test_week_bounds_is_a_plain_tuple_of_dates(self):
        week = facts()
        self.assertIsInstance(week.week_start, date)
        self.assertEqual(week.week_end - week.week_start, __import__("datetime").timedelta(days=6))


class WeeklyHrvAboveTests(unittest.TestCase):
    def test_a_week_mean_above_the_range_says_above(self):
        week = facts(week_mean_ms=40, previous_week_ms=36, low_ms=Decimal("28.2"),
                     high_ms=Decimal("37.1"), band="green")
        line = render(week).lines[-1]
        self.assertIn("above 28–37", line)
        self.assertNotIn("inside", line)
