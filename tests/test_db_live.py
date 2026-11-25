"""The database layer against the **real** ``psycopg`` and a real Postgres.

Opt-in twice over: this skips unless ``psycopg`` is importable *and*
``GARMIN_TEST_PG=1`` is set, so it can never run by accident against the
collector's own database. It creates a throwaway ``garmin_test_<id>`` database on
the same server, runs the real ``migrations/*.sql`` through the real
``migrate()``, and drops the database afterwards.

Why it exists: Phase 2 shipped a psycopg2-style call and a ``datetime``/``date``
mix-up that fakes could not catch. ``docs/PHASE3_VERIFY.md`` runs this inside the
image, where ``psycopg`` is installed.

Deliberately *not* tested here: setting the ``grafana_ro`` password. That role is
cluster-wide, so a test would change the real Grafana password; ``migrate`` is
called without one (which only logs a warning).
"""

from __future__ import annotations

import importlib.util
import os
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone

from collector import db
from collector.config import DbSettings
from collector.normalize import TABLES

HAVE_PSYCOPG = importlib.util.find_spec("psycopg") is not None
OPT_IN = os.environ.get("GARMIN_TEST_PG", "").strip() not in ("", "0", "no", "false")

SLEEP_ROW = {
    "date": date(2024, 3, 4),
    "bedtime": datetime(2024, 3, 4, 5, 0, tzinfo=timezone.utc),
    "wake_time": datetime(2024, 3, 4, 13, 0, tzinfo=timezone.utc),
    "total_s": 28800,
    "deep_s": 5400,
    "light_s": 14400,
    "rem_s": 9000,
    "awake_s": 600,
    "awake_count": 3,
    "score": 81,
    "score_qualifier": "GOOD",
    "avg_sleep_hr_bpm": 57.0,
    "avg_sleep_stress": 21.0,
    "avg_respiration_per_min": 14.5,
    "avg_spo2_pct": 96.0,
    "source_file": "sleep/2024-03-04.json",
}

ACTIVITY_ROW = {
    "activity_id": 9,
    "type_key": "running",
    "start_time": datetime(2024, 3, 5, 15, 30, tzinfo=timezone.utc),
    "start_time_local": datetime(2024, 3, 5, 7, 30),
    "duration_s": 1800.5,
    "distance_m": 5000.0,
    "avg_hr_bpm": 141.0,
    "elevation_gain_m": 22.5,
    "activity_training_load": 88.5,
    "source_file": "activities/2024-03.json",
}


def connect(settings: DbSettings, dbname: str | None = None, *, autocommit: bool = False):
    import psycopg

    return psycopg.connect(
        host=settings.host,
        port=settings.port,
        dbname=dbname or settings.dbname,
        user=settings.user,
        password=settings.password or None,
        connect_timeout=settings.connect_timeout_s,
        autocommit=autocommit,
    )


def create_scratch_database(settings: DbSettings) -> str:
    """Create an empty ``garmin_test_<id>`` database and return its name."""
    name = f"garmin_test_{uuid.uuid4().hex[:8]}"
    admin = connect(settings, autocommit=True)
    try:
        admin.execute(f'create database "{name}"')
    finally:
        admin.close()
    return name


def drop_scratch_database(settings: DbSettings, name: str) -> None:
    admin = connect(settings, autocommit=True)
    try:
        admin.execute(f'drop database if exists "{name}" with (force)')
    finally:
        admin.close()


