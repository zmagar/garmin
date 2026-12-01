"""The heat fit, recomputed independently in Python, on a live fixture.

The fixture is built so that the confound the detrending exists for is real:

* fitness **rises steadily** through the year (a linear seasonal trend), and
* within any month, heat **lowers** efficiency by a known ``TRUE_SLOPE`` per °C.

So the *raw* slope is dominated by the season (near zero or positive) while the
*detrended* slope recovers the true negative one. The oracle below is a second
implementation -- median of pairwise slopes, Sen's CI, the ±30-day residual median --
written from the definition, with no SQL in common, and compared with ``heat_fit``
row by row.

One test per gate condition that must fail when that condition is removed, plus a
deliberately wrong formula (no detrending) that must disagree.
"""

from __future__ import annotations

import random
import statistics
import unittest
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from collector import heat
from tests.livedb import LiveDatabaseCase, live_test

PACIFIC = ZoneInfo("America/Los_Angeles")
LAT = Decimal("37.8")
LON = Decimal("-122.4")

#: The effect the fixture puts in, in units of the metric per °C of dew point.
TRUE_SLOPE = -0.10
#: How fast fitness climbs across the year, in metric units per day.
SEASON_PER_DAY = 0.016
#: Median of ``y``: the value the fixture is built around.
BASE = 1.26
#: The reference the adjustment corrects to.
REFERENCE = 10.0


def utc_midnight(day: date) -> datetime:
    return datetime.combine(day, time(9, 0), tzinfo=PACIFIC).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# The oracle: a second implementation, in Python, from the definition
# ---------------------------------------------------------------------------
def oracle_detrend(points, *, days: int = 30, min_neighbours: int = 5):
    """``(x, y - median of the same metric's neighbours)`` for the usable points."""
    out = []
    for point in points:
        neighbours = [
            other["y"]
            for other in points
            if other["i"] != point["i"]
            and abs((other["day"] - point["day"]).days) <= days
        ]
        if len(neighbours) < min_neighbours:
            continue
        out.append({"x": point["x"], "y_resid": point["y"] - statistics.median(neighbours)})
    return out


def oracle_pairwise_slopes(points):
    slopes = []
    for first in points:
        for second in points:
            if second["x"] > first["x"]:
                slopes.append((second["y_resid"] - first["y_resid"]) / (second["x"] - first["x"]))
    return sorted(slopes)


