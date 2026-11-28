"""The fitness estimate on a real database: the formula, the filters, the oracle.

``tests/test_fitness_views.py`` holds three kinds of test:

* one window, hand-computed: the ACSM running equation, %HRR and Swain's identity,
  with the numbers written out in the assertion;
* every filter of the plan's §4, just inside and just outside;
* the oracle: a generated history recomputed in Python from the raw samples and
  compared row by row with the materialized view -- including a deliberately
  broken formula that must fail, so the oracle cannot agree with itself.

Opt-in twice over (``GARMIN_TEST_PG=1`` and psycopg), like every live module.
"""

from __future__ import annotations

import random
import unittest
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from collector import db
from tests.livedb import LiveDatabaseCase, live_test

PACIFIC = ZoneInfo("America/Los_Angeles")
WINDOW_S = 60
STEP_S = 5


def to_utc(local: datetime) -> datetime:
    return local.astimezone(timezone.utc)


def at(day: date, hour: int = 7) -> datetime:
    return datetime.combine(day, time(hour, 0), tzinfo=PACIFIC)


def ramp(start: float, step: float, count: int = 13) -> list[float]:
    return [start + step * index for index in range(count)]


def ls_slope(xs: list[float], ys: list[float]) -> float:
    """Ordinary least-squares slope of ys on xs, written out (what regr_slope does)."""
    n = len(xs)
    mean_x, mean_y = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    sxx = sum((x - mean_x) ** 2 for x in xs)
    return sxy / sxx


def expected_estimate(*, speed_mps: float, grade: float, hr: float, hr_rest: float,
                      hr_max: float) -> float:
    """The three published pieces, applied in the open."""
    speed_m_min = speed_mps * 60
    vo2 = 0.2 * speed_m_min + 0.9 * speed_m_min * grade + 3.5
    hrr = (hr - hr_rest) / (hr_max - hr_rest)
    return round((vo2 - 3.5) / hrr + 3.5, 1)


@live_test
class FitnessCase(LiveDatabaseCase):
    """A run made of windows, and the helpers that build one."""

    def add_wellness(self, day: date, resting_hr: int) -> None:
        self.conn.execute(
            "insert into wellness_daily (date, resting_hr_bpm, source_file) "
            "values (%s, %s, 'test') on conflict (date) do nothing",   # runs on adjacent days share nights
            (day, resting_hr),
        )
        self.conn.commit()

    def add_resting_week(self, run_day: date, values=(48, 52, 50, 51, 49, 50, 47)):
        # the 7 days BEFORE the run (offsets 1..7); start=7 put them outside the window
        for offset, value in enumerate(values, start=1):
            self.add_wellness(run_day - timedelta(days=offset), value)

    def add_run(self, activity_id: int, day: date, *, indoor: bool = False,
                max_hr: int | None = 150, type_key: str | None = None) -> None:
        moment = at(day)
        self.conn.execute(
            "insert into runs (activity_id, type_key, indoor, start_time, "
            "start_time_local, duration_s, moving_duration_s, distance_m, max_hr_bpm, "
            "source_file) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'test')",
            (
                activity_id,
                type_key or ("treadmill_running" if indoor else "running"),
                indoor,
                to_utc(moment),
                moment.replace(tzinfo=None),
                3600,
                3600,
                10000.0,
                max_hr,
            ),
        )
        self.conn.commit()

    def add_window(self, activity_id: int, *, start_s: int = 300, speed: float = 3.0,
                   hr: float = 150.0, altitude_step: float = 0.25,
                   samples: int = 12, step_s: int = STEP_S,   # 0..55 s: 13 spilled into the next window
                   hr_spread: float = 0.0) -> None:
        """One 60-second window: ``samples`` points, altitude on a linear ramp."""
        rows = []
        distance = 0.0
        altitude = 100.0
        for index in range(samples):
            t_s = start_s + index * step_s
            this_hr = hr + (hr_spread if index % 2 else 0.0)
            # run_samples.hr_bpm is smallint: COPY rejects "150.0"
            rows.append((activity_id, t_s, round(this_hr), speed, distance, altitude, "test"))
            distance += speed * step_s
            altitude += altitude_step
        with self.conn.cursor() as cur:
            with cur.copy(
                "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, distance_m, "
                "altitude_m, source_file) from stdin"
            ) as copy:
                for row in rows:
                    copy.write_row(row)
        self.conn.commit()

    def add_hr_history(self, count: int = 20, *, spike: int | None = 191,
                       top: int = 190, day: date | None = None) -> None:
        """Runs whose only purpose is to give the history a max heart rate."""
        base = day or date(2026, 1, 1)
        for index in range(count):
            self.add_run(900000 + index, base + timedelta(days=index), max_hr=top)
        if spike is not None:
            self.add_run(999999, base + timedelta(days=count + 1), max_hr=spike)

    def refresh(self) -> None:
        db.refresh_views(self.scratch_settings, force=True)

    def estimate(self, activity_id: int) -> dict:
        rows = self.rows(
            "select * from fitness_estimate where activity_id = %s", (activity_id,)
        )
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def windows(self, activity_id: int) -> int:
        """How many 60-second windows survived every filter."""
        value = self.scalar(
            "select valid_windows from fitness_estimate where activity_id = %s",
            (activity_id,),
        )
        return int(value or 0)


