"""Weather and heat: the parser, the planner, the gate, and the request.

The HTTP is exercised against a real ``http.server`` on 127.0.0.1 (``StubServer``),
never by mocking ``urllib``. Everything the network could hide -- the URL, the
rounding, the cache path, the pending backoff, the archive-over-recent order -- is
asserted here, one condition per test so that deleting a condition fails something.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from collector import heat, parse, weather
from collector.briefing.facts import warm_clause
from collector.config import WeatherSettings
from tests.support import StubServer

PACIFIC = ZoneInfo("America/Los_Angeles")


def payload(temperatures, *, start=1794200400):
    """An Open-Meteo-shaped response with ``temperatures`` one hour apart."""
    return {
        "latitude": 37.8,
        "longitude": -122.4,
        "hourly": {
            "time": [start + 3600 * i for i in range(len(temperatures))],
            "temperature_2m": list(temperatures),
            "dew_point_2m": [None if t is None else t - 3 for t in temperatures],
            # An unpublished hour is null in every series, which is what the archive
            # actually returns -- so a None temperature here means the whole hour.
            "relative_humidity_2m": [None if t is None else 80 for t in temperatures],
            "wind_speed_10m": [None if t is None else 5.0 for t in temperatures],
        },
    }


class RoundingTests(unittest.TestCase):
    """One decimal degree, before anything is stored, named or requested."""

    def test_a_semicircle_is_degrees(self):
        # 2**31 semicircles = 180 degrees, so 2**30 = 90 and 2**31/2 = 90.
        self.assertAlmostEqual(parse.semicircles_to_degrees(2**30), 90.0)
        self.assertAlmostEqual(parse.semicircles_to_degrees(-(2**30)), -90.0)
        # A real value: 37.774929 degrees in semicircles, back to degrees.
        semicircles = int(37.774929 * 2**31 / 180.0)
        self.assertAlmostEqual(parse.semicircles_to_degrees(semicircles), 37.774929, places=5)

    def test_rounding_is_one_decimal_and_never_negative_zero(self):
        self.assertEqual(parse.round_position(37.774929), 37.8)
        self.assertEqual(parse.round_position(-122.4194), -122.4)
        self.assertEqual(parse.round_position(12.25), 12.2)   # half to even
        self.assertEqual(parse.round_position(-0.04), 0.0)
        self.assertEqual(repr(parse.round_position(-0.04)), "0.0")

    def test_a_swapped_pair_is_refused_rather_than_stored(self):
        self.assertIsNone(parse.round_position(91.0, limit=90.0))
        self.assertEqual(parse.round_position(-122.4, limit=180.0), -122.4)

    def test_the_position_reaches_the_run_row_rounded(self):
        detail = {
            "activityId": 1,
            "activityTypeDTO": {"typeKey": "running"},
            "summaryDTO": {
                "startTimeGMT": "2026-11-08 16:37:30",
                "startTimeLocal": "2026-11-08 08:37:30",
                "startLatitude": 37.774929,
                "startLongitude": -122.4194,
            },
        }
        row = parse.run_row(detail, "activity/1.json")
        self.assertEqual((row["start_lat"], row["start_lon"]), (37.8, -122.4))

    def test_the_fit_position_wins_over_the_detail(self):
        detail = {
            "activityId": 1,
            "activityTypeDTO": {"typeKey": "running"},
            "summaryDTO": {
                "startTimeGMT": "2026-11-08 16:37:30",
                "startTimeLocal": "2026-11-08 08:37:30",
                "startLatitude": 37.774929,
                "startLongitude": -122.4194,
            },
        }
        row = parse.run_row(detail, "activity/1.json", fit_position=(40.1234, -74.9876))
        self.assertEqual((row["start_lat"], row["start_lon"]), (40.1, -75.0))

    def test_no_position_anywhere_is_null_not_zero(self):
        detail = {
            "activityId": 1,
            "activityTypeDTO": {"typeKey": "running"},
            "summaryDTO": {"startTimeGMT": "2026-11-08 16:37:30"},
        }
        row = parse.run_row(detail, "activity/1.json")
        self.assertIsNone(row["start_lat"])
        self.assertIsNone(row["start_lon"])


class WeatherParseTests(unittest.TestCase):
    def test_a_normal_month(self):
        rows = parse.weather_hours(
            payload([12.4, 13.0]), "weather/37.8_-122.4/2026-11.json",
            lat=37.8, lon=-122.4, zone=PACIFIC,
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["temperature_c"], 12.4)
        self.assertEqual(rows[0]["dew_point_c"], 9.4)
        self.assertEqual(rows[0]["humidity_pct"], 80.0)
        self.assertEqual(rows[0]["wind_kmh"], 5.0)
        self.assertEqual(rows[0]["ts"], datetime.fromtimestamp(1794200400, tz=timezone.utc))

    def test_a_null_hour_is_a_null_not_a_zero(self):
        # One wholly unpublished hour is dropped; a partially null hour is kept with
        # NULLs in the columns that are missing, never with zeros.
        document = payload([12.4, None, 13.0])
        document["hourly"]["relative_humidity_2m"][1] = 81       # one column present
        rows = parse.weather_hours(document, "f", lat=1.0, lon=2.0, zone=PACIFIC)
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows[1]["temperature_c"])
        self.assertIsNone(rows[1]["dew_point_c"])
        self.assertEqual(rows[1]["humidity_pct"], 81.0)

    def test_a_whole_null_day_is_no_rows(self):
        # The archive's "not published yet": pending, not a month of nulls.
        rows = parse.weather_hours(
            payload([None, None, None]), "f", lat=1.0, lon=2.0, zone=PACIFIC
        )
        self.assertEqual(rows, [])

    def test_a_local_string_is_read_in_the_analysis_zone(self):
        document = {
            "hourly": {
                "time": ["2026-11-08T16:00"], "temperature_2m": [11.0],
                "dew_point_2m": [8.0], "relative_humidity_2m": [70],
                "wind_speed_10m": [3.0],
            }
        }
        rows = parse.weather_hours(document, "f", lat=1.0, lon=2.0, zone=PACIFIC)
        self.assertEqual(rows[0]["ts"], datetime(2026, 11, 9, 0, 0, tzinfo=timezone.utc))

    def test_a_body_without_hourly_is_an_error(self):
        with self.assertRaises(parse.ParseError):
            parse.weather_hours({"error": True}, "f", lat=1.0, lon=2.0, zone=PACIFIC)


class UrlAndPathTests(unittest.TestCase):
    def setUp(self):
        self.item = weather.Wanted(lat=37.8, lon=-122.4, month=date(2026, 11, 1),
                                   tier=weather.TIER_ARCHIVE)

    def test_the_archive_request_is_exactly_this(self):
        url = weather.build_url(
            "https://archive.test/archive", self.item,
            timezone_name="America/Los_Angeles", today=date(2026, 12, 1),
        )
        self.assertIn("latitude=37.8", url)
        self.assertIn("longitude=-122.4", url)
        self.assertIn("start_date=2026-11-01", url)
        self.assertIn("end_date=2026-11-30", url)          # the whole month
        self.assertIn("timezone=America%2FLos_Angeles", url)
        self.assertIn("timeformat=unixtime", url)
        self.assertIn("temperature_2m", url)
        self.assertNotIn("past_days", url)

    def test_the_recent_request_asks_for_past_days(self):
        item = weather.Wanted(lat=37.8, lon=-122.4, month=date(2026, 11, 1),
                              tier=weather.TIER_RECENT)
        url = weather.build_url("https://forecast.test/f", item,
                                timezone_name="UTC", today=date(2026, 11, 5))
        self.assertIn("past_days=", url)
        self.assertIn("forecast_days=0", url)
        self.assertNotIn("start_date", url)

    def test_the_month_file_is_one_decimal_always(self):
        path = weather.month_path("/raw", 37.8, -122.4, date(2026, 11, 1))
        self.assertEqual(path, Path("/raw/weather/37.8_-122.4/2026-11.json"))
        recent = weather.month_path("/raw", 0.0, 5.0, date(2026, 11, 1), weather.TIER_RECENT)
        self.assertEqual(recent, Path("/raw/weather_recent/0.0_5.0/2026-11.json"))


class PlanTests(unittest.TestCase):
    """Which requests are worth making -- one condition per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw = Path(self.tmp.name)
        self.row = {
            "lat": 37.8, "lon": -122.4, "month": date(2026, 11, 1),
            "last_outcome": None, "last_attempt_at": None,
        }
        self.now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)

    def plan(self, rows, **kwargs):
        options = dict(now=self.now, today=date(2026, 11, 20),
                       retry_after_hours=6, recent_days=7)
        options.update(kwargs)
        return weather.plan(rows, self.raw, **options)

    def test_a_month_with_no_file_and_no_attempt_is_wanted(self):
        wanted = self.plan([self.row])
        self.assertEqual(len(wanted), 1)
        self.assertEqual(wanted[0].tier, weather.TIER_ARCHIVE)

    def test_an_existing_archive_file_is_not_wanted(self):
        path = weather.month_path(self.raw, 37.8, -122.4, date(2026, 11, 1))
        path.parent.mkdir(parents=True)
        path.write_text("{}")
        self.assertEqual(self.plan([self.row]), [])

    def cached(self, **row):
        path = weather.month_path(self.raw, 37.8, -122.4, date(2026, 11, 1))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
        return {**self.row, **row}

    def test_a_month_cached_while_it_was_running_is_fetched_again(self):
        # Fetched on Nov 2 for a Nov 1 run; a Nov 15 run must not be stuck without.
        row = self.cached(last_outcome="fetched",
                          last_attempt_at=datetime(2026, 11, 2, 12, tzinfo=timezone.utc))
        wanted = self.plan([row])
        self.assertEqual([(w.month, w.tier) for w in wanted],
                         [(date(2026, 11, 1), weather.TIER_ARCHIVE)])

    def test_that_refetch_waits_out_the_backoff(self):
        row = self.cached(last_outcome="fetched",
                          last_attempt_at=self.now - timedelta(hours=5))
        self.assertEqual(self.plan([row]), [])

    def test_a_month_fetched_after_it_settled_is_final(self):
        # Nov 30 + 7 days = Dec 7; a Dec 8 fetch is the last one ever needed.
        row = self.cached(last_outcome="fetched",
                          last_attempt_at=datetime(2026, 12, 8, 12, tzinfo=timezone.utc))
        later = datetime(2027, 3, 1, tzinfo=timezone.utc)
        self.assertEqual(self.plan([row], now=later, today=later.date()), [])

    def test_a_failed_refetch_after_settling_does_not_count_as_final(self):
        # The file is from mid-month; only the failed attempt is late.
        row = self.cached(last_outcome="failed",
                          last_attempt_at=datetime(2026, 12, 8, 12, tzinfo=timezone.utc))
        later = datetime(2026, 12, 9, tzinfo=timezone.utc)
        wanted = self.plan([row], now=later, today=later.date())
        self.assertEqual([w.tier for w in wanted], [weather.TIER_ARCHIVE])

    def test_a_recent_pending_month_waits_out_the_backoff(self):
        row = {**self.row, "last_outcome": "pending",
               "last_attempt_at": self.now - timedelta(hours=1)}
        self.assertEqual(self.plan([row]), [])

    def test_after_the_backoff_a_recent_pending_month_uses_the_forecast_api(self):
        row = {**self.row, "last_outcome": "pending",
               "last_attempt_at": self.now - timedelta(hours=7)}
        wanted = self.plan([row])
        self.assertEqual(len(wanted), 1)
        self.assertEqual(wanted[0].tier, weather.TIER_RECENT)

    def test_an_old_pending_month_never_asks_the_forecast_api(self):
        row = {**self.row, "month": date(2026, 1, 1), "last_outcome": "pending",
               "last_attempt_at": self.now - timedelta(hours=7)}
        wanted = self.plan([row])
        self.assertEqual([item.tier for item in wanted], [weather.TIER_ARCHIVE])

    def test_a_rejected_request_is_never_retried(self):
        row = {**self.row, "last_outcome": "rejected",
               "last_attempt_at": self.now - timedelta(days=30)}
        self.assertEqual(self.plan([row]), [])


