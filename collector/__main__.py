"""CLI entry point.

    python -m collector sync --since YYYY-MM-DD      # Garmin API -> raw/
    python -m collector migrate                      # apply migrations/*.sql
    python -m collector normalize [--since D | --all]  # raw/ -> Postgres
    python -m collector run                          # one cycle: sync + normalize
    python -m collector backfill [--to YYYY-MM]      # month by month, newest first
    python -m collector serve                        # hourly cycles + /metrics
    python -m collector refresh-views [--force]      # refresh the materialized views

Logs go to stderr, one line per HTTP request plus one line per stored/skipped
file. The single machine-readable summary line goes to stdout, so
``... | tee run.log`` captures both streams and ``grep '^done'`` works:

* ``done: ...``         sync handled the range, every file is in place (exit 0);
* ``failed: ...``       sync handled the range but some files failed (exit 1);
* ``migrate: applied=N skipped=M``   migrations are up to date (exit 0);
* ``normalized: files=N rows=M failed=K``   raw/ is loaded (exit 0, or 1 if K>0).

A fatal error is logged as one truncated line (300 characters) so an HTML error
page from Garmin cannot flood the log.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
from datetime import date
from typing import Any

from garmin.client import (
    AuthError,
    ClientConfigError,
    GarminClient,
    TransportError,
)
from garmin_personal_api import GarminPersonalApiError

from .config import ConfigError, DbSettings, Settings, raw_dir_from_env
from .backfill import month_bounds
from .sync import SyncError, one_line, sync

__all__ = ["main"]

log = logging.getLogger("collector")

#: Longest fatal error message kept in the log; the rest is cut off.
FATAL_ERROR_LIMIT = 300


def _iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a date in YYYY-MM-DD form"
        ) from None


def _iso_month(value: str) -> str:
    try:
        first, last = month_bounds(value)
    except (ValueError, TypeError):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a month in YYYY-MM form"
        ) from None
    if last < first:  # pragma: no cover - defensive
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid month")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m collector",
        description="Fetch Garmin Connect data into the local raw store, and load it into Postgres.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser(
        "sync",
        help="fetch a date range into raw/ (safe to re-run)",
        description=(
            "Fetch daily data (sleep summaries, HRV, Body Battery, daily "
            "summaries, stress), per-day sleep, activity lists and running "
            "activities with their FIT files for an inclusive date range."
        ),
    )
    sync_parser.add_argument(
        "--since",
        required=True,
        type=_iso_date,
        metavar="YYYY-MM-DD",
        help="first date to fetch (inclusive)",
    )
    sync_parser.add_argument(
        "--until",
        type=_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="last date to fetch (inclusive); defaults to today",
    )
    sync_parser.add_argument(
        "--force",
        action="store_true",
        help="refetch files that already exist",
    )

    subparsers.add_parser(
        "migrate",
        help="apply pending migrations/*.sql (safe to re-run)",
        description=(
            "Apply the numbered SQL files in migrations/ in order, recording "
            "each in schema_migrations, and set the grafana_ro password from "
            "GRAFANA_RO_PASSWORD."
        ),
    )

    normalize_parser = subparsers.add_parser(
        "normalize",
        help="load raw/ into Postgres (safe to re-run)",
        description=(
            "Parse the files in raw/ and upsert them into the normalized "
            "tables. By default only files modified since the last successful "
            "run are read; --all rebuilds everything from scratch."
        ),
    )
    mode = normalize_parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--since",
        type=_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="re-read every file but only load rows dated on or after this date",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="re-read every file, ignoring the last-run watermark",
    )

    subparsers.add_parser(
        "run",
        help="one cycle: sync the automatic window, then normalize",
        description=(
            "Fetch from min(today - 2 days, last successful sync - 1 day), never "
            "more than 62 days back, then load raw/ incrementally. This is what "
            "`serve` runs every hour; run it by hand after an outage."
        ),
    )

    backfill_parser = subparsers.add_parser(
        "backfill",
        help="walk the months newest -> oldest, then normalize",
        description=(
            "Fetch one month at a time, starting with the month before the "
            "current one, and stop after 3 consecutive empty months or at --to. "
            "Re-running continues where an interrupted run stopped: month files "
            "already on disk are skipped."
        ),
    )
    backfill_parser.add_argument(
        "--to",
        type=_iso_month,
        default=None,
        metavar="YYYY-MM",
        help="oldest month to process (inclusive)",
    )

    refresh_parser = subparsers.add_parser(
        "refresh-views",
        help="refresh the materialized views (run_hr_drift)",
        description=(
            "REFRESH MATERIALIZED VIEW CONCURRENTLY for every materialized view in "
            "collector.db.REFRESH_TARGETS. normalize/run do this on their own when "
            "they change a view's input tables; this command is for when they could "
            "not, or after loading rows by hand."
        ),
    )
    refresh_parser.add_argument(
        "--force",
        action="store_true",
        help="refresh even if nothing looks changed",
    )

    subparsers.add_parser(
        "serve",
        help="run a cycle at startup and then hourly at :17, serving /metrics",
        description=(
            "Long-running scheduler: one cycle at startup, then every hour at "
            "minute 17 local time, plus Prometheus metrics on METRICS_PORT. "
            "SIGTERM ends the current cycle cleanly and exits."
        ),
    )

    return parser


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        stream=sys.stderr,
    )
    # The official client logs its own request lines at INFO; ours is the single
    # request log, so keep only its warnings/errors.
    for noisy in ("garmin_personal_api", "urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _run_sync(args: argparse.Namespace, settings: Settings) -> int:
    until = args.until or settings.today
    if args.since > until:
        print(
            f"error: --since {args.since} is after --until {until}",
            file=sys.stderr,
            flush=True,
        )
        return 2
    if args.since > settings.today:
        print(
            f"error: --since {args.since} is in the future "
            f"(today is {settings.today})",
            file=sys.stderr,
            flush=True,
        )
        return 2

    log.info(
        "sync %s..%s force=%s refresh_days=%d spacing=%ss raw=%s",
        args.since,
        until,
        args.force,
        settings.refresh_days,
        settings.spacing_s,
        settings.raw_dir,
    )
    try:
        with GarminClient(
            api_key=settings.api_key,
            token_cache_file=settings.token_cache_file,
            spacing_s=settings.spacing_s,
            max_attempts=settings.max_attempts,
            timeout_s=settings.timeout_s,
        ) as client:
            stats = sync(
                client=client,
                since=args.since,
                until=until,
                raw_dir=settings.raw_dir,
                force=args.force,
                refresh_days=settings.refresh_days,
                page_limit=settings.page_limit,
                today=settings.today,
            )
            api_requests = client.requests_made
    except (
        ClientConfigError,
        AuthError,
        ConfigError,
        SyncError,
        GarminPersonalApiError,
        TransportError,
        OSError,
    ) as exc:
        log.error("sync failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1

    summary = (
        f"since={args.since} until={until} written={stats.written} "
        f"skipped={stats.skipped} runs={stats.runs} failed={stats.failed} "
        f"api_requests={api_requests}"
    )
    if stats.failed:
        log.error("%d file(s) failed; re-run to retry them", stats.failed)
        print(f"failed: {summary}", flush=True)
        return 1
    print(f"done: {summary}", flush=True)
    return 0


def _database_failures() -> tuple[type[BaseException], ...]:
    """Errors a database command reports as one line instead of a traceback.

    ``psycopg`` is imported here (not at module level) so that ``sync`` and the
    offline test suite never need the driver.
    """
    from .db import DbError, database_errors

    return (ConfigError, DbError, OSError, ValueError) + database_errors()


def _run_migrate(args: argparse.Namespace) -> int:
    from . import db

    db_settings = DbSettings.from_env()
    password = (os.environ.get("GRAFANA_RO_PASSWORD") or "").strip()
    log.info("migrate: target %s", db_settings.describe())
    try:
        with db.connect(db_settings) as conn:
            applied, skipped = db.migrate(conn, grafana_ro_password=password)
    except _database_failures() as exc:
        log.error("migrate failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1
    print(f"migrate: applied={len(applied)} skipped={len(skipped)}", flush=True)
    return 0


def _run_normalize(args: argparse.Namespace) -> int:
    from . import db
    from .normalize import run as run_normalize
    from .runcycle import BUSY_MESSAGE

    db_settings = DbSettings.from_env()
    raw_dir = raw_dir_from_env()
    explicit = args.all or args.since is not None
    log.info(
        "normalize: raw=%s target=%s since=%s all=%s",
        raw_dir,
        db_settings.describe(),
        args.since,
        args.all,
    )
    try:
        with db.connect(db_settings) as conn:
            store = db.DbStateStore(conn, settings=db_settings)
            if not db.try_lock(conn):
                # Same lock the scheduler and run/backfill take: two writers into
                # the same tables is exactly what it exists to prevent.
                log.error("normalize: %s", BUSY_MESSAGE)
                return 1
            sink = db.DbSink(conn)
            # The watermark is this run's start time, not its end: a file that
            # lands while we are running is picked up by the next run.
            started_at = db.now(conn)
            watermark = None if explicit else db.last_success_at(conn)
            stats = run_normalize(
                sink=sink,
                raw_dir=raw_dir,
                since=args.since,
                all_=args.all,
                watermark=watermark,
            )
            if not stats.failed:
                db.set_last_success_at(conn, started_at)
            # Refresh after the rows are committed; the refresh itself opens its
            # own autocommit connection (REFRESH ... CONCURRENTLY needs one).
            _refresh_changed(store, stats)
    except _database_failures() as exc:
        log.error("normalize failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1

    print(stats.line(), flush=True)
    if stats.failed:
        log.error(
            "%d file(s) failed; the watermark was not advanced, so the next run "
            "retries them",
            stats.failed,
        )
        return 1
    return 0


def _refresh_changed(store: Any, stats: Any) -> None:
    """Refresh the materialized views a normalize run made stale (never fatal)."""
    changed = getattr(stats, "changed_by_table", None) or {}
    if not changed:
        return
    try:
        store.refresh_views(changed)
    except _database_failures() as exc:
        log.error(
            "cannot refresh the analysis views (run `collector refresh-views "
            "--force`): %s",
            one_line(exc, FATAL_ERROR_LIMIT),
        )


def _metrics_or_none() -> tuple[Any, int]:
    """Build ``Metrics``; on a missing library, report it the way sync errors are."""
    from .metrics import Metrics, MetricsUnavailable

    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return None, 1
    try:
        return Metrics(api_key_expires=settings.api_key_expires), 0
    except MetricsUnavailable as exc:
        log.error("%s", one_line(exc, FATAL_ERROR_LIMIT))
        return None, 1


def _run_once(args: argparse.Namespace) -> int:
    """``collector run``: one sync + normalize cycle, by hand."""
    from . import db
    from .runcycle import run_cycle

    settings = Settings.from_env()
    db_settings = DbSettings.from_env()
    metrics, code = _metrics_or_none()
    if metrics is None:
        return code

    log.info("run: target %s raw=%s", db_settings.describe(), settings.raw_dir)
    try:
        with db.connect(db_settings) as conn:
            store = db.DbStateStore(conn, settings=db_settings)
            state = store.read()
            metrics.restore(state.counters)
            metrics.restore_success(state.last_run_success_at)
            result = run_cycle(settings=settings, metrics=metrics, store_factory=lambda: _fixed_store(store))
    except _database_failures() as exc:
        metrics.count_failure("state")
        log.error("run failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1

    print(result.line(), flush=True)
    if result.error:
        log.error("run: %s", result.error)
    return result.exit_code


@contextlib.contextmanager
def _fixed_store(store: Any):
    """A store factory that reuses an already-open connection (the manual path)."""
    yield store


def _run_backfill(args: argparse.Namespace) -> int:
    """``collector backfill``: months newest -> oldest, then one normalize."""
    from . import db
    from .backfill import backfill

    settings = Settings.from_env()
    db_settings = DbSettings.from_env()
    metrics, code = _metrics_or_none()
    if metrics is None:
        return code

    log.info(
        "backfill: target %s raw=%s to=%s",
        db_settings.describe(),
        settings.raw_dir,
        args.to,
    )
    try:
        with db.connect(db_settings) as conn:
            store = db.DbStateStore(conn, settings=db_settings)
            state = store.read()
            metrics.restore(state.counters)
            metrics.restore_success(state.last_run_success_at)
            result = backfill(
                settings=settings,
                store=store,
                metrics=metrics,
                to=args.to,
            )
            # The walk incremented api_requests/files_failed; persist them while
            # the connection is still open, so a restart cannot silently lose
            # them (`run`/`serve` write the mirrors back; backfill must too).
            db.write_state(conn, counters=metrics.snapshot())
            # The walk ended with one normalize; refresh what it made stale.
            _refresh_changed(store, result.normalize_stats)
    except _database_failures() as exc:
        log.error("backfill failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1

    print(result.line(), flush=True)
    return result.exit_code


def _run_refresh_views(args: argparse.Namespace) -> int:
    """``collector refresh-views``: REFRESH ... CONCURRENTLY the materialized views."""
    from . import db

    db_settings = DbSettings.from_env()
    log.info("refresh-views: target %s force=%s", db_settings.describe(), args.force)
    try:
        durations = db.refresh_views(db_settings, force=args.force)
    except _database_failures() as exc:
        log.error("refresh-views failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1

    if not durations:
        print("refresh-views: nothing to refresh", flush=True)
        return 0
    for view, seconds in durations.items():
        print(f"refresh-views: {view} {round(seconds * 1000)} ms", flush=True)
    return 0


def _run_serve(args: argparse.Namespace) -> int:
    """``collector serve``: startup cycle, then hourly at :17, plus /metrics."""
    import signal
    import threading

    from . import db
    from .runcycle import POLICY_SKIP, local_now, run_cycle
    from .serve import serve

    settings = Settings.from_env()
    db_settings = DbSettings.from_env()
    metrics, code = _metrics_or_none()
    if metrics is None:
        return code

    try:
        with db.connect(db_settings) as conn:
            state = db.read_state(conn)
            metrics.restore(state.counters)
            # A Gauge reads 0 from creation, so without this a restart looks like
            # a 6-hour outage until the first cycle finishes.
            metrics.restore_success(state.last_run_success_at)
    except _database_failures() as exc:
        log.warning(
            "serve: cannot read collector_state yet (%s); counters start at 0",
            one_line(exc, FATAL_ERROR_LIMIT),
        )
    try:
        metrics.start_server(settings.metrics_port)
    except OSError as exc:
        log.error(
            "serve: cannot serve metrics on :%d: %s",
            settings.metrics_port,
            one_line(exc, FATAL_ERROR_LIMIT),
        )
        return 1

    def persist_counters() -> None:
        """Write the counter mirrors between cycles (skips, shutdown)."""
        try:
            with db.connect(db_settings) as conn:
                db.write_state(conn, counters=metrics.snapshot())
        except _database_failures() as exc:
            log.warning(
                "serve: cannot persist the counter mirrors: %s",
                one_line(exc, FATAL_ERROR_LIMIT),
            )

    def note_skips(count: int) -> None:
        metrics.count_slots_skipped(count)
        persist_counters()

    stop = threading.Event()

    def _handle(signum: int, _frame: object) -> None:
        log.info("serve: signal %d, finishing the current step", signum)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _handle)

    log.info(
        "serve: target %s raw=%s metrics=:%d",
        db_settings.describe(),
        settings.raw_dir,
        settings.metrics_port,
    )
    serve(
        cycle=lambda: run_cycle(
            settings=settings,
            metrics=metrics,
            should_stop=stop.is_set,
            # A held lock means "skip this slot", not "this cycle failed".
            busy_policy=POLICY_SKIP,
        ),
        clock=local_now,
        stop_event=stop,
        on_skipped=note_skips,
    )
    # A skipped slot and the last cycle's counters are only in memory until now.
    persist_counters()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging()

    try:
        if args.command == "sync":
            return _run_sync(args, Settings.from_env())
        if args.command == "migrate":
            return _run_migrate(args)
        if args.command == "normalize":
            return _run_normalize(args)
        if args.command == "run":
            return _run_once(args)
        if args.command == "backfill":
            return _run_backfill(args)
        if args.command == "serve":
            return _run_serve(args)
        if args.command == "refresh-views":
            return _run_refresh_views(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1

    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
