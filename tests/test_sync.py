"""Offline checks for Phase 1: month-aligned raw store, freshness, FIT handling,
error containment, and the HTTP client's retry/logging rules.

Run from the repository root -- no network, no third-party packages::

    python3 -m unittest

``tests/__init__.py`` puts ``tests/stubs`` first on ``sys.path``, so the fake
``requests`` and ``garmin_personal_api`` modules stand in for the real ones.

No test depends on the wall clock: ``TODAY`` is the real today and every stored
date is derived from it, so the freshness rules (which compare a file's mtime
with a month end) behave the same on any machine on any day.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import garmin_personal_api as stub_api
import requests as stub_requests

from collector import sync as sync_module
from collector.__main__ import FATAL_ERROR_LIMIT, main
from collector.storage import atomic_write_json, read_json
from collector.sync import (
    MonthSpan,
    SyncError,
    _extract_fit,
    _month_halves,
    month_end,
    month_spans,
    month_start,
    one_line,
    sync,
)
from garmin.client import AuthError, GarminClient, TransportError

#: The real today, frozen once for the whole run.
TODAY = date.today()

#: The month *before last*: it ended at least REFRESH_DAYS days ago on any day of
#: the year, so it is never inside the recent window of a test.
PAST_END = month_start(month_start(TODAY) - timedelta(days=1)) - timedelta(days=1)
PAST_START = month_start(PAST_END)
PAST = f"{PAST_START:%Y-%m}"
PAST_FILE = f"{PAST}.json"

#: A day inside the past month: used as "stored while the month was still open".
PAST_MID = PAST_START + timedelta(days=9)

#: A day late in the past month (the 20th; every month has one).
PAST_LATE = PAST_START + timedelta(days=19)

def month_of_length(length: int, before: date) -> tuple[date, date]:
    """The most recent month of ``length`` days that ended before ``before``."""
    cursor = month_start(month_start(before) - timedelta(days=1))
    for _ in range(14):
        if (month_end(cursor) - cursor).days + 1 == length:
            return cursor, month_end(cursor)
        cursor = month_start(cursor - timedelta(days=1))
    raise AssertionError(f"no {length}-day month in the 14 months before {before}")


#: The most recent 31-day month before this one: the worst case for the stress
#: endpoint, which caps a range at 28 days. Clock-independent like the rest.
LONG_START, LONG_END = month_of_length(31, TODAY)
LONG_FILE = f"{LONG_START:%Y-%m}.json"

#: An operation name list of the five range endpoints, as the fake client logs them.
RANGE_OPS = (
    "sleep_summaries",
    "hrv_summaries",
    "body_battery",
    "daily_summaries",
    "stress",
)

#: Every file the month grid owns for the past month, relative to ``raw/``.
MONTH_FILES = sorted(
    f"{directory}/{PAST_FILE}" for directory in (*RANGE_OPS, "activities")
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def make_raw_dir(testcase: unittest.TestCase) -> Path:
    """An empty ``raw/`` directory that is removed when the test ends."""
    directory = tempfile.TemporaryDirectory()
    testcase.addCleanup(directory.cleanup)
    return Path(directory.name)


def fit_zip(payload: bytes = b"FITDATA", name: str = "123_ACTIVITY.fit") -> bytes:
    """A Garmin-shaped activity ZIP with one member."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, payload)
    return buffer.getvalue()


def run_row(activity_id: object, day: date, type_key: str = "running") -> dict:
    """One activity-search row, shaped like the rows in ``samples/``."""
    return {
        "activityId": activity_id,
        "activityType": {"typeKey": type_key},
        "startTimeLocal": f"{day} 07:15:00",
    }


def day_rows(start: date, end: date, *, reverse: bool = False) -> list[dict]:
    """One entry per day of ``[start, end]``, shaped like a stress day."""
    rows = [
        {"calendarDate": str(start + timedelta(days=offset)), "values": []}
        for offset in range((end - start).days + 1)
    ]
    return list(reversed(rows)) if reverse else rows


def tree(root: Path) -> list[str]:
    """Every file under ``root`` as a sorted POSIX relative path."""
    return sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    )


def grid_files(paths: list[str]) -> list[str]:
    """Only the month-grid files, without run detail or FIT."""
    return [
        path for path in paths if not path.startswith(("activity/", "fit/"))
    ]


def set_mtime(path: Path, day: date) -> None:
    """Pretend ``path`` was written at noon local time on ``day``."""
    stamp = datetime(day.year, day.month, day.day, 12, 0, 0).timestamp()
    os.utime(path, (stamp, stamp))


def file_date(path: Path) -> date:
    """The local calendar date a file was last written, as the sync sees it."""
    return date.fromtimestamp(path.stat().st_mtime)


def _restore_logging(handlers: list[logging.Handler], level: int) -> None:
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level)