class FromMonthTests(unittest.TestCase):
    """``--since``: whole months, from the one that contains the date."""

    ROWS = [{"month": date(2025, m, 1)} for m in (4, 5, 6, 7)]

    def test_none_keeps_everything(self):
        self.assertEqual(weather.from_month(self.ROWS, None), self.ROWS)

    def test_a_mid_month_date_keeps_its_own_month(self):
        kept = weather.from_month(self.ROWS, date(2025, 6, 15))
        self.assertEqual([row["month"].month for row in kept], [6, 7])


class FetchTests(unittest.TestCase):
    """The real ``fetch`` against a stub server, and the file it writes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw = Path(self.tmp.name)
        self.settings = WeatherSettings.from_env(
            {"WEATHER_BASE_URL": "http://127.0.0.1:1/archive", "WEATHER_TIMEOUT_S": "2"}
        )

    def test_a_good_response_is_written_verbatim(self):
        document = payload([12.4, 13.0])
        body = json.dumps(document).encode()
        with StubServer(lambda request: (200, body)) as stub:
            item = weather.Wanted(37.8, -122.4, date(2026, 11, 1), weather.TIER_ARCHIVE)
            url = weather.build_url(stub.url, item, timezone_name="UTC",
                                    today=date(2026, 12, 1))
            fetched = weather.fetch(url, timeout_s=2)
            self.assertEqual(json.loads(fetched), document)
            outcome = weather.run_wanted(self.raw, item, fetched, zone=PACIFIC)
            self.assertEqual(outcome, "fetched")
            path = weather.month_path(self.raw, 37.8, -122.4, date(2026, 11, 1))
            self.assertEqual(json.loads(path.read_text()), document)
            self.assertEqual(stub.requests[0].path.split("?")[0], "/")

    def test_an_all_null_month_is_pending_and_writes_no_file(self):
        item = weather.Wanted(37.8, -122.4, date(2026, 11, 1), weather.TIER_ARCHIVE)
        outcome = weather.run_wanted(
            self.raw, item, json.dumps(payload([None, None])).encode(), zone=PACIFIC
        )
        self.assertEqual(outcome, "pending")
        self.assertFalse(weather.month_path(self.raw, 37.8, -122.4, date(2026, 11, 1)).exists())

    def test_a_4xx_is_rejected_and_a_500_is_failed(self):
        with StubServer(lambda request: (404, b"")) as stub:
            with self.assertRaises(weather.WeatherError) as caught:
                weather.fetch(f"{stub.url}/archive?x=1", timeout_s=2)
            self.assertEqual(caught.exception.kind, "rejected")
        with StubServer(lambda request: (503, b"")) as stub:
            with self.assertRaises(weather.WeatherError) as caught:
                weather.fetch(f"{stub.url}/archive?x=1", timeout_s=2)
            self.assertEqual(caught.exception.kind, "failed")


class WarmClauseTests(unittest.TestCase):
    """The briefing's optional clause: at the threshold, and one degree below it."""

    row = {"warm_temperature_c": 24, "warm_dew_point_c": 18}

    def test_at_the_threshold_it_says_warm(self):
        self.assertEqual(warm_clause({**self.row, "temperature_c": 24.0}), "warm: 24 °C")

    def test_a_degree_cooler_says_nothing(self):
        self.assertIsNone(warm_clause({**self.row, "temperature_c": 23.0}))

    def test_a_muggy_day_adds_the_dew_point(self):
        clause = warm_clause(
            {**self.row, "temperature_c": 26.0, "dew_point_c": 18.0}
        )
        self.assertEqual(clause, "warm: 26 °C, dew 18 °C")

    def test_no_weather_yet_says_nothing(self):
        self.assertIsNone(warm_clause({**self.row, "temperature_c": None}))
        self.assertIsNone(warm_clause(None))


