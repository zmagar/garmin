"""CLI entry point.

    python -m collector sync --since YYYY-MM-DD      # Garmin API -> raw/
    python -m collector migrate                      # apply migrations/*.sql
    python -m collector normalize [--since D | --all]  # raw/ -> Postgres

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
import logging
import os
import sys
from datetime import date

from garmin.client import (
    AuthError,
    ClientConfigError,
    GarminClient,
    TransportError,
)
from garmin_personal_api import GarminPersonalApiError

from .config import ConfigError, DbSettings, Settings, raw_dir_from_env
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
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1

    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
