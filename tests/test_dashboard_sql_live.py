"""Every panel's SQL, against **real Postgres**, as the role Grafana uses.

This is the test that makes the dashboards trustworthy: it loads each dashboard
JSON, pulls out every ``rawSql``, substitutes the Grafana macros the server cannot
see (``$__timeFilter(...)`` and ``$activity_id``), and runs the result as
``grafana_ro`` on a scratch database filled with fixture rows.

It fails on three things that are otherwise only visible in the browser:

* a SQL error (a mistyped column, a cast PostgreSQL will not do),
* a panel that returns **no rows** when the fixture has data for it (a missing
  grant, a join that eliminates everything, a window that misses the data),
* a connection that is not actually ``grafana_ro`` -- if it were the owner, every
  grant would pass unnoticed. That is the same class of bug Phase 2 shipped: a
  fake hid a real call.

Fixture dates are relative to today, so the panels' own 60/90-day windows always
contain them.
"""

from __future__ import annotations

import os
import re
import unittest
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from tests.livedb import connect_as
from tests.test_dashboards import dashboards, panels, targets
from tests.test_views_live import ViewsCase

LA = ZoneInfo("America/Los_Angeles")

#: Standing in for the dashboard's own time picker: **-90 days to tomorrow**.
#: Narrowed on purpose. A decade-wide window would make every ``$__timeFilter`` a
#: no-op, and then a panel that converted its date the wrong way (or not at all)
#: would still return rows and still pass. With a real window the fixture rows have
#: to fall inside it -- which they only do if ``at time zone analysis_tz()`` puts
#: them at local midnight rather than 8 hours off.
WINDOW = (
    (date.today() - timedelta(days=90)).isoformat() + "T00:00:00Z",
    (date.today() + timedelta(days=1)).isoformat() + "T00:00:00Z",
)

#: Grafana's own macro pattern (pkg/tsdb/grafana-postgresql-datasource): the
#: argument is ``[^)]*``, so it ends at the FIRST ``)``. A balanced-parenthesis
#: parser here once let ``$__timeFilter((... analysis_tz()))`` pass while Grafana
#: cut it in half and every chart failed with a syntax error. Mirror Grafana, and
#: let a macro Grafana would mangle fail here too.
GRAFANA_MACRO = re.compile(r"\$__(\w+)\(([^)]*)\)")


def substitute(sql: str, activity_id: int) -> str:
    """Replace Grafana's macros the way Grafana does, then the variable."""
    start, end = WINDOW

    def expand(match: re.Match) -> str:
        name, argument = match.group(1), match.group(2)
        if name == "timeFilter":
            return f"{argument} BETWEEN '{start}' AND '{end}'"
        if name == "timeFrom":
            return f"'{start}'"
        if name == "timeTo":
            return f"'{end}'"
        raise AssertionError(f"macro $__{name} is not handled by this test")

    expanded = GRAFANA_MACRO.sub(expand, sql)
    if "$__" in expanded:
        raise AssertionError(f"unexpanded macro left in:\n{expanded}")
    return expanded.replace("$activity_id", str(activity_id))


