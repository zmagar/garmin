"""Offline checks for ``collector.normalize``: file walking, the incremental
rules and the two correctness guarantees Phase 2 has to keep.

The database is replaced by :class:`FakeSink`, so this runs with the standard
library only -- no Postgres, no psycopg, no network. Every payload comes from
``tests/fixtures.py`` and is invented; no real health data is used.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from collector.normalize import TABLES, run
from collector.parse import ParseError
from tests import fixtures
from tests.support import QuietLogs


class FakeSink:
    """In-memory stand-in for ``collector.db.DbSink``.

    It records every upsert call per run, so a test can assert exactly which
    tables were written and with what values, and it only counts a row as
    changed when its content differs -- the same rule the real
    ``WHERE ... IS DISTINCT FROM`` upsert enforces.
    """

    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple, dict]] = {name: {} for name in TABLES}
        self.calls: list[tuple[str, list[dict]]] = []
        self.pruned: list[tuple[str, dict, object, int]] = []
        self.transactions = 0
        self._in_transaction = False

    @contextlib.contextmanager
    def transaction(self):
        self.transactions += 1
        self._in_transaction = True
        try:
            yield
        finally:
            self._in_transaction = False

    def upsert(self, table, columns, key, rows) -> int:
        if not self._in_transaction:
            raise AssertionError(f"{table}: upsert outside a transaction")
        changed = 0
        recorded: list[dict] = []
        for row in rows:
            values = {column: row[column] for column in columns}
            recorded.append(values)
            identity = tuple(values[column] for column in key)
            if self.tables[table].get(identity) == values:
                continue
            self.tables[table][identity] = values
            changed += 1
        self.calls.append((table, recorded))
        return changed

    def prune(self, table, where, above=None) -> int:
        if not self._in_transaction:
            raise AssertionError(f"{table}: prune outside a transaction")
        if not where:
            raise AssertionError("refusing to prune without a condition")
        removed = 0
        for identity, values in list(self.tables[table].items()):
            if any(values[column] != value for column, value in where.items()):
                continue
            if above is not None and not values[above[0]] > above[1]:
                continue
            del self.tables[table][identity]
            removed += 1
        if removed:
            self.pruned.append((table, dict(where), above, removed))
        return removed

    # -- assertions helpers ------------------------------------------------

    def rows(self, table: str) -> list[dict]:
        return list(self.tables[table].values())

    def row(self, table: str, **key: object) -> dict:
        for values in self.tables[table].values():
            if all(values[column] == value for column, value in key.items()):
                return values
        raise AssertionError(f"no {table} row matching {key}; have {self.rows(table)}")

    def calls_for(self, table: str) -> list[list[dict]]:
        return [rows for name, rows in self.calls if name == table]

    def finish_run(self) -> None:
        self.calls.clear()
        self.pruned.clear()


class RawTree:
    """A throwaway ``raw/`` directory."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def write(self, relative: str, payload: object) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def write_text(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def touch(self, relative: str, when: datetime) -> None:
        stamp = when.timestamp()
        os.utime(self.root / relative, (stamp, stamp))


def in_a_while(**offset: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(**offset)


class NormalizeTestCase(QuietLogs):
    def setUp(self) -> None:
        super().setUp()  # QuietLogs: this path logs deliberately
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "raw"
        self.tree = RawTree(self.root)
        self.sink = FakeSink()

    def load(self, **kwargs: object):
        return run(sink=self.sink, raw_dir=self.root, **kwargs)

    def write_month(self, *days: str, kinds=("daily_summaries", "body_battery", "stress")):
        """Write the month files of every requested wellness source."""
        builders = {
            "daily_summaries": fixtures.daily_summaries,
            "body_battery": fixtures.body_battery,
            "stress": fixtures.stress,
        }
        for kind in kinds:
            self.tree.write(f"{kind}/2024-03.json", builders[kind](*days))


class ChangedByTableTests(NormalizeTestCase):
    """The per-table change counts the materialized-view refresh depends on."""

    def test_a_changed_table_is_reported(self):
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        stats = self.load()
        self.assertEqual(stats.changed_by_table, {"sleep_daily": 1})

    def test_a_second_run_reports_no_changes(self):
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        self.load()
        stats = self.load()
        self.assertEqual(stats.changed_by_table, {})

    def test_the_per_table_counts_add_up_to_the_total(self):
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        self.tree.write("sleep/2024-03-05.json",
                        fixtures.sleep_payload(calendarDate="2024-03-05"))
        stats = self.load()
        self.assertEqual(sum(stats.changed_by_table.values()), stats.changed)
        self.assertEqual(stats.changed_by_table, {"sleep_daily": 2})

    def test_a_failed_file_contributes_nothing(self):
        self.tree.write_text("sleep/2024-03-04.json", "{ truncated")
        stats = self.load()
        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.changed_by_table, {})


