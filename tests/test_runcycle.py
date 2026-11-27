"""Offline checks for one ``collector run`` cycle: the window and the failure matrix.

No Garmin, no Postgres, no network: the stage functions, the store and the clock
are all injected. The real ``prometheus_client`` behaviour is pinned separately in
``tests/test_metrics.py``, and the real ``psycopg`` behaviour in
``tests/test_db_live.py``; here ``RecordingMetrics`` only records calls.
"""

from __future__ import annotations

import contextlib
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from collector import runcycle
from collector.metrics import STAGE_NORMALIZE, STAGE_STATE, STAGE_SYNC
from collector.runcycle import choose_since, run_cycle
from collector.sync import SyncStats
from tests.support import QuietLogs

TODAY = date(2026, 11, 24)


class RecordingMetrics:
    """Records what a cycle asked the metrics to do."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.counters = {
            "sync_failures": 0,
            "normalize_failures": 0,
            "state_failures": 0,
            "files_failed": 0,
            "api_requests": 0,
            "slots_skipped": 0,
        }

    def record_attempt(self, epoch: float) -> None:
        self.calls.append(("attempt", (epoch,)))

    def record_success(self, epoch: float) -> None:
        self.calls.append(("success", (epoch,)))

    def record_duration(self, seconds: float) -> None:
        self.calls.append(("duration", (round(seconds, 3),)))

    def count_failure(self, stage: str) -> None:
        self.calls.append(("failure", (stage,)))
        self.counters[f"{stage}_failures"] += 1

    def count_files_failed(self, count: int) -> None:
        if count > 0:
            self.calls.append(("files_failed", (count,)))
            self.counters["files_failed"] += count

    def count_api_requests(self, count: int) -> None:
        if count > 0:
            self.calls.append(("api_requests", (count,)))
            self.counters["api_requests"] += count

    def count_slots_skipped(self, count: int = 1) -> None:
        self.calls.append(("slots_skipped", (count,)))

    def set_latest_data(self, kind: str, epoch: float | None) -> None:
        self.calls.append(("latest", (kind, epoch)))

    def snapshot(self) -> dict[str, int]:
        return dict(self.counters)

    def restore(self, counters) -> None:  # pragma: no cover - not used here
        self.counters.update(counters)

    def named(self, name: str) -> list[tuple]:
        return [args for call, args in self.calls if call == name]


class FakeStore:
    """In-memory double for ``collector.db.DbStateStore``."""

    def __init__(self, *, last_successful_sync_date=None, counters=None, latest=None,
                 lock_available=True):
        self.state = SimpleNamespace(last_successful_sync_date=last_successful_sync_date)
        self.counters = counters or {}
        self.latest = latest if latest is not None else {"sleep": 1.0, "activity": 2.0}
        self.writes: list[dict] = []
        self.read_error: BaseException | None = None
        self.write_error: BaseException | None = None
        self.lock_available = lock_available
        self.lock_calls = 0
        self.unlock_calls = 0
        self.refreshed: list[frozenset[str]] = []

    def read(self):
        if self.read_error is not None:
            raise self.read_error
        return self.state.__class__(
            last_successful_sync_date=self.state.last_successful_sync_date
        )

    def write(self, *, last_successful_sync_date=None, counters=None,
              last_run_success_at=None) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.writes.append(
            {
                "last_successful_sync_date": last_successful_sync_date,
                "counters": dict(counters or {}),
                "last_run_success_at": last_run_success_at,
            }
        )

    def latest_data(self):
        return dict(self.latest)

    def normalize_watermark(self):
        return None

    def sink(self):
        return "sink"

    def try_lock(self) -> bool:
        self.lock_calls += 1
        return self.lock_available

    def unlock(self) -> None:
        self.unlock_calls += 1

    def refresh_views(self, changed_tables=(), *, force=False):
        self.refreshed.append(frozenset(changed_tables))
        return {"run_hr_drift": 0.01}


class FakeClient:
    def __init__(self, requests: int = 4) -> None:
        self._requests = requests

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def requests_made(self) -> int:
        return self._requests


def settings(**overrides) -> SimpleNamespace:
    values = dict(
        api_key="KEY",
        token_cache_file="/tmp/token.json",
        raw_dir="/tmp/raw",
        spacing_s=0.0,
        max_attempts=1,
        timeout_s=1.0,
        page_limit=20,
        refresh_days=2,
        today=TODAY,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class ChooseSinceTests(unittest.TestCase):
    def test_the_default_window_is_two_days(self):
        self.assertEqual(choose_since(TODAY, None), TODAY - timedelta(days=2))

    def test_a_recent_success_keeps_the_default_window(self):
        self.assertEqual(
            choose_since(TODAY, TODAY - timedelta(days=1)), TODAY - timedelta(days=2)
        )

    def test_an_outage_widens_the_window_to_one_day_before_the_last_success(self):
        self.assertEqual(
            choose_since(TODAY, TODAY - timedelta(days=9)), TODAY - timedelta(days=10)
        )

    def test_the_window_is_capped_at_sixty_two_days(self):
        self.assertEqual(
            choose_since(TODAY, TODAY - timedelta(days=400)), TODAY - timedelta(days=62)
        )

    def test_a_future_success_date_is_treated_as_today(self):
        self.assertEqual(
            choose_since(TODAY, TODAY + timedelta(days=5)), TODAY - timedelta(days=2)
        )


class CycleTestCase(QuietLogs):
    def setUp(self) -> None:
        super().setUp()
        self.metrics = RecordingMetrics()
        self.store = FakeStore(last_successful_sync_date=TODAY - timedelta(days=1))
        self.sync_calls: list[dict] = []
        self.normalize_calls: list[dict] = []
        self.normalize_stats = SimpleNamespace(failed=0, rows=10, stopped=False)
        self.sync_stats = SyncStats(written=3, runs=1, failed=0)
        self.clock_values = [
            datetime(2026, 11, 24, 17, 17, tzinfo=timezone.utc),
            datetime(2026, 11, 24, 17, 17, 30, tzinfo=timezone.utc),
        ]

    def clock(self) -> datetime:
        return self.clock_values.pop(0) if len(self.clock_values) > 1 else self.clock_values[0]

    def run_cycle(self, **overrides):
        kwargs = dict(
            settings=settings(),
            metrics=self.metrics,
            store_factory=lambda: contextlib.nullcontext(self.store),
            sync_fn=self.sync_fn,
            normalize_fn=self.normalize_fn,
            client_factory=FakeClient,
            clock=self.clock,
        )
        kwargs.update(overrides)
        return run_cycle(**kwargs)

    def sync_fn(self, **kwargs):
        self.sync_calls.append(kwargs)
        return self.sync_stats

    def normalize_fn(self, **kwargs):
        self.normalize_calls.append(kwargs)
        return self.normalize_stats


class CleanCycleTests(CycleTestCase):
    def test_a_clean_cycle_runs_both_stages_and_advances_the_window(self):
        result = self.run_cycle()

        self.assertTrue(result.success)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.since, TODAY - timedelta(days=2))
        self.assertEqual(len(self.sync_calls), 1)
        self.assertEqual(self.sync_calls[0]["since"], TODAY - timedelta(days=2))
        self.assertEqual(self.sync_calls[0]["until"], TODAY)
        self.assertEqual(len(self.normalize_calls), 1)
        self.assertEqual(self.normalize_calls[0]["sink"], "sink")

        self.assertEqual(self.store.writes[-1]["last_successful_sync_date"], TODAY)
        self.assertEqual(self.store.writes[-1]["counters"]["api_requests"], 4)
        self.assertEqual(self.metrics.named("success"), [(self.clock_values[0].timestamp(),)])
        self.assertEqual(self.metrics.named("attempt"), [(self.clock_values[0].timestamp(),)])
        self.assertEqual(self.metrics.named("duration"), [(30.0,)])

    def test_a_successful_cycle_persists_the_success_time(self):
        # A label-less Gauge reads 0 after a restart, so the time has to live in
        # the database; the gauge and the stored value must be the same instant.
        result = self.run_cycle()

        stored = self.store.writes[-1]["last_run_success_at"]
        self.assertIsNotNone(stored)
        self.assertEqual(result.success_at, stored)
        self.assertEqual(
            self.metrics.named("success"), [(stored.timestamp(),)]
        )

    def test_a_contained_failure_still_persists_the_success_time(self):
        # D2: no fatal error means the gauge advances, so it is persisted too.
        self.sync_stats = SyncStats(written=1, failed=1)
        self.run_cycle()
        self.assertIsNotNone(self.store.writes[-1]["last_run_success_at"])

    def test_a_failed_cycle_does_not_move_the_success_time(self):
        def broken(**kwargs):
            raise runcycle.SyncError("401")

        result = self.run_cycle(sync_fn=broken)

        self.assertIsNone(result.success_at)
        self.assertIsNone(self.store.writes[-1]["last_run_success_at"])

    def test_the_latest_data_gauges_are_published_after_normalize(self):
        self.run_cycle()
        self.assertEqual(
            self.metrics.named("latest"), [("sleep", 1.0), ("activity", 2.0)]
        )

    def test_the_window_narrows_after_a_clean_cycle(self):
        self.store.state.last_successful_sync_date = TODAY - timedelta(days=9)
        result = self.run_cycle()
        self.assertEqual(result.since, TODAY - timedelta(days=10))
        self.assertEqual(self.store.writes[-1]["last_successful_sync_date"], TODAY)

    def test_the_summary_line_is_machine_readable(self):
        line = self.run_cycle().line()
        self.assertIn("since=2026-11-22", line)
        self.assertIn("sync=ok", line)
        self.assertIn("normalize=ok", line)
        self.assertIn("result=ok", line)
        self.assertIn("exit=0", line)


class ContainedFailureTests(CycleTestCase):
    def test_sync_file_failures_still_normalize_but_fail_the_cycle(self):
        self.sync_stats = SyncStats(written=2, runs=1, failed=2)
        result = self.run_cycle()

        self.assertEqual(len(self.normalize_calls), 1)  # files that did arrive load
        self.assertEqual(result.exit_code, 1)
        # D2: contained failures still count as a cycle without a fatal error.
        self.assertTrue(result.success)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_SYNC,)])
        self.assertEqual(self.metrics.named("files_failed"), [(2,)])
        # The window does not narrow: the next cycle retries the failed days.
        self.assertIsNone(self.store.writes[-1]["last_successful_sync_date"])

    def test_normalize_file_failures_fail_the_cycle_but_not_the_success_gauge(self):
        self.normalize_stats = SimpleNamespace(failed=1, rows=3, stopped=False)
        result = self.run_cycle()

        self.assertEqual(result.exit_code, 1)
        self.assertTrue(result.success)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_NORMALIZE,)])
        self.assertEqual(self.metrics.named("files_failed"), [(1,)])


class FatalFailureTests(CycleTestCase):
    def test_a_fatal_sync_skips_normalize_and_records_the_stage(self):
        def broken(**kwargs):
            raise runcycle.SyncError("garmin said 401")

        result = self.run_cycle(sync_fn=broken)

        self.assertEqual(self.normalize_calls, [])
        self.assertIsNone(result.normalize)
        self.assertFalse(result.success)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.fatal_stage, STAGE_SYNC)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_SYNC,)])
        self.assertEqual(self.metrics.named("success"), [])
        self.assertEqual(len(self.metrics.named("attempt")), 1)
        self.assertIn("401", result.error or "")

    def test_a_fatal_normalize_marks_the_normalize_stage(self):
        def broken(**kwargs):
            raise runcycle.SyncError("cannot read raw/")

        result = self.run_cycle(normalize_fn=broken)

        self.assertEqual(result.exit_code, 1)
        self.assertFalse(result.success)
        self.assertEqual(result.fatal_stage, STAGE_NORMALIZE)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_NORMALIZE,)])
        # The window still narrows: the range itself was fine.
        self.assertEqual(self.store.writes[-1]["last_successful_sync_date"], TODAY)

    def test_a_database_that_cannot_be_read_is_its_own_stage(self):
        self.store.read_error = OSError("connection refused")

        result = self.run_cycle()

        self.assertEqual(self.sync_calls, [])
        self.assertEqual(result.exit_code, 1)
        self.assertFalse(result.success)
        self.assertEqual(result.fatal_stage, STAGE_STATE)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_STATE,)])
        self.assertEqual(self.store.writes, [])  # nothing to write
        self.assertEqual(len(self.metrics.named("attempt")), 1)

    def test_a_real_database_error_is_the_state_stage(self):
        # db.DbError is what db.connect() raises, and psycopg's own errors are
        # what the state queries raise; neither is an OSError, so both have to be
        # in the fatal set or a dead database escapes this branch.
        from collector.db import DbError

        self.store.read_error = DbError("cannot connect to garmin@db:5432/garmin")

        result = self.run_cycle()

        self.assertEqual(result.fatal_stage, STAGE_STATE)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_STATE,)])

    def test_a_store_that_cannot_be_opened_is_a_state_failure(self):
        @contextlib.contextmanager
        def broken_store():
            raise OSError("cannot connect")
            yield  # pragma: no cover

        result = self.run_cycle(store_factory=broken_store)

        self.assertEqual(result.fatal_stage, STAGE_STATE)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_STATE,)])

    def test_a_failed_state_write_is_logged_but_not_fatal(self):
        self.store.write_error = OSError("disk gone")
        result = self.run_cycle()

        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.success)
        # But it is *not* claimed as a success: the gauge must never hold an
        # instant the database does not, or a restart would rewind it.
        self.assertIsNone(result.success_at)
        self.assertEqual(self.metrics.named("success"), [])
        self.assertEqual(len(self.metrics.named("attempt")), 1)


class RefreshTests(CycleTestCase):
    """The materialized views are refreshed from the normalize stage's change counts."""

    def test_run_data_changing_triggers_a_refresh(self):
        self.normalize_stats = SimpleNamespace(
            failed=0, rows=12, stopped=False,
            changed_by_table={"runs": 1, "run_samples": 240},
        )
        result = self.run_cycle()

        self.assertEqual(self.store.refreshed, [frozenset({"runs", "run_samples"})])
        self.assertEqual(result.exit_code, 0)

    def test_the_change_counts_are_passed_through_untouched(self):
        # Deciding what is stale is the store's job (db.REFRESH_TARGETS); a sleep-only
        # change still has to reach it, and must not be pre-filtered here.
        self.normalize_stats = SimpleNamespace(
            failed=0, rows=3, stopped=False, changed_by_table={"sleep_daily": 1},
        )
        self.run_cycle()
        self.assertEqual(self.store.refreshed, [frozenset({"sleep_daily"})])

    def test_nothing_changed_means_no_refresh(self):
        self.normalize_stats = SimpleNamespace(failed=0, rows=0, stopped=False)
        self.run_cycle()
        self.assertEqual(self.store.refreshed, [])

    def test_a_fatal_normalize_does_not_refresh(self):
        def broken(**kwargs):
            raise runcycle.SyncError("cannot read raw/")

        self.run_cycle(normalize_fn=broken)
        self.assertEqual(self.store.refreshed, [])

    def test_a_failed_refresh_does_not_fail_the_cycle(self):
        def refuse(changed_tables=(), *, force=False):
            raise runcycle.SyncError("refresh refused")

        self.store.refresh_views = refuse
        self.normalize_stats = SimpleNamespace(
            failed=0, rows=1, stopped=False, changed_by_table={"run_samples": 5},
        )
        result = self.run_cycle()

        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.success)

    def test_a_contained_failure_still_refreshes_the_rows_that_loaded(self):
        self.sync_stats = SyncStats(written=1, failed=1)
        self.normalize_stats = SimpleNamespace(
            failed=1, rows=4, stopped=False, changed_by_table={"runs": 1},
        )
        self.run_cycle()
        self.assertEqual(self.store.refreshed, [frozenset({"runs"})])


