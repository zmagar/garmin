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
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import DbSettings

__all__ = [
    "ADVISORY_LOCK_KEY",
    "DbError",
    "DbSink",
    "MIGRATIONS_DIR",
    "UPSERT_CHUNK_ROWS",
    "connect",
    "database_errors",
    "last_success_at",
    "migrate",
    "now",
    "set_last_success_at",
]
log = logging.getLogger("collector.db")

#: ``migrations/*.sql`` shipped in the image next to the ``collector`` package.
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

#: Rows per INSERT statement; keeps the bind-parameter count far from the limit.
UPSERT_CHUNK_ROWS = 500

#: Fixed key for ``pg_advisory_lock``; serialises concurrent ``migrate`` runs.
ADVISORY_LOCK_KEY = 0x6761726D696E  # "garmin"

#: Table and column names are interpolated into SQL, so they must be plain.
_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")

#: Longest error text echoed into a log line.
_ERROR_LIMIT = 300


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
                    with conn.cursor(cursor_factory=psycopg.ClientCursor) as cur:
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