class FormulaTests(FitnessCase):
    """The arithmetic, on windows that are computed here by hand."""

    RUN_DAY = date(2026, 11, 24)

    def setUp(self) -> None:
        super().setUp()
        self.set_config(fitness_min_windows=1)    # one window per run here; 4-vs-5 sets 5
        self.add_resting_week(self.RUN_DAY)      # median 50
        self.add_hr_history()

    def test_an_uphill_window(self):
        self.add_run(1, self.RUN_DAY, max_hr=150)
        self.add_window(1, altitude_step=0.25)         # +0.25 m per sample
        self.refresh()
        row = self.estimate(1)

        # Samples every 5 s at 3.0 m/s are 15 m apart and climb 0.25 m each, so the
        # least-squares grade is exactly 0.25 / 15 = +0.0166667 (a straight ramp
        # must read as its true slope -- the plan's §5 number, restored).
        # speed 3.0 m/s -> 180 m/min; HR 150, rest 50, max 190 -> %HRR 0.7142857
        #   VO2   = 0.2*180 + 0.9*180*0.0166667 + 3.5 = 42.2
        #   est   = (42.2 - 3.5) / 0.7142857 + 3.5 = 57.68 -> 57.7
        self.assertEqual(self.windows(1), 1)
        self.assertAlmostEqual(row["vo2max_est"], 57.7, places=1)
        self.assertAlmostEqual(row["grade_avg"], 0.017, places=3)
        self.assertGreater(row["grade_avg"], 0)       # uphill is positive
        self.assertEqual(row["hr_max_bpm"], 190)
        self.assertEqual(row["hr_rest_bpm"], 50)
        self.assertEqual(row["skipped_reason"], None)

    def test_a_downhill_window_is_negative(self):
        self.add_run(2, self.RUN_DAY, max_hr=150)
        self.add_window(2, altitude_step=-0.25)        # -0.0166667 grade
        self.refresh()
        row = self.estimate(2)
        #   VO2 = 36 - 2.7 + 3.5 = 36.8 -> est = (36.8 - 3.5)/0.7142857 + 3.5 = 50.12
        self.assertAlmostEqual(row["grade_avg"], -0.017, places=3)
        self.assertLess(row["grade_avg"], 0)
        self.assertAlmostEqual(row["vo2max_est"], 50.1, places=1)

    def test_a_straight_ramp_reads_its_true_grade(self):
        distances = [15.0 * i for i in range(12)]
        self.assertAlmostEqual(ls_slope(distances, ramp(100.0, 0.25, 12)), 0.25 / 15, places=12)
        self.assertAlmostEqual(ls_slope(distances, ramp(100.0, -0.25, 12)), -0.25 / 15, places=12)

    def test_one_gps_altitude_step_does_not_make_a_cliff(self):
        distances = [15.0 * i for i in range(12)]
        flat_with_a_jump = [100.0] * 11 + [103.0]      # last sample jumps 3 m
        first_minus_last = (flat_with_a_jump[-1] - flat_with_a_jump[0]) / distances[-1]
        self.assertAlmostEqual(first_minus_last, 0.0182, places=4)   # a 1.8 % "hill"
        self.assertLess(abs(ls_slope(distances, flat_with_a_jump)), 0.008)

    def test_the_estimate_matches_the_formula_written_out(self):
        self.add_run(3, self.RUN_DAY, max_hr=150)
        self.add_window(3, altitude_step=0.10)
        self.refresh()
        row = self.estimate(3)
        grade = 0.10 / 15.0          # 0.10 m per 15 m sample spacing, exact
        expected = expected_estimate(
            speed_mps=3.0, grade=grade, hr=150, hr_rest=50, hr_max=190
        )
        self.assertAlmostEqual(row["vo2max_est"], expected, places=1)