class LockConflictTests(CycleTestCase):
    """A second collector job must not queue: the scheduler skips, a human is told."""

    def test_a_held_lock_skips_the_cycle_entirely(self):
        self.store.lock_available = False

        result = self.run_cycle(busy_policy=runcycle.POLICY_SKIP)

        self.assertTrue(result.busy)
        self.assertEqual(self.sync_calls, [])
        self.assertEqual(self.normalize_calls, [])
        self.assertEqual(self.store.writes, [])   # nothing read, nothing written
        self.assertFalse(result.success)
        self.assertEqual(result.exit_code, 0)     # a skipped slot is not a failure
        self.assertEqual(self.metrics.named("failure"), [])
        self.assertEqual(self.metrics.named("success"), [])
        # A skipped slot is not an attempt either: no cycle ran.
        self.assertEqual(self.metrics.named("attempt"), [])
        self.assertIn("another collector job is running", result.line())

    def test_a_held_lock_fails_a_manual_run_immediately(self):
        self.store.lock_available = False

        result = self.run_cycle()  # POLICY_FAIL is the default

        self.assertTrue(result.busy)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("try again later", result.line())
        self.assertEqual(self.sync_calls, [])
        self.assertEqual(self.store.lock_calls, 1)  # tried once, no waiting

    def test_the_lock_is_released_even_when_a_stage_is_fatal(self):
        def broken(**kwargs):
            raise runcycle.SyncError("401")

        self.run_cycle(sync_fn=broken)

        self.assertEqual(self.store.lock_calls, 1)
        self.assertEqual(self.store.unlock_calls, 1)

    def test_the_lock_is_released_after_a_clean_cycle(self):
        self.run_cycle()
        self.assertEqual(self.store.lock_calls, 1)
        self.assertEqual(self.store.unlock_calls, 1)

    def test_a_lock_that_cannot_be_taken_is_a_state_failure(self):
        from collector.db import DbError

        def broken_lock() -> bool:
            raise DbError("connection lost while locking")

        self.store.try_lock = broken_lock

        result = self.run_cycle()

        self.assertEqual(result.fatal_stage, STAGE_STATE)
        self.assertEqual(self.metrics.named("failure"), [(STAGE_STATE,)])

    def test_an_unknown_policy_is_refused(self):
        with self.assertRaises(ValueError):
            self.run_cycle(busy_policy="wait")