class FullRunTests(NormalizeTestCase):
    def populate(self) -> None:
        self.tree.write(
            "activities/2024-03.json",
            [
                fixtures.activity_row(),
                fixtures.activity_row(
                    activityId=41000000002,
                    activityType={"typeKey": "road_biking"},
                    elevationGain=None,
                ),
            ],
        )
        self.tree.write("activity/41000000001.json", fixtures.run_detail())
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        self.tree.write(
            "sleep_summaries/2024-03.json",
            [
                fixtures.sleep_payload(calendarDate="2024-03-04", sleepTimeSeconds=111),
                fixtures.sleep_payload(calendarDate="2024-03-05", sleepTimeSeconds=222),
            ],
        )
        self.tree.write("hrv_summaries/2024-03.json", fixtures.hrv_summaries("2024-03-04"))
        self.write_month("2024-03-04")

    def test_every_source_lands_in_its_table(self):
        self.populate()
        stats = self.load()
        self.assertEqual(stats.failed, 0)
        self.assertEqual(len(self.sink.rows("activities")), 2)
        self.assertEqual(len(self.sink.rows("runs")), 1)
        self.assertEqual(len(self.sink.rows("sleep_daily")), 2)
        self.assertEqual(len(self.sink.rows("hrv_daily")), 1)
        self.assertEqual(len(self.sink.rows("wellness_daily")), 1)
        self.assertEqual(stats.rows, 2 + 1 + 2 + 1 + 1)

    def test_the_per_day_night_comes_first_and_the_summary_fills_the_rest(self):
        self.populate()
        self.load()
        per_day = self.sink.row("sleep_daily", date=fixtures.day("2024-03-04"))
        self.assertEqual(per_day["total_s"], 28800)
        self.assertEqual(per_day["source_file"], "sleep/2024-03-04.json")
        summary = self.sink.row("sleep_daily", date=fixtures.day("2024-03-05"))
        self.assertEqual(summary["total_s"], 222)
        self.assertEqual(summary["source_file"], "sleep_summaries/2024-03.json")

    def test_a_run_takes_its_elevation_from_the_activity_list(self):
        self.populate()
        self.load()
        run_row = self.sink.row("runs", activity_id=fixtures.ACTIVITY_ID)
        self.assertEqual(run_row["elev_gain_m"], 22.5)
        self.assertEqual(
            run_row["source_file"],
            "activity/41000000001.json,activities/2024-03.json",
        )
        self.assertTrue(run_row["type_key"] == "running")
        self.assertFalse(run_row["indoor"])

    def test_every_source_unit_is_written_in_its_own_transaction(self):
        self.populate()
        stats = self.load()
        # 8 raw files: activity list, run detail, per-day sleep, sleep summaries,
        # HRV and the three wellness month files. The three wellness files are
        # one unit, so they share one transaction.
        self.assertEqual(stats.files, 8)
        self.assertEqual(self.sink.transactions, 6)

    def test_a_second_run_without_changes_writes_nothing(self):
        self.populate()
        first = self.load()
        self.assertGreater(first.changed, 0)
        self.sink.finish_run()
        second = self.load(watermark=datetime.now(timezone.utc))
        self.assertEqual((second.files, second.rows, second.changed), (0, 0, 0))
        self.assertEqual(self.sink.calls, [])

    def test_all_mode_rereads_everything_and_changes_nothing(self):
        self.populate()
        self.load()
        self.sink.finish_run()
        again = self.load(all_=True)
        self.assertGreater(again.files, 0)
        self.assertEqual(again.changed, 0)

    def test_a_missing_raw_directory_is_fatal(self):
        with self.assertRaises(ParseError):
            run(sink=self.sink, raw_dir=self.root / "nope")