class PanelSqlTests(ViewsCase):
    """One fixture that every panel can read something from."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.grafana_password = os.environ.get("GRAFANA_RO_PASSWORD", "").strip()
        if not cls.grafana_password:
            raise unittest.SkipTest(
                "GRAFANA_RO_PASSWORD is not set, so grafana_ro cannot log in; the "
                "panels are meant to be run as that role"
            )

    def setUp(self) -> None:
        super().setUp()
        self.seed()
        self.refresh()

    # -- the fixture ------------------------------------------------------

    def seed(self) -> None:
        # five runs are too few to derive a max HR (fitness_hr_max_min_runs = 20):
        # pin it, so the fitness panel has estimates to draw
        self.set_config(fitness_hr_max_bpm=185)
        today = date.today()
        for offset in range(21, 0, -1):
            day = today - timedelta(days=offset)
            self.add_sleep(day, 25200 + offset * 120, bed=(23, 0), wake=(7, 0),
                           deep=3600, rem=5400)
            self.add_hrv(day, 60 + offset % 7)
            self.add_wellness(day, 50 + offset % 4)
            self.add_activity(
                100000 + offset,
                datetime.combine(day, dtime(18, 0), tzinfo=LA),
                load=40.0,
            )
        for index, offset in enumerate((3, 6, 9, 12, 15), start=1):
            moment = datetime.combine(today - timedelta(days=offset),
                                      dtime(7, 30), tzinfo=LA)
            self.add_run(200000 + index, moment, moving_s=2400, distance_m=8000.0,
                         avg_hr_bpm=140.0, avg_speed_m_per_s=3.33)
            self.add_track(200000 + index, duration_s=2400, first=(3.4, 138),
                           second=(3.3, 145))
            self.add_laps(200000 + index, 4)

    def add_wellness(self, day: date, resting_hr_bpm: int) -> None:
        self.conn.execute(
            "insert into wellness_daily (date, resting_hr_bpm, source_file) "
            "values (%s, %s, 'test')",
            (day, resting_hr_bpm),
        )
        self.conn.commit()

    def add_track(self, activity_id: int, *, duration_s: int, first, second,
                  altitude_m: float = 100.0) -> None:
        """5-second samples with an altitude, which ``ViewsCase.add_samples`` omits."""
        rows = []
        half = duration_s / 2
        distance = 0.0
        for t_s in range(0, duration_s + 1, 5):
            speed, hr = first if t_s <= half else second
            rows.append((activity_id, t_s, hr, speed, distance,
                         altitude_m + t_s * 0.01, "test"))
            distance += speed * 5      # the fitness estimate needs distance for its grade
        with self.conn.cursor() as cur:
            with cur.copy(
                "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, "
                "distance_m, altitude_m, source_file) from stdin"
            ) as copy:
                for row in rows:
                    copy.write_row(row)
        self.conn.commit()

    def add_laps(self, activity_id: int, count: int) -> None:
        self.conn.cursor().executemany(
            "insert into run_laps (activity_id, lap_no, elapsed_s, distance_m, "
            "avg_hr_bpm, max_hr_bpm, avg_pace_s_per_km, total_ascent_m, "
            "total_descent_m, source_file) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'test')",
            [(activity_id, lap, 600, 2000.0, 140.0, 152.0, 300.0, 5.0, 3.0)
             for lap in range(1, count + 1)],
        )
        self.conn.commit()

    # -- helpers ----------------------------------------------------------

    def grafana_ro(self):
        connection = connect_as(self.settings, self.name, "grafana_ro",
                                self.grafana_password)
        self.addCleanup(connection.close)
        return connection

    def rows_as_grafana_ro(self, connection, sql: str) -> list[tuple]:
        with connection.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()
        connection.rollback()
        return rows

    # -- the tests --------------------------------------------------------

    def test_the_session_really_is_grafana_ro(self):
        connection = self.grafana_ro()
        with connection.cursor() as cur:
            cur.execute("select current_user")
            self.assertEqual(cur.fetchone()[0], "grafana_ro")
        connection.rollback()
        # A catalog ordinary roles cannot read: proof the grants are doing work,
        # not that the connection happens to be an owner.
        with self.assertRaises(Exception):
            self.rows_as_grafana_ro(connection, "select count(*) from pg_authid")

    def test_every_panel_returns_rows(self):
        connection = self.grafana_ro()
        activity_id = self.scalar("select min(activity_id) from runs")
        self.assertIsNotNone(activity_id)

        checked = 0
        for name, document in dashboards().items():
            for panel, target in targets(document):
                checked += 1
                with self.subTest(f"{name}: {panel['title']}"):
                    sql = substitute(target["rawSql"], int(activity_id))
                    try:
                        rows = self.rows_as_grafana_ro(connection, sql)
                    except Exception as error:      # noqa: BLE001 - report the SQL
                        self.fail(
                            f"{name}: {panel['title']} failed on real Postgres:\n"
                            f"{error}\n\n{sql}"
                        )
                    self.assertTrue(
                        rows,
                        f"{name}: {panel['title']} returned no rows, but the "
                        f"fixture has data for it:\n{sql}",
                    )
        self.assertGreaterEqual(checked, 18, "panels went missing")

    def test_the_activity_variable_lists_runs(self):
        connection = self.grafana_ro()
        variable = dashboards()["garmin-run-detail"]["templating"]["list"][0]
        sql = substitute(variable["query"]["query"], 0)
        rows = self.rows_as_grafana_ro(connection, sql)
        self.assertEqual(len(rows), 5)
        label, value = rows[0]
        self.assertIn(" km", label)
        self.assertTrue(str(value).isdigit(), f"the value must be an id, got {value!r}")

    def test_the_overview_view_is_what_the_runs_table_reads(self):
        connection = self.grafana_ro()
        rows = self.rows_as_grafana_ro(
            connection,
            "select activity_id, distance_km, drift_pct from runs_overview "
            "order by start_time_local desc",
        )
        self.assertEqual(len(rows), 5)
        activity_id, distance_km, drift_pct = rows[0]
        self.assertAlmostEqual(float(distance_km), 8.0, places=6)
        self.assertIsNotNone(drift_pct, "run_hr_drift was refreshed, so drift exists")

    def test_every_panel_of_an_empty_database_still_runs(self):
        """No rows is a valid answer; a SQL error is not."""
        connection = self.grafana_ro()
        self.reset()
        self.refresh()
        activity_id = 1
        for name, document in dashboards().items():
            for panel, target in targets(document):
                with self.subTest(f"{name}: {panel['title']}"):
                    sql = substitute(target["rawSql"], activity_id)
                    try:
                        self.rows_as_grafana_ro(connection, sql)
                    except Exception as error:      # noqa: BLE001 - report the SQL
                        self.fail(
                            f"{name}: {panel['title']} is not valid on an empty "
                            f"database:\n{error}\n\n{sql}"
                        )


if __name__ == "__main__":
    unittest.main()