class CounterPersistenceTests(CycleTestCase):
    """Counters must be written back on every path, not just the happy one."""

    def test_a_fatal_sync_still_persists_its_counter(self):
        def broken(**kwargs):
            raise runcycle.SyncError("401")

        self.run_cycle(sync_fn=broken)
        self.assertEqual(len(self.store.writes), 1)
        self.assertEqual(self.store.writes[0]["counters"]["sync_failures"], 1)

    def test_a_stop_before_the_cycle_still_persists(self):
        self.run_cycle(should_stop=lambda: True)
        self.assertEqual(len(self.store.writes), 1)


class StopTests(CycleTestCase):
    def test_a_stop_request_before_the_cycle_does_nothing(self):
        result = self.run_cycle(should_stop=lambda: True)

        self.assertTrue(result.stopped)
        self.assertEqual(self.sync_calls, [])
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.success)
        self.assertEqual(self.metrics.named("failure"), [])

    def test_a_stop_during_sync_skips_normalize(self):
        def stopped_sync(**kwargs):
            self.sync_calls.append(kwargs)
            return SyncStats(written=1, stopped=True)

        result = self.run_cycle(sync_fn=stopped_sync)

        self.assertTrue(result.stopped)
        self.assertEqual(self.normalize_calls, [])
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(self.metrics.named("failure"), [])

    def test_a_stop_during_normalize_still_writes_the_state(self):
        self.normalize_stats = SimpleNamespace(failed=0, rows=1, stopped=True)
        result = self.run_cycle()

        self.assertTrue(result.stopped)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(len(self.store.writes), 1)


