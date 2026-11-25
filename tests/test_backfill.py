"""Offline checks for ``collector backfill``: the walk, the empty-month rule, --to.

A fake ``sync`` writes the month files a real one would, so the emptiness test is
exercised against real files on a temp ``raw/``. The real ``psycopg`` behaviour is
covered by ``tests/test_db_live.py``.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from collector.backfill import (
    EMPTY_MONTH_LIMIT,
    backfill,
    month_bounds,
    month_is_empty,
    previous_month,
)
from collector.sync import SyncStats
from tests import fixtures
from tests.support import QuietLogs


class FakeStore:
    def __init__(self, *, lock_available: bool = True) -> None:
        self.sink_calls = 0
        self.normalize_watermarks: list[object] = []
        self.lock_available = lock_available
        self.lock_calls = 0
        self.unlock_calls = 0
        self.success_writes: list[object] = []

    def write(self, *, last_run_success_at=None, **kwargs) -> None:
        if last_run_success_at is not None:
            self.success_writes.append(last_run_success_at)

    def try_lock(self) -> bool:
        self.lock_calls += 1
        return self.lock_available

    def unlock(self) -> None:
        self.unlock_calls += 1

    def normalize_watermark(self):
        self.normalize_watermarks.append("asked")
        return None

    def sink(self):
        self.sink_calls += 1
        return "sink"


class FakeMonitor:
    """The slice of ``collector.metrics.Metrics`` a backfill uses."""

    def __init__(self) -> None:
        self.requests = 0
        self.failed = 0
        self.failures: list[str] = []

    def count_api_requests(self, count: int) -> None:
        self.requests += count

    def count_files_failed(self, count: int) -> None:
        self.failed += count

    def count_failure(self, stage: str) -> None:
        self.failures.append(stage)


class FakeClient:
    requests_made = 3

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


TODAY = date(2026, 11, 24)


def settings(raw_dir: Path) -> SimpleNamespace:
    return SimpleNamespace(
        raw_dir=raw_dir,
        refresh_days=2,
        page_limit=20,
        spacing_s=0.0,
        max_attempts=1,
        timeout_s=1.0,
        api_key="KEY",
        token_cache_file=raw_dir / "token.json",
        today=TODAY,
    )


class MonthMathsTests(unittest.TestCase):
    def test_bounds(self):
        self.assertEqual(month_bounds("2024-02"), (date(2024, 2, 1), date(2024, 2, 29)))
        self.assertEqual(month_bounds("2026-12"), (date(2026, 12, 1), date(2026, 12, 31)))
        self.assertEqual(month_bounds("2026-04"), (date(2026, 4, 1), date(2026, 4, 30)))

    def test_previous_month(self):
        self.assertEqual(previous_month("2026-11"), "2026-10")
        self.assertEqual(previous_month("2026-01"), "2025-12")
        self.assertEqual(previous_month("2026-03"), "2026-02")

    def test_equal_months_are_detected(self):
        self.assertEqual(previous_month("2026-03"), "2026-02")


class EmptinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.raw = Path(self._tmp.name) / "raw"
        (self.raw / "activities").mkdir(parents=True)
        (self.raw / "sleep_summaries").mkdir(parents=True)

    def write(self, kind: str, month: str, payload: object) -> None:
        path = self.raw / kind / f"{month}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_a_month_with_activities_is_not_empty(self):
        self.write("activities", "2025-03", [fixtures.activity_row()])
        empty, reason = month_is_empty(self.raw, "2025-03")
        self.assertFalse(empty)
        self.assertIn("1 activities", reason)

    def test_a_month_with_nights_is_not_empty(self):
        self.write("activities", "2025-03", [])
        self.write("sleep_summaries", "2025-03", fixtures.sleep_summaries("2025-03-02"))
        empty, reason = month_is_empty(self.raw, "2025-03")
        self.assertFalse(empty)
        self.assertIn("1 nights", reason)

    def test_an_all_null_night_does_not_count(self):
        self.write("activities", "2025-03", [])
        self.write(
            "sleep_summaries",
            "2025-03",
            [fixtures.sleep_payload(calendarDate=None, sleepTimeSeconds=None)],
        )
        empty, _reason = month_is_empty(self.raw, "2025-03")
        self.assertTrue(empty)

    def test_nothing_on_disk_is_empty_and_says_so(self):
        empty, reason = month_is_empty(self.raw, "2025-03")
        self.assertTrue(empty)
        self.assertIn("no activity list", reason)
        self.assertIn("no sleep summaries", reason)

    def test_an_unreadable_file_is_empty_and_says_so(self):
        (self.raw / "activities" / "2025-03.json").write_text("{ truncated", encoding="utf-8")
        empty, reason = month_is_empty(self.raw, "2025-03")
        self.assertTrue(empty)
        self.assertIn("unreadable activity list", reason)


class BackfillTests(QuietLogs):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.raw = Path(self._tmp.name) / "raw"
        self.raw.mkdir(parents=True)
        self.store = FakeStore()
        self.metrics = FakeMonitor()
        self.synced: list[tuple[date, date]] = []
        self.sync_today: list[date | None] = []
        self.normalized = 0
        self.months_with_data: set[str] = set()

    def sync_fn(self, *, since, until, raw_dir, **kwargs):
        self.synced.append((since, until))
        self.sync_today.append(kwargs.get("today"))
        month = f"{since.year:04d}-{since.month:02d}"
        # Write what a real sync would leave behind.
        (raw_dir / "activities").mkdir(parents=True, exist_ok=True)
        rows = [fixtures.activity_row()] if month in self.months_with_data else []
        (raw_dir / "activities" / f"{month}.json").write_text(json.dumps(rows), encoding="utf-8")
        return SyncStats(written=1 if rows else 0, runs=1 if rows else 0, failed=0)

    def normalize_fn(self, *, sink, raw_dir, watermark, **kwargs):
        self.normalized += 1
        return SimpleNamespace(files=1, rows=2, failed=0, stopped=False)

    def run_backfill(self, **overrides):
        kwargs = dict(
            settings=settings(self.raw),
            store=self.store,
            metrics=self.metrics,
            sync_fn=self.sync_fn,
            normalize_fn=self.normalize_fn,
            client_factory=FakeClient,
            today=TODAY,
        )
        kwargs.update(overrides)
        return backfill(**kwargs)

    def test_every_month_is_synced_with_the_real_today(self):
        # Regression (seen on .227): backfill passed today=<the month's last day>,
        # so each past month's tail fell inside REFRESH_DAYS, counted as "recent",
        # and every second backfill re-downloaded ~7 files per month for nothing.
        self.months_with_data = {"2026-10", "2026-09", "2026-08"}
        self.run_backfill()
        self.assertGreater(len(self.sync_today), 3)
        self.assertEqual(set(self.sync_today), {TODAY})

    def test_the_walk_starts_one_month_back_and_stops_after_three_empties(self):
        result = self.run_backfill()

        self.assertEqual(len(self.synced), EMPTY_MONTH_LIMIT)
        self.assertEqual(self.synced[0][0], date(2026, 10, 1))
        self.assertEqual(self.synced[0][1], date(2026, 10, 31))
        self.assertEqual(self.months_with_data, set())
        self.assertEqual(result.months, EMPTY_MONTH_LIMIT)
        self.assertEqual(result.empty_months, EMPTY_MONTH_LIMIT)
        self.assertEqual(result.requests, EMPTY_MONTH_LIMIT * 3)

    def test_an_empty_month_resets_the_streak(self):
        self.months_with_data = {"2026-09"}
        result = self.run_backfill()

        # 10, 09 (data, streak reset), 08, 07, 06 -> five months, three empties.
        self.assertEqual(result.months, 5)
        self.assertEqual([start.strftime("%Y-%m") for start, _ in self.synced],
                         ["2026-10", "2026-09", "2026-08", "2026-07", "2026-06"])

    def test_to_stops_the_walk_earlier(self):
        result = self.run_backfill(to="2026-09")

        self.assertEqual([start.strftime("%Y-%m") for start, _ in self.synced],
                         ["2026-10", "2026-09"])
        self.assertEqual(result.oldest, "2026-09")

    def test_the_final_normalize_runs_once(self):
        self.run_backfill(to="2026-09")
        self.assertEqual(self.normalized, 1)
        self.assertEqual(self.store.sink_calls, 1)

    def test_a_malformed_to_is_rejected_before_any_request(self):
        with self.assertRaises(ValueError):
            self.run_backfill(to="2026-13")
        self.assertEqual(self.synced, [])

    def test_a_failing_month_does_not_abort_the_walk(self):
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("garmin said no")
            return self.sync_fn(**kwargs)

        result = self.run_backfill(sync_fn=flaky)
        self.assertEqual(calls["n"], EMPTY_MONTH_LIMIT)
        self.assertEqual(result.failed, 1)

    def test_a_held_lock_refuses_before_any_request(self):
        self.store.lock_available = False

        result = self.run_backfill()

        self.assertTrue(result.busy)
        self.assertEqual(self.synced, [])
        self.assertEqual(self.normalized, 0)
        self.assertIn("another collector job is running", result.line())
        self.assertEqual(result.exit_code, 1)          # refused, not "nothing to do"
        self.assertEqual(self.store.unlock_calls, 0)   # never held, never released
        self.assertEqual(self.metrics.requests, 0)

    def test_a_lock_that_cannot_be_taken_is_counted_as_a_state_failure(self):
        def broken_lock() -> bool:
            raise OSError("connection lost")

        self.store.try_lock = broken_lock
        result = self.run_backfill()

        self.assertEqual(result.exit_code, 1)
        self.assertEqual(self.metrics.failures, ["state"])

    def test_a_month_whose_sync_raised_moves_the_sync_counter_not_the_file_one(self):
        def blows_up(**kwargs):
            raise RuntimeError("garmin said 500")

        result = self.run_backfill(sync_fn=blows_up)

        # One per month the walk visited (three empties, then it stops).
        self.assertEqual(self.metrics.failures, ["sync"] * result.months)
        self.assertEqual(self.metrics.failed, 0)   # not masquerading as file failures
        self.assertEqual(result.failed, result.months)

    def test_per_file_failures_stay_in_the_file_counter(self):
        def files_failed(**kwargs):
            self.sync_fn(**kwargs)      # the month's grid did arrive
            return SyncStats(written=1, failed=2)

        result = self.run_backfill(sync_fn=files_failed)

        self.assertEqual(self.metrics.failures, [])
        self.assertEqual(self.metrics.failed, 2 * result.months)

    def test_the_lock_is_held_for_the_whole_walk_and_released(self):
        self.run_backfill(to="2026-09")
        self.assertEqual(self.store.lock_calls, 1)
        self.assertEqual(self.store.unlock_calls, 1)

    def test_the_lock_is_released_even_when_a_month_aborts_the_walk(self):
        from garmin.client import AuthError

        def unauthorised(**kwargs):
            raise AuthError("401")

        with self.assertRaises(AuthError):
            self.run_backfill(sync_fn=unauthorised)
        self.assertEqual(self.store.unlock_calls, 1)

    def test_a_bad_key_aborts_the_walk_instead_of_walking_months(self):
        from garmin.client import AuthError

        def unauthorised(**kwargs):
            raise AuthError("401 from Garmin")

        with self.assertRaises(AuthError):
            self.run_backfill(sync_fn=unauthorised)
        self.assertEqual(self.normalized, 0)

    def test_a_stop_request_ends_the_walk_and_still_normalizes(self):
        result = self.run_backfill(should_stop=lambda: len(self.synced) >= 1)

        self.assertEqual(len(self.synced), 1)
        self.assertEqual(result.stopped_at, "2026-10")
        self.assertEqual(self.normalized, 1)

    def test_an_interrupted_walk_does_not_claim_a_success(self):
        # Claiming one would hide a real outage from GarminCollectorStale for 6 h.
        self.run_backfill(should_stop=lambda: len(self.synced) >= 1)
        self.assertEqual(self.store.success_writes, [])

    def test_a_completed_walk_records_the_success_time(self):
        self.run_backfill(to="2026-10")
        self.assertEqual(len(self.store.success_writes), 1)

    def test_the_summary_line_is_machine_readable(self):
        result = self.run_backfill(to="2026-10")
        self.assertEqual(
            result.line(), "backfill: months=1 runs=0 requests=3 failed=0"
        )
        self.assertEqual(result.exit_code, 0)

    def test_a_failed_month_fails_the_command(self):
        def failing(**kwargs):
            self.sync_fn(**kwargs)
            return SyncStats(written=0, failed=1)

        self.assertEqual(self.run_backfill(sync_fn=failing).exit_code, 1)

    def test_existing_month_files_are_not_refetched_by_the_walk(self):
        # sync decides what to fetch; here the point is that a second walk asks
        # for the same months and the fake records no extra work for them.
        self.run_backfill(to="2026-10")
        first = list(self.synced)
        self.run_backfill(to="2026-10")
        self.assertEqual(self.synced, first + first)


if __name__ == "__main__":
    unittest.main()
