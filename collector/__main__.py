"""CLI entry point.

    python -m collector sync --since YYYY-MM-DD      # Garmin API -> raw/
    python -m collector migrate                      # apply migrations/*.sql
    python -m collector normalize [--since D | --all]  # raw/ -> Postgres
    python -m collector run                          # one cycle: sync + normalize
    python -m collector backfill [--to YYYY-MM]      # month by month, newest first
    python -m collector serve                        # hourly cycles + /metrics
    python -m collector refresh-views [--force]      # refresh the materialized views
    python -m collector briefing [--date D] [--dry-run] [--no-llm] [--force]
                                                     # the morning briefing
    python -m collector weekly [--week D] [--dry-run] [--no-llm] [--force]
                                                     # the Sunday weekly summary
    python -m collector weather-backfill [--since D] [--limit N] [--dry-run]
                                                     # fetch historical weather
    python -m collector heat-fit [--dry-run]          # refit the heat slopes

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
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from garmin.client import (
    AuthError,
    ClientConfigError,
    GarminClient,
    TransportError,
)
from garmin_personal_api import GarminPersonalApiError

from .config import BriefingSettings, ConfigError, DbSettings, Settings, raw_dir_from_env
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

    briefing_parser = subparsers.add_parser(
        "briefing",
        help="build (and send) the morning briefing for one local date",
        description=(
            "Ask the Phase 4 views about one morning, render the template, optionally "
            "let the local model reword it (and check what it said), then push it to "
            "the phone. Normally the scheduler does this between 06:00 and 10:45; "
            "this command is for a dry run and for when a morning went wrong."
        ),
    )
    briefing_parser.add_argument(
        "--date",
        type=_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="the local date to brief (default: today in analysis_config_text)",
    )
    briefing_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the facts, the template, the model's text and the verdict; send nothing",
    )
    briefing_parser.add_argument(
        "--no-llm",
        action="store_true",
        help="skip the model even when BRIEFING_LLM_MODEL is set",
    )
    briefing_parser.add_argument(
        "--force",
        action="store_true",
        help="ignore the once-per-day rule (and allow sending a past --date)",
    )

    weekly_parser = subparsers.add_parser(
        "weekly",
        help="build (and send) the weekly summary for one ISO week",
        description=(
            "Ask the Phase 4 and 7 views about one ISO week (Monday to Sunday), render "
            "the template, optionally let the local model reword it (and check what it "
            "said), then push it to the phone. Normally the scheduler does this on "
            "Sunday evening; this command is for a dry run and for when a week went "
            "wrong."
        ),
    )
    weekly_parser.add_argument(
        "--week",
        type=_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="any day of the ISO week to summarise (default: this week)",
    )
    weekly_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the facts, the template, the model's text and the verdict; send nothing",
    )
    weekly_parser.add_argument(
        "--no-llm",
        action="store_true",
        help="skip the model even when BRIEFING_LLM_MODEL is set",
    )
    weekly_parser.add_argument(
        "--force",
        action="store_true",
        help="ignore the once-per-week rule (and allow sending a past week)",
    )

    weather_parser = subparsers.add_parser(
        "weather-backfill",
        help="fetch historical hourly weather for the runs already stored",
        description=(
            "Ask Open-Meteo for one month of hourly weather per rounded position the "
            "outdoor runs cover, newest first and spaced like every other outbound "
            "request. Unlike the scheduled cycle it is not capped per run unless "
            "--limit says so. Re-running resumes for free: the work is derived from "
            "the database, not from a checkpoint."
        ),
    )
    weather_parser.add_argument(
        "--since", type=_iso_date, default=None, metavar="YYYY-MM-DD",
        help="only months from this date on (default: all of them)",
    )
    weather_parser.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="stop after N requests",
    )
    weather_parser.add_argument(
        "--dry-run", action="store_true", help="print the plan and send nothing",
    )

    heat_parser = subparsers.add_parser(
        "heat-fit",
        help="refit the heat slope (the numbers behind the adjusted views)",
        description=(
            "Recompute heat_fit from the runs in the database: Theil-Sen on detrended "
            "residuals, Sen's 95% CI, and the honesty gate. Runs after every normalize; "
            "this is the manual version, for a dry run and for tuning."
        ),
    )
    heat_parser.add_argument(
        "--dry-run", action="store_true", help="print the numbers, write nothing",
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
            try:
                zone_name = db.read_time_zone(conn)
            except Exception:
                # A fresh database, a fake connection in a test, or psycopg missing:
                # the cycle works without a zone (epoch timestamps only), so this is
                # not fatal and must not stop the run.
                zone_name = None
            result = run_cycle(
                settings=settings,
                metrics=metrics,
                store_factory=lambda: _fixed_store(store),
                zone_name=zone_name,
            )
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
    from .briefing import run as briefing_run
    from .config import WeeklySettings
    from .runcycle import POLICY_SKIP, local_now, refresh_sleep_stage, run_cycle
    from .serve import (
        MorningSchedule,
        Track,
        WeeklySchedule,
        next_weekly_check,
        serve,
        weekly_window_epochs,
        window_epochs,
    )
    from .weekly import run as weekly_run

    settings = Settings.from_env()
    db_settings = DbSettings.from_env()
    metrics, code = _metrics_or_none()
    if metrics is None:
        return code

    #: The last briefing epoch, restored from the log and updated on every send, so
    #: the window-start gauge can be published before the first check of the day.
    last_briefing: dict[str, float | None] = {"epoch": None}
    #: The same for the weekly summary, over whole weeks.
    last_weekly: dict[str, float | None] = {"epoch": None}

    zone_name = (os.environ.get("TZ") or "").strip()
    try:
        with db.connect(db_settings) as conn:
            state = db.read_state(conn)
            metrics.restore(state.counters)
            # A Gauge reads 0 from creation, so without this a restart looks like
            # a 6-hour outage until the first cycle finishes.
            metrics.restore_success(state.last_run_success_at)
            # The briefing log is the counter for the briefing metrics, for the
            # same reason: garmin_last_briefing_timestamp_seconds reads 0, and 0
            # would fire GarminBriefingMissed after every restart.
            restore = db.read_briefing_metrics(conn)
            metrics.restore_briefing(restore)
            if restore.last_sent_at is not None:
                last_briefing["epoch"] = restore.last_sent_at.timestamp()
            weekly_restore = db.read_weekly_metrics(conn)
            metrics.restore_weekly(weekly_restore)
            if weekly_restore.last_sent_at is not None:
                last_weekly["epoch"] = weekly_restore.last_sent_at.timestamp()
            zone_name = db.read_time_zone(conn)
    except _database_failures() as exc:
        log.warning(
            "serve: cannot read collector_state yet (%s); counters start at 0",
            one_line(exc, FATAL_ERROR_LIMIT),
        )
    if not zone_name:
        zone_name = "UTC"
        log.warning(
            "serve: no time zone from the database yet, falling back to UTC; the "
            "morning window will be wrong until migrate has run"
        )
    zone = ZoneInfo(zone_name)
    container_zone = (os.environ.get("TZ") or "").strip()
    if container_zone and container_zone != zone_name:
        log.warning(
            "serve: TZ=%s but analysis_config_text.time_zone=%s; the briefing "
            "follows the database, the rest of the collector follows TZ",
            container_zone,
            zone_name,
        )
    briefing = BriefingSettings.from_env()
    schedule = MorningSchedule(
        window_start=briefing.window_start,
        window_end=briefing.window_end,
        every_min=briefing.every_min,
        zone=zone,
    )
    weekly = WeeklySettings.from_env(delivery=briefing)
    weekly_schedule = WeeklySchedule(
        send_at=weekly.send_at,
        every_min=weekly.every_min,
        window_end=weekly.window_end,
        zone=zone,
    )

    def publish_windows(local_now: Any) -> None:
        """Publish each window as two epochs so the rules need no time zone.

        Only for a track that exists: with no HA token there is no message to miss,
        and an absent series is what keeps the two missed rules quiet.
        """
        if morning is not None:
            start_epoch, deadline_epoch = window_epochs(
                local_now, schedule, last_briefing=last_briefing["epoch"]
            )
            metrics.set_briefing_window(
                start_epoch=start_epoch, deadline_epoch=deadline_epoch
            )
        if weekly_track is not None:
            start_epoch, deadline_epoch = weekly_window_epochs(
                local_now, weekly_schedule, last_weekly=last_weekly["epoch"]
            )
            metrics.set_weekly_window(
                start_epoch=start_epoch, deadline_epoch=deadline_epoch
            )

    def sleep_is_loaded(conn: Any, day: Any) -> bool:
        with conn.cursor() as cur:
            cur.execute(
                "select total_s is not null from sleep_daily where date = %s", (day,)
            )
            row = cur.fetchone()
        return bool(row and row[0])

    def morning_job() -> Any:
        """One 15-minute check: the lock, the sleep refresh, the send."""
        local_now = datetime.now(zone)
        publish_windows(local_now)
        with db.connect(db_settings) as conn:
            store = db.DbStateStore(conn, settings=db_settings)

            def fetch_sleep() -> bool:
                outcome = refresh_sleep_stage(
                    store=store,
                    settings=settings,
                    day=local_now.date(),
                    metrics=metrics,
                    should_stop=stop.is_set,
                )
                if outcome.fatal:
                    return False
                return sleep_is_loaded(conn, local_now.date())

            result = briefing_run.morning(
                conn=conn,
                settings=settings,
                briefing=briefing,
                metrics=metrics,
                now=local_now,
                store=store,
                fetch_sleep=fetch_sleep,
                allow_llm=True,
            )
            # Read today's row back rather than trusting this process's memory: a
            # `briefing --force` in another container sends too, and the window-start
            # gauge must follow it or the rule fires at 10:45 on a day that was sent.
            row = db.read_briefing_row(conn, local_now.date())
            if row is not None and row.sent_at is not None:
                last_briefing["epoch"] = row.sent_at.timestamp()
                publish_windows(local_now)
            return result

    def note_morning(outcome: Any) -> None:
        """The check counts its own outcome; here we remember the send and persist."""
        if getattr(outcome, "action", None) == "sent":
            last_briefing["epoch"] = datetime.now(zone).timestamp()
            publish_windows(datetime.now(zone))
        persist_counters()

    def weekly_job() -> Any:
        """One Sunday check: the lock, the facts, the send."""
        local_now = datetime.now(zone)
        publish_windows(local_now)
        with db.connect(db_settings) as conn:
            store = db.DbStateStore(conn, settings=db_settings)
            result = weekly_run.weekly(
                conn=conn,
                weekly=weekly,
                metrics=metrics,
                now=local_now,
                store=store,
                allow_llm=True,
            )
            # Read the week's row back rather than trusting this process's memory: a
            # `weekly --force` in another container sends too, and the window-start
            # gauge must follow it or the rule fires at 21:15 on a week that was sent.
            row = db.read_weekly_row(conn, result.week_start) if result.week_start else None
            if row is not None and row.sent_at is not None:
                last_weekly["epoch"] = row.sent_at.timestamp()
                publish_windows(local_now)
            return result

    def note_weekly(outcome: Any) -> None:
        if getattr(outcome, "action", None) in ("sent", "already_sent"):
            last_weekly["epoch"] = last_weekly["epoch"] or datetime.now(zone).timestamp()
            publish_windows(datetime.now(zone))
        persist_counters()

    def note_weekly_skipped(count: int) -> None:
        for _ in range(max(0, count)):
            metrics.count_weekly_check("skipped_overrun")
        persist_counters()

    def note_morning_skipped(count: int) -> None:
        for _ in range(max(0, count)):
            metrics.count_briefing_check("skipped_overrun")
        persist_counters()

    morning = morning_job if briefing.can_send else None
    if morning is None:
        log.warning("serve: HA_TOKEN is not set, so the morning briefing is disabled")
    weekly_track = (
        Track(
            name="weekly",
            next_due=lambda now: next_weekly_check(now, weekly_schedule),
            job=weekly_job,
            on_outcome=note_weekly,
            on_skipped=note_weekly_skipped,
        )
        if weekly.can_send
        else None
    )
    if weekly_track is None:
        log.warning("serve: HA_TOKEN is not set, so the weekly summary is disabled")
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
    publish_windows(datetime.now(zone))

    def cycle_job() -> Any:
        """One cycle, then re-publish both windows: they must never go stale."""
        outcome = run_cycle(
            settings=settings,
            metrics=metrics,
            should_stop=stop.is_set,
            # A held lock means "skip this slot", not "this cycle failed".
            busy_policy=POLICY_SKIP,
            zone_name=zone_name,
        )
        publish_windows(datetime.now(zone))
        return outcome

    serve(
        cycle=cycle_job,
        clock=local_now,
        stop_event=stop,
        on_skipped=note_skips,
        morning=morning,
        morning_schedule=schedule,
        on_morning=note_morning,
        on_morning_skipped=note_morning_skipped,
        extra_tracks=(weekly_track,) if weekly_track is not None else (),
    )
    # A skipped slot and the last cycle's counters are only in memory until now.
    persist_counters()
    return 0


def _fixed(value: Any, places: int, *, signed: bool = False) -> str:
    """A numeric column for a one-line report: fixed places, ``-`` when NULL.

    Postgres numeric division carries dozens of digits (an R² printed 55 of them).
    """
    if value is None:
        return "-"
    return f"{float(value):{'+' if signed else ''}.{places}f}"


def _run_weather_backfill(args: argparse.Namespace) -> int:
    """``collector weather-backfill``: fetch the weather for runs already stored."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from . import db
    from .config import WeatherSettings
    from .runcycle import BUSY_MESSAGE
    from .weather import from_month, plan, run as weather_run, thresholds, wanted

    db_settings = DbSettings.from_env()
    settings = WeatherSettings.from_env()
    try:
        with db.connect(db_settings) as conn:
            zone_name = db.read_time_zone(conn)
            zone = ZoneInfo(zone_name)
            now = datetime.now(zone)
            store = db.DbStateStore(conn, settings=db_settings)
            if not store.try_lock():
                log.error("weather-backfill: %s", BUSY_MESSAGE)
                return 1
            try:
                raw_dir = raw_dir_from_env()
                if args.dry_run:
                    retry_after_hours, recent_days = thresholds(conn)
                    pending = plan(
                        from_month(wanted(conn), args.since),
                        raw_dir,
                        now=now,
                        today=now.date(),
                        retry_after_hours=retry_after_hours,
                        recent_days=recent_days,
                    )
                    for item in pending[: args.limit or len(pending)]:
                        print(
                            f"would fetch {item.tier} {item.month} "
                            f"at {item.lat:.1f},{item.lon:.1f}"
                        )
                    print(f"weather-backfill: planned={len(pending)} (dry run)")
                    return 0
                stats = weather_run(
                    conn=conn,
                    settings=settings,
                    raw_dir=raw_dir,
                    zone=zone,
                    timezone_name=zone_name,
                    today=now.date(),
                    limit=None,
                    # The per-cycle cap (WEATHER_MAX_REQUESTS_PER_CYCLE) is for the
                    # scheduler; a backfill asked for by hand runs to the end unless
                    # --limit says otherwise. Spacing still applies to every request.
                    max_requests=args.limit if args.limit is not None else sys.maxsize,
                    since=args.since,
                    now=now,
                )
                # Load the weather files, as the run cycle's second pass does: without
                # this a fetched month sits in raw/ until the next scheduled normalize.
                # Always, not only after a fetch, so a month cached by an earlier run
                # is loaded too (a few dozen small files; the upsert skips unchanged
                # rows). Weather only, and the watermark is left alone, because this
                # pass did not look at anything else.
                from .normalize import run as run_normalize

                loaded = run_normalize(
                    sink=db.DbSink(conn),
                    raw_dir=raw_dir,
                    all_=True,
                    only=("weather",),
                    zone=zone,
                )
                print(loaded.line(), flush=True)
                _refresh_changed(store, loaded)
                if loaded.failed:
                    log.error("weather-backfill: %d weather file(s) failed to load",
                              loaded.failed)
                    return 1
            finally:
                store.unlock()
    except _database_failures() as exc:
        log.error("weather-backfill failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1
    print(stats.line())
    return 0 if not stats.failed and not stats.rejected else 1


def _run_heat_fit(args: argparse.Namespace) -> int:
    """``collector heat-fit``: refit the heat slope, or print what is stored."""
    from . import db
    from .heat import compute, refit
    from .heat import classify as heat_classify

    db_settings = DbSettings.from_env()
    try:
        with db.connect(db_settings) as conn:
            if args.dry_run:
                for data in compute(conn):
                    ok, reason = heat_classify(
                        n_runs=int(data["n_runs"]),
                        spread=float(data["spread"]),
                        ci_low=float(data["ci_low"]),
                        ci_high=float(data["ci_high"]),
                        min_runs=float(data["min_runs"]),
                        min_spread=float(data["min_spread"]),
                    )
                    print(
                        f"{data['metric']}: n={data['n_runs']} "
                        f"slope={float(data['slope']):+.5f} "
                        f"ci=[{float(data['ci_low']):+.5f}, {float(data['ci_high']):+.5f}] "
                        f"spread={float(data['spread']):.1f} "
                        f"r2_dew={_fixed(data['r2_dew_point'], 4)} "
                        f"r2_temp={_fixed(data['r2_temperature'], 4)} "
                        f"raw_slope={_fixed(data['raw_slope'], 5, signed=True)} "
                        f"gate={'on' if ok else 'off'} ({reason})"
                    )
                return 0
            rows = refit(conn)
    except _database_failures() as exc:
        log.error("heat-fit failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1
    for row in rows:
        print(row.sentence())
    return 0


def _run_weekly(args: argparse.Namespace) -> int:
    """``collector weekly``: one explicit run of the weekly summary."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from . import db
    from .config import WeeklySettings
    from .runcycle import BUSY_MESSAGE
    from .weekly import run as weekly_run
    from .weekly.facts import week_bounds

    db_settings = DbSettings.from_env()
    try:
        weekly = WeeklySettings.from_env()
    except ConfigError as exc:
        log.error("weekly: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1
    if not args.dry_run and not weekly.can_send:
        log.error("weekly: HA_TOKEN is not set, so nothing can be sent (try --dry-run)")
        return 1

    try:
        with db.connect(db_settings) as conn:
            zone = ZoneInfo(db.read_time_zone(conn))
            now = datetime.now(zone)
            week_start, _ = week_bounds(args.week or now.date())
            current_week, _ = week_bounds(now.date())
            if not args.dry_run and week_start != current_week and not args.force:
                log.error(
                    "weekly: the week of %s is not this week; add --force to send it "
                    "anyway",
                    week_start,
                )
                return 2
            store = db.DbStateStore(conn, settings=db_settings)
            if not store.try_lock():
                log.error("weekly: %s", BUSY_MESSAGE)
                return 1
            try:
                result = weekly_run.run_once(
                    conn=conn,
                    weekly=weekly,
                    week_start=week_start,
                    now=now,
                    allow_llm=not args.no_llm,
                    force=args.force,
                    dry_run=args.dry_run,
                )
            finally:
                store.unlock()
    except _database_failures() as exc:
        log.error("weekly failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1
    return 0 if result.action in ("sent", "dry_run") else 1


def _run_briefing(args: argparse.Namespace) -> int:
    """``collector briefing``: one explicit run of the morning briefing."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from . import db
    from .briefing import run as briefing_run
    from .config import BriefingSettings
    from .runcycle import BUSY_MESSAGE

    db_settings = DbSettings.from_env()
    try:
        briefing = BriefingSettings.from_env()
    except ConfigError as exc:
        log.error("briefing: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1
    if not args.dry_run and not briefing.can_send:
        log.error("briefing: HA_TOKEN is not set, so nothing can be sent (try --dry-run)")
        return 1

    try:
        with db.connect(db_settings) as conn:
            zone = ZoneInfo(db.read_time_zone(conn))
            now = datetime.now(zone)
            day = args.date or now.date()
            if not args.dry_run and day != now.date() and not args.force:
                log.error(
                    "briefing: --date %s is not today; add --force to send it anyway",
                    day,
                )
                return 2
            store = db.DbStateStore(conn, settings=db_settings)
            if not store.try_lock():
                log.error("briefing: %s", BUSY_MESSAGE)
                return 1
            try:
                result = briefing_run.run_once(
                    conn=conn,
                    briefing=briefing,
                    day=day,
                    now=now,
                    allow_llm=not args.no_llm,
                    force=args.force,
                    dry_run=args.dry_run,
                )
            finally:
                store.unlock()
    except _database_failures() as exc:
        log.error("briefing failed: %s", one_line(exc, FATAL_ERROR_LIMIT))
        return 1
    return 0 if result.action in ("sent", "dry_run") else 1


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
        if args.command == "briefing":
            return _run_briefing(args)
        if args.command == "weekly":
            return _run_weekly(args)
        if args.command == "weather-backfill":
            return _run_weather_backfill(args)
        if args.command == "heat-fit":
            return _run_heat_fit(args)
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
