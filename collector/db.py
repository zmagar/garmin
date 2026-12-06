"""Thin Postgres layer: connection, migrations, upsert, normalize watermark.

Everything that is not plumbing lives elsewhere: the parsing is in
``collector.parse`` (pure functions) and the orchestration is in
``collector.normalize``. This module only turns row dicts into SQL.

``psycopg`` is imported inside the functions, so importing this module without
the driver installed fails with a clear message instead of an ImportError at
import time.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .config import DbSettings

__all__ = [
    "ADVISORY_LOCK_KEY",
    "BriefingMetrics",
    "BriefingRow",
    "COLLECTOR_LOCK_KEY",
    "CollectorState",
    "DbError",
    "DbSink",
    "DbStateStore",
    "MIGRATIONS_DIR",
    "STATE_COUNTERS",
    "REFRESH_TARGETS",
    "UPSERT_CHUNK_ROWS",
    "LogMetrics",
    "LogRow",
    "claim_briefing",
    "claim_log_row",
    "claim_weekly",
    "connect",
    "connect_autocommit",
    "database_errors",
    "finish_briefing",
    "finish_log_row",
    "finish_weekly",
    "last_success_at",
    "latest_data_epochs",
    "migrate",
    "now",
    "read_briefing_metrics",
    "read_briefing_row",
    "read_log_metrics",
    "read_log_row",
    "read_weekly_metrics",
    "read_weekly_row",
    "read_state",
    "read_time_zone",
    "refresh_views",
    "set_last_success_at",
    "try_lock",
    "unlock",
    "write_state",
]
log = logging.getLogger("collector.db")

#: ``migrations/*.sql`` shipped in the image next to the ``collector`` package.
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

#: Rows per INSERT statement; keeps the bind-parameter count far from the limit.
UPSERT_CHUNK_ROWS = 500

#: Fixed key for ``pg_advisory_lock``; serialises concurrent ``migrate`` runs.
ADVISORY_LOCK_KEY = 0x6761726D696E  # "garmin" -- held by `migrate` only

#: "One collector job at a time" (0x6761726D72 = "garmr"). Session-level, taken by
#: `run`, `backfill` and `normalize` -- never by `migrate`, which has its own key
#: because a migration must be able to run while a cycle is fetching.
COLLECTOR_LOCK_KEY = 0x6761726D72

#: Table and column names are interpolated into SQL, so they must be plain.
_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")

#: Longest error text echoed into a log line.
_ERROR_LIMIT = 300

#: Materialized views and the base tables each one reads. A refresh only happens
#: when a normalize run actually changed one of those tables.
REFRESH_TARGETS: Mapping[str, tuple[str, ...]] = {
    "run_hr_drift": ("runs", "run_samples"),
    # Zone seconds come from the samples; the boundaries come from runs.max_hr_bpm
    # (through analysis_hr_max()), so both tables move the numbers.
    "run_hr_zones": ("runs", "run_samples"),
    # The fitness estimate aggregates every sample of every outdoor run, and it
    # also reads resting HR (a corrected resting rate re-derives the runs it
    # covers), so all three tables have to trigger a refresh.
    "fitness_estimate": ("runs", "run_samples", "wellness_daily"),
}

#: Counter columns of ``collector_state``. They mirror the Prometheus counters
#: one-for-one (``collector_state.sync_failures`` <-> ``garmin_run_failures_total
#: {stage="sync"}``), so a restart can re-apply them.
STATE_COUNTERS: tuple[str, ...] = (
    "sync_failures",
    "normalize_failures",
    "state_failures",
    "files_failed",
    "api_requests",
    "slots_skipped",
)


class DbError(RuntimeError):
    """A database operation failed in a way the CLI reports as one line."""


def _one_line(text: Any) -> str:
    """Collapse text to a single short line for a log message."""
    return " ".join(str(text).split())[:_ERROR_LIMIT]


def _psycopg() -> Any:
    """Import ``psycopg`` on demand, with a message that names the dependency."""
    try:
        import psycopg
    except ImportError:  # pragma: no cover - only without the driver installed
        raise DbError(
            "psycopg is not installed, so database commands are unavailable "
            "(pip install 'psycopg[binary]', or run inside the collector image)"
        ) from None
    return psycopg


def database_errors() -> tuple[type[BaseException], ...]:
    """Driver exception classes, or ``()`` when the driver is not installed."""
    try:
        import psycopg
    except ImportError:  # pragma: no cover - only without the driver installed
        return ()
    return (psycopg.Error,)


def connect(settings: DbSettings) -> Any:
    """Open one connection to the collector database."""
    psycopg = _psycopg()
    try:
        return psycopg.connect(
            host=settings.host,
            port=settings.port,
            dbname=settings.dbname,
            user=settings.user,
            password=settings.password or None,
            application_name="garmin-collector",
            connect_timeout=settings.connect_timeout_s,
        )
    except psycopg.Error as exc:
        raise DbError(f"cannot connect to {settings.describe()}: {_one_line(exc)}") from None


def connect_autocommit(settings: DbSettings) -> Any:
    """Open a connection that is not inside a transaction.

    ``REFRESH MATERIALIZED VIEW CONCURRENTLY`` refuses to run inside a transaction
    block, so the refresh needs its own connection -- every other call site here
    hands around one that is in a transaction.
    """
    psycopg = _psycopg()
    try:
        return psycopg.connect(
            host=settings.host,
            port=settings.port,
            dbname=settings.dbname,
            user=settings.user,
            password=settings.password or None,
            application_name="garmin-collector-refresh",
            connect_timeout=settings.connect_timeout_s,
            autocommit=True,
        )
    except psycopg.Error as exc:
        raise DbError(f"cannot connect to {settings.describe()}: {_one_line(exc)}") from None


def refresh_views(
    settings: DbSettings,
    changed_tables: Collection[str] = (),
    *,
    force: bool = False,
) -> dict[str, float]:
    """Refresh the materialized views whose input tables changed.

    Returns ``{view: seconds}`` for what was actually refreshed (empty when nothing
    needed it). ``force`` refreshes every target regardless. Each refresh is logged
    with its duration, because that number is what to watch as history grows.
    """
    wanted = [
        view
        for view, tables in REFRESH_TARGETS.items()
        if force or set(tables) & set(changed_tables)
    ]
    if not wanted:
        return {}

    durations: dict[str, float] = {}
    conn = connect_autocommit(settings)
    try:
        for view in wanted:
            _guard([view], "materialized view name")
            started = time.perf_counter()
            try:
                conn.execute(f"refresh materialized view concurrently {view}")
            except database_errors() as exc:
                raise DbError(f"refresh of {view} failed: {_one_line(exc)}") from None
            durations[view] = time.perf_counter() - started
            log.info(
                "refresh-views: %s refreshed in %d ms", view, round(durations[view] * 1000)
            )
    finally:
        conn.close()
    return durations


# --------------------------------------------------------------------------
# migrations
# --------------------------------------------------------------------------


def migrate(
    conn: Any,
    *,
    directory: Path | str = MIGRATIONS_DIR,
    grafana_ro_password: str | None = None,
) -> tuple[list[str], list[str]]:
    """Apply every pending ``migrations/*.sql`` in filename order.

    Returns ``(applied, skipped)``. Each file and its ``schema_migrations`` row
    commit together, so a failure leaves neither the tables nor the version
    behind. Re-running is a no-op. A second, concurrent run waits on an advisory
    lock instead of racing.
    """
    psycopg = _psycopg()
    folder = Path(directory)
    files = sorted(folder.glob("*.sql"))
    if not files:
        raise DbError(f"no migrations found in {folder}")

    with conn.transaction():
        conn.execute(
            "create table if not exists schema_migrations ("
            "version text primary key, "
            "applied_at timestamptz not null default now())"
        )
        conn.execute("select pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))

    try:
        with conn.cursor() as cur:
            cur.execute("select version from schema_migrations")
            done = {row[0] for row in cur.fetchall()}
        conn.commit()

        applied: list[str] = []
        skipped: list[str] = []
        for path in files:
            version = path.stem
            if version in done:
                skipped.append(version)
                continue
            text = path.read_text(encoding="utf-8")
            try:
                with conn.transaction():
                    # ClientCursor speaks the simple protocol, which is what lets
                    # one file hold several statements and dollar-quoted blocks.
                    with psycopg.ClientCursor(conn) as cur:
                        cur.execute(text)
                    conn.execute(
                        "insert into schema_migrations (version) values (%s)", (version,)
                    )
            except psycopg.Error as exc:
                raise DbError(
                    f"migration {path.name} failed: {_one_line(exc)}"
                ) from None
            applied.append(version)
            log.info("applied %s", path.name)

        _apply_grafana_ro_password(conn, grafana_ro_password)
        return applied, skipped
    finally:
        with contextlib.suppress(Exception):
            conn.execute("select pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
            conn.commit()


def _apply_grafana_ro_password(conn: Any, password: str | None) -> None:
    """Set ``grafana_ro``'s password from the environment (never from a SQL file).

    Postgres has no parameterised ``ALTER ROLE``, so the password does travel in
    the statement text. That is why it is set once here, from the environment,
    and never committed to a migration file; a server configured with
    ``log_statement = all`` would still capture it, so keep that off (the
    default) on the collector database.
    """
    if not password:
        log.warning(
            "GRAFANA_RO_PASSWORD is empty: grafana_ro exists but cannot log in "
            "until it is set in .env and `migrate` is run again"
        )
        return
    psycopg = _psycopg()
    sql = psycopg.sql
    with conn.cursor() as cur:
        cur.execute("select 1 from pg_roles where rolname = 'grafana_ro'")
        exists = cur.fetchone() is not None
        conn.commit()
        if not exists:
            log.warning(
                "GRAFANA_RO_PASSWORD is set but role grafana_ro does not exist; "
                "run the migrations first"
            )
            return
        cur.execute(
            sql.SQL("alter role grafana_ro with password {}").format(sql.Literal(password))
        )
    conn.commit()
    log.info("grafana_ro password set from GRAFANA_RO_PASSWORD")


# --------------------------------------------------------------------------
# upsert sink
# --------------------------------------------------------------------------


def _guard(names: Sequence[str], what: str) -> None:
    for name in names:
        if not _IDENTIFIER.match(name):
            raise DbError(f"refusing to use {name!r} as a {what}")


def _upsert_sql(sql: Any, table: str, columns: Sequence[str], key: Sequence[str], rows: int) -> Any:
    """Build ``INSERT ... ON CONFLICT ... DO UPDATE ... WHERE ... IS DISTINCT FROM``.

    The ``WHERE`` clause is what makes a re-run a no-op: an unchanged row keeps
    its ``loaded_at`` and is not counted, so ``normalize`` can report exactly how
    many rows it changed.
    """
    group = sql.SQL("(") + sql.SQL(", ").join(
        [*(sql.Placeholder() for _ in columns), sql.SQL("now()")]
    ) + sql.SQL(")")
    values = sql.SQL(", ").join([group] * rows)
    insert_columns = sql.SQL(", ").join(
        [*(sql.Identifier(column) for column in columns), sql.Identifier("loaded_at")]
    )
    assignments = sql.SQL(", ").join(
        [
            *(
                sql.SQL("{} = excluded.{}").format(sql.Identifier(column), sql.Identifier(column))
                for column in columns
                if column not in key
            ),
            sql.SQL("loaded_at = now()"),
        ]
    )
    current = sql.SQL(", ").join(
        sql.SQL("{}.{}").format(sql.Identifier(table), sql.Identifier(column))
        for column in columns
    )
    incoming = sql.SQL(", ").join(
        sql.SQL("excluded.{}").format(sql.Identifier(column)) for column in columns
    )
    return sql.SQL(
        "insert into {table} ({columns}) values {values} "
        "on conflict ({key}) do update set {assignments} "
        "where ({current}) is distinct from ({incoming})"
    ).format(
        table=sql.Identifier(table),
        columns=insert_columns,
        values=values,
        key=sql.SQL(", ").join(sql.Identifier(column) for column in key),
        assignments=assignments,
        current=current,
        incoming=incoming,
    )


class DbSink:
    """The database end of ``collector.normalize``: transactions and upserts."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    @contextlib.contextmanager
    def transaction(self) -> Any:
        """One transaction per source file: all of its rows, or none of them."""
        with self._conn.transaction():
            yield

    def upsert(
        self,
        table: str,
        columns: Sequence[str],
        key: Sequence[str],
        rows: Sequence[Mapping[str, Any]],
    ) -> int:
        """Upsert ``rows`` into ``table``; return how many were inserted or changed."""
        pending = list(rows)
        if not pending:
            return 0
        psycopg = _psycopg()
        _guard([table, *columns, *key], "table or column name")
        changed = 0
        for start in range(0, len(pending), UPSERT_CHUNK_ROWS):
            chunk = pending[start : start + UPSERT_CHUNK_ROWS]
            query = _upsert_sql(psycopg.sql, table, columns, key, len(chunk))
            parameters = [row[column] for row in chunk for column in columns]
            with self._conn.cursor() as cur:
                cur.execute(query, parameters)
                changed += max(cur.rowcount, 0)
        return changed

    def prune(
        self,
        table: str,
        where: Mapping[str, Any],
        above: tuple[str, Any] | None = None,
    ) -> int:
        """Delete the rows of ``table`` selected by ``where`` / ``above``.

        ``where`` is a mapping of equality conditions; ``above`` adds
        ``column > value``, which is how a re-read FIT drops the tail of a
        previous, longer version without touching the rows it still describes
        (``lap_no > 3``, ``t_s > 1295``). Call it inside the same transaction as
        the upsert.
        """
        if not where:
            raise DbError("refusing to prune without a condition")
        psycopg = _psycopg()
        sql = psycopg.sql
        _guard([table, *where, *(() if above is None else above[:1])], "table or column name")
        conditions = [sql.SQL("{} = %s").format(sql.Identifier(column)) for column in where]
        parameters: list[Any] = list(where.values())
        if above is not None:
            conditions.append(sql.SQL("{} > %s").format(sql.Identifier(above[0])))
            parameters.append(above[1])
        statement = sql.SQL("delete from {} where {}").format(
            sql.Identifier(table), sql.SQL(" and ").join(conditions)
        )
        with self._conn.cursor() as cur:
            cur.execute(statement, tuple(parameters))
            return max(cur.rowcount, 0)


# --------------------------------------------------------------------------
# normalize watermark
# --------------------------------------------------------------------------


def now(conn: Any) -> datetime:
    """The database's clock, so the watermark does not depend on the container."""
    with conn.cursor() as cur:
        cur.execute("select now()")
        value = cur.fetchone()[0]
    conn.commit()
    return value


def last_success_at(conn: Any) -> datetime | None:
    """When the last successful ``normalize`` started, or ``None`` on a fresh DB."""
    with conn.cursor() as cur:
        cur.execute("select last_success_at from normalize_state where singleton")
        row = cur.fetchone()
    conn.commit()
    return row[0] if row else None


def set_last_success_at(conn: Any, when: datetime) -> None:
    """Record the start time of a successful ``normalize`` run."""
    with conn.transaction():
        conn.execute(
            "insert into normalize_state (singleton, last_success_at) values (true, %s) "
            "on conflict (singleton) do update "
            "set last_success_at = excluded.last_success_at",
            (when,),
        )


# --------------------------------------------------------------------------
# collector state (scheduler window + counter mirrors)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CollectorState:
    """The one ``collector_state`` row.

    ``last_successful_sync_date`` is ``None`` on a fresh database, which makes
    ``collector run`` fall back to its default window. ``counters`` always carries
    every :data:`STATE_COUNTERS` key, so callers never special-case a missing one.
    """

    last_successful_sync_date: date | None = None
    #: End of the last cycle with no fatal error (the success gauge's value).
    last_run_success_at: datetime | None = None
    counters: Mapping[str, int] = field(
        default_factory=lambda: {name: 0 for name in STATE_COUNTERS}
    )


def read_state(conn: Any) -> CollectorState:
    """Read the state row; an empty database reads as "nothing known yet"."""
    columns = ", ".join(STATE_COUNTERS)
    with conn.cursor() as cur:
        cur.execute(
            f"select last_successful_sync_date, last_run_success_at, {columns} "
            f"from collector_state where singleton"
        )
        row = cur.fetchone()
    conn.commit()
    if row is None:
        return CollectorState()
    return CollectorState(
        last_successful_sync_date=row[0],
        last_run_success_at=row[1],
        counters={name: int(value or 0) for name, value in zip(STATE_COUNTERS, row[2:])},
    )


def write_state(
    conn: Any,
    *,
    last_successful_sync_date: date | None = None,
    counters: Mapping[str, int] | None = None,
    last_run_success_at: datetime | None = None,
) -> None:
    """Upsert the state row.

    ``last_successful_sync_date=None`` and ``last_run_success_at=None`` leave the
    stored values alone (they only ever move forward), and the counters move with
    ``GREATEST()`` so a concurrent manual ``run`` cannot lower them.
    """
    _guard(STATE_COUNTERS, "counter column")
    if last_run_success_at is not None and last_run_success_at.tzinfo is None:
        # A naive value would be cast with the session TimeZone, silently skewing
        # the success gauge (and therefore GarminCollectorStale) by the UTC offset.
        last_run_success_at = last_run_success_at.replace(tzinfo=timezone.utc)
    values = {name: int((counters or {}).get(name, 0)) for name in STATE_COUNTERS}
    columns = ", ".join(STATE_COUNTERS)
    placeholders = ", ".join(["%s"] * len(STATE_COUNTERS))
    assignments = ", ".join(
        f"{name} = greatest(collector_state.{name}, excluded.{name})"
        for name in STATE_COUNTERS
    )
    parameters = [
        last_successful_sync_date,
        last_run_success_at,
        *(values[name] for name in STATE_COUNTERS),
    ]
    with conn.transaction():
        conn.execute(
            "insert into collector_state "
            f"(singleton, last_successful_sync_date, last_run_success_at, {columns}) "
            f"values (true, %s, %s, {placeholders}) "
            "on conflict (singleton) do update set "
            # GREATEST() ignores NULLs, so this is "the later of the two dates":
            # a stale writer (a manual `run` that read the row earlier, or a
            # clock that moved back) can never widen tomorrow's window by
            # dragging the date backwards.
            "last_successful_sync_date = greatest("
            "coalesce(excluded.last_successful_sync_date, "
            "collector_state.last_successful_sync_date), "
            "collector_state.last_successful_sync_date), "
            "last_run_success_at = greatest("
            "coalesce(excluded.last_run_success_at, "
            "collector_state.last_run_success_at), "
            "collector_state.last_run_success_at), "
            f"{assignments}, updated_at = now()",
            parameters,
        )


def latest_data_epochs(conn: Any) -> dict[str, float | None]:
    """Epoch seconds of the newest sleep night and the newest activity.

    ``sleep_daily.date`` is a *date*, so it is pinned to UTC midnight
    (``::timestamp at time zone 'UTC'``) — otherwise the result would depend on
    the session ``TimeZone``, which is how timezone bugs get in.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select extract(epoch from (max(date)::timestamp at time zone 'UTC')), "
            "(select extract(epoch from max(start_time)) from activities) "
            "from sleep_daily"
        )
        row = cur.fetchone()
    conn.commit()
    if row is None:
        return {"sleep": None, "activity": None}
    sleep_epoch, activity_epoch = row
    return {
        "sleep": None if sleep_epoch is None else float(sleep_epoch),
        "activity": None if activity_epoch is None else float(activity_epoch),
    }


def try_lock(conn: Any, key: int = COLLECTOR_LOCK_KEY) -> bool:
    """Try to take the collector lock; ``False`` means another job holds it.

    Session-level (``pg_try_advisory_lock``): it is released by :func:`unlock` or,
    fail-safe, when the connection closes. Never waits -- both callers want an
    immediate answer, either to skip the slot or to tell the user to come back.
    """
    with conn.cursor() as cur:
        cur.execute("select pg_try_advisory_lock(%s)", (key,))
        row = cur.fetchone()
    conn.commit()
    return bool(row and row[0])


def unlock(conn: Any, key: int = COLLECTOR_LOCK_KEY) -> None:
    """Release the collector lock (a no-op if this session does not hold it)."""
    with conn.cursor() as cur:
        cur.execute("select pg_advisory_unlock(%s)", (key,))
    conn.commit()


class DbStateStore:
    """What one cycle needs from the database, behind one object.

    ``collector.runcycle`` talks to this instead of to psycopg, so the cycle can
    be unit-tested with an in-memory double while production uses the real row.
    """

    def __init__(self, conn: Any, *, settings: DbSettings | None = None) -> None:
        self._conn = conn
        self._settings = settings

    def read(self) -> CollectorState:
        return read_state(self._conn)

    def write(
        self,
        *,
        last_successful_sync_date: date | None = None,
        counters: Mapping[str, int] | None = None,
        last_run_success_at: datetime | None = None,
    ) -> None:
        write_state(
            self._conn,
            last_successful_sync_date=last_successful_sync_date,
            counters=counters,
            last_run_success_at=last_run_success_at,
        )

    def latest_data(self) -> dict[str, float | None]:
        return latest_data_epochs(self._conn)

    def normalize_watermark(self) -> datetime | None:
        return last_success_at(self._conn)

    def sink(self) -> DbSink:
        return DbSink(self._conn)

    def connection(self) -> Any:
        """The connection this store holds -- for a stage that needs its own queries.

        ``weather`` and ``heat`` both read and write tables the store's upsert path
        does not cover, and both must use the same locked session.
        """
        return self._conn

    def refresh_views(
        self, changed_tables: Collection[str] = (), *, force: bool = False
    ) -> dict[str, float]:
        """Refresh what the last normalize run made stale (docs/PHASE4_PLAN.md 5)."""
        if self._settings is None:
            raise DbError(
                "this store was built without DbSettings, so it cannot open the "
                "autocommit connection a materialized-view refresh needs"
            )
        return refresh_views(self._settings, changed_tables, force=force)

    def try_lock(self) -> bool:
        return try_lock(self._conn)

    def unlock(self) -> None:
        unlock(self._conn)


# ---------------------------------------------------------------------------
# The delivery logs (migrations/008_briefing.sql, 010_weekly.sql)
#
# The morning briefing and the Sunday weekly summary keep the same kind of row --
# one per period, with the same claim/retry/stale rules -- so the SQL lives here
# once and the table name is chosen from a whitelist. A table name never comes
# from a caller.
# ---------------------------------------------------------------------------

#: The two delivery logs, and the column that identifies one period in each.
LOG_TABLES: Mapping[str, str] = {
    "briefing_log": "date",
    "weekly_log": "week_start",
}


@dataclass(frozen=True)
class LogRow:
    """One period's delivery state.

    ``key`` is a local date: the day for ``briefing_log``, the Monday of the ISO
    week for ``weekly_log``.
    """

    key: date
    status: str
    source: str | None
    attempts: int
    sent_at: datetime | None
    error: str | None

    @property
    def sent(self) -> bool:
        return self.status == "sent"


#: The briefing's row is a ``LogRow``; the name is kept for the call sites.
BriefingRow = LogRow
#: The weekly summary's row, the same shape over ``week_start``.
WeeklyRow = LogRow


@dataclass(frozen=True)
class LogMetrics:
    """What a delivery's metrics are restored from, straight out of its log."""

    sent_by_source: dict[str, int]
    fallbacks_by_reason: dict[str, int]
    last_sent_at: datetime | None
    last_llm_ms: int | None


#: The briefing's metrics are a ``LogMetrics``; the name is kept for the call sites.
BriefingMetrics = LogMetrics


def _log_key_column(table: str) -> str:
    """The key column of a delivery log, or a ``DbError`` for any other table."""
    try:
        return LOG_TABLES[table]
    except KeyError:  # pragma: no cover - only a programming error reaches this
        raise DbError(f"unknown delivery log {table!r}") from None


def read_time_zone(conn: Any) -> str:
    """The IANA zone ``analysis_config_text`` holds; the project's definition of local.

    The container's ``TZ`` and this must agree -- "today" in the briefing has to be
    the same day ``readiness_daily`` is keyed on. ``serve`` warns when they differ.
    """
    with conn.cursor() as cur:
        cur.execute("select value from analysis_config_text where key = 'time_zone'")
        row = cur.fetchone()
    if row is None or not str(row[0]).strip():
        raise DbError("analysis_config_text has no time_zone row; run `collector migrate`")
    return str(row[0]).strip()


def read_log_row(conn: Any, table: str, key: date) -> LogRow | None:
    """One period's row, or ``None`` when nothing has been attempted yet."""
    column = _log_key_column(table)
    with conn.cursor() as cur:
        cur.execute(
            f"select {column}, status, source, attempts, sent_at, error "  # noqa: S608
            f"from {table} where {column} = %s",
            (key,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return LogRow(
        key=row[0], status=row[1], source=row[2], attempts=row[3],
        sent_at=row[4], error=row[5],
    )


def read_briefing_row(conn: Any, day: date) -> LogRow | None:
    return read_log_row(conn, "briefing_log", day)


def read_weekly_row(conn: Any, week_start: date) -> LogRow | None:
    return read_log_row(conn, "weekly_log", week_start)


def claim_log_row(conn: Any, table: str, key: date, *, force: bool = False) -> int | None:
    """Claim one period. ``None`` means someone already sent it.

    One statement, so two callers cannot both win: a row whose status is already
    ``sent`` is not claimable, a ``failed`` one is, and the attempt counter moves
    for every claim. The returned number is the attempt this caller just started.

    Two deliberate exceptions, both narrow:

    * ``force`` (``briefing --force``, ``weekly --force``) may claim a ``sent`` row
      again. Without it the flag would be a no-op, because the row it wants to
      re-send is the one the guard exists to protect.
    * a row stuck in ``sending`` is claimable again after ten minutes, so a process
      killed mid-push cannot block the day (or the week) forever. A retry never
      lands in ``sending`` (a failed attempt records ``failed``), so only a crash
      can leave one there.
    """
    column = _log_key_column(table)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            f"insert into {table} ({column}, status, attempts, updated_at) "  # noqa: S608
            "values (%s, 'sending', 1, now()) "
            f"on conflict ({column}) do update "
            f"   set status = 'sending', attempts = {table}.attempts + 1, "
            "       updated_at = now() "
            " where %s "
            f"    or ({table}.status <> 'sent' "
            f"        and ({table}.status <> 'sending' "
            f"             or {table}.updated_at < now() - interval '10 minutes')) "
            "returning attempts",
            (key, force),
        )
        row = cur.fetchone()
    return None if row is None else int(row[0])


def claim_briefing(conn: Any, day: date, *, force: bool = False) -> int | None:
    return claim_log_row(conn, "briefing_log", day, force=force)


def claim_weekly(conn: Any, week_start: date, *, force: bool = False) -> int | None:
    return claim_log_row(conn, "weekly_log", week_start, force=force)


def finish_log_row(
    conn: Any,
    table: str,
    key: date,
    *,
    status: str,
    source: str | None = None,
    title: str | None = None,
    body: str | None = None,
    llm_model: str | None = None,
    llm_ms: int | None = None,
    error: str | None = None,
    sent: bool = False,
) -> None:
    """Record the outcome of one attempt.

    A ``None`` argument leaves that column alone: ``gave_up`` must not erase the text
    of the last attempt, which is the only record of what was tried.
    """
    column = _log_key_column(table)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            f"update {table} set "  # noqa: S608
            "       status = %s, "
            "       source = coalesce(%s, source), "
            "       title = coalesce(%s, title), "
            "       body = coalesce(%s, body), "
            "       llm_model = coalesce(%s, llm_model), "
            "       llm_ms = coalesce(%s, llm_ms), "
            "       error = %s, "
            "       updated_at = now(), "
            "       sent_at = case when %s then now() else sent_at end "
            f" where {column} = %s",
            (status, source, title, body, llm_model, llm_ms, error, sent, key),
        )


def finish_briefing(
    conn: Any,
    day: date,
    *,
    status: str,
    source: str | None = None,
    title: str | None = None,
    body: str | None = None,
    llm_model: str | None = None,
    llm_ms: int | None = None,
    error: str | None = None,
    sent: bool = False,
) -> None:
    finish_log_row(
        conn, "briefing_log", day, status=status, source=source, title=title,
        body=body, llm_model=llm_model, llm_ms=llm_ms, error=error, sent=sent,
    )


def finish_weekly(
    conn: Any,
    week_start: date,
    *,
    status: str,
    source: str | None = None,
    title: str | None = None,
    body: str | None = None,
    llm_model: str | None = None,
    llm_ms: int | None = None,
    error: str | None = None,
    sent: bool = False,
) -> None:
    finish_log_row(
        conn, "weekly_log", week_start, status=status, source=source, title=title,
        body=body, llm_model=llm_model, llm_ms=llm_ms, error=error, sent=sent,
    )


def read_log_metrics(conn: Any, table: str) -> LogMetrics:
    """The restore source for a delivery's metrics: the log is the counter.

    Fallbacks are counted from rows that were **sent**: a fallback that then failed to
    send is recorded with the send error, which is the more useful half of the story,
    and its live counter is not restored here.
    """
    _log_key_column(table)
    with conn.cursor() as cur:
        cur.execute(
            f"select coalesce(source, 'template'), count(*) from {table} "  # noqa: S608
            " where status = 'sent' group by 1"
        )
        sent = {str(name): int(count) for name, count in cur.fetchall()}
        cur.execute(
            f"select split_part(error, ':', 2), count(*) from {table} "  # noqa: S608
            " where error like 'llm:%%' group by 1"
        )
        fallbacks = {str(name): int(count) for name, count in cur.fetchall() if name}
        cur.execute(f"select max(sent_at) from {table} where status = 'sent'")  # noqa: S608
        last_sent = cur.fetchone()[0]
        cur.execute(
            f"select llm_ms from {table} where llm_ms is not null "  # noqa: S608
            " order by updated_at desc limit 1"
        )
        row = cur.fetchone()
    return LogMetrics(
        sent_by_source=sent,
        fallbacks_by_reason=fallbacks,
        last_sent_at=last_sent,
        last_llm_ms=None if row is None else int(row[0]),
    )


def read_briefing_metrics(conn: Any) -> LogMetrics:
    return read_log_metrics(conn, "briefing_log")


def read_weekly_metrics(conn: Any) -> LogMetrics:
    return read_log_metrics(conn, "weekly_log")