class FakeClient:
    """Duck-typed stand-in for :class:`garmin.client.GarminClient`.

    ``collector.sync.sync`` only needs the endpoint methods, so the happy-path
    checks drive this instead of the full HTTP stack. Errors are injected per
    operation and the calls are recorded for assertions.
    """

    requests_made = 0

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.answers: dict[str, object] = {}
        self.errors: dict[str, BaseException] = {}
        self.activity_rows: list[object] = []
        self.raw_activities: object | None = None
        self.failing_fits: set[object] = set()
        self.detail: dict = {"activityId": "detail"}
        self.zip: bytes = fit_zip()

    # -- lifecycle (so it can replace GarminClient in the CLI tests) --------

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def close(self) -> None:
        return None

    # -- recording ---------------------------------------------------------

    def operations(self) -> list[str]:
        return [call[0] for call in self.calls]

    def _record(self, name: str, *args: object) -> None:
        self.calls.append((name, *args))

    def _fail(self, name: str) -> None:
        error = self.errors.get(name)
        if error is not None:
            raise error

    def _answer(self, name: str, **params: object) -> object:
        self._fail(name)
        answer = self.answers.get(name)
        if answer is None:
            # Echo the requested range, so a payload mismatch means a changed
            # request window rather than a constant.
            return {
                "endpoint": name,
                **{key: str(value) for key, value in params.items()},
            }
        return answer(**params) if callable(answer) else answer

    # -- range endpoints ---------------------------------------------------

    def sleep_summaries(self, start: date, end: date) -> object:
        self._record("sleep_summaries", start, end)
        return self._answer("sleep_summaries", start=start, end=end)

    def hrv_summaries(self, start: date, end: date) -> object:
        self._record("hrv_summaries", start, end)
        return self._answer("hrv_summaries", start=start, end=end)

    def body_battery(self, start: date, end: date) -> object:
        self._record("body_battery", start, end)
        return self._answer("body_battery", start=start, end=end)

    def daily_summaries(self, start: date, end: date) -> object:
        self._record("daily_summaries", start, end)
        return self._answer("daily_summaries", start=start, end=end)

    def stress(self, start: date, end: date) -> object:
        self._record("stress", start, end)
        self._fail("stress")
        if "stress" not in self.answers:
            # The real endpoint answers with one entry per day, never a dict.
            return day_rows(start, end)
        return self._answer("stress", start=start, end=end)

    # -- activities --------------------------------------------------------

    def activities(
        self, *, offset: int, limit: int, start: date, end: date
    ) -> object:
        self._record("activities", start, end, offset)
        self._fail("activities")
        if self.raw_activities is not None:
            return self.raw_activities
        return list(self.activity_rows[offset : offset + limit])

    def activity(self, activity_id: object) -> object:
        self._record("activity", activity_id)
        self._fail("activity")
        return self.detail

    def activity_fit(self, activity_id: object) -> object:
        self._record("activity_fit", activity_id)
        if activity_id in self.failing_fits:
            return b"not a zip at all"
        self._fail("activity_fit")
        return self.zip


class QuietLogs(unittest.TestCase):
    """Base class that keeps the root logger off the terminal.

    The collector logs one line per stored and skipped file, which is sometimes
    exactly what a test wants to read -- but never printed over the test report.
    ``assertLogs`` still works: it installs its own handler.
    """

    def setUp(self) -> None:
        root = logging.getLogger()
        handlers, level = list(root.handlers), root.level
        root.addHandler(logging.NullHandler())
        self.addCleanup(_restore_logging, handlers, level)


class SyncTestCase(QuietLogs):
    """Base class with a fresh ``raw/`` and a fresh fake client."""

    def setUp(self) -> None:
        super().setUp()
        self.raw = make_raw_dir(self)
        self.client = FakeClient()

    def sync(self, since: date, until: date, **kwargs: object):
        return sync(
            client=kwargs.pop("client", self.client),
            since=since,
            until=until,
            raw_dir=kwargs.pop("raw_dir", self.raw),
            today=kwargs.pop("today", TODAY),
            **kwargs,
        )


# --------------------------------------------------------------------------
# the month grid itself (pure date arithmetic, fixed dates)
# --------------------------------------------------------------------------


class MonthGridTests(QuietLogs):
    def test_month_bounds_cover_every_month_length(self):
        self.assertEqual(month_start(date(2026, 3, 17)), date(2026, 3, 1))
        self.assertEqual(month_end(date(2026, 1, 5)), date(2026, 1, 31))
        self.assertEqual(month_end(date(2026, 2, 1)), date(2026, 2, 28))
        self.assertEqual(month_end(date(2024, 2, 10)), date(2024, 2, 29))  # leap year
        self.assertEqual(month_end(date(2026, 4, 1)), date(2026, 4, 30))
        self.assertEqual(month_end(date(2026, 12, 31)), date(2026, 12, 31))

    def test_file_name_is_the_month(self):
        span = MonthSpan(date(2026, 3, 1), date(2026, 3, 31), date(2026, 3, 31))
        self.assertEqual(span.name, "2026-03.json")
        self.assertEqual(span.label, "2026-03-01..2026-03-31")

    def test_every_overlapping_month_is_planned(self):
        spans = list(month_spans(date(2026, 1, 31), date(2026, 4, 1), date(2026, 4, 2)))
        self.assertEqual(
            [span.name for span in spans],
            ["2026-01.json", "2026-02.json", "2026-03.json", "2026-04.json"],
        )
        self.assertEqual(
            [span.request_end for span in spans],
            # The final month is requested up to today, not just up to --until:
            # the file owns the whole month, so later days of it belong there too.
            [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 2)],
        )
        # Always requested from the 1st, never from --since.
        self.assertTrue(all(span.start.day == 1 for span in spans))

    def test_a_one_day_window_plans_the_whole_month(self):
        (span,) = list(month_spans(TODAY, TODAY, TODAY))
        self.assertEqual(span.start, month_start(TODAY))
        self.assertEqual(span.end, month_end(TODAY))
        self.assertEqual(span.request_end, TODAY)

    def test_no_month_starts_after_today(self):
        spans = list(
            month_spans(month_start(TODAY), TODAY + timedelta(days=200), TODAY)
        )
        self.assertEqual(spans[-1].start, month_start(TODAY))
        self.assertEqual(spans[-1].request_end, TODAY)
        self.assertTrue(all(span.start <= TODAY for span in spans))

    def test_since_after_until_is_rejected(self):
        with self.assertRaises(SyncError):
            list(month_spans(date(2026, 3, 5), date(2026, 3, 1), TODAY))

    def test_since_in_the_future_is_rejected(self):
        with self.assertRaises(SyncError) as caught:
            sync(
                client=FakeClient(),
                since=TODAY + timedelta(days=40),
                until=TODAY + timedelta(days=45),
                raw_dir=make_raw_dir(self),
                today=TODAY,
            )
        self.assertIn("in the future", str(caught.exception))

    def test_an_until_in_the_future_is_clipped(self):
        raw = make_raw_dir(self)
        client = FakeClient()
        stats = sync(
            client=client,
            since=month_start(TODAY),
            until=TODAY + timedelta(days=400),
            raw_dir=raw,
            today=TODAY,
        )

        current = f"{TODAY:%Y-%m}.json"
        expected = sorted(
            f"{directory}/{current}" for directory in (*RANGE_OPS, "activities")
        )
        self.assertEqual(grid_files(tree(raw)), expected)
        windows = [
            (call[0], call[1], call[2])
            for call in client.calls
            if call[0] in RANGE_OPS
        ]
        stress_windows = [window[1:] for window in windows if window[0] == "stress"]
        self.assertEqual(stress_windows, _month_halves(month_start(TODAY), TODAY))
        for operation, start, end in windows:
            if operation == "stress":
                continue
            self.assertEqual(start, month_start(TODAY), operation)
            self.assertEqual(end, TODAY, operation)
        self.assertGreater(stats.written, 0)