class WellnessMonthTests(NormalizeTestCase):
    """A month is the unit of work: one changed file rebuilds all three together."""

    def test_only_stress_changed_keeps_resting_hr_and_body_battery(self):
        self.write_month("2024-03-04", "2024-03-05")
        self.load()
        before = self.sink.row("wellness_daily", date=fixtures.day("2024-03-04"))
        self.assertIsNotNone(before["resting_hr_bpm"])
        self.assertIsNotNone(before["body_battery_high"])

        self.sink.finish_run()
        watermark = datetime.now(timezone.utc)
        self.tree.touch("stress/2024-03.json", in_a_while(hours=1))
        stats = self.load(watermark=watermark)

        # All three files of the month were re-read, not just the changed one.
        self.assertEqual(stats.files, 3)
        self.assertEqual({table for table, _rows in self.sink.calls}, {"wellness_daily"})
        for rows in self.sink.calls_for("wellness_daily"):
            for row in rows:
                self.assertIsNotNone(row["resting_hr_bpm"])
                self.assertIsNotNone(row["body_battery_high"])
                self.assertIsNotNone(row["body_battery_low"])
                self.assertIsNotNone(row["avg_stress"])

        after = self.sink.row("wellness_daily", date=fixtures.day("2024-03-04"))
        self.assertEqual(after, before)
        # Nothing actually changed, so the database was not touched.
        self.assertEqual(stats.changed, 0)

    def test_an_unreadable_month_file_skips_the_whole_month(self):
        self.write_month("2024-03-04")
        self.tree.write_text("stress/2024-03.json", "{ this is not json")
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        stats = self.load()

        self.assertEqual(stats.failed, 1)
        self.assertEqual(self.sink.calls_for("wellness_daily"), [])
        # The rest of the run is unaffected.
        self.assertEqual(len(self.sink.rows("sleep_daily")), 1)

    def test_a_missing_source_only_nulls_its_own_columns(self):
        self.write_month("2024-03-04", kinds=("daily_summaries", "stress"))
        self.load()
        row = self.sink.row("wellness_daily", date=fixtures.day("2024-03-04"))
        self.assertIsNotNone(row["resting_hr_bpm"])
        self.assertIsNone(row["body_battery_high"])
        self.assertEqual(
            row["source_file"], "daily_summaries/2024-03.json,stress/2024-03.json"
        )