class FilterTests(FitnessCase):
    """Every filter of the plan's §4, just inside and just outside."""

    RUN_DAY = date(2026, 11, 24)

    def setUp(self) -> None:
        super().setUp()
        self.set_config(fitness_min_windows=1)    # one window per run here; 4-vs-5 sets 5
        self.add_resting_week(self.RUN_DAY)
        self.add_hr_history()

    def fresh(self) -> None:
        """Truncate and put the fixtures back, on the connection we already have."""
        self.reset()
        self.add_resting_week(self.RUN_DAY)
        self.add_hr_history()

    def window(self, *, indoor: bool = False, **kwargs) -> dict:
        self.add_run(10, self.RUN_DAY, indoor=indoor, max_hr=150)
        self.add_window(10, **kwargs)
        self.refresh()
        return self.estimate(10)

    def test_the_warm_up_is_skipped(self):
        inside = self.window(start_s=300)
        self.assertEqual(inside["valid_windows"], 1)
        self.fresh()
        outside = self.window(start_s=0)
        self.assertIsNone(outside["vo2max_est"])
        self.assertEqual(outside["skipped_reason"], "no steady window")

    def test_ten_samples_are_enough_and_nine_are_not(self):
        self.assertEqual(self.window(samples=11)["valid_windows"], 1)   # span 50 s
        self.fresh()
        self.assertIsNone(self.window(samples=10, step_s=5)["vo2max_est"])  # span 45 s

    def test_the_speed_floor_is_two_point_two(self):
        self.assertEqual(self.window(speed=2.25)["valid_windows"], 1)
        self.fresh()
        self.assertIsNone(self.window(speed=2.15)["vo2max_est"])

    def test_the_speed_ceiling(self):
        self.assertEqual(self.window(speed=5.9)["valid_windows"], 1)
        self.fresh()
        self.assertIsNone(self.window(speed=6.1)["vo2max_est"])

    def test_the_grade_floor(self):
        # fitness_grade_min = -0.02: -0.0167 is in, a steeper drop is out.
        self.assertEqual(self.window(altitude_step=-0.25)["valid_windows"], 1)   # -0.25/15
        self.fresh()
        steep = self.window(altitude_step=-0.40)      # -0.40/15 = -0.0267
        self.assertIsNone(steep["vo2max_est"])

    def test_the_grade_ceiling(self):
        self.assertEqual(self.window(altitude_step=2.2)["valid_windows"], 1)  # 2.2/15 = 0.1467
        self.fresh()
        self.assertIsNone(self.window(altitude_step=2.4)["vo2max_est"])       # 2.4/15 = 0.16

    def test_an_unsteady_heart_rate_is_rejected(self):
        self.assertEqual(self.window(hr_spread=6.0)["valid_windows"], 1)   # range 6
        self.fresh()
        self.assertIsNone(self.window(hr_spread=10.0)["vo2max_est"])       # range 10

    def test_a_heart_rate_below_the_band_is_rejected(self):
        # 0.55 * 140 + 50 = 127 bpm is the floor; 120 is under it.
        self.assertEqual(self.window(hr=130)["valid_windows"], 1)
        self.fresh()
        self.assertIsNone(self.window(hr=120)["vo2max_est"])

    def test_a_heart_rate_above_the_band_is_rejected(self):
        # 0.85 * 140 + 50 = 169 bpm is the ceiling; 175 is over it.
        self.assertEqual(self.window(hr=165)["valid_windows"], 1)
        self.fresh()
        self.assertIsNone(self.window(hr=175)["vo2max_est"])

    def test_a_treadmill_run_is_named(self):
        row = self.window(indoor=True)
        self.assertIsNone(row["vo2max_est"])
        self.assertEqual(row["skipped_reason"], "treadmill")

    def test_a_run_with_four_windows_is_not_enough(self):
        self.set_config(fitness_min_windows=5)
        self.add_run(11, self.RUN_DAY, max_hr=150)
        for index in range(4):
            self.add_window(11, start_s=300 + index * 60)
        self.refresh()
        row = self.estimate(11)
        self.assertEqual(row["valid_windows"], 4)
        self.assertIsNone(row["vo2max_est"])
        self.assertEqual(row["skipped_reason"], "not enough steady windows")

    def test_five_windows_are_enough_and_the_median_is_taken(self):
        self.set_config(fitness_min_windows=5)
        self.add_run(12, self.RUN_DAY, max_hr=150)
        for index, step in enumerate((0.25, 0.10, 0.0, -0.10, -0.25)):
            self.add_window(12, start_s=300 + index * 60, altitude_step=step)
        self.refresh()
        row = self.estimate(12)
        self.assertEqual(row["valid_windows"], 5)
        grades = [s / 15.0 for s in (0.25, 0.10, 0.0, -0.10, -0.25)]
        estimates = sorted(
            expected_estimate(speed_mps=3.0, grade=g, hr=150, hr_rest=50, hr_max=190)
            for g in grades
        )
        self.assertAlmostEqual(row["vo2max_est"], estimates[2], places=1)