# --------------------------------------------------------------------------
# the grid on disk
# --------------------------------------------------------------------------


class FileGridTests(SyncTestCase):
    def test_two_different_since_values_write_the_same_month_files(self):
        self.sync(PAST_START, PAST_START + timedelta(days=4))

        other_raw = make_raw_dir(self)
        other_client = FakeClient()
        self.sync(
            PAST_START + timedelta(days=16),
            PAST_LATE,
            client=other_client,
            raw_dir=other_raw,
        )

        self.assertEqual(grid_files(tree(self.raw)), MONTH_FILES)
        self.assertEqual(grid_files(tree(other_raw)), MONTH_FILES)
        # Same names *and* the same bytes, because both asked for the whole month.
        for relative in MONTH_FILES:
            self.assertEqual(
                read_json(self.raw / relative),
                read_json(other_raw / relative),
                relative,
            )

        for client in (self.client, other_client):
            windows = [
                (call[0], call[1], call[2])
                for call in client.calls
                if call[0] in (*RANGE_OPS, "activities")
            ]
            for operation, start, end in windows:
                if operation == "stress":
                    continue
                self.assertEqual((start, end), (PAST_START, PAST_END), operation)
            self.assertEqual(
                [window[1:] for window in windows if window[0] == "stress"],
                _month_halves(PAST_START, PAST_END),
            )
            self.assertEqual(
                len([window for window in windows if window[0] == "activities"]), 1
            )

    def test_runs_still_follow_the_window(self):
        self.client.activity_rows = [
            run_row(101, PAST_START + timedelta(days=1)),
            run_row(102, PAST_LATE),
            run_row(103, PAST_LATE + timedelta(days=1), "cycling"),
        ]
        since = PAST_START + timedelta(days=16)
        stats = self.sync(since, PAST_LATE)

        # Only the run inside [since, until] is downloaded.
        self.assertEqual(
            [path for path in tree(self.raw) if path.startswith("fit/")],
            ["fit/102.fit"],
        )
        self.assertTrue((self.raw / "activity" / "102.json").exists())
        self.assertFalse((self.raw / "activity" / "101.json").exists())
        self.assertFalse((self.raw / "activity" / "103.json").exists())
        self.assertEqual(stats.runs, 1)

        # The month file itself still holds every row of the month.
        self.assertEqual(len(read_json(self.raw / "activities" / PAST_FILE)), 3)

    def test_per_day_sleep_is_no_longer_fetched(self):
        # Phase 3: the single-day response was identical to the summaries entry
        # on all 54 nights checked on .227, so sync stops asking for it. The
        # month-grid sleep summaries are still fetched (below).
        self.sync(PAST_START, PAST_START + timedelta(days=3))

        self.assertEqual(
            [path for path in tree(self.raw) if path.startswith("sleep/")], []
        )
        self.assertNotIn("sleep_day", self.client.operations())
        self.assertEqual(self.client.operations().count("sleep_summaries"), 1)
        self.assertTrue((self.raw / "sleep_summaries" / PAST_FILE).exists())

    def test_activity_pages_are_concatenated_into_one_month_file(self):
        self.client.activity_rows = [
            run_row(index, PAST_START + timedelta(days=index - 1))
            for index in range(1, 6)
        ]
        self.sync(PAST_START, PAST_END, page_limit=2)

        offsets = [call[3] for call in self.client.calls if call[0] == "activities"]
        self.assertEqual(offsets, [0, 2, 4])
        self.assertEqual(len(read_json(self.raw / "activities" / PAST_FILE)), 5)

    def test_an_existing_month_file_is_reused_for_a_narrower_run(self):
        self.client.activity_rows = [
            run_row(201, PAST_START + timedelta(days=1)),
            run_row(202, PAST_START + timedelta(days=18)),
        ]
        self.sync(PAST_START, PAST_END)
        self.client.calls.clear()

        stats = self.sync(PAST_START + timedelta(days=17), PAST_LATE)

        self.assertEqual(self.client.calls, [])
        self.assertEqual(stats.written, 0)
        self.assertGreater(stats.skipped, 0)

    def test_non_object_activity_rows_are_ignored(self):
        self.client.raw_activities = [
            42,
            "nope",
            run_row(301, PAST_START + timedelta(days=1)),
        ]
        stats = self.sync(PAST_START, PAST_START + timedelta(days=1))

        self.assertEqual(stats.failed, 0)
        self.assertEqual(stats.runs, 1)
        self.assertTrue((self.raw / "fit" / "301.fit").exists())


