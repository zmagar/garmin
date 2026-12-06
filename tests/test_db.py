"""Checks for the SQL the database layer builds, without Postgres.

`psycopg` is not installed in the offline test environment, so this module
provides a small stand-in for ``psycopg.sql`` (composables that render to text)
and a fake connection that records what would be executed. That is enough to pin
the parts that a typo would silently break: the shape of the upsert statement,
the order of the bind parameters, the chunking, the pruning conditions, and the
migration bookkeeping.

For the same reason, the ``normalize`` command's watermark rule is exercised
here with the driver calls mocked out.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from unittest import mock

from collector import db
from collector.normalize import TABLES, RunStats
from tests.support import QuietLogs


# --------------------------------------------------------------------------
# a stand-in for psycopg.sql + psycopg
# --------------------------------------------------------------------------


class _Composable:
    def as_string(self) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def __add__(self, other: object) -> "_Sql":
        return _Sql(self.as_string() + _render(other))

    def __radd__(self, other: object) -> "_Sql":
        return _Sql(_render(other) + self.as_string())


class _Sql(_Composable):
    def __init__(self, text: str) -> None:
        self.text = text

    def as_string(self) -> str:
        return self.text

    def join(self, parts) -> "_Sql":
        return _Sql(self.text.join(_render(part) for part in parts))

    def format(self, *args: object, **kwargs: object) -> "_Sql":
        text = self.text
        for value in args:
            text = text.replace("{}", _render(value), 1)
        for name, value in kwargs.items():
            text = text.replace("{" + name + "}", _render(value), 1)
        return _Sql(text)


class _Identifier(_Composable):
    def __init__(self, name: str) -> None:
        self.name = str(name)

    def as_string(self) -> str:
        return f'"{self.name}"'


class _Placeholder(_Composable):
    def as_string(self) -> str:
        return "%s"


def _render(value: object) -> str:
    return value.as_string() if isinstance(value, _Composable) else str(value)


class FakePsycopg(ModuleType):
    """Just enough of ``psycopg`` for ``collector.db``."""

    class Error(Exception):
        pass

    @staticmethod
    def ClientCursor(conn):  # psycopg 3: ClientCursor(conn), not conn.cursor(cursor_factory=...)
        return conn.cursor()

    def __init__(self) -> None:
        super().__init__("psycopg")
        self.sql = ModuleType("psycopg.sql")
        self.sql.SQL = _Sql
        self.sql.Identifier = _Identifier
        self.sql.Placeholder = _Placeholder
        self.sql.Literal = lambda value: _Sql("'<literal>'")  # noqa: E731


class FakeCursor:
    def __init__(self, conn: "FakeConnection") -> None:
        self._conn = conn
        self.rowcount = -1

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, query: object, params: object = None) -> None:
        text = query.as_string() if hasattr(query, "as_string") else str(query)
        self._conn.executed.append((text, params))
        self._conn.statements.append(text)
        self.rowcount = self._conn.rowcounts.pop(0) if self._conn.rowcounts else 0
        # A database where nobody holds the collector lock -- unless a test queued
        # its own answer with ``conn.fetchone = [(False,)]``.
        if "pg_try_advisory_lock" in text and not self._conn.fetchone:
            self._conn.fetchone.append((True,))

    def fetchall(self):
        return self._conn.fetchall.pop(0) if self._conn.fetchall else []

    def fetchone(self):
        return self._conn.fetchone.pop(0) if self._conn.fetchone else None


class FakeConnection:
    """Records statements; returns queued fetch results and rowcounts."""

    def __init__(self, **kwargs: object) -> None:
        self.executed: list[tuple[str, object]] = []
        self.statements: list[str] = []
        self.rowcounts: list[int] = []
        self.fetchall: list[list] = []
        self.fetchone: list = []
        self.transactions = 0
        self.commits = 0
        self.kwargs = kwargs

    # -- context manager (``with db.connect(...) as conn``) -----------------
    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def cursor(self, *args: object, **kwargs: object) -> FakeCursor:
        return FakeCursor(self)

    @contextlib.contextmanager
    def transaction(self):
        self.transactions += 1
        yield

    def execute(self, query: object, params: object = None) -> FakeCursor:
        cursor = FakeCursor(self)
        cursor.execute(query, params)
        return cursor

    def commit(self) -> None:
        self.commits += 1


class DriverError(Exception):
    """Stands in for ``psycopg.Error`` (not installed in the offline suite)."""


class RefreshViewsTests(unittest.TestCase):
    """``db.refresh_views``: what refreshes, and what it costs.

    REFRESH ... CONCURRENTLY must not run inside a transaction, so the refresh opens
    its own autocommit connection; that connection is faked here, and the real one
    is exercised by ``tests/test_views_live.py``.
    """

    SETTINGS = db.DbSettings(host="h", port=1, dbname="d", user="u", password="p")

    def setUp(self) -> None:
        self.conn = FakeConnection()
        self.closed = False

        def close() -> None:
            self.closed = True

        self.conn.close = close
        for patcher in (
            mock.patch.object(db, "connect_autocommit", lambda settings: self.conn),
            mock.patch.object(db, "database_errors", lambda: (DriverError,)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_targets_are_declared(self):
        self.assertEqual(
            db.REFRESH_TARGETS,
            {
                "run_hr_drift": ("runs", "run_samples"),
                # Zone seconds come from the samples; the boundaries come from
                # runs.max_hr_bpm, through analysis_hr_max().
                "run_hr_zones": ("runs", "run_samples"),
                # The fitness estimate aggregates samples and reads resting HR, so
                # a corrected resting rate has to re-derive the runs it covers.
                "fitness_estimate": ("runs", "run_samples", "wellness_daily"),
            },
        )

    def test_a_sleep_only_change_refreshes_nothing(self):
        self.assertEqual(db.refresh_views(self.SETTINGS, ("sleep_daily", "hrv_daily")), {})
        self.assertEqual(self.conn.statements, [])   # no statement, not even a connection

    def test_a_changed_run_table_refreshes_the_materialized_views(self):
        durations = db.refresh_views(self.SETTINGS, ("runs", "sleep_daily"))
        self.assertIn("run_hr_drift", durations)
        self.assertIn("fitness_estimate", durations)
        self.assertEqual(
            self.conn.statements,
            [
                "refresh materialized view concurrently run_hr_drift",
                "refresh materialized view concurrently run_hr_zones",
                "refresh materialized view concurrently fitness_estimate",
            ],
        )

    def test_either_run_table_is_enough(self):
        for table in ("runs", "run_samples"):
            self.conn.statements.clear()
            self.assertIn("run_hr_drift", db.refresh_views(self.SETTINGS, (table,)))
            self.assertIn("fitness_estimate", db.refresh_views(self.SETTINGS, (table,)))

    def test_a_wellness_change_refreshes_only_the_fitness_estimate(self):
        durations = db.refresh_views(self.SETTINGS, ("wellness_daily",))
        self.assertEqual(list(durations), ["fitness_estimate"])

    def test_force_refreshes_without_a_change_list(self):
        self.assertIn("run_hr_drift", db.refresh_views(self.SETTINGS, force=True))
        self.assertIn("fitness_estimate", db.refresh_views(self.SETTINGS, force=True))

    def test_the_refresh_is_timed_and_logged(self):
        with self.assertLogs("collector.db", level="INFO") as captured:
            durations = db.refresh_views(self.SETTINGS, ("runs",))
        self.assertGreaterEqual(durations["run_hr_drift"], 0.0)
        self.assertIn("refresh-views: run_hr_drift refreshed in", captured.output[0])
        self.assertTrue(captured.output[0].rstrip().endswith("ms"))

    def test_the_connection_is_closed_even_when_the_refresh_fails(self):
        def explode(*args, **kwargs):
            raise DriverError("no such materialized view")

        self.conn.execute = explode
        with self.assertRaises(db.DbError):
            db.refresh_views(self.SETTINGS, ("runs",))
        self.assertTrue(self.closed)

    def test_a_failure_names_the_view(self):
        def explode(*args, **kwargs):
            raise DriverError("permission denied for materialized view run_hr_drift")

        self.conn.execute = explode
        with self.assertRaises(db.DbError) as caught:
            db.refresh_views(self.SETTINGS, ("runs",))
        self.assertIn("run_hr_drift", str(caught.exception))

    def test_a_store_without_settings_refuses_to_refresh(self):
        store = db.DbStateStore(FakeConnection())
        with self.assertRaises(db.DbError) as caught:
            store.refresh_views(("runs",))
        self.assertIn("without DbSettings", str(caught.exception))

    def test_a_store_with_settings_delegates(self):
        store = db.DbStateStore(self.conn, settings=self.SETTINGS)
        self.assertIn("run_hr_drift", store.refresh_views(("run_samples",)))


class CollectorLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = FakeConnection()

    def test_the_lock_is_session_level_and_never_waits(self):
        self.assertTrue(db.try_lock(self.conn))
        statement, params = self.conn.executed[-1]
        self.assertIn("pg_try_advisory_lock", statement)
        self.assertEqual(params, (db.COLLECTOR_LOCK_KEY,))
        # Not pg_advisory_lock: that one would block behind a backfill.
        self.assertNotIn("select pg_advisory_lock", statement)
        self.assertEqual(self.conn.commits, 1)

    def test_a_held_lock_reports_false(self):
        self.conn.fetchone = [(False,)]
        self.assertFalse(db.try_lock(self.conn))

    def test_unlock_uses_the_same_key(self):
        db.unlock(self.conn)
        statement, params = self.conn.executed[-1]
        self.assertIn("pg_advisory_unlock", statement)
        self.assertEqual(params, (db.COLLECTOR_LOCK_KEY,))

    def test_the_collector_key_differs_from_the_migration_key(self):
        # migrate must be able to run while a cycle is fetching.
        self.assertNotEqual(db.COLLECTOR_LOCK_KEY, db.ADVISORY_LOCK_KEY)

    def test_both_keys_fit_in_a_postgres_bigint(self):
        for key in (db.COLLECTOR_LOCK_KEY, db.ADVISORY_LOCK_KEY):
            self.assertLess(key, 2**63)
            self.assertGreater(key, 0)


class DbTestCase(QuietLogs):
    def setUp(self) -> None:
        super().setUp()
        self.psycopg = FakePsycopg()
        patches = [
            mock.patch.object(db, "_psycopg", return_value=self.psycopg),
            mock.patch.dict("sys.modules", {"psycopg": self.psycopg}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.conn = FakeConnection()


# --------------------------------------------------------------------------
# the upsert statement
# --------------------------------------------------------------------------


class UpsertSqlTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sink = db.DbSink(self.conn)
        self.columns, self.key = TABLES["run_samples"]

    def rows(self, count: int) -> list[dict]:
        return [
            {column: (index if column != "source_file" else f"s/{index}") for column in self.columns}
            | {"t_s": index * 5}
            for index in range(count)
        ]

    def test_one_statement_per_chunk_with_the_expected_value_groups(self):
        stats = self.sink.upsert("run_samples", self.columns, self.key, self.rows(1201))
        self.assertEqual(len(self.conn.statements), 3)
        groups = [statement.count("), (") + 1 for statement in self.conn.statements]
        self.assertEqual(groups, [500, 500, 201])
        self.assertEqual(stats, 0)  # rowcount default in the fake

    def test_parameters_follow_the_column_order_of_every_row(self):
        rows = self.rows(2)
        self.sink.upsert("run_samples", self.columns, self.key, rows)
        params = self.conn.executed[0][1]
        expected = [row[column] for row in rows for column in self.columns]
        self.assertEqual(list(params), expected)

    def test_the_statement_upserts_on_the_natural_key(self):
        self.sink.upsert("run_samples", self.columns, self.key, self.rows(1))
        statement = self.conn.statements[0]
        self.assertTrue(statement.startswith('insert into "run_samples" ('))
        self.assertIn('on conflict ("activity_id", "t_s") do update set', statement)
        self.assertNotIn('"activity_id" = excluded."activity_id"', statement)
        self.assertNotIn('"t_s" = excluded."t_s"', statement)

    def test_an_unchanged_row_is_left_alone(self):
        self.sink.upsert("run_samples", self.columns, self.key, self.rows(1))
        statement = self.conn.statements[0]
        # The WHERE clause is what keeps loaded_at (and the rowcount) stable.
        self.assertIn("is distinct from (excluded.", statement)
        self.assertIn("loaded_at = now()", statement)
        self.assertNotIn("loaded_at", statement.split("is distinct from")[1])

    def test_a_chunk_stays_well_under_the_parameter_limit(self):
        widest = max(len(columns) for columns, _key in TABLES.values())
        self.assertLess(db.UPSERT_CHUNK_ROWS * widest, 65535)

    def test_an_empty_row_list_executes_nothing(self):
        self.assertEqual(self.sink.upsert("run_samples", self.columns, self.key, []), 0)
        self.assertEqual(self.conn.statements, [])

    def test_an_odd_identifier_is_refused(self):
        with self.assertRaises(db.DbError):
            self.sink.upsert("run_samples; drop table runs", self.columns, self.key, self.rows(1))


class PruneTests(DbTestCase):
    def test_a_bounded_delete_names_its_conditions(self):
        removed = db.DbSink(self.conn).prune(
            "run_samples", {"activity_id": 7}, ("t_s", 1295)
        )
        self.assertEqual(removed, 0)
        statement, params = self.conn.executed[0]
        self.assertEqual(
            statement, 'delete from "run_samples" where "activity_id" = %s and "t_s" > %s'
        )
        self.assertEqual(params, (7, 1295))

    def test_a_delete_without_a_bound_still_carries_its_where(self):
        db.DbSink(self.conn).prune("runs", {"activity_id": 7}, None)
        statement, params = self.conn.executed[0]
        self.assertEqual(statement, 'delete from "runs" where "activity_id" = %s')
        self.assertEqual(params, (7,))

    def test_pruning_without_a_condition_is_refused(self):
        with self.assertRaises(db.DbError):
            db.DbSink(self.conn).prune("runs", {}, None)


# --------------------------------------------------------------------------
# migrations
# --------------------------------------------------------------------------


class MigrateTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)
        (self.folder / "001_a.sql").write_text("create table a (id int);\n")
        (self.folder / "002_b.sql").write_text("create table b (id int);\n")

    def test_pending_files_are_applied_in_order_each_in_one_transaction(self):
        self.conn.fetchall = [[]]  # "no versions yet"
        applied, skipped = db.migrate(self.conn, directory=self.folder)
        self.assertEqual(applied, ["001_a", "002_b"])
        self.assertEqual(skipped, [])
        # One transaction for the bootstrap (schema_migrations + advisory lock)
        # and one per file, so the DDL and its version row commit together.
        self.assertEqual(self.conn.transactions, 3)
        self.assertTrue(
            any("create table a (id int)" in text for text in self.conn.statements)
        )
        self.assertIn(
            ("insert into schema_migrations (version) values (%s)", ("001_a",)),
            self.conn.executed,
        )

    def test_a_second_run_is_a_no_op(self):
        self.conn.fetchall = [[]]
        db.migrate(self.conn, directory=self.folder)
        self.conn.executed.clear()
        self.conn.statements.clear()
        self.conn.fetchall = [[("001_a",), ("002_b",)]]
        applied, skipped = db.migrate(self.conn, directory=self.folder)
        self.assertEqual((applied, skipped), ([], ["001_a", "002_b"]))
        self.assertFalse(
            any("create table a (id int)" in text for text in self.conn.statements)
        )

    def test_a_failing_migration_names_its_file(self):
        self.conn.fetchall = [[]]
        conn = self.conn

        class Exploding(FakeCursor):
            def execute(self, query, params=None):
                super().execute(query, params)
                if "create table a" in str(query):
                    raise self_psycopg.Error("boom")

        self_psycopg = self.psycopg
        conn.cursor = lambda *a, **k: Exploding(conn)
        with self.assertRaises(db.DbError) as caught:
            db.migrate(conn, directory=self.folder)
        self.assertIn("001_a.sql", str(caught.exception))

    def test_a_missing_migrations_directory_is_fatal(self):
        with self.assertRaises(db.DbError):
            db.migrate(self.conn, directory=self.folder / "nope")

    def test_the_grafana_password_is_set_from_the_environment_only(self):
        self.conn.fetchall = [[]]
        self.conn.fetchone = [(1,)]  # the role exists
        db.migrate(self.conn, directory=self.folder, grafana_ro_password="s3cret")
        statement, _params = [
            (text, params)
            for text, params in self.conn.executed
            if "alter role" in text
        ][0]
        self.assertIn("alter role grafana_ro with password", statement)
        # The value is a client-side literal (the shim renders it as
        # '<literal>'), never a bind parameter, and never a file.
        self.assertIn("'<literal>'", statement)
        self.assertFalse(
            any("s3cret" in str(params) for _text, params in self.conn.executed)
        )


class NormalizeStateTests(DbTestCase):
    def test_the_watermark_is_read_and_written(self):
        self.conn.fetchone = [None]
        self.assertIsNone(db.last_success_at(self.conn))
        self.assertIn(
            "select last_success_at from normalize_state where singleton",
            self.conn.statements,
        )

        when = datetime(2026, 11, 23, 21, 0, tzinfo=timezone.utc)
        db.set_last_success_at(self.conn, when)
        statement, params = self.conn.executed[-1]
        self.assertIn("insert into normalize_state", statement)
        self.assertIn("on conflict (singleton) do update", statement)
        self.assertEqual(params, (when,))

    def test_now_comes_from_the_database(self):
        stamp = datetime(2026, 11, 23, 21, 0, tzinfo=timezone.utc)
        self.conn.fetchone = [(stamp,)]
        self.assertEqual(db.now(self.conn), stamp)
        self.assertEqual(self.conn.statements[0], "select now()")


# --------------------------------------------------------------------------
# the normalize command's watermark rule
# --------------------------------------------------------------------------


class NormalizeCommandTests(DbTestCase):
    def run_command(self, stats: RunStats, *, argv: list[str] | None = None):
        connection = self.conn
        calls: dict[str, object] = {}

        def fake_on_success(conn, when):
            calls["set_last_success_at"] = when

        def fake_run(**kwargs):
            calls["run"] = kwargs
            return stats

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(db, "connect", lambda settings: connection))
            stack.enter_context(mock.patch.object(db, "now", lambda conn: "START"))
            stack.enter_context(mock.patch.object(db, "last_success_at", lambda conn: "PREVIOUS"))
            stack.enter_context(mock.patch.object(db, "set_last_success_at", fake_on_success))
            stack.enter_context(mock.patch("collector.normalize.run", fake_run))
            stdout = io.StringIO()
            stack.enter_context(contextlib.redirect_stdout(stdout))
            from collector.__main__ import main

            code = main(argv or ["normalize"])
        return code, stdout.getvalue(), calls

    def test_a_clean_run_advances_the_watermark_to_the_start_time(self):
        code, out, calls = self.run_command(RunStats(files=2, rows=3))
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "normalized: files=2 rows=3 failed=0")
        self.assertEqual(calls["set_last_success_at"], "START")
        self.assertEqual(calls["run"]["watermark"], "PREVIOUS")

    def test_a_run_with_failures_keeps_the_old_watermark(self):
        code, out, calls = self.run_command(RunStats(files=2, rows=3, failed=1))
        self.assertEqual(code, 1)
        self.assertIn("failed=1", out)
        self.assertNotIn("set_last_success_at", calls)

    def test_a_held_lock_makes_normalize_refuse(self):
        # fetchone is consumed by the lock query first, so the refusal is what
        # this run sees; no upsert may follow.
        self.conn.fetchone = [(False,)]
        code, out, calls = self.run_command(RunStats(files=2, rows=3))

        self.assertEqual(code, 1)
        self.assertEqual(out, "")                     # nothing to report
        self.assertNotIn("run", calls)                # normalize never started
        self.assertIn("pg_try_advisory_lock", " ".join(self.conn.statements))

    def test_all_and_since_ignore_the_watermark(self):
        _code, _out, calls = self.run_command(RunStats(), argv=["normalize", "--all"])
        self.assertIsNone(calls["run"]["watermark"])
        self.assertTrue(calls["run"]["all_"])
        _code, _out, calls = self.run_command(
            RunStats(), argv=["normalize", "--since", "2026-11-01"]
        )
        self.assertIsNone(calls["run"]["watermark"])


if __name__ == "__main__":
    unittest.main()