class MaxHeartRateTests(FitnessCase):
    """The derived HR_max: the second highest, over the whole history."""

    RUN_DAY = date(2026, 11, 24)

    def setUp(self) -> None:
        super().setUp()
        self.set_config(fitness_min_windows=1)    # one window per run here; 4-vs-5 sets 5
        self.add_resting_week(self.RUN_DAY)

    def fresh(self) -> None:
        self.reset()
        self.add_resting_week(self.RUN_DAY)

    def test_a_single_spike_does_not_set_the_maximum(self):
        self.add_hr_history(count=20, top=190, spike=215)
        self.add_run(1, self.RUN_DAY, max_hr=150)
        self.add_window(1)
        self.refresh()
        self.assertEqual(self.estimate(1)["hr_max_bpm"], 190)

    def test_too_few_runs_with_a_max_hr_give_no_estimate(self):
        self.add_hr_history(count=5, top=190, spike=None)
        self.add_run(1, self.RUN_DAY, max_hr=150)
        self.add_window(1)
        self.refresh()
        row = self.estimate(1)
        self.assertIsNone(row["hr_max_bpm"])
        self.assertEqual(row["skipped_reason"], "no max heart rate")

    def test_an_implausible_maximum_is_refused(self):
        self.add_hr_history(count=20, top=230, spike=None)
        self.add_run(1, self.RUN_DAY, max_hr=150)
        self.add_window(1)
        self.refresh()
        row = self.estimate(1)
        self.assertEqual(row["skipped_reason"], "implausible max HR")
        self.assertIsNone(row["vo2max_est"])

    def test_the_config_override_wins(self):
        self.add_hr_history(count=20, top=190, spike=None)
        self.add_run(1, self.RUN_DAY, max_hr=150)
        self.add_window(1)
        self.set_config(fitness_hr_max_bpm=180)
        self.refresh()
        row = self.estimate(1)
        self.assertEqual(row["hr_max_bpm"], 180)
        expected = expected_estimate(
            speed_mps=3.0, grade=0.25 / 15, hr=150, hr_rest=50, hr_max=180
        )
        self.assertAlmostEqual(row["vo2max_est"], expected, places=1)

    def test_a_run_without_resting_hr_has_no_estimate(self):
        self.conn.execute("truncate wellness_daily")
        self.conn.commit()
        self.add_hr_history(count=20, top=190, spike=None)
        self.add_run(1, self.RUN_DAY, max_hr=150)
        self.add_window(1)
        self.refresh()
        row = self.estimate(1)
        self.assertEqual(row["skipped_reason"], "no resting heart rate")
        self.assertIsNone(row["vo2max_est"])