# --------------------------------------------------------------------------
# freshness
# --------------------------------------------------------------------------


class FreshnessTests(SyncTestCase):
    def test_a_complete_month_is_skipped_without_requests(self):
        self.sync(PAST_START, PAST_END)
        before = len(self.client.calls)

        stats = self.sync(PAST_START, PAST_END)

        self.assertEqual(self.client.calls[before:], [])
        self.assertEqual(stats.written, 0)
        self.assertEqual(stats.failed, 0)

    def test_the_current_month_is_refetched_on_every_run(self):
        self.sync(TODAY, TODAY)
        stats = self.sync(TODAY, TODAY)

        self.assertEqual(self.client.operations().count("sleep_summaries"), 2)
        self.assertGreater(stats.written, 0)

    def test_a_month_written_while_open_is_completed_exactly_once(self):
        stored = self.raw / "sleep_summaries" / PAST_FILE
        self.sync(PAST_START, PAST_END)
        set_mtime(stored, PAST_MID)  # stored while the month was still running
        self.client.calls.clear()

        with self.assertLogs("collector.sync", logging.INFO) as logs:
            self.sync(PAST_START, PAST_END)
        self.assertEqual(self.client.operations().count("sleep_summaries"), 1)
        self.assertIn("incomplete", "\n".join(logs.output))
        self.assertGreater(file_date(stored), PAST_END)

        self.client.calls.clear()
        second = self.sync(PAST_START, PAST_END)
        self.assertEqual(self.client.operations().count("sleep_summaries"), 0)
        self.assertEqual(second.written, 0)

    def test_the_completion_boundary_is_the_month_end(self):
        stored = self.raw / "sleep_summaries" / PAST_FILE
        self.sync(PAST_START, PAST_END)

        # Written on the month's last day: could still be missing that night.
        set_mtime(stored, PAST_END)
        self.client.calls.clear()
        self.sync(PAST_START, PAST_END)
        self.assertEqual(self.client.operations().count("sleep_summaries"), 1)

        # Written after the month ended: final, nothing to do.
        set_mtime(stored, PAST_END + timedelta(days=1))
        self.client.calls.clear()
        self.sync(PAST_START, PAST_END)
        self.assertEqual(self.client.operations().count("sleep_summaries"), 0)

    def test_force_rewrites_a_complete_month(self):
        self.sync(PAST_START, PAST_END)
        self.client.calls.clear()

        stats = self.sync(PAST_START, PAST_END, force=True)

        self.assertEqual(self.client.operations().count("sleep_summaries"), 1)
        self.assertEqual(stats.skipped, 0)
        self.assertGreater(stats.written, 0)

    def test_a_failed_month_is_retried_on_the_next_run(self):
        self.client.errors["sleep_summaries"] = stub_api.HttpError(404, "no data yet")
        first = self.sync(PAST_START, PAST_END)
        self.assertEqual(first.failed, 1)
        self.assertFalse((self.raw / "sleep_summaries" / PAST_FILE).exists())

        del self.client.errors["sleep_summaries"]
        self.client.calls.clear()
        self.sync(PAST_START, PAST_END)

        self.assertEqual(self.client.operations().count("sleep_summaries"), 1)
        self.assertTrue((self.raw / "sleep_summaries" / PAST_FILE).exists())

    def test_refresh_days_zero_leaves_a_current_month_alone(self):
        self.sync(TODAY, TODAY, refresh_days=0)
        self.client.calls.clear()

        stats = self.sync(TODAY, TODAY, refresh_days=0)

        self.assertEqual(self.client.calls, [])
        self.assertEqual(stats.written, 0)

    def test_refresh_days_zero_still_completes_an_ended_month(self):
        stored = self.raw / "sleep_summaries" / PAST_FILE
        self.sync(PAST_START, PAST_END, refresh_days=0)
        set_mtime(stored, PAST_MID)
        self.client.calls.clear()

        self.sync(PAST_START, PAST_END, refresh_days=0)
        self.assertEqual(self.client.operations().count("sleep_summaries"), 1)

        self.client.calls.clear()
        self.sync(PAST_START, PAST_END, refresh_days=0)
        self.assertEqual(self.client.operations().count("sleep_summaries"), 0)


# --------------------------------------------------------------------------
# stress: a month is two requests because the endpoint caps a range at 28 days
# --------------------------------------------------------------------------