@unittest.skipUnless(HAVE_PSYCOPG, "psycopg is not installed here")
@unittest.skipUnless(OPT_IN, "set GARMIN_TEST_PG=1 to run the live database tests")
class LiveDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.settings = DbSettings.from_env()
        cls.name = create_scratch_database(cls.settings)
        cls.addClassCleanup(drop_scratch_database, cls.settings, cls.name)
        cls.conn = connect(cls.settings, cls.name)

        def close() -> None:
            cls.conn.close()

        cls.addClassCleanup(close)
        # No grafana_ro password: the role is cluster-wide and shared with the
        # real database, so a test must not touch it.
        cls.applied, cls.skipped = db.migrate(cls.conn)

    #: Every table a test writes to, emptied before each test: the class shares
    #: one scratch database, so a test must not depend on which ran before it.
    TABLES_TO_CLEAR = (
        "sleep_daily",
        "hrv_daily",
        "wellness_daily",
        "activities",
        "runs",
        "run_laps",
        "run_samples",
        "collector_state",
        "normalize_state",
    )

    def setUp(self) -> None:
        self.sink = db.DbSink(self.conn)
        self.conn.execute(
            "truncate " + ", ".join(self.TABLES_TO_CLEAR) + " restart identity"
        )
        self.conn.commit()

    # -- migrations --------------------------------------------------------

    def test_the_real_migrations_apply_in_order(self):
        self.assertEqual(
            self.applied, ["001_init", "002_grafana_ro", "003_collector_state"]
        )
        self.assertEqual(self.skipped, [])

    def test_a_second_migrate_is_a_no_op(self):
        applied, skipped = db.migrate(self.conn)
        self.assertEqual(applied, [])
        self.assertEqual(skipped, self.applied)

    def test_every_table_exists(self):
        for table in (*TABLES, "schema_migrations", "collector_state"):
            with self.conn.cursor() as cur:
                cur.execute("select to_regclass(%s)", (f"public.{table}",))
                self.assertIsNotNone(cur.fetchone()[0], table)

    # -- upsert ------------------------------------------------------------

    def test_an_upsert_round_trips_dates_and_timestamps(self):
        columns, key = TABLES["sleep_daily"]
        self.assertEqual(self.sink.upsert("sleep_daily", columns, key, [SLEEP_ROW]), 1)

        with self.conn.cursor() as cur:
            cur.execute(
                "select date, bedtime, total_s, score from sleep_daily where date = %s",
                (SLEEP_ROW["date"],),
            )
            row = cur.fetchone()
        self.conn.commit()

        self.assertIsInstance(row[0], date)
        self.assertIsInstance(row[1], datetime)
        self.assertIsNotNone(row[1].tzinfo)
        self.assertEqual(row[1].astimezone(timezone.utc).hour, 5)
        self.assertEqual(row[2], 28800)
        self.assertEqual(row[3], 81)

    def test_an_unchanged_row_is_not_counted_and_keeps_loaded_at(self):
        columns, key = TABLES["sleep_daily"]
        self.sink.upsert("sleep_daily", columns, key, [SLEEP_ROW])
        with self.conn.cursor() as cur:
            cur.execute(
                "select loaded_at from sleep_daily where date = %s", (SLEEP_ROW["date"],)
            )
            before = cur.fetchone()[0]
        self.conn.commit()

        self.assertEqual(self.sink.upsert("sleep_daily", columns, key, [SLEEP_ROW]), 0)

        with self.conn.cursor() as cur:
            cur.execute(
                "select loaded_at from sleep_daily where date = %s", (SLEEP_ROW["date"],)
            )
            after = cur.fetchone()[0]
        self.conn.commit()
        self.assertEqual(before, after)

        changed = self.sink.upsert(
            "sleep_daily", columns, key, [{**SLEEP_ROW, "total_s": 29000}]
        )
        self.assertEqual(changed, 1)

    def test_a_missing_value_is_stored_as_null_not_zero(self):
        columns, key = TABLES["sleep_daily"]
        row = {
            **SLEEP_ROW,
            "date": date(2024, 3, 5),
            "avg_sleep_hr_bpm": None,
            "score": None,
        }
        self.sink.upsert("sleep_daily", columns, key, [row])
        with self.conn.cursor() as cur:
            cur.execute(
                "select avg_sleep_hr_bpm, score from sleep_daily where date = %s",
                (row["date"],),
            )
            self.assertEqual(cur.fetchone(), (None, None))
        self.conn.commit()

    def test_prune_removes_only_what_is_above_the_bound(self):
        columns, key = TABLES["run_samples"]
        rows = [
            {
                "activity_id": 5,
                "t_s": t_s,
                "hr_bpm": 100,
                "speed_m_per_s": 2.0,
                "cadence_spm": 160,
                "distance_m": float(t_s),
                "power_w": 200,
                "altitude_m": None,
                "source_file": "fit/5.fit",
            }
            for t_s in (0, 5, 10, 15)
        ]
        self.sink.upsert("run_samples", columns, key, rows)

        self.assertEqual(self.sink.prune("run_samples", {"activity_id": 5}, ("t_s", 5)), 2)

        with self.conn.cursor() as cur:
            cur.execute("select t_s from run_samples where activity_id = 5 order by t_s")
            self.assertEqual([row[0] for row in cur.fetchall()], [0, 5])
        self.conn.commit()

    # -- state -------------------------------------------------------------

    def test_the_state_row_round_trips_and_counts_never_go_backwards(self):
        db.write_state(
            self.conn,
            last_successful_sync_date=date(2026, 11, 24),
            counters={"sync_failures": 2, "api_requests": 40},
        )
        state = db.read_state(self.conn)
        self.assertEqual(state.last_successful_sync_date, date(2026, 11, 24))
        self.assertEqual(state.counters["sync_failures"], 2)
        self.assertEqual(state.counters["api_requests"], 40)
        self.assertEqual(state.counters["normalize_failures"], 0)

        # A stale writer (a manual `run` that read the row earlier) cannot lower
        # a counter, and a None date leaves the stored one alone.
        db.write_state(self.conn, counters={"sync_failures": 1, "api_requests": 3})
        state = db.read_state(self.conn)
        self.assertEqual(state.counters["sync_failures"], 2)
        self.assertEqual(state.counters["api_requests"], 40)
        self.assertEqual(state.last_successful_sync_date, date(2026, 11, 24))

        # Nor can an older date drag the window backwards (a clock that moved
        # back, or a cycle that started before the last one committed).
        db.write_state(self.conn, last_successful_sync_date=date(2026, 11, 20))
        self.assertEqual(
            db.read_state(self.conn).last_successful_sync_date, date(2026, 11, 24)
        )
        # A newer one does move it forward.
        db.write_state(self.conn, last_successful_sync_date=date(2026, 11, 25))
        self.assertEqual(
            db.read_state(self.conn).last_successful_sync_date, date(2026, 11, 25)
        )

    def test_the_success_time_round_trips_and_only_moves_forward(self):
        # A Gauge reads 0 after a restart, so this value is what keeps
        # GarminCollectorStale quiet; it must survive a restart and never regress.
        when = datetime(2026, 11, 24, 17, 17, 30, tzinfo=timezone.utc)
        db.write_state(self.conn, last_run_success_at=when)

        state = db.read_state(self.conn)
        self.assertIsNotNone(state.last_run_success_at)
        self.assertEqual(state.last_run_success_at, when)
        # psycopg returns timestamptz in the *session* time zone (UTC in the
        # postgres image, the host zone elsewhere); what matters is the instant.
        self.assertIsNotNone(state.last_run_success_at.tzinfo)

        # A None leaves it alone, an older value cannot drag it back, a newer one
        # does move it.
        db.write_state(self.conn, last_run_success_at=None)
        self.assertEqual(db.read_state(self.conn).last_run_success_at, when)

        db.write_state(self.conn, last_run_success_at=when - timedelta(days=2))
        self.assertEqual(db.read_state(self.conn).last_run_success_at, when)

        later = when + timedelta(minutes=1)
        db.write_state(self.conn, last_run_success_at=later)
        self.assertEqual(db.read_state(self.conn).last_run_success_at, later)

    def test_a_second_state_row_is_refused(self):
        import psycopg

        # read_state() does not create the row -- the upsert in write_state does.
        db.write_state(self.conn)
        with self.assertRaises(psycopg.errors.Error):
            self.conn.execute("insert into collector_state (singleton) values (true)")
        self.conn.rollback()

    # -- the collector lock ------------------------------------------------

    def test_only_one_job_can_hold_the_collector_lock(self):
        other = connect(self.settings, self.name)
        self.addCleanup(other.close)

        self.assertTrue(db.try_lock(self.conn))
        # A second job (the scheduler, or a hand-run backfill) must be told so
        # immediately -- that is what makes `run` refuse instead of queueing.
        self.assertFalse(db.try_lock(other))

        db.unlock(self.conn)
        self.assertTrue(db.try_lock(other))
        db.unlock(other)

    def test_the_lock_does_not_block_the_migration_lock(self):
        other = connect(self.settings, self.name)
        self.addCleanup(other.close)

        self.assertTrue(db.try_lock(self.conn))
        with other.cursor() as cur:
            cur.execute("select pg_try_advisory_lock(%s)", (db.ADVISORY_LOCK_KEY,))
            self.assertTrue(cur.fetchone()[0])
            cur.execute("select pg_advisory_unlock(%s)", (db.ADVISORY_LOCK_KEY,))
        other.commit()
        db.unlock(self.conn)

    def test_closing_the_connection_releases_the_lock(self):
        # Fail-safe: a crashed cycle cannot wedge the scheduler forever.
        closing = connect(self.settings, self.name)
        self.assertTrue(db.try_lock(closing))
        self.assertFalse(db.try_lock(self.conn))
        closing.close()
        self.addCleanup(lambda: None)
        self.assertTrue(db.try_lock(self.conn))
        db.unlock(self.conn)

    # -- latest data -------------------------------------------------------

    def test_latest_data_does_not_depend_on_the_session_timezone(self):
        # setUp truncates every table, so this test inserts its own night.
        columns, key = TABLES["sleep_daily"]
        self.sink.upsert("sleep_daily", columns, key, [SLEEP_ROW])
        columns, key = TABLES["activities"]
        self.sink.upsert("activities", columns, key, [ACTIVITY_ROW])

        utc = db.latest_data_epochs(self.conn)
        self.conn.execute("set time zone 'Asia/Kolkata'")
        try:
            kolkata = db.latest_data_epochs(self.conn)
        finally:
            self.conn.execute("set time zone 'UTC'")
            self.conn.commit()

        self.assertEqual(utc, kolkata)
        # The sleep date is pinned to UTC midnight whatever the session says.
        self.assertEqual(utc["sleep"], datetime(2024, 3, 4, tzinfo=timezone.utc).timestamp())
        self.assertEqual(
            utc["activity"], datetime(2024, 3, 5, 15, 30, tzinfo=timezone.utc).timestamp()
        )

    def test_an_empty_database_reports_no_timestamps(self):
        name = create_scratch_database(self.settings)
        self.addCleanup(drop_scratch_database, self.settings, name)
        conn = connect(self.settings, name)
        try:
            db.migrate(conn)
            self.assertEqual(
                db.latest_data_epochs(conn), {"sleep": None, "activity": None}
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
