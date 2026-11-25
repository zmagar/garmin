"""``python -m collector backfill [--to YYYY-MM]``.

Walks **months newest -> oldest**, starting with the month before the current one,
running one month-scoped ``sync`` at a time and a single incremental ``normalize``
at the end.

``sync`` already skips month files that exist (and are not inside the refresh
window), and per-run detail/FIT files are immutable, so an interrupted backfill
simply continues where it stopped on the next run: no checkpoint table.

The walk holds the collector lock (the same one a cycle takes) for its whole
duration, so the scheduler skips its slots instead of fetching the same months
twice, and a manual ``run`` refuses to start.

The walk stops after three consecutive months that look empty on disk -- an empty
activity list *and* no ``sleep_summaries`` entry with a non-null
``sleepTimeSeconds`` -- or at ``--to`` (inclusive), whichever comes first.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from garmin.client import AuthError, ClientConfigError

from .config import ConfigError
from .metrics import STAGE_STATE, STAGE_SYNC
from .runcycle import BUSY_MESSAGE
from .sync import SyncError

#: Errors that mean the walk cannot succeed at all (bad key, bad settings), as
#: opposed to one month's file failing: those are counted and the walk continues.
_ABORT_ERRORS: tuple[type[BaseException], ...] = (
    ClientConfigError,
    AuthError,
    ConfigError,
    SyncError,
)

__all__ = [
    "EMPTY_MONTH_LIMIT",
    "BackfillResult",
    "backfill",
    "month_bounds",
    "month_is_empty",
    "previous_month",
]

log = logging.getLogger("collector.backfill")

#: Stop after this many consecutive empty months (Phase 0: sleep/HRV reach ~2 years).
EMPTY_MONTH_LIMIT = 3


def _one_line(text: Any, limit: int = 200) -> str:
    return " ".join(str(text).split())[:limit]


def month_of(day: date) -> str:
    """``date`` -> ``"YYYY-MM"``, the name ``sync`` gives a month file."""
    return f"{day.year:04d}-{day.month:02d}"


def month_bounds(month: str) -> tuple[date, date]:
    """First and last day of ``"YYYY-MM"``."""
    year, month_number = (int(part) for part in month.split("-"))
    first = date(year, month_number, 1)
    if month_number == 12:
        last = date(year + 1, 1, 1)
    else:
        last = date(year, month_number + 1, 1)
    return first, last.fromordinal(last.toordinal() - 1)


def previous_month(month: str) -> str:
    """The month before ``"YYYY-MM"``."""
    first, _last = month_bounds(month)
    return month_of(first.replace(day=1) - date.resolution)


def month_is_empty(raw_dir: Path | str, month: str) -> tuple[bool, str]:
    """``(empty, reason)`` for one month, judged from what is on disk.

    A month is empty when its activity list is an empty array *and* none of its
    sleep-summary entries has a non-null ``sleepTimeSeconds``. A missing or
    unreadable file counts as empty but says so in the reason, so the caller can
    log it rather than mistake it for "we reached the start of history".
    """
    raw_dir = Path(raw_dir)
    reasons: list[str] = []

    activities_path = raw_dir / "activities" / f"{month}.json"
    try:
        activities = json.loads(activities_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        reasons.append("no activity list")
    except (OSError, ValueError) as exc:
        reasons.append(f"unreadable activity list ({_one_line(exc)})")
    else:
        if isinstance(activities, list) and activities:
            return False, f"{len(activities)} activities"

    sleep_path = raw_dir / "sleep_summaries" / f"{month}.json"
    try:
        summaries = json.loads(sleep_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        reasons.append("no sleep summaries")
    except (OSError, ValueError) as exc:
        reasons.append(f"unreadable sleep summaries ({_one_line(exc)})")
    else:
        nights = [
            entry
            for entry in (summaries if isinstance(summaries, list) else [])
            if isinstance(entry, dict) and entry.get("sleepTimeSeconds") is not None
        ]
        if nights:
            return False, f"{len(nights)} nights"

    return True, ", ".join(reasons) or "nothing in it"


@dataclass
class BackfillResult:
    """What the walk covered."""

    months: int = 0
    runs: int = 0
    requests: int = 0
    failed: int = 0
    empty_months: int = 0
    #: The last month that was processed (``None`` if the walk never ran).
    stopped_at: str | None = None
    oldest: str | None = None
    #: Another collector job held the lock, so the walk did nothing at all.
    busy: bool = False
    #: The ``RunStats`` of the single normalize at the end (``None`` if it never
    #: ran); the caller refreshes the materialized views from its change counts.
    normalize_stats: Any = None

    def line(self) -> str:
        if self.busy:
            return f"backfill: skipped ({BUSY_MESSAGE})"
        return (
            f"backfill: months={self.months} runs={self.runs} "
            f"requests={self.requests} failed={self.failed}"
        )

    @property
    def exit_code(self) -> int:
        """``1`` when refused, or when anything failed."""
        if self.busy:
            return 1
        return 0 if self.failed == 0 else 1


def backfill(
    *,
    settings: Any,
    store: Any,
    metrics: Any = None,
    sync_fn: Callable[..., Any] | None = None,
    normalize_fn: Callable[..., Any] | None = None,
    client_factory: Callable[[], Any] | None = None,
    today: date | None = None,
    to: str | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> BackfillResult:
    """Walk the months, newest first, and load everything into the database."""
    if sync_fn is None:
        from .sync import sync as sync_fn
    if normalize_fn is None:
        from .normalize import run as normalize_fn
    if client_factory is None:
        from .runcycle import _default_client_factory

        client_factory = _default_client_factory(settings)

    try:
        locked = store.try_lock()
    except Exception as exc:
        # Cannot even reach the database: the same condition `run` reports as
        # stage="state", so it is counted the same way.
        log.error("backfill: cannot take the collector lock: %s", _one_line(exc))
        if metrics is not None:
            metrics.count_failure(STAGE_STATE)
        return BackfillResult(failed=1)
    if not locked:
        log.error("backfill: %s", BUSY_MESSAGE)
        return BackfillResult(busy=True)

    try:
        return _walk(
            store=store,
            settings=settings,
            metrics=metrics,
            sync_fn=sync_fn,
            normalize_fn=normalize_fn,
            client_factory=client_factory,
            today=today or date.today(),
            to=to,
            should_stop=should_stop,
        )
    finally:
        try:
            store.unlock()
        except Exception as exc:  # pragma: no cover - connection already gone
            log.warning("backfill: cannot release the collector lock: %s", _one_line(exc))


def _walk(
    *,
    store: Any,
    settings: Any,
    metrics: Any,
    sync_fn: Callable[..., Any],
    normalize_fn: Callable[..., Any],
    client_factory: Callable[[], Any],
    today: date,
    to: str | None,
    should_stop: Callable[[], bool] | None,
) -> BackfillResult:
    """The month walk proper, with the collector lock already held."""
    result = BackfillResult()
    consecutive_empty = 0
    month = previous_month(month_of(today))

    if to is not None:
        month_bounds(to)  # fail loudly on a malformed --to before any request

    while True:
        if should_stop is not None and should_stop():
            log.info("backfill: stopping before %s on request", month)
            result.stopped_at = result.oldest  # the last month that was processed
            break

        start, end = month_bounds(month)
        until = min(end, today)
        requests, written, runs, failed, stopped, month_error = _sync_month(
            month=month,
            since=start,
            until=until,
            today=today,
            settings=settings,
            sync_fn=sync_fn,
            client_factory=client_factory,
            should_stop=should_stop,
        )
        result.months += 1
        result.requests += requests
        result.runs += runs
        result.failed += failed
        if metrics is not None:
            metrics.count_api_requests(requests)
            if month_error:
                # The month's sync itself failed (network, Garmin refused): that
                # is a stage failure, not "a file in raw/ would not load", which
                # is what garmin_files_failed_total means.
                metrics.count_failure(STAGE_SYNC)
            else:
                metrics.count_files_failed(failed)

        empty, reason = month_is_empty(settings.raw_dir, month)
        result.empty_months += 1 if empty else 0
        result.oldest = month
        log.info(
            "backfill %s: files=%d runs=%d empty=%s (%s)",
            month,
            written,
            runs,
            "yes" if empty else "no",
            reason,
        )

        consecutive_empty = consecutive_empty + 1 if empty else 0

        if stopped:
            result.stopped_at = month
            break
        if to is not None and month <= to:
            break
        if consecutive_empty >= EMPTY_MONTH_LIMIT:
            log.info(
                "backfill: stopping after %d consecutive empty months (%s)",
                EMPTY_MONTH_LIMIT,
                month,
            )
            break
        following = previous_month(month)
        if following >= month:  # pragma: no cover - defensive
            break
        month = following

    _normalize_at_the_end(
        store=store,
        settings=settings,
        normalize_fn=normalize_fn,
        result=result,
        should_stop=should_stop,
    )
    # A *completed* clean walk is a successful cycle too, so the success gauge
    # survives a restart that happens before the scheduler's first cycle. An
    # interrupted walk (`stopped_at`) is not: claiming it would hide a real outage
    # from GarminCollectorStale for up to 6 h.
    if result.failed == 0 and result.stopped_at is None:
        try:
            store.write(last_run_success_at=datetime.now(timezone.utc))
        except Exception as exc:  # pragma: no cover - the walk already succeeded
            log.warning("backfill: cannot record the success time: %s", _one_line(exc))
    log.info("backfill: %s", result.line())
    return result


def _sync_month(
    *,
    month: str,
    since: date,
    until: date,
    today: date,
    settings: Any,
    sync_fn: Callable[..., Any],
    client_factory: Callable[[], Any],
    should_stop: Callable[[], bool] | None,
) -> tuple[int, int, int, int, bool, bool]:
    """Sync one month.

    Returns ``(requests, written, runs, failed, stopped, month_error)``, where
    ``month_error`` means the sync itself raised (as opposed to ``failed``, which
    counts individual files Garmin refused).
    """
    requests = 0
    try:
        with client_factory() as client:
            try:
                stats = sync_fn(
                    client=client,
                    since=since,
                    until=until,
                    raw_dir=settings.raw_dir,
                    force=False,
                    refresh_days=settings.refresh_days,
                    page_limit=settings.page_limit,
                    # The real date, not the month's end: with today=until every
                    # past month looked "recent" and was re-downloaded on each
                    # backfill (seen on .227: ~7 requests per month, for nothing).
                    today=today,
                    should_stop=should_stop,
                )
            finally:
                requests = int(getattr(client, "requests_made", 0) or 0)
    except _ABORT_ERRORS:
        raise
    except Exception as exc:
        log.error("backfill %s: sync failed: %s", month, _one_line(exc))
        return requests, 0, 0, 1, False, True
    return (
        requests,
        int(getattr(stats, "written", 0) or 0),
        int(getattr(stats, "runs", 0) or 0),
        int(getattr(stats, "failed", 0) or 0),
        bool(getattr(stats, "stopped", False)),
        False,
    )


def _normalize_at_the_end(
    *,
    store: Any,
    settings: Any,
    normalize_fn: Callable[..., Any],
    result: BackfillResult,
    should_stop: Callable[[], bool] | None,
) -> None:
    """One incremental normalize for everything the walk wrote."""
    try:
        stats = normalize_fn(
            sink=store.sink(),
            raw_dir=settings.raw_dir,
            watermark=store.normalize_watermark(),
            should_stop=should_stop,
        )
    except Exception as exc:
        log.error("backfill: normalize failed: %s", _one_line(exc))
        result.failed += 1
        return
    result.normalize_stats = stats
    result.failed += int(getattr(stats, "failed", 0) or 0)
    log.info(
        "backfill: normalized files=%d rows=%d failed=%d",
        int(getattr(stats, "files", 0) or 0),
        int(getattr(stats, "rows", 0) or 0),
        int(getattr(stats, "failed", 0) or 0),
    )