class StressHalvesTests(QuietLogs):
    def test_a_whole_month_is_split_at_the_16th(self):
        self.assertEqual(
            _month_halves(date(2026, 10, 1), date(2026, 10, 31)),
            [
                (date(2026, 10, 1), date(2026, 10, 15)),
                (date(2026, 10, 16), date(2026, 10, 31)),
            ],
        )

    def test_every_month_length_is_covered_by_halves_under_the_limit(self):
        for year, month in ((2026, 1), (2026, 4), (2026, 2), (2024, 2), (2026, 12)):
            with self.subTest(month=f"{year}-{month:02d}"):
                start, end = date(year, month, 1), month_end(date(year, month, 1))
                halves = _month_halves(start, end)
                self.assertEqual(halves[0][0], start)
                self.assertEqual(halves[-1][1], end)
                for half_start, half_end in halves:
                    self.assertLessEqual((half_end - half_start).days + 1, 16)
                # Contiguous: each half starts the day after the previous one ends.
                for previous, following in zip(halves, halves[1:]):
                    self.assertEqual(previous[1] + timedelta(days=1), following[0])

    def test_the_16th_is_the_first_day_of_the_second_half(self):
        self.assertEqual(
            _month_halves(date(2026, 10, 1), date(2026, 10, 16)),
            [
                (date(2026, 10, 1), date(2026, 10, 15)),
                (date(2026, 10, 16), date(2026, 10, 16)),
            ],
        )

    def test_a_month_clipped_before_the_16th_is_one_request(self):
        self.assertEqual(
            _month_halves(date(2026, 10, 1), date(2026, 10, 10)),
            [(date(2026, 10, 1), date(2026, 10, 10))],
        )

    def test_a_window_inside_the_second_half_is_one_request(self):
        self.assertEqual(
            _month_halves(date(2026, 10, 20), date(2026, 10, 25)),
            [(date(2026, 10, 20), date(2026, 10, 25))],
        )


class StressSplitTests(SyncTestCase):
    def test_a_31_day_month_makes_two_requests_and_keeps_both_halves(self):
        # The second half comes back newest-first, so merging has to sort.
        def payload(*, start: date, end: date) -> list[dict]:
            return day_rows(start, end, reverse=start != LONG_START)

        self.client.answers["stress"] = payload

        self.sync(LONG_START, LONG_END)

        halves = [
            (call[1], call[2]) for call in self.client.calls if call[0] == "stress"
        ]
        self.assertEqual(
            halves,
            [
                (LONG_START, LONG_START + timedelta(days=14)),
                (LONG_START + timedelta(days=15), LONG_END),
            ],
        )
        stored = read_json(self.raw / "stress" / LONG_FILE)
        self.assertEqual(
            [entry["calendarDate"] for entry in stored],
            [str(LONG_START + timedelta(days=offset)) for offset in range(31)],
        )

    def test_a_failed_half_writes_nothing_and_counts_as_one_file(self):
        second_half = LONG_START + timedelta(days=15)

        for failing in (LONG_START, second_half):
            with self.subTest(failing_half=str(failing)):
                raw = make_raw_dir(self)
                client = FakeClient()

                def payload(*, start: date, end: date) -> list[dict]:
                    if start == failing:
                        raise stub_api.HttpError(400, "")
                    return day_rows(start, end)

                client.answers["stress"] = payload

                stats = self.sync(
                    LONG_START, LONG_END, client=client, raw_dir=raw
                )

                self.assertEqual(stats.failed, 1)  # one month file, not one per half
                self.assertFalse((raw / "stress" / LONG_FILE).exists())
                self.assertFalse(
                    list((raw / "stress").glob("*")) if (raw / "stress").exists() else []
                )
                # The other endpoints of the same month are unaffected.
                self.assertTrue((raw / "sleep_summaries" / LONG_FILE).exists())

    def test_a_null_half_is_refused_rather_than_half_written(self):
        def payload(*, start: date, end: date) -> object:
            if start == LONG_START:
                return day_rows(start, end)
            return None  # a null body for the second half

        self.client.answers["stress"] = payload

        stats = self.sync(LONG_START, LONG_END)

        self.assertEqual(stats.failed, 1)
        self.assertFalse((self.raw / "stress" / LONG_FILE).exists())

    def test_a_failed_half_keeps_the_previous_month_file_under_force(self):
        def payload(*, start: date, end: date) -> list[dict]:
            return day_rows(start, end)

        self.client.answers["stress"] = payload
        self.sync(LONG_START, LONG_END)
        stable = day_rows(LONG_START, LONG_END)

        def broken(*, start: date, end: date) -> list[dict]:
            raise stub_api.HttpError(400, "")

        self.client.answers["stress"] = broken
        stats = self.sync(LONG_START, LONG_END, force=True)

        self.assertEqual(stats.failed, 1)
        self.assertEqual(read_json(self.raw / "stress" / LONG_FILE), stable)


# --------------------------------------------------------------------------
# writes, FIT files, containment
# --------------------------------------------------------------------------


class AtomicWriteTests(SyncTestCase):
    def test_an_interrupted_write_keeps_the_previous_file(self):
        path = self.raw / "sleep_summaries" / PAST_FILE
        atomic_write_json(path, {"version": "old"})

        failure = mock.patch(
            "collector.storage.os.replace", side_effect=OSError("disk full")
        )
        with failure:
            with self.assertRaises(OSError):
                atomic_write_json(path, {"version": "new"})

        self.assertEqual(read_json(path), {"version": "old"})
        self.assertEqual(
            [entry.name for entry in path.parent.iterdir()], [PAST_FILE]
        )

    def test_a_sync_leaves_no_temporary_files_behind(self):
        self.client.activity_rows = [run_row(401, PAST_START + timedelta(days=1))]
        self.sync(PAST_START, PAST_END)

        self.assertEqual(list(self.raw.rglob("*.tmp")), [])
        self.assertFalse(any(path.name.startswith(".") for path in self.raw.rglob("*")))