class TrendTests(FitnessCase):
    """``fitness_trend``: per day, and never below three estimates."""

    def setUp(self) -> None:
        super().setUp()
        self.set_config(fitness_min_windows=1)    # one window per run here; 4-vs-5 sets 5
        self.today = (self.scalar("select (now() at time zone analysis_tz())::date"))

    def add_estimate(self, activity_id: int, day: date) -> None:
        self.add_wellness(day - timedelta(days=3), 50)
        self.add_wellness(day - timedelta(days=4), 52)
        self.add_wellness(day - timedelta(days=5), 48)
        self.add_run(activity_id, day, max_hr=150)
        self.add_window(activity_id)

    def test_two_estimates_publish_nothing_and_three_do(self):
        self.add_hr_history(count=20, top=190, spike=None, day=date(2026, 1, 1))
        for index in range(2):
            self.add_estimate(20 + index, self.today - timedelta(days=index))
        self.refresh()
        row = self.rows("select * from fitness_trend where date = %s", (self.today,))[0]
        self.assertEqual(row["estimates"], 2)
        self.assertIsNone(row["trend_vo2max_est"])
        self.assertIsNotNone(row["median_vo2max_est"])

        self.add_estimate(29, self.today - timedelta(days=2))
        self.refresh()
        row = self.rows("select * from fitness_trend where date = %s", (self.today,))[0]
        self.assertEqual(row["estimates"], 3)
        self.assertAlmostEqual(row["trend_vo2max_est"], row["median_vo2max_est"], places=1)

    def test_the_trend_reaches_today(self):
        self.add_hr_history(count=20, top=190, spike=None, day=date(2026, 1, 1))  # else no max HR, no estimate
        self.add_estimate(30, self.today)
        self.refresh()
        row = self.rows("select * from fitness_trend where date = %s", (self.today,))
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["estimates"], 1)