class GateTests(unittest.TestCase):
    """``heat.classify``: four conditions, each with its own reason."""

    good = dict(n_runs=30, spread=10.0, ci_low=-0.4, ci_high=-0.1,
                min_runs=25, min_spread=4.0)

    def test_the_good_case_is_on(self):
        self.assertEqual(heat.classify(**self.good), (True, "ok"))

    def test_too_few_runs(self):
        self.assertEqual(heat.classify(**{**self.good, "n_runs": 24}),
                         (False, "too few runs"))

    def test_not_enough_spread(self):
        self.assertEqual(heat.classify(**{**self.good, "spread": 3.9}),
                         (False, "not enough spread"))

    def test_an_interval_covering_zero_is_not_significant(self):
        self.assertEqual(
            heat.classify(**{**self.good, "ci_low": -0.2, "ci_high": 0.3}),
            (False, "slope not significant"),
        )

    def test_a_positive_significant_slope_switches_the_adjustment_off(self):
        self.assertEqual(
            heat.classify(**{**self.good, "ci_low": 0.1, "ci_high": 0.4}),
            (False, "slope not negative"),
        )

    def test_the_first_failing_condition_names_the_reason(self):
        # n_runs is checked first, so both being wrong still says "too few runs".
        self.assertEqual(
            heat.classify(**{**self.good, "n_runs": 1, "spread": 0.0}),
            (False, "too few runs"),
        )

    def test_a_sentence_for_a_row_that_is_off(self):
        row = heat._unfitted("efficiency", {"reference_value": 10.0, "detrend_days": 30.0})
        self.assertIn("adjustment off", row.sentence())
        self.assertFalse(row.gate_on)
        with self.assertRaises(Exception):
            row.slope = 1.0  # frozen