class FitTests(QuietLogs):
    def test_the_fit_member_is_extracted(self):
        payload = b"FIT" * 500
        self.assertEqual(_extract_fit(fit_zip(payload), 42), payload)

    def test_a_zip_without_a_fit_member_is_refused(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("readme.txt", "no fit here")
        with self.assertRaises(SyncError):
            _extract_fit(buffer.getvalue(), 42)

    def test_a_broken_zip_is_refused(self):
        with self.assertRaises(SyncError):
            _extract_fit(b"this is not a zip", 42)

    def test_a_non_bytes_download_is_refused(self):
        with self.assertRaises(SyncError):
            _extract_fit({"size": 1}, 42)

    def test_a_fit_over_the_size_cap_is_refused(self):
        with mock.patch.object(sync_module, "MAX_FIT_BYTES", 4):
            with self.assertRaises(SyncError):
                _extract_fit(fit_zip(b"x" * 100), 42)


class ContainmentTests(SyncTestCase):
    def test_a_4xx_fails_only_that_file(self):
        for status in (400, 404, 410, 422):
            with self.subTest(status=status):
                raw = make_raw_dir(self)
                client = FakeClient()
                client.errors["hrv_summaries"] = stub_api.HttpError(
                    status, "<html>oops</html>"
                )

                stats = self.sync(
                    PAST_START, PAST_END, client=client, raw_dir=raw
                )

                self.assertEqual(stats.failed, 1)
                self.assertFalse((raw / "hrv_summaries" / PAST_FILE).exists())
                self.assertTrue((raw / "sleep_summaries" / PAST_FILE).exists())

    def test_auth_and_throttling_abort_the_run(self):
        for status in (401, 403, 429, 500, 503):
            with self.subTest(status=status):
                client = FakeClient()
                client.errors["stress"] = stub_api.HttpError(status, "stop")
                with self.assertRaises(stub_api.HttpError):
                    self.sync(PAST_START, PAST_END, client=client)

    def test_a_bad_zip_fails_only_that_run(self):
        self.client.activity_rows = [
            run_row(501, PAST_START + timedelta(days=1)),
            run_row(502, PAST_START + timedelta(days=1)),
        ]
        self.client.failing_fits = {"501"}

        stats = self.sync(PAST_START, PAST_START + timedelta(days=1))

        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.runs, 1)
        self.assertTrue((self.raw / "fit" / "502.fit").exists())
        self.assertFalse((self.raw / "fit" / "501.fit").exists())
        self.assertTrue((self.raw / "activity" / "501.json").exists())

    def test_a_contained_fit_failure_still_counts_an_existing_run(self):
        self.client.activity_rows = [run_row(551, PAST_START + timedelta(days=1))]
        self.sync(PAST_START, PAST_START + timedelta(days=1))
        self.client.errors["activity_fit"] = stub_api.HttpError(404, "gone")

        stats = self.sync(
            PAST_START, PAST_START + timedelta(days=1), force=True
        )

        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.runs, 1)  # the stored FIT is still there
        self.assertTrue((self.raw / "fit" / "551.fit").exists())

    def test_an_unusable_activity_id_is_counted_and_skipped(self):
        self.client.activity_rows = [
            {
                "activityId": "not-a-number",
                "activityType": {"typeKey": "running"},
                "startTimeLocal": f"{PAST_START + timedelta(days=1)} 07:00:00",
            },
            run_row(601, PAST_START + timedelta(days=2)),
        ]

        stats = self.sync(PAST_START, PAST_START + timedelta(days=2))

        self.assertEqual(stats.failed, 1)
        self.assertTrue((self.raw / "fit" / "601.fit").exists())

    def test_a_malformed_activity_payload_fails_only_that_file(self):
        self.client.raw_activities = {"activities": []}

        stats = self.sync(PAST_START, PAST_END)

        self.assertEqual(stats.failed, 1)
        self.assertFalse((self.raw / "activities" / PAST_FILE).exists())
        # The other endpoints were still collected.
        self.assertTrue((self.raw / "sleep_summaries" / PAST_FILE).exists())

    def test_an_unreadable_existing_activity_file_is_a_sync_error(self):
        path = self.raw / "activities" / PAST_FILE
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        set_mtime(path, TODAY)

        with self.assertRaises(SyncError) as caught:
            self.sync(PAST_START, PAST_END)
        self.assertIn("--force", str(caught.exception))

    def test_an_existing_activity_file_must_hold_a_list(self):
        path = self.raw / "activities" / PAST_FILE
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
        set_mtime(path, TODAY)

        with self.assertRaises(SyncError) as caught:
            self.sync(PAST_START, PAST_END)
        self.assertIn("not a JSON list", str(caught.exception))


class OneLineTests(QuietLogs):
    def test_it_collapses_whitespace_and_truncates(self):
        self.assertEqual(one_line("  a\n\tb   c  "), "a b c")
        self.assertEqual(one_line("x" * 500), "x" * 200)
        self.assertEqual(one_line("x" * 500, 300), "x" * 300)
        self.assertEqual(one_line(None), "")
        self.assertEqual(one_line(""), "")


# --------------------------------------------------------------------------
# the HTTP client, driven through the stubbed libraries
# --------------------------------------------------------------------------


class ClientTestCase(QuietLogs):
    API_KEY = "KEY-do-not-log-0123456789"

    def setUp(self) -> None:
        super().setUp()
        self.server = stub_api.StubServer()
        self.addCleanup(stub_api.install, stub_api.install(self.server))
        self.cache = make_raw_dir(self) / "token.json"
        self.sleeps: list[float] = []
        sleeper = mock.patch("garmin.client.sleep", side_effect=self.sleeps.append)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def client(self, **kwargs: object) -> GarminClient:
        options = {
            "token_cache_file": self.cache,
            "spacing_s": 0.0,
            "max_attempts": 3,
            "timeout_s": 5.0,
        }
        options.update(kwargs)
        return GarminClient(api_key=self.API_KEY, **options)