class SleepPrecedenceTests(NormalizeTestCase):
    """A per-day file owns its date: the summaries never overwrite it."""

    def test_re_reading_the_summaries_does_not_overwrite_a_per_day_file(self):
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        self.tree.write(
            "sleep_summaries/2024-03.json",
            [fixtures.sleep_payload(calendarDate="2024-03-04", sleepTimeSeconds=9999)],
        )
        self.load()
        self.assertEqual(
            self.sink.row("sleep_daily", date=fixtures.day("2024-03-04"))["total_s"], 28800
        )

        self.sink.finish_run()
        watermark = datetime.now(timezone.utc)
        self.tree.write(
            "sleep_summaries/2024-03.json",
            [fixtures.sleep_payload(calendarDate="2024-03-04", sleepTimeSeconds=7777)],
        )
        self.tree.touch("sleep_summaries/2024-03.json", in_a_while(hours=1))
        stats = self.load(watermark=watermark)

        self.assertEqual(stats.files, 1)  # the summaries were re-read...
        self.assertEqual(self.sink.calls_for("sleep_daily"), [])  # ...and wrote nothing
        stored = self.sink.row("sleep_daily", date=fixtures.day("2024-03-04"))
        self.assertEqual(stored["total_s"], 28800)
        self.assertEqual(stored["source_file"], "sleep/2024-03-04.json")

    def test_a_summary_entry_is_used_when_there_is_no_per_day_file(self):
        self.tree.write("sleep_summaries/2024-03.json", fixtures.sleep_summaries("2024-03-04"))
        self.load()
        stored = self.sink.row("sleep_daily", date=fixtures.day("2024-03-04"))
        self.assertEqual(stored["source_file"], "sleep_summaries/2024-03.json")

    def test_a_per_day_file_that_arrives_later_replaces_the_summary_row(self):
        self.tree.write(
            "sleep_summaries/2024-03.json",
            [fixtures.sleep_payload(calendarDate="2024-03-04", sleepTimeSeconds=9999)],
        )
        self.load()
        self.assertEqual(
            self.sink.row("sleep_daily", date=fixtures.day("2024-03-04"))["total_s"], 9999
        )

        watermark = datetime.now(timezone.utc)
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        self.tree.touch("sleep/2024-03-04.json", in_a_while(minutes=5))
        self.load(watermark=watermark)

        stored = self.sink.row("sleep_daily", date=fixtures.day("2024-03-04"))
        self.assertEqual(stored["total_s"], 28800)
        self.assertEqual(stored["source_file"], "sleep/2024-03-04.json")


class FailureTests(NormalizeTestCase):
    def test_an_unreadable_file_is_counted_and_the_run_continues(self):
        self.tree.write_text("hrv_summaries/2024-03.json", "{ truncated")
        self.tree.write("sleep/2024-03-04.json", fixtures.sleep_payload())
        stats = self.load()
        self.assertEqual(stats.failed, 1)
        self.assertEqual(len(self.sink.rows("sleep_daily")), 1)

    def test_a_payload_of_the_wrong_shape_is_counted_as_failed(self):
        self.tree.write("sleep_summaries/2024-03.json", {"data": []})
        stats = self.load()
        self.assertEqual(stats.failed, 1)
        self.assertEqual(self.sink.rows("sleep_daily"), [])

    def test_a_fit_file_named_after_no_activity_is_counted(self):
        self.tree.write_text("fit/not-an-id.fit", "irrelevant")
        stats = self.load()
        self.assertEqual(stats.failed, 1)


