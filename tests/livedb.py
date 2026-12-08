"""Shared scaffolding for the live-database tests.

Every module that needs a real Postgres gets its **own** throwaway
``garmin_test_<id>`` database on the same server, migrated with the real
``migrations/*.sql`` through the real ``db.migrate()`` and dropped afterwards.
Each test starts from truncated tables, so **any order passes** — that was a real
Phase 3 bug (two tests passed alone and failed in the suite).

Opt-in twice over: everything here skips unless ``psycopg`` is importable *and*
``GARMIN_TEST_PG=1`` is set, so it can never run by accident against the
collector's own database.

Deliberately never done here: setting the ``grafana_ro`` password. That role is
cluster-wide, so a test would change the real Grafana password; ``migrate`` is
called without one (which only logs a warning).
"""

from __future__ import annotations

import importlib.util
import os
import unittest
import uuid
from dataclasses import replace
from decimal import Decimal

from collector import db
from collector.config import DbSettings

HAVE_PSYCOPG = importlib.util.find_spec("psycopg") is not None
OPT_IN = os.environ.get("GARMIN_TEST_PG", "").strip() not in ("", "0", "no", "false")

#: Every table the tests write to. Truncated before each test.
TABLES_TO_CLEAR: tuple[str, ...] = (
    "sleep_daily",
    "hrv_daily",
    "wellness_daily",
    "activities",
    "runs",
    "run_laps",
    "run_samples",
    "collector_state",
    "normalize_state",
    "briefing_log",
    "weekly_log",
    # Phase 8. weather_request_log too: `weather` writes it, and a leftover row would
    # change what the planner decides in the next test.
    "weather_hourly",
    "weather_request_log",
)

#: The analysis thresholds back to their shipped defaults, so a test that edits
#: one cannot leak into the next.
DEFAULT_CONFIG: dict[str, str] = {
    "easy_run_max_avg_hr": "150",
    "easy_run_min_duration_s": "1200",
    "ae_window_days": "28",
    "ae_min_runs": "3",
    "sleep_baseline_nights": "28",
    "sleep_consistency_nights": "14",
    "min_baseline_nights": "14",
    "hrv_baseline_nights": "60",
    "hrv_week_nights": "7",
    "readiness_hrv_yellow_sd": "1",
    "readiness_hrv_red_sd": "2",
    "readiness_sleep_ok_ratio": "0.90",
    "readiness_sleep_red_ratio": "0.75",
    "readiness_acwr_yellow": "1.3",
    "readiness_acwr_red": "1.5",
    "readiness_acwr_min_chronic": "15",
    "hr_drift_min_duration_s": "1200",
    # Phase 7: the fitness estimate's thresholds (migrations/009_fitness.sql).
    "fitness_hr_max_bpm": "0",
    "fitness_hr_max_min_runs": "20",
    "fitness_hr_max_min_bpm": "150",
    "fitness_hr_max_max_bpm": "210",
    "fitness_rest_window_days": "7",
    "fitness_rest_days_min": "3",
    "fitness_warmup_s": "300",
    "fitness_window_s": "60",
    "fitness_window_min_samples": "10",
    "fitness_window_span_s": "50",
    "fitness_speed_cv_max": "0.05",
    "fitness_hr_range_max_bpm": "8",
    "fitness_hrr_min": "0.55",
    "fitness_hrr_max": "0.85",
    "fitness_speed_min_m_per_s": "2.2",
    "fitness_speed_max_m_per_s": "6.0",
    "fitness_grade_min": "-0.02",
    "fitness_grade_max": "0.15",
    "fitness_min_distance_m": "50",
    "fitness_min_windows": "5",
    "fitness_trend_window_days": "28",
    "fitness_trend_min_runs": "3",
}

DEFAULT_TIME_ZONE = "America/Los_Angeles"


def live_test(cls: type) -> type:
    """Mark a test class as needing a real database (both gates)."""
    cls = unittest.skipUnless(
        HAVE_PSYCOPG, "psycopg is not installed here"
    )(cls)
    return unittest.skipUnless(
        OPT_IN, "set GARMIN_TEST_PG=1 to run the live database tests"
    )(cls)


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


#: The maintenance database used for CREATE/DROP DATABASE, so the tests never even
#: connect to the collector's own database to administer the scratch one.
MAINTENANCE_DATABASE = "postgres"