class ClientTests(ClientTestCase):
    def test_it_exchanges_a_token_and_then_fetches(self):
        self.server.answer("sleep_summaries", {"nights": [1]})

        with self.client() as client:
            payload = client.sleep_summaries(PAST_START, PAST_END)
            self.assertEqual(client.requests_made, 2)
            self.assertEqual(payload, {"nights": [1]})

        self.assertEqual(self.server.count("token"), 1)
        self.assertEqual(self.server.params("token")[0]["api_key"], self.API_KEY)
        self.assertEqual(
            self.server.params("sleep_summaries")[0],
            {"start": PAST_START, "end": PAST_END},
        )

    def test_the_token_cache_is_tightened_to_mode_600(self):
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text("{}", encoding="utf-8")
        os.chmod(self.cache, 0o644)

        with self.client():
            pass

        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)

    def test_a_5xx_is_retried_with_backoff_then_succeeds(self):
        state = {"calls": 0}

        def answer(**params: object) -> dict:
            state["calls"] += 1
            if state["calls"] == 1:
                raise stub_api.HttpError(503, "busy")
            return {"ok": True}

        self.server.answer("stress", answer)

        with self.client() as client:
            self.assertEqual(
                client.stress(PAST_START, PAST_END), {"ok": True}
            )

        self.assertEqual(state["calls"], 2)
        self.assertEqual(self.sleeps, [1.0])

    def test_a_5xx_that_never_clears_is_raised_after_the_budget(self):
        self.server.answer("stress", stub_api.HttpError(500, "boom"))

        with self.client() as client:
            with self.assertRaises(stub_api.HttpError):
                client.stress(PAST_START, PAST_END)

        self.assertEqual(self.server.count("stress"), 3)  # max_attempts = 3
        self.assertEqual(self.sleeps, [1.0, 2.0])

    def test_429_uses_the_same_backoff(self):
        self.server.answer("stress", stub_api.HttpError(429, "slow down"))

        with self.client() as client:
            with self.assertRaises(stub_api.HttpError):
                client.stress(PAST_START, PAST_END)

        self.assertEqual(self.server.count("stress"), 3)

    def test_a_network_error_becomes_a_transport_error(self):
        self.server.answer("stress", stub_requests.RequestException("connection reset"))

        with self.client() as client:
            with self.assertRaises(TransportError):
                client.stress(PAST_START, PAST_END)

        self.assertEqual(self.server.count("stress"), 3)

    def test_a_401_forces_one_token_refresh_and_retries(self):
        state = {"calls": 0}

        def answer(**params: object) -> dict:
            state["calls"] += 1
            if state["calls"] == 1:
                raise stub_api.HttpError(401, "token expired")
            return {"ok": True}

        self.server.answer("body_battery", answer)

        with self.client() as client:
            self.assertEqual(
                client.body_battery(PAST_START, PAST_END), {"ok": True}
            )
            # token, 401, forced token, 200
            self.assertEqual(client.requests_made, 4)

        self.assertEqual(self.server.count("token"), 2)
        self.assertTrue(self.server.params("token")[1]["force_refresh"])

    def test_a_401_after_the_refresh_raises_auth_error(self):
        self.server.answer("stress", stub_api.HttpError(401, "still no"))

        with self.client() as client:
            with self.assertRaises(AuthError):
                client.stress(PAST_START, PAST_END)

        self.assertEqual(self.server.count("token"), 2)

    def test_a_rejected_api_key_raises_auth_error(self):
        self.server.answer("token", stub_api.HttpError(401, "bad key"))

        with self.assertRaises(AuthError):
            with self.client():
                pass

    def test_the_request_log_has_the_path_but_no_query_or_secret(self):
        self.server.answer("sleep_summaries", [])

        with self.assertLogs("collector.http", logging.INFO) as logs:
            with self.client() as client:
                client.sleep_summaries(PAST_START, PAST_END)

        text = "\n".join(logs.output)
        self.assertIn("GET /sleep-service/sleep/dailySleepSummariesByDate 200", text)
        self.assertNotIn("startDate", text)
        self.assertNotIn(self.API_KEY, text)
        self.assertNotIn("stub-token", text)

    def test_spacing_waits_between_requests(self):
        self.server.answer("stress", [])

        with self.client(spacing_s=2.0) as client:
            client.stress(PAST_START, PAST_END)
            client.stress(PAST_START, PAST_END)

        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(all(1.5 < delay <= 2.0 for delay in self.sleeps), self.sleeps)

    def test_a_full_sync_leaks_no_secret_into_the_log(self):
        raw = make_raw_dir(self)
        for operation in RANGE_OPS:
            self.server.answer(operation, {"day": "stub"})
        # stress answers with a day array, and is asked twice per month.
        self.server.answer(
            "stress", lambda **params: [{"calendarDate": str(params["start"])}]
        )
        self.server.answer(
            "activities", [run_row(701, PAST_START + timedelta(days=1))]
        )
        self.server.answer("activity", {"activityId": 701})
        self.server.answer("activity_fit", fit_zip())

        with self.assertLogs(level=logging.INFO) as logs:
            with self.client() as client:
                stats = sync(
                    client=client,
                    since=PAST_START,
                    until=PAST_START + timedelta(days=1),
                    raw_dir=raw,
                    today=TODAY,
                )

        self.assertEqual(stats.failed, 0)
        self.assertEqual(stats.runs, 1)
        text = "\n".join(logs.output).lower()
        secrets = (self.API_KEY.lower(), "stub-token", "authorization", "bearer", "eyj")
        for secret in secrets:
            self.assertNotIn(secret, text)


# --------------------------------------------------------------------------
# the CLI
# --------------------------------------------------------------------------


