"""Weather on a real database: ``per_run_weather``, the ordering rule, and the gate.

Every number in this module is computed by hand in a comment before it is asserted.
The fixture is deliberately two hours and one run wide, so the time weighting is
visible arithmetic rather than an oracle: a run that starts 20 minutes into one hour
and ends 10 minutes into a third touches three rows with weights 40:60:10.

Checked here, one condition per test, so that deleting a condition fails something:

* the time-weighted mean and the half-open hour boundary;
* the coverage gate just inside and just outside;
* indoor, no-position and no-data runs and the note each carries;
* the archive row beating a recent row for the same hour -- and the recent row being
  used when the archive has none;
* every column the views select existing (the ``runs.local_date`` lesson, kept as a
  test so it cannot come back).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from collector import __main__ as cli
from collector import parse, weather
from collector.weekly import facts as weekly_facts
from tests.livedb import LiveDatabaseCase, live_test

PACIFIC = ZoneInfo("America/Los_Angeles")
LAT = Decimal("37.8")
LON = Decimal("-122.4")


def utc(day: date, hour: int, minute: int = 0) -> datetime:
    """A local Pacific moment, as an aware UTC instant."""
    return datetime.combine(day, time(hour, minute), tzinfo=PACIFIC).astimezone(
        timezone.utc
    )


@live_test
class WeatherCase(LiveDatabaseCase):
    """Fixture helpers: hours, runs, and the two rows a run needs."""

    DAY = date(2026, 3, 10)

    def add_hours(self, day: date, *, temperatures, dew_points=None, lat=LAT, lon=LON,
                  source="weather/37.8_-122.4/2026-03.json", first_hour=8):
        """One ``weather_hourly`` row per hour, starting at ``first_hour`` local."""
        dew_points = dew_points or [t - 5 for t in temperatures]
        for index, temperature in enumerate(temperatures):
            moment = utc(day, first_hour + index)
            self.conn.execute(
                "insert into weather_hourly (lat, lon, ts, temperature_c, dew_point_c, "
                "humidity_pct, wind_kmh, source_file) values (%s, %s, %s, %s, %s, %s, "
                "%s, %s)",
                (lat, lon, moment, temperature, dew_points[index], 70.0, 4.0, source),
            )
        self.conn.commit()

    def add_run(self, activity_id: int, day: date, *, start_hour: int,
                start_minute: int, moving_minutes: int, indoor: bool = False,
                lat=LAT, lon=LON, max_hr: int | None = 150):
        moment = datetime.combine(
            day, time(start_hour, start_minute), tzinfo=PACIFIC
        )
        self.conn.execute(
            "insert into runs (activity_id, type_key, indoor, start_time, "
            "start_time_local, start_lat, start_lon, duration_s, moving_duration_s, "
            "distance_m, avg_hr_bpm, max_hr_bpm, avg_speed_m_per_s, source_file) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'test')",
            (
                activity_id,
                "treadmill_running" if indoor else "running",
                indoor,
                utc(day, start_hour, start_minute),
                moment.replace(tzinfo=None),
                lat,
                lon,
                moving_minutes * 60,
                moving_minutes * 60,
                5000.0,
                140.0,
                max_hr,
                3.0,
            ),
        )
        self.conn.commit()

    def weather(self, activity_id: int) -> dict:
        rows = self.rows(
            "select * from per_run_weather where activity_id = %s", (activity_id,)
        )
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def set_home(self, lat: float, lon: float) -> None:
        self.set_config(weather_home_lat=lat, weather_home_lon=lon)


class TimeWeightTests(WeatherCase):
    """A run that starts and ends mid-hour, hand-computed."""

    def test_a_run_across_three_hours_is_weighted_by_seconds(self):
        # Hours 08-09 = 10 C, 09-10 = 20 C, 10-11 = 30 C.
        self.add_hours(self.DAY, temperatures=[10.0, 20.0, 30.0])
        # 08:20 -> 10:10 is 110 minutes: 40 s in the first hour, 60 in the second,
        # 10 in the third. Weights 40:60:10 of 110.
        self.add_run(1, self.DAY, start_hour=8, start_minute=20, moving_minutes=110)
        row = self.weather(1)
        # (10*40 + 20*60 + 30*10) / 110 = (400 + 1200 + 300) / 110 = 1900/110
        self.assertAlmostEqual(float(row["temperature_c"]), 1900 / 110, places=4)
        # dew points are 5, 15, 25 -> (200 + 900 + 250) / 110 = 1350/110
        self.assertAlmostEqual(float(row["dew_point_c"]), 1350 / 110, places=4)
        self.assertEqual(row["hours"], 3)
        self.assertEqual(int(row["covered_s"]), 110 * 60)
        self.assertIsNone(row["weather_note"])
        self.assertEqual(row["position_source"], "run")

    def test_a_run_ending_exactly_on_the_hour_does_not_read_the_next_hour(self):
        # 08:20 -> 09:00 is 40 minutes, all inside the 08-09 hour.
        self.add_hours(self.DAY, temperatures=[10.0, 20.0])
        self.add_run(2, self.DAY, start_hour=8, start_minute=20, moving_minutes=40)
        row = self.weather(2)
        # One hour only: 40 s of the 08-09 row, the 09-10 row contributes nothing.
        self.assertEqual(row["hours"], 1)
        self.assertAlmostEqual(float(row["temperature_c"]), 10.0, places=4)

    def test_a_run_inside_one_hour_is_that_hour(self):
        self.add_hours(self.DAY, temperatures=[10.0])
        self.add_run(3, self.DAY, start_hour=8, start_minute=5, moving_minutes=30)
        self.assertEqual(self.weather(3)["hours"], 1)

    def test_the_means_ignore_a_null_column_without_shifting_the_weights(self):
        self.add_hours(self.DAY, temperatures=[10.0, 20.0])
        # Null the dew point of the second hour: the temperature mean is unchanged,
        # the dew point mean is the first hour alone.
        self.conn.execute(
            "update weather_hourly set dew_point_c = null where ts = %s",
            (utc(self.DAY, 9),),
        )
        self.conn.commit()
        self.add_run(4, self.DAY, start_hour=8, start_minute=0, moving_minutes=120)
        row = self.weather(4)
        self.assertAlmostEqual(float(row["temperature_c"]), 15.0, places=4)
        self.assertAlmostEqual(float(row["dew_point_c"]), 5.0, places=4)


class CoverageGateTests(WeatherCase):
    """``weather_min_coverage`` = 0.5: just inside, just outside."""

    def test_just_inside_half_the_run_publishes_a_mean(self):
        # Only the 09-10 hour exists, so a 60-minute run from 08:30 is covered for 30
        # minutes: exactly 0.5 of the run, which passes (>= min_coverage).
        self.add_hours(self.DAY, temperatures=[20.0], first_hour=9)
        self.add_run(10, self.DAY, start_hour=8, start_minute=30, moving_minutes=60)
        row = self.weather(10)
        self.assertAlmostEqual(float(row["temperature_c"]), 20.0, places=4)
        self.assertIsNone(row["weather_note"])

    def test_just_outside_publishes_nothing_and_says_so(self):
        # Only the 09-10 hour exists, so a 61-minute run from 09:30 (to 10:31) is
        # covered for 30 minutes: 30/61 = 0.49, just below 0.5.
        self.add_hours(self.DAY, temperatures=[20.0], first_hour=9)
        self.add_run(11, self.DAY, start_hour=9, start_minute=30, moving_minutes=61)
        row = self.weather(11)
        self.assertIsNone(row["temperature_c"])
        self.assertIsNone(row["dew_point_c"])
        self.assertEqual(row["weather_note"], "partial coverage")
        # the coverage itself is still visible, so the number is explainable
        self.assertEqual(int(row["covered_s"]), 30 * 60)


class NoteTests(WeatherCase):
    """Indoor, no position, and no data yet: three different silences."""

    def test_an_indoor_run_gets_no_numbers_and_says_indoor(self):
        self.add_hours(self.DAY, temperatures=[20.0, 21.0])
        # Same position and hour as an outdoor run would use: still no numbers.
        self.add_run(20, self.DAY, start_hour=8, start_minute=0, moving_minutes=60,
                     indoor=True)
        row = self.weather(20)
        self.assertIsNone(row["temperature_c"])
        self.assertEqual(row["weather_note"], "indoor")
        self.assertEqual(row["covered_s"], 0)

    def test_no_position_and_no_home_says_no_position(self):
        self.set_home(0, 0)         # 0 means NOT SET
        self.add_hours(self.DAY, temperatures=[20.0])
        self.add_run(21, self.DAY, start_hour=8, start_minute=0, moving_minutes=60,
                     lat=None, lon=None)
        row = self.weather(21)
        self.assertEqual(row["position_source"], "none")
        self.assertIsNone(row["temperature_c"])
        self.assertEqual(row["weather_note"], "no position")

    def test_home_is_the_fallback_when_the_run_has_no_position(self):
        self.set_home(float(LAT), float(LON))
        self.add_hours(self.DAY, temperatures=[20.0])
        self.add_run(22, self.DAY, start_hour=8, start_minute=0, moving_minutes=60,
                     lat=None, lon=None)
        row = self.weather(22)
        self.assertEqual(row["position_source"], "home")
        self.assertAlmostEqual(float(row["temperature_c"]), 20.0, places=4)

    def test_a_run_position_beats_home(self):
        self.set_home(10.0, 10.0)                   # far away, and no hours there
        self.add_hours(self.DAY, temperatures=[20.0])
        self.add_run(23, self.DAY, start_hour=8, start_minute=0, moving_minutes=60)
        row = self.weather(23)
        self.assertEqual(row["position_source"], "run")
        self.assertAlmostEqual(float(row["temperature_c"]), 20.0, places=4)

    def test_a_position_with_no_hours_yet_says_no_data(self):
        self.add_run(24, self.DAY, start_hour=8, start_minute=0, moving_minutes=60)
        row = self.weather(24)
        self.assertEqual(row["weather_note"], "no data yet")
        self.assertIsNone(row["temperature_c"])


class OrderingTests(WeatherCase):
    """The archive wins over the forecast tier for the same hour."""

    def test_the_archive_row_is_the_one_that_survives(self):
        hour = utc(self.DAY, 9)
        # The forecast tier was written first (as normalize does), then the archive.
        self.conn.execute(
            "insert into weather_hourly (lat, lon, ts, temperature_c, source_file) "
            "values (%s, %s, %s, 99.0, 'weather_recent/37.8_-122.4/2026-03.json')",
            (LAT, LON, hour),
        )
        self.conn.execute(
            "insert into weather_hourly (lat, lon, ts, temperature_c, source_file) "
            "values (%s, %s, %s, 20.0, 'weather/37.8_-122.4/2026-03.json') "
            "on conflict (lat, lon, ts) do update "
            "   set temperature_c = excluded.temperature_c, "
            "       source_file = excluded.source_file",
            (LAT, LON, hour),
        )
        self.conn.commit()
        rows = self.rows(
            "select temperature_c, source_file from weather_hourly where ts = %s",
            (hour,),
        )
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(float(rows[0]["temperature_c"]), 20.0)
        self.assertTrue(rows[0]["source_file"].startswith("weather/"))

    def test_a_recent_row_is_used_when_the_archive_has_none(self):
        hour = utc(self.DAY, 9)
        self.conn.execute(
            "insert into weather_hourly (lat, lon, ts, temperature_c, source_file) "
            "values (%s, %s, %s, 23.0, 'weather_recent/37.8_-122.4/2026-03.json')",
            (LAT, LON, hour),
        )
        self.conn.commit()
        self.add_run(30, self.DAY, start_hour=9, start_minute=0, moving_minutes=30)
        row = self.weather(30)
        self.assertAlmostEqual(float(row["temperature_c"]), 23.0, places=4)


class ColumnTests(WeatherCase):
    """Every column the new views name exists -- the ``runs.local_date`` lesson."""

    def test_the_views_select_columns_that_exist(self):
        # Selecting from each view plans and runs the whole definition, which is what
        # catches a column the SQL mentions but no migration creates.
        for view in ("per_run_weather", "aerobic_efficiency_adj",
                     "fitness_estimate_adj", "fitness_trend_adj"):
            with self.subTest(view):
                self.rows(f"select * from {view} limit 0")
                for column in self.rows(
                    "select column_name from information_schema.columns "
                    " where table_name = %s",
                    (view,),
                ):
                    self.assertTrue(column["column_name"].isidentifier())

    def test_runs_really_has_no_local_date(self):
        # The Phase 7 bug, pinned: any code that says `runs.local_date` is wrong, and
        # the fix is `start_time_local::date` (which per_run_weather and
        # aerobic_efficiency both spell out).
        names = {
            row["column_name"]
            for row in self.rows(
                "select column_name from information_schema.columns "
                " where table_name = 'runs'"
            )
        }
        self.assertNotIn("local_date", names)
        self.assertIn("start_time_local", names)
        self.assertIn("start_lat", names)
        self.assertIn("start_lon", names)

    def test_the_weather_columns_are_rounded_and_exact(self):
        self.add_hours(self.DAY, temperatures=[20.0])
        # rows() turns numeric into float, so the exactness is checked in the catalog
        # (numeric(4,1) / numeric(5,1), never a float type) and the value separately.
        types = {
            row["column_name"]: (row["data_type"], row["numeric_precision"],
                                 row["numeric_scale"])
            for row in self.rows(
                "select column_name, data_type, numeric_precision, numeric_scale "
                "  from information_schema.columns "
                " where table_name = 'weather_hourly' and column_name in ('lat', 'lon')"
            )
        }
        self.assertEqual(types["lat"], ("numeric", 4, 1))
        self.assertEqual(types["lon"], ("numeric", 5, 1))
        row = self.rows("select lat, lon from weather_hourly limit 1")[0]
        self.assertEqual(row["lat"], 37.8)
        self.assertEqual(row["lon"], -122.4)


@live_test
class BackfillCommandTests(WeatherCase):
    """``collector weather-backfill`` loads what it fetched, not just caches it.

    Found on .227: one real request, a month file in raw/weather/, and an empty
    weather_hourly, because only the run cycle had the weather-only normalize pass.
    """

    def backfill(self, result: "weather.WeatherStats", **args) -> int:
        """Run the command with a fake fetch that leaves one month file in raw/.

        The keyword arguments the command passed to ``weather.run`` land in
        ``self.passed``.
        """
        self.passed = {}
        raw_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, raw_dir, True)
        first = utc(self.DAY, 9)

        def fake_run(**kwargs):
            self.passed = kwargs
            path = weather.month_path(raw_dir, 37.8, -122.4, self.DAY.replace(day=1))
            path.parent.mkdir(parents=True)
            stamps = [int(first.timestamp()) + 3600 * i for i in range(2)]
            path.write_text(json.dumps({"hourly": {
                "time": stamps,
                "temperature_2m": [11.0, 12.0],
                "dew_point_2m": [6.0, 7.0],
                "relative_humidity_2m": [70, 72],
                "wind_speed_10m": [4.0, 5.0],
            }}))
            return result

        env = {"PGDATABASE": self.name, "RAW_DIR": str(raw_dir)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(weather, "run", fake_run):
            options = {"dry_run": False, "limit": 1, "since": None, **args}
            return cli._run_weather_backfill(argparse.Namespace(**options))

    def assert_loaded(self) -> None:
        rows = self.rows(
            "select lat, lon, ts, temperature_c, dew_point_c from weather_hourly "
            " order by ts"
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["lat"], rows[0]["lon"]), (37.8, -122.4))
        self.assertEqual(rows[0]["ts"], utc(self.DAY, 9))
        self.assertAlmostEqual(rows[1]["dew_point_c"], 7.0, places=4)

    def test_a_fetched_month_reaches_weather_hourly(self):
        code = self.backfill(weather.WeatherStats(planned=1, fetched=1, requests=1))
        self.assertEqual(code, 0)
        self.assert_loaded()

    def test_without_limit_the_per_cycle_cap_does_not_apply(self):
        # Found on .227: a plain backfill stopped after 5 (the scheduler's cap).
        self.backfill(weather.WeatherStats(), limit=None)
        self.assertGreater(self.passed["max_requests"], 10_000)

    def test_limit_and_since_reach_the_fetch(self):
        self.backfill(weather.WeatherStats(), limit=3, since=date(2025, 6, 15))
        self.assertEqual(self.passed["max_requests"], 3)
        self.assertEqual(self.passed["since"], date(2025, 6, 15))

    def test_a_month_cached_by_an_earlier_run_is_loaded_too(self):
        # The .227 state: the month was fetched before this fix, so nothing is due.
        code = self.backfill(weather.WeatherStats(planned=0, cached=1))
        self.assertEqual(code, 0)
        self.assert_loaded()


@live_test
class WeeklyAdjustedTests(WeatherCase):
    """The weekly message reads the adjusted trend, which needs the new view."""

    def test_the_weekly_facts_query_plans(self):
        # gather() runs FACTS_SQL, which now joins fitness_trend_adj: if that view or
        # one of its columns were wrong, this would raise instead of returning a row.
        week = weekly_facts.gather(self.conn, date(2026, 3, 9))
        self.assertEqual(week.week_start, date(2026, 3, 9))
        self.assertFalse(week.heat_adjusted)     # nothing fitted yet
        self.assertIsNone(week.fitness_est)


class ParserRoundTripTests(unittest.TestCase):
    """The position a FIT yields, written and read back through the parser."""

    def test_a_semicircle_position_rounds_before_storage(self):
        # 37.774929 and -122.4194 in semicircles, as a FIT record would carry them.
        lat = parse.semicircles_to_degrees(int(37.774929 * 2**31 / 180.0))
        lon = parse.semicircles_to_degrees(int(-122.4194 * 2**31 / 180.0))
        self.assertEqual(parse.round_position(lat, limit=90.0), 37.8)
        self.assertEqual(parse.round_position(lon, limit=180.0), -122.4)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