class SelectionTests(NormalizeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tree.write(
            "activities/2024-03.json",
            [
                fixtures.activity_row(),
                fixtures.activity_row(
                    activityId=41000000003,
                    beginTimestamp=1709740800000,  # 2024-03-06
                    startTimeGMT="2024-03-06 15:30:00",
                ),
            ],
        )

    def test_since_keeps_only_the_later_rows(self):
        stats = self.load(since=fixtures.day("2024-03-06"))
        self.assertEqual(stats.failed, 0)
        self.assertEqual(
            [row["activity_id"] for row in self.sink.rows("activities")],
            [41000000003],
        )

    def test_only_files_touched_after_the_watermark_are_read(self):
        self.load()
        self.assertEqual(len(self.sink.rows("activities")), 2)
        self.sink.finish_run()
        watermark = datetime.now(timezone.utc)
        before = self.sink.transactions
        self.tree.touch("activities/2024-03.json", in_a_while(hours=1))
        stats = self.load(watermark=watermark)
        self.assertEqual(stats.files, 1)
        self.assertEqual(self.sink.transactions - before, 1)

    def test_the_run_index_is_rebuilt_even_when_the_list_is_not_reread(self):
        # The elevation fallback must survive an incremental run that only sees
        # the detail file: the activity-list index is rebuilt every time.
        self.tree.write("activity/41000000001.json", fixtures.run_detail())
        self.load()
        self.assertEqual(
            self.sink.row("runs", activity_id=fixtures.ACTIVITY_ID)["elev_gain_m"], 22.5
        )

        self.sink.finish_run()
        watermark = datetime.now(timezone.utc)
        self.tree.touch("activity/41000000001.json", in_a_while(hours=1))
        self.load(watermark=watermark)
        rewritten = self.sink.calls_for("runs")
        self.assertEqual(len(rewritten), 1)
        self.assertEqual(rewritten[0][0]["elev_gain_m"], 22.5)
        self.assertEqual(
            self.sink.row("runs", activity_id=fixtures.ACTIVITY_ID)["elev_gain_m"], 22.5
        )


class StaleRowTests(NormalizeTestCase):
    """A re-read source is authoritative for the rows it owns."""

    def test_a_detail_that_is_no_longer_a_run_removes_its_row(self):
        self.tree.write("activity/41000000001.json", fixtures.run_detail())
        self.load()
        self.assertEqual(len(self.sink.rows("runs")), 1)

        self.sink.finish_run()
        watermark = datetime.now(timezone.utc)
        self.tree.write(
            "activity/41000000001.json",
            fixtures.run_detail(activityTypeDTO={"typeKey": "road_biking"}),
        )
        self.tree.touch("activity/41000000001.json", in_a_while(hours=1))
        stats = self.load(watermark=watermark)

        self.assertEqual(self.sink.rows("runs"), [])
        self.assertEqual(stats.removed, 1)
        self.assertEqual(self.sink.pruned[0][0], "runs")

    def test_since_never_prunes_a_run_row_it_filtered_out(self):
        self.tree.write("activity/41000000001.json", fixtures.run_detail())
        self.load()
        self.sink.finish_run()
        watermark = datetime.now(timezone.utc)
        self.tree.touch("activity/41000000001.json", in_a_while(hours=1))
        self.load(watermark=watermark, since=fixtures.day("2024-04-01"))
        self.assertEqual(len(self.sink.rows("runs")), 1)  # still there
        self.assertEqual(self.sink.pruned, [])


class FitPruneTests(NormalizeTestCase):
    """A re-read FIT is authoritative for its own lap and sample rows."""

    def lap(self, lap_no: int) -> dict:
        return {
            "activity_id": fixtures.ACTIVITY_ID,
            "lap_no": lap_no,
            "start_time": None,
            "elapsed_s": 60.0,
            "duration_s": 60.0,
            "distance_m": 250.0,
            "avg_hr_bpm": 140,
            "max_hr_bpm": 150,
            "avg_speed_m_per_s": 2.5,
            "max_speed_m_per_s": 3.0,
            "avg_pace_s_per_km": 400.0,
            "avg_cadence_spm": 160,
            "max_cadence_spm": 170,
            "avg_power_w": 300.0,
            "max_power_w": 320.0,
            "total_ascent_m": None,
            "total_descent_m": None,
            "source_file": "fit/41000000001.fit",
        }

    def sample(self, t_s: int) -> dict:
        return {
            "activity_id": fixtures.ACTIVITY_ID,
            "t_s": t_s,
            "hr_bpm": 140,
            "speed_m_per_s": 2.5,
            "cadence_spm": 160,
            "distance_m": float(t_s),
            "power_w": 300,
            "altitude_m": None,
            "source_file": "fit/41000000001.fit",
        }

    def parse_returning(self, laps: int, samples: list[int]):
        payload = ([self.lap(number) for number in range(1, laps + 1)],
                   [self.sample(t_s) for t_s in samples])
        return mock.patch("collector.parse.parse_fit", lambda *a, **k: payload)

    def test_a_shorter_fit_removes_the_rows_it_no_longer_has(self):
        self.tree.write_text("fit/41000000001.fit", "fake fit bytes")
        with self.parse_returning(3, [0, 5, 10, 15]):
            self.load()
        self.assertEqual(len(self.sink.rows("run_laps")), 3)
        self.assertEqual(len(self.sink.rows("run_samples")), 4)

        self.sink.finish_run()
        watermark = datetime.now(timezone.utc)
        self.tree.touch("fit/41000000001.fit", in_a_while(hours=1))
        with self.parse_returning(2, [0, 5]):
            stats = self.load(watermark=watermark)

        self.assertEqual(sorted(row["lap_no"] for row in self.sink.rows("run_laps")), [1, 2])
        self.assertEqual(sorted(row["t_s"] for row in self.sink.rows("run_samples")), [0, 5])
        self.assertEqual(stats.removed, 3)  # one lap + two samples
        self.assertEqual(
            [(table, where, above) for table, where, above, _n in self.sink.pruned],
            [
                ("run_laps", {"activity_id": fixtures.ACTIVITY_ID}, ("lap_no", 2)),
                ("run_samples", {"activity_id": fixtures.ACTIVITY_ID}, ("t_s", 5)),
            ],
        )

    def test_an_unchanged_fit_prunes_nothing(self):
        self.tree.write_text("fit/41000000001.fit", "fake fit bytes")
        with self.parse_returning(2, [0, 5]):
            self.load()
        self.sink.finish_run()
        with self.parse_returning(2, [0, 5]):
            stats = self.load(all_=True)
        self.assertEqual(stats.removed, 0)
        self.assertEqual(stats.changed, 0)
        self.assertEqual(self.sink.pruned, [])


class MissingSourceTests(NormalizeTestCase):
    def test_a_missing_month_file_nulls_only_its_columns_and_warns(self):
        self.write_month("2024-03-04", kinds=("daily_summaries", "stress"))
        with self.assertLogs("collector.normalize", level="WARNING") as logs:
            self.load()
        self.assertTrue(any("body_battery" in line for line in logs.output), logs.output)
        row = self.sink.row("wellness_daily", date=fixtures.day("2024-03-04"))
        self.assertIsNotNone(row["resting_hr_bpm"])
        self.assertIsNone(row["body_battery_high"])  # never a stale value

    def test_an_unreadable_month_file_is_fatal_for_that_month_only(self):
        self.write_month("2024-03-04")
        self.tree.write_text("body_battery/2024-03.json", "{}")
        self.load()
        self.assertEqual(self.sink.rows("wellness_daily"), [])


if __name__ == "__main__":
    unittest.main()


class WeatherLayoutTests(NormalizeTestCase):
    """Weather files sit one level down: ``raw/weather/<lat>_<lon>/<YYYY-MM>.json``.

    The first version globbed ``raw/weather/*.json`` and so never read one; found on
    .227 after the first real fetch left weather_hourly empty.
    """

    HOUR = int(datetime(2026, 11, 1, 16, tzinfo=timezone.utc).timestamp())

    def hours(self, temperature: float) -> dict:
        return {"hourly": {
            "time": [self.HOUR],
            "temperature_2m": [temperature],
            "dew_point_2m": [temperature - 4],
            "relative_humidity_2m": [75],
            "wind_speed_10m": [6.0],
        }}

    def test_a_month_file_under_its_position_directory_is_loaded(self):
        self.tree.write("weather/47.7_-122.0/2026-11.json", self.hours(9.0))
        stats = self.load(all_=True, only=("weather",))
        self.assertEqual(stats.failed, 0)
        row = self.sink.row("weather_hourly", lat=47.7, lon=-122.0)
        self.assertEqual(row["temperature_c"], 9.0)
        self.assertEqual(row["source_file"], "weather/47.7_-122.0/2026-11.json")

    def test_the_archive_is_read_after_the_recent_tier(self):
        self.tree.write("weather_recent/47.7_-122.0/2026-11.json", self.hours(8.0))
        self.tree.write("weather/47.7_-122.0/2026-11.json", self.hours(9.0))
        self.load(all_=True, only=("weather",))
        rows = self.sink.rows("weather_hourly")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["temperature_c"], 9.0)

    def test_a_file_directly_in_weather_is_not_a_month_file(self):
        # The old flat glob's only match; it names no position, so it is ignored.
        self.tree.write("weather/2026-11.json", self.hours(9.0))
        stats = self.load(all_=True, only=("weather",))
        self.assertEqual(stats.failed, 0)
        self.assertEqual(self.sink.rows("weather_hourly"), [])