class MainCliTests(QuietLogs):
    def setUp(self) -> None:
        super().setUp()
        self.raw = make_raw_dir(self)
        self.settings = SimpleNamespace(
            api_key="KEY",
            token_cache_file=self.raw / "token.json",
            raw_dir=self.raw,
            spacing_s=0.0,
            max_attempts=1,
            timeout_s=1.0,
            page_limit=20,
            refresh_days=2,
            today=TODAY,
        )
        self.since_arg = f"{PAST_START:%Y-%m-%d}"
        self.until_arg = f"{PAST_START + timedelta(days=1):%Y-%m-%d}"

    def run_main(self, argv: list[str], client: object | None = None) -> int:
        patches = [
            mock.patch(
                "collector.__main__.Settings.from_env", return_value=self.settings
            )
        ]
        if client is not None:
            patches.append(mock.patch("collector.__main__.GarminClient", client))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return main(argv)

    def test_since_after_until_is_a_usage_error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = self.run_main(
                ["sync", "--since", self.until_arg, "--until", self.since_arg]
            )
        self.assertEqual(code, 2)
        self.assertIn("after --until", stderr.getvalue())

    def test_a_since_in_the_future_is_a_usage_error(self):
        future = f"{TODAY + timedelta(days=40):%Y-%m-%d}"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = self.run_main(
                [
                    "sync",
                    "--since",
                    future,
                    "--until",
                    f"{TODAY + timedelta(days=45):%Y-%m-%d}",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("in the future", stderr.getvalue())

    def test_a_fatal_error_is_logged_as_one_truncated_line(self):
        message = "x" * 1000 + "\nsecond line " + "y" * 100

        def broken_client(**kwargs: object) -> object:
            raise SyncError(message)

        with self.assertLogs("collector", logging.ERROR) as logs:
            code = self.run_main(
                ["sync", "--since", self.since_arg, "--until", self.until_arg],
                client=broken_client,
            )

        self.assertEqual(code, 1)
        (record,) = logs.records
        text = record.getMessage()
        self.assertEqual(text, "sync failed: " + "x" * FATAL_ERROR_LIMIT)
        self.assertNotIn("\n", text)

    def test_a_successful_run_prints_one_done_line(self):
        client = FakeClient()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = self.run_main(
                ["sync", "--since", self.since_arg, "--until", self.until_arg],
                client=lambda **kwargs: contextlib.nullcontext(client),
            )

        self.assertEqual(code, 0)
        self.assertRegex(
            stdout.getvalue().strip(),
            rf"^done: since={self.since_arg} until={self.until_arg} written=\d+ "
            r"skipped=\d+ runs=\d+ failed=0 api_requests=0$",
        )

    def test_a_contained_failure_exits_non_zero_with_a_failed_line(self):
        client = FakeClient()
        client.errors["hrv_summaries"] = stub_api.HttpError(404, "missing")
        stdout = io.StringIO()
        with self.assertLogs("collector", logging.ERROR):
            with contextlib.redirect_stdout(stdout):
                code = self.run_main(
                    ["sync", "--since", self.since_arg, "--until", self.until_arg],
                    client=lambda **kwargs: contextlib.nullcontext(client),
                )

        self.assertEqual(code, 1)
        self.assertTrue(stdout.getvalue().startswith("failed: "))
        self.assertIn("failed=1", stdout.getvalue())


# --------------------------------------------------------------------------
# the harness itself
# --------------------------------------------------------------------------


class StubWiringTests(QuietLogs):
    def test_the_fake_libraries_shadow_the_real_ones(self):
        self.assertEqual(Path(stub_requests.__file__).resolve().name, "requests.py")
        self.assertEqual(Path(stub_requests.__file__).resolve().parent.name, "stubs")
        self.assertEqual(
            Path(stub_api.__file__).resolve().parent.name, "garmin_personal_api"
        )

    def test_the_stub_session_cannot_reach_the_network(self):
        session = stub_requests.Session()
        self.assertFalse(hasattr(session, "get"))
        self.assertFalse(hasattr(session, "post"))


if __name__ == "__main__":
    unittest.main()


class MorningRefreshTests(SyncTestCase):
    """``refresh_sleep_summaries``, the morning check's data step, run for real.

    Until 2026-11-30 it fetched sleep only: the briefing went out as soon as last
    night's sleep landed, before the :17 cycle brought HRV, so every morning push
    said "No HRV". Nothing called this function directly.
    """

    DAY = date(2026, 11, 30)

    def refresh(self, client=None):
        from collector.sync import refresh_sleep_summaries

        client = client or FakeClient()
        raw = make_raw_dir(self)
        stats = refresh_sleep_summaries(client=client, raw_dir=raw, day=self.DAY, today=self.DAY)
        return client, raw, stats

    def test_both_sleep_and_hrv_are_fetched_for_this_month(self):
        client, raw, stats = self.refresh()
        self.assertEqual(
            client.calls,
            [("sleep_summaries", date(2026, 11, 1), self.DAY),
             ("hrv_summaries", date(2026, 11, 1), self.DAY)],
        )
        self.assertTrue((raw / "sleep_summaries" / "2026-11.json").exists())
        self.assertTrue((raw / "hrv_summaries" / "2026-11.json").exists())
        self.assertEqual(stats.written, 2)

    def test_an_hrv_failure_still_keeps_the_sleep_file(self):
        client = FakeClient()
        client.errors["hrv_summaries"] = stub_api.HttpError(404, "no data yet")   # a contained 4xx
        client, raw, stats = self.refresh(client)
        self.assertTrue((raw / "sleep_summaries" / "2026-11.json").exists())
        self.assertFalse((raw / "hrv_summaries" / "2026-11.json").exists())
        self.assertEqual(stats.failed, 1)