def create_scratch_database(settings: DbSettings) -> str:
    """Create an empty ``garmin_test_<id>`` database and return its name."""
    name = f"garmin_test_{uuid.uuid4().hex[:8]}"
    admin = connect(settings, MAINTENANCE_DATABASE, autocommit=True)
    try:
        admin.execute(f'create database "{name}"')
    finally:
        admin.close()
    return name


def drop_scratch_database(settings: DbSettings, name: str) -> None:
    admin = connect(settings, MAINTENANCE_DATABASE, autocommit=True)
    try:
        admin.execute(f'drop database if exists "{name}" with (force)')
    finally:
        admin.close()


def connect_as(settings: DbSettings, dbname: str, user: str, password: str, *,
               autocommit: bool = False):
    """Connect as an arbitrary role (used to prove the ``grafana_ro`` grants)."""
    import psycopg

    return psycopg.connect(
        host=settings.host,
        port=settings.port,
        dbname=dbname,
        user=user,
        password=password or None,
        connect_timeout=settings.connect_timeout_s,
        autocommit=autocommit,
    )


@live_test
class LiveDatabaseCase(unittest.TestCase):
    """One scratch database per class, migrated once, truncated before each test."""

    #: Set to False by a subclass that wants its own data to survive ``setUp``.
    truncate = True

    @classmethod
    def setUpClass(cls) -> None:
        cls.settings = DbSettings.from_env()
        cls.name = create_scratch_database(cls.settings)
        cls.addClassCleanup(drop_scratch_database, cls.settings, cls.name)
        cls.conn = connect(cls.settings, cls.name)

        def close() -> None:
            cls.conn.close()

        cls.addClassCleanup(close)
        # grafana_ro is a CLUSTER-wide role: 002_grafana_ro.sql creates it without a
        # password and `migrate` gives it one from the environment. On .227 the real
        # `migrate` had already done that, which is why the tests passed there while
        # never setting it here. On a brand-new cluster (CI) the role would have no
        # password, so every ``connect_as(..., "grafana_ro", ...)`` test would ERROR
        # with "password authentication failed" instead of skipping.
        cls.applied, cls.skipped = db.migrate(
            cls.conn,
            grafana_ro_password=os.environ.get("GRAFANA_RO_PASSWORD", "").strip() or None,
        )

    @property
    def scratch_settings(self) -> DbSettings:
        """The same settings, pointed at the scratch database.

        Anything that opens its own connection (``db.refresh_views``) must use this,
        or it would reach the collector's real database.
        """
        return replace(self.settings, dbname=self.name)

    def setUp(self) -> None:
        # A fresh connection per test: a failed one must not poison the next.
        self.conn = connect(self.settings, self.name)
        self.addCleanup(self.conn.close)
        if self.truncate:
            self.reset()

    def reset(self) -> None:
        """Empty every table and put the thresholds back to their defaults."""
        self.conn.execute(
            "truncate " + ", ".join(TABLES_TO_CLEAR) + " restart identity"
        )
        for key, value in DEFAULT_CONFIG.items():
            self.conn.execute(
                "update analysis_config set value = %s where key = %s", (value, key)
            )
        self.conn.execute(
            "update analysis_config_text set value = %s where key = 'time_zone'",
            (DEFAULT_TIME_ZONE,),
        )
        self.conn.commit()

    # -- helpers the view tests share ------------------------------------

    def set_config(self, **values: object) -> None:
        """Set analysis thresholds for one test (reset again by the next setUp)."""
        for key, value in values.items():
            self.conn.execute(
                "update analysis_config set value = %s where key = %s", (value, key)
            )
        self.conn.commit()

    def _execute(self, cur, sql: str, params: object) -> None:
        if params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)

    def rows(self, sql: str, params: object = None) -> list[dict]:
        """``select`` as a list of dicts, for readable assertions.

        ``numeric`` columns come back as ``Decimal``, which cannot be compared with
        a float in ``assertAlmostEqual`` (``Decimal - float`` raises); the view tests
        are about values, so those become floats here. Everything else keeps its
        type, which is what ``test_db_live`` relies on.
        """
        with self.conn.cursor() as cur:
            self._execute(cur, sql, params)
            names = [column.name for column in cur.description]
            return [
                {name: float(value) if isinstance(value, Decimal) else value
                 for name, value in zip(names, row)}
                for row in cur.fetchall()
            ]

    def scalar(self, sql: str, params: object = None):
        with self.conn.cursor() as cur:
            self._execute(cur, sql, params)
            row = cur.fetchone()
        if row is None:
            return None
        value = row[0]
        return float(value) if isinstance(value, Decimal) else value