def oracle_fit(points, *, ci_z: float = 1.96):
    """Theil-Sen slope, Sen's 95% CI, and the intercept, all by definition."""
    slopes = oracle_pairwise_slopes(points)
    n = len(points)
    n_pairs = len(slopes)
    slope = statistics.median(slopes)
    # Kendall's Var(S) with the tie correction for equal x (pairs with equal x have no
    # slope, so n_pairs above is already the count that exists).
    ties = sum(t * (t - 1) * (2 * t + 5) for t in Counter(p["x"] for p in points).values())
    offset = int(round(ci_z * ((n * (n - 1) * (2 * n + 5) - ties) / 18.0) ** 0.5))
    low_rank = max(1, (n_pairs - offset) // 2)
    high_rank = min(n_pairs, (n_pairs + offset) // 2 + 1)
    intercept = statistics.median(p["y_resid"] - slope * p["x"] for p in points)
    return {
        "n": n,
        "n_pairs": n_pairs,
        "slope": slope,
        "ci_low": slopes[low_rank - 1],
        "ci_high": slopes[high_rank - 1],
        "intercept": intercept,
    }


@live_test
class HeatCase(LiveDatabaseCase):
    """The fixture: easy runs, each with its own hour of weather."""

    START = date(2025, 1, 6)

    def generate(
        self,
        *,
        runs: int = 80,
        slope: float = TRUE_SLOPE,
        season_per_day: float = SEASON_PER_DAY,
        dew_spread: float = 7.0,
        noise: float = 0.004,
        seed: int = 12,
        dew_centre: float = 12.0,
        dew_step: float = 0.1,
    ) -> list[dict]:
        """``runs`` easy runs, one every ~4 days, returning the expected points."""
        random.seed(seed)
        points = []
        for index in range(runs):
            day = self.START + timedelta(days=4 * index)
            # Open-Meteo reports 0.1 °C; weather_hourly is real, so match the API.
            raw_dew = dew_centre + random.uniform(-dew_spread, dew_spread)
            dew = round(round(raw_dew / dew_step) * dew_step, 1)
            y = (
                BASE
                + season_per_day * (day - self.START).days
                + slope * (dew - REFERENCE)
                + random.uniform(-noise, noise)
            )
            activity_id = 1000 + index
            # The view derives m_per_min_per_bpm as speed*60/hr, so pick an easy HR and
            # back out the speed that yields exactly this y.
            hr = 140.0
            speed = y * hr / 60.0
            moment = utc_midnight(day)
            self.conn.execute(
                "insert into runs (activity_id, type_key, indoor, start_time, "
                "start_time_local, start_lat, start_lon, duration_s, moving_duration_s, "
                "distance_m, avg_hr_bpm, max_hr_bpm, avg_speed_m_per_s, source_file) "
                "values (%s, 'running', false, %s, %s, %s, %s, 1800, 1800, 9000, %s, "
                "160, %s, 'test')",
                (activity_id, moment, moment.replace(tzinfo=None), LAT, LON, hr, speed),
            )
            self.conn.execute(
                "insert into weather_hourly (lat, lon, ts, temperature_c, dew_point_c, "
                "humidity_pct, wind_kmh, source_file) values (%s, %s, %s, %s, %s, 60, 5, "
                "'test')",
                (LAT, LON, moment, dew + 4.0, dew),
            )
            points.append({"i": index, "day": day, "x": dew, "y": y})
        self.conn.commit()
        return points

    def fit(self, metric: str = "efficiency") -> dict:
        heat.refit(self.conn)
        rows = self.rows("select * from heat_fit where metric = %s", (metric,))
        self.assertEqual(len(rows), 1, rows)
        return rows[0]


class OracleTests(HeatCase):
    """The fixture says the detrended fit finds the heat, and the raw one does not."""

    def test_the_detrended_slope_recovers_the_true_one(self):
        points = self.generate()
        expected = oracle_fit(oracle_detrend(points))
        row = self.fit()

        # The oracle's own numbers first: it must actually see the effect.
        self.assertLess(expected["slope"], 0)
        # ±30-day detrending attenuates a little: the neighbour median carries part of
        # their own heat signal, so the recovered slope sits ~10 % inside the true one.
        self.assertAlmostEqual(expected["slope"], TRUE_SLOPE, delta=0.03)
        self.assertGreaterEqual(expected["n"], 25)

        # Then the SQL: same slope, same interval, same n, same intercept.
        self.assertEqual(int(row["n_runs"]), expected["n"])
        self.assertAlmostEqual(float(row["slope"]), expected["slope"], places=6)
        self.assertAlmostEqual(float(row["ci_low"]), expected["ci_low"], places=6)
        self.assertAlmostEqual(float(row["ci_high"]), expected["ci_high"], places=6)
        self.assertAlmostEqual(float(row["intercept"]), expected["intercept"], places=6)

    def test_the_interval_matches_the_oracle_when_dew_points_tie(self):
        # Whole-degree dew points: many runs share an x. Pairs with equal x have no
        # slope, and Var(S) loses sum t(t-1)(2t+5)/18; both change the interval ranks.
        points = self.generate(dew_step=1.0)
        expected = oracle_fit(oracle_detrend(points))
        self.assertLess(expected["n_pairs"], expected["n"] * (expected["n"] - 1) // 2)
        row = self.fit()
        self.assertAlmostEqual(float(row["slope"]), expected["slope"], places=6)
        self.assertAlmostEqual(float(row["ci_low"]), expected["ci_low"], places=6)
        self.assertAlmostEqual(float(row["ci_high"]), expected["ci_high"], places=6)

    def test_the_published_interval_is_entirely_negative(self):
        # The honest statistical claim: the interval excludes zero and every value in
        # it is a cost. It is also close to the truth the fixture put in.
        self.generate()
        row = self.fit()
        self.assertLess(float(row["ci_high"]), 0)
        self.assertAlmostEqual(float(row["slope"]), TRUE_SLOPE, delta=0.03)

    def test_the_raw_slope_is_dominated_by_the_season(self):
        # Fitness climbs through the year and so does the dew point, so the slope
        # measured on raw values is near zero (or positive) instead of -0.10.
        self.generate()
        row = self.fit()
        self.assertGreater(float(row["raw_slope"]), -0.02)
        self.assertGreater(float(row["raw_slope"]), float(row["slope"]) + 0.05)

    def test_a_formula_without_detrending_fails_the_oracle(self):
        points = self.generate()
        undetrended = oracle_fit([{"x": p["x"], "y_resid": p["y"]} for p in points])
        row = self.fit()
        # The broken version must disagree with what was published -- by a lot.
        self.assertGreater(abs(undetrended["slope"] - float(row["slope"])), 0.05)
        self.assertGreater(undetrended["slope"], float(row["ci_high"]))

    def test_the_gate_is_on_for_a_real_heat_signal(self):
        self.generate()
        row = self.fit()
        self.assertTrue(row["gate_on"])
        self.assertEqual(row["gate_reason"], "ok")
        self.assertLess(float(row["slope_pct_per_unit"]), 0)

    def test_the_adjusted_value_corrects_a_hot_run(self):
        points = self.generate()
        self.fit()
        row = self.rows(
            "select local_date, round(m_per_min_per_bpm::numeric, 10) as observed, "
            "       round(m_per_min_per_bpm_adj::numeric, 10) as adjusted, "
            "       round(dew_point_c::numeric, 10) as dew, gate_on "
            "  from aerobic_efficiency_adj where dew_point_c is not null "
            " order by local_date desc limit 1"
        )[0]
        self.assertTrue(row["gate_on"])
        # adjusted = observed - slope*(dew - reference), and the slope is negative, so
        # a run hotter than the reference is corrected UP.
        hottest = max(points, key=lambda p: p["x"])
        self.assertGreater(hottest["x"], REFERENCE)
        slope = float(self.rows("select slope from heat_fit where metric = 'efficiency'")[0]["slope"])
        expected = float(row["observed"]) - slope * (float(row["dew"]) - REFERENCE)
        self.assertAlmostEqual(float(row["adjusted"]), expected, places=6)
        self.assertGreater(float(row["adjusted"]), float(row["observed"]))


class GateConditionTests(HeatCase):
    """One fixture per gate condition, each failing only that condition."""

    def test_too_few_runs(self):
        self.generate(runs=20)
        row = self.fit()
        self.assertFalse(row["gate_on"])
        self.assertEqual(row["gate_reason"], "too few runs")

    def test_not_enough_spread(self):
        # 60 runs, real heat, but every dew point within 1 °C of 12.
        self.generate(runs=60, dew_spread=0.5)
        row = self.fit()
        self.assertFalse(row["gate_on"])
        self.assertEqual(row["gate_reason"], "not enough spread")

    def test_a_slope_whose_interval_covers_zero(self):
        # No heat effect at all: only season and noise remain after detrending.
        self.generate(runs=60, slope=0.0, dew_spread=7.0, noise=0.02)
        row = self.fit()
        self.assertFalse(row["gate_on"])
        self.assertEqual(row["gate_reason"], "slope not significant")

    def test_a_positive_slope_switches_the_adjustment_off(self):
        # Heat that RAISES efficiency: significant, positive, and not a heat effect.
        self.generate(runs=80, slope=-TRUE_SLOPE)  # TRUE_SLOPE is negative
        row = self.fit()
        self.assertFalse(row["gate_on"])
        self.assertEqual(row["gate_reason"], "slope not negative")


class RowShapeTests(HeatCase):
    """The table always describes both metrics, even with nothing to fit."""

    def test_an_unfitted_metric_is_recorded_rather_than_absent(self):
        self.generate(runs=10)
        heat.refit(self.conn)
        metrics = {
            row["metric"]: row
            for row in self.rows("select metric, gate_on, gate_reason from heat_fit")
        }
        self.assertEqual(set(metrics), {"efficiency", "vo2max"})
        self.assertFalse(metrics["vo2max"]["gate_on"])
        self.assertEqual(metrics["vo2max"]["gate_reason"], "too few runs")

    def test_the_predictor_is_always_dew_point(self):
        self.generate()
        row = self.fit()
        self.assertEqual(row["predictor"], "dew_point_c")
        # ... while the temperature R2 is still reported next to it
        self.assertIsNotNone(row["r2_dew_point"])
        self.assertIsNotNone(row["r2_temperature"])

    def test_refit_is_idempotent(self):
        self.generate()
        first = self.fit()
        heat.refit(self.conn)
        second = self.fit()
        self.assertAlmostEqual(float(first["slope"]), float(second["slope"]), places=9)
        self.assertEqual(int(first["n_runs"]), int(second["n_runs"]))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