class OracleTests(FitnessCase):
    """A generated history, recomputed in Python, compared with the view."""

    END = date(2026, 11, 24)

    def generate(self, *, seed: int = 7, runs: int = 30) -> None:
        """Runs over ~120 days ending today, with the edge cases built in."""
        random.seed(seed)
        day = self.END
        for offset in range(120, 0, -1):
            self.add_wellness(day - timedelta(days=offset), 48 + offset % 5)
        self.add_hr_history(count=20, top=190, spike=214, day=self.END - timedelta(days=200))
        for index in range(runs):
            run_day = self.END - timedelta(days=runs - index)
            activity_id = 700000 + index
            indoor = index % 7 == 0                      # a treadmill in the mix
            self.add_run(activity_id, run_day, indoor=indoor, max_hr=150 + index % 20)
            windows = 6 if index % 3 else 3              # some runs are too short
            for window in range(windows):
                step = random.choice([0.25, 0.10, 0.0, -0.10, -0.25, 0.40])
                self.add_window(
                    activity_id,
                    start_s=300 + window * 60,
                    speed=random.choice([2.5, 3.0, 3.4, 4.0]),
                    hr=random.choice([140.0, 150.0, 160.0]),
                    altitude_step=step,
                )

    def recompute(self, *, coefficient: float = 0.9) -> dict[int, float | None]:
        """The same three equations, a second time, from the raw samples."""
        rows = self.rows(
            "select activity_id, indoor, local_date from fitness_estimate "
            "order by activity_id"
        )
        samples: dict[int, list[dict]] = {}
        for row in self.rows(
            "select activity_id, t_s, hr_bpm, speed_m_per_s, distance_m, altitude_m "
            "from run_samples order by activity_id, t_s"
        ):
            samples.setdefault(int(row["activity_id"]), []).append(row)
        resting = {}
        for row in self.rows("select date, resting_hr_bpm from wellness_daily"):
            resting[row["date"]] = int(row["resting_hr_bpm"])
        # independent of the view: straight from runs (the rows above never had it)
        maxima = sorted(
            (int(r["max_hr_bpm"]) for r in self.rows(
                "select max_hr_bpm from runs where max_hr_bpm is not null")),
            reverse=True,
        )
        hr_max = maxima[1] if len(maxima) >= 20 else None

        out: dict[int, float | None] = {}
        for row in rows:
            activity_id = int(row["activity_id"])
            if row["indoor"] or hr_max is None or not 150 <= hr_max <= 210:
                out[activity_id] = None
                continue
            day = row["local_date"]
            nights = [
                value for when, value in resting.items()
                if day - timedelta(days=7) <= when <= day - timedelta(days=1)
            ]
            if len(nights) < 3:
                out[activity_id] = None
                continue
            nights.sort()
            hr_rest = (nights[(len(nights) - 1) // 2] + nights[len(nights) // 2]) / 2

            estimates: list[float] = []
            windows: dict[int, list[dict]] = {}
            for sample in samples.get(activity_id, []):
                windows.setdefault(int(sample["t_s"]) // WINDOW_S, []).append(sample)
            for points in windows.values():
                if len(points) < 10:
                    continue
                if points[-1]["t_s"] - points[0]["t_s"] < 50:
                    continue
                if min(points[0]["t_s"], 0) < 300 and points[0]["t_s"] < 300:
                    continue
                if any(point["altitude_m"] is None for point in points):
                    continue
                distance = points[-1]["distance_m"] - points[0]["distance_m"]
                if distance < 50:
                    continue
                speeds = [point["speed_m_per_s"] for point in points]
                mean_speed = sum(speeds) / len(speeds)
                variance = sum((value - mean_speed) ** 2 for value in speeds) / (
                    len(speeds) - 1
                )
                if mean_speed <= 0 or (variance ** 0.5) / mean_speed > 0.05:
                    continue
                if not 2.2 <= mean_speed <= 6.0:
                    continue
                hrs = [point["hr_bpm"] for point in points]
                if max(hrs) - min(hrs) > 8:
                    continue
                altitudes = [point["altitude_m"] for point in points]
                grade = ls_slope([point["distance_m"] for point in points], altitudes)
                if not -0.02 <= grade <= 0.15:
                    continue
                mean_hr = sum(hrs) / len(hrs)
                hrr = (mean_hr - hr_rest) / (hr_max - hr_rest)
                if not 0.55 <= hrr <= 0.85:
                    continue
                speed_m_min = mean_speed * 60
                vo2 = 0.2 * speed_m_min + coefficient * speed_m_min * grade + 3.5
                estimates.append((vo2 - 3.5) / hrr + 3.5)
            if len(estimates) < 5:
                out[activity_id] = None
                continue
            estimates.sort()
            middle = len(estimates) // 2
            median = (
                estimates[middle]
                if len(estimates) % 2
                else (estimates[middle - 1] + estimates[middle]) / 2
            )
            out[activity_id] = round(median, 1)
        return out

    def test_the_view_agrees_with_the_independent_recomputation(self):
        self.generate()
        self.refresh()
        expected = self.recompute()
        actual = {
            int(row["activity_id"]): row["vo2max_est"]
            for row in self.rows("select activity_id, vo2max_est from fitness_estimate")
        }
        self.assertEqual(set(actual), set(expected))
        with_estimate = 0
        for activity_id, value in expected.items():
            if value is None:
                self.assertIsNone(actual[activity_id], activity_id)
                continue
            with_estimate += 1
            self.assertAlmostEqual(actual[activity_id], value, places=1, msg=activity_id)
        # The fixture has to be able to fail: at least a few runs must qualify.
        self.assertGreaterEqual(with_estimate, 5)
        self.assertLess(with_estimate, len(expected))

    def test_a_broken_formula_fails_the_oracle(self):
        self.generate()
        self.refresh()
        wrong = self.recompute(coefficient=0.8)
        actual = {
            int(row["activity_id"]): row["vo2max_est"]
            for row in self.rows("select activity_id, vo2max_est from fitness_estimate")
        }
        mismatches = [
            activity_id
            for activity_id, value in wrong.items()
            if value is not None
            and actual[activity_id] is not None
            and abs(actual[activity_id] - value) > 0.05
        ]
        self.assertTrue(mismatches, "the oracle agreed with a wrong coefficient")