class LatestDataTests(CycleTestCase):
    def test_missing_data_is_passed_through_as_none(self):
        self.store.latest = {"sleep": None, "activity": None}
        self.run_cycle()
        self.assertEqual(
            self.metrics.named("latest"), [("sleep", None), ("activity", None)]
        )


if __name__ == "__main__":
    unittest.main()


class RefreshSleepStageTests(CycleTestCase):
    """The morning check's data step, with the real (frozen) StageOutcome.

    On .227 on 2026-11-27 every morning check raised "cannot assign to field
    'requests'": the stage added to a frozen dataclass in place, and nothing
    tested refresh_sleep_stage itself.
    """

    def refresh(self, **overrides):
        from unittest import mock

        kwargs = dict(
            store=self.store,
            settings=settings(),
            day=TODAY,
            metrics=self.metrics,
            client_factory=lambda: FakeClient(1),
            normalize_fn=self.normalize_fn,
        )
        kwargs.update(overrides)
        with mock.patch("collector.sync.refresh_sleep_summaries",
                        return_value=SyncStats(written=1)) as refresh:
            outcome = runcycle.refresh_sleep_stage(**kwargs)
        return outcome, refresh

    def test_a_clean_refresh_adds_the_sync_to_the_normalize_outcome(self):
        outcome, refresh = self.refresh()
        refresh.assert_called_once()
        self.assertFalse(outcome.fatal)
        self.assertEqual(outcome.requests, 1)
        self.assertEqual(outcome.written, 10 + 1)      # normalize rows + the file
        self.assertEqual(outcome.failed_files, 0)
        self.assertEqual(len(self.normalize_calls), 1)
        self.assertEqual(len(self.store.refreshed), 1)

    def test_contained_failures_are_summed(self):
        self.normalize_stats = SimpleNamespace(failed=2, rows=0, stopped=False)
        outcome, _ = self.refresh()
        self.assertEqual(outcome.failed_files, 2)
        self.assertFalse(outcome.fatal)
