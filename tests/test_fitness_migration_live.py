"""`migrations/016_fitness_shared_hr_max.sql` against **real Postgres**.

`016` replaces the copy of the HR_max derivation inside `fitness_estimate` with
`analysis_hr_max()` / `analysis_hr_max_ok()`. Postgres has no `create or replace` for a
materialized view, so the migration has to drop it and everything that reads it, then put
all of it back. Two things can go wrong, and each has a test:

* **the dependent list is incomplete** → the drop fails, or worse, a view is silently
  recreated over the wrong thing. `pg_depend` is walked here, transitively, and the
  closure is compared with the list the migration's header claims.
* **the numbers move** → every row and column of `fitness_estimate` and `fitness_trend` is
  snapshotted before and after, as text, on a real fixture.

The fixture is the Phase 7 oracle's own generator, plus resting heart rates: without
`wellness_daily` every run fails the "no resting heart rate" gate first, and the
plausibility band this migration touches would never be exercised.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from collector import db
from collector.config import DbSettings
from tests.livedb import (
    LiveDatabaseCase,
    connect,
    create_scratch_database,
    drop_scratch_database,
    live_test,
)

#: What the migration's header says reads `fitness_estimate`.
DEPENDENTS = {"fitness_trend", "fitness_estimate_adj", "fitness_trend_adj"}

DEPENDENT_QUERY = """
with recursive dep as (
    select c.oid, c.relname
      from pg_depend d
      join pg_rewrite r on r.oid = d.objid
      join pg_class c   on c.oid = r.ev_class
     where d.refobjid = 'fitness_estimate'::regclass
       and d.classid  = 'pg_rewrite'::regclass
       and c.oid <> d.refobjid
    union
    select c.oid, c.relname
      from dep
      join pg_depend d  on d.refobjid = dep.oid and d.classid = 'pg_rewrite'::regclass
      join pg_rewrite r on r.oid = d.objid
      join pg_class c   on c.oid = r.ev_class
     where c.oid <> dep.oid
)
select distinct relname from dep order by 1
"""


LA = ZoneInfo("America/Los_Angeles")
UTC = ZoneInfo("UTC")

#: Enough runs for the derivation (`fitness_hr_max_min_runs` = 20) and inside the
#: plausible band (150..210). The value matters: with HR_max 185 and a resting rate of
#: 50, the seeded window's intensity is (150-50)/(185-50) = 0.74, inside
#: fitness_hrr_min..max, so the window really is estimated.
HR_MAX = 185
RESTING_HR = 50


def day_moment(day: date) -> datetime:
    return datetime.combine(day, time(9, 0), tzinfo=LA)


def add_run(conn, activity_id: int, day: date) -> None:
    moment = day_moment(day)
    conn.execute(
        "insert into runs (activity_id, type_key, indoor, start_time, start_time_local,"
        " duration_s, moving_duration_s, distance_m, max_hr_bpm, avg_speed_m_per_s,"
        " source_file)"
        " values (%s, 'running', false, %s, %s, 3600, 3600, 10000, %s, 3.0, 'migration')",
        (activity_id, moment.astimezone(UTC), moment.replace(tzinfo=None), HR_MAX),
    )


def add_resting_week(conn, day: date) -> None:
    """The 7 days before a run: 009 needs `fitness_rest_days_min` (3) of them, and the
    window is [local_date - 7, local_date - 1]."""
    for offset in range(1, 8):
        conn.execute(
            "insert into wellness_daily (date, resting_hr_bpm, source_file)"
            " values (%s, %s, 'migration') on conflict (date) do nothing",
            (day - timedelta(days=offset), RESTING_HR),
        )


def add_steady_minutes(conn, activity_id: int, *, minutes: int = 7,
                       start_s: int = 300, speed: float = 3.0, hr: int = 150,
                       step_s: int = 5) -> None:
    """``minutes`` of continuous steady running, with distance and altitude throughout.

    Not "one window": `fitness_min_windows` is **5**, so a single 60-second window gives
    `valid_windows = 1` and 009 publishes no estimate at all — the run comes out with
    `skipped_reason = 'not enough steady windows'` and the snapshot compares nothing.
    Seven minutes from 300 s (the warm-up) is samples at 300, 305 ... 720 s, which is
    windows 5..12; the last one holds a single sample and is dropped, so **7** valid
    windows (each with 12 of its 13 five-second samples).

    Every gate a valid window has to pass, and how this meets it:

    | `analysis_config` key | value | here |
    |---|---|---|
    | `fitness_warmup_s` | 300 | first sample at 300 s |
    | `fitness_window_min_samples` | 10 | 12 samples per window |
    | `fitness_window_span_s` | 50 | 55 s per window |
    | `fitness_min_distance_m` | 50 | 165 m per window (3 m/s x 55 s) |
    | `fitness_speed_min/max_m_per_s` | 2.2 / 6.0 | 3.0 |
    | `fitness_speed_cv_max` | 0.05 | constant speed, CV 0 |
    | `fitness_hr_range_max_bpm` | 8 | constant HR, span 0 |
    | `fitness_grade_min/max` | -0.02 / 0.15 | 0.25 m per 15 m = 0.0167 |
    | `fitness_hrr_min/max` | 0.55 / 0.85 | (150-50)/(185-50) = 0.741 |
    | `fitness_min_windows` | 5 | 7 windows |

    and altitude, heart rate and speed are present on **every** sample, which 009 checks
    before it will compute a grade or an intensity.
    """
    rows, distance, altitude = [], 0.0, 100.0
    for index in range(minutes * 60 // step_s + 1):
        rows.append((activity_id, start_s + index * step_s, hr, speed, distance,
                     altitude, "migration"))
        distance += speed * step_s
        altitude += 0.25
    with conn.cursor() as cur:
        with cur.copy(
            "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, distance_m,"
            " altitude_m, source_file) from stdin"
        ) as copy:
            for row in rows:
                copy.write_row(row)


def column_types(conn, relation: str) -> list[tuple[str, str]]:
    """``[(column, its type as Postgres spells it)]``, in column order.

    Recreating a materialized view is exactly where a column quietly changes type --
    014's ``analysis_hr_max()`` returns ``numeric`` where 009's CTE handed a ``smallint``
    through a ``coalesce`` -- so the type is part of what "identical" means here.
    """
    return [
        (name, type_)
        for name, type_ in conn.execute(
            "select a.attname, format_type(a.atttypid, a.atttypmod)"
            "  from pg_attribute a"
            " where a.attrelid = %s::regclass and a.attnum > 0 and not a.attisdropped"
            " order by a.attnum",
            (relation,),
        ).fetchall()
    ]


def snapshot(conn, relation: str) -> tuple[list[tuple[str, str]], list[tuple[str, ...]]]:
    """Column types, and every row with values as text, in primary-key order.

    ``str()`` on every value is deliberate: it keeps a ``numeric`` from being compared as
    a float and a date from being compared as a datetime, and it exposes a scale change
    (185 vs 185.0) that a float comparison would hide. This is about *identical*, not
    *close*.
    """
    with conn.cursor() as cur:
        cur.execute(f"select * from {relation} order by 1")
        rows = [tuple(str(value) for value in row) for row in cur.fetchall()]
    return column_types(conn, relation), rows


@live_test
class SharedHrMaxTests(unittest.TestCase):
    """One scratch database, migrated to 015, then to 016, with a real fixture between."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.settings = DbSettings.from_env()
        cls.name = create_scratch_database(cls.settings)
        cls.addClassCleanup(drop_scratch_database, cls.settings, cls.name)

        cls.conn = connect(cls.settings, cls.name)
        cls.addClassCleanup(cls.conn.close)

        # 1. Every migration except the one under test, so this really exercises it.
        with tempfile.TemporaryDirectory() as folder:
            older = Path(folder) / "migrations"
            shutil.copytree(db.MIGRATIONS_DIR, older)
            target = older / "016_fitness_shared_hr_max.sql"
            cls.had_target = target.exists()
            target.unlink(missing_ok=True)
            cls.applied_before, _ = db.migrate(cls.conn, directory=older)

        # 2. A fixture that actually publishes estimates. The Phase 7 *oracle* fixture
        #    cannot: its samples carry no distance and no altitude, so every window fails
        #    009's "a grade needs altitude everywhere" gate and the whole table comes out
        #    with vo2max_est NULL -- which would have made this whole comparison compare
        #    nothing but skipped rows. These are the four things it lacked, and the first
        #    CI run of this test found that out the hard way:
        #      * >= fitness_hr_max_min_runs (20) runs carrying a max heart rate --
        #        22 are seeded so the gate is passed with something to spare,
        #      * resting heart rates in the 7 days before each run (rest_days >= 3),
        #      * >= fitness_min_windows (5) valid 60 s windows per run, with distance and
        #        altitude on every sample,
        #      * an intensity inside fitness_hrr_min..max -- see HR_MAX above.
        cls.first = date(2026, 1, 5)
        for index in range(22):
            add_run(cls.conn, 7000 + index, cls.first + timedelta(days=index))
        # Two runs with a window each, so the comparison has estimated rows to compare.
        cls.estimated_ids = (7000, 7001)
        for activity_id, offset in ((7000, 0), (7001, 1)):
            add_resting_week(cls.conn, cls.first + timedelta(days=offset))
            add_steady_minutes(cls.conn, activity_id)
        cls.conn.commit()
        cls.conn.execute("refresh materialized view fitness_estimate")
        cls.conn.commit()

        cls.before = {
            relation: snapshot(cls.conn, relation)
            for relation in ("fitness_estimate", "fitness_trend")
        }

        # 3. The migration itself.
        cls.applied_after, _ = db.migrate(cls.conn)

        cls.after = {
            relation: snapshot(cls.conn, relation)
            for relation in ("fitness_estimate", "fitness_trend")
        }

    # -- the migration ran -------------------------------------------------

    def test_the_file_was_the_only_one_left_to_apply(self):
        self.assertTrue(self.had_target, "016_fitness_shared_hr_max.sql is missing")
        self.assertNotIn("016_fitness_shared_hr_max", self.applied_before)
        self.assertEqual(self.applied_after, ["016_fitness_shared_hr_max"])

    # -- the numbers did not move -----------------------------------------

    def test_the_fixture_publishes_estimates_so_the_comparison_means_something(self):
        published = self.conn.execute(
            "select count(*) from fitness_estimate where vo2max_est is not null"
        ).fetchone()[0]
        self.assertEqual(
            published, len(self.estimated_ids),
            "the seeded runs with a valid window are the ones that must be estimated",
        )
        self.assertIsNotNone(
            self.conn.execute(
                "select distinct hr_max_bpm from fitness_estimate where vo2max_est is not null"
            ).fetchone()[0]
        )

    def test_the_snapshot_covers_the_estimated_rows(self):
        """A row-for-row comparison over a table of NULLs proves nothing; this is the
        assertion that keeps the one above from becoming that again."""
        types, rows = self.before["fitness_estimate"]
        column = [name for name, _ in types].index("vo2max_est")
        estimated = [row for row in rows if row[column] != "None"]
        self.assertEqual(len(estimated), len(self.estimated_ids))
        self.assertEqual(len(rows), len(self.after["fitness_estimate"][1]))

    def test_every_column_keeps_its_type(self):
        """Named separately from the row comparison, so a type change reads as one."""
        for relation in ("fitness_estimate", "fitness_trend"):
            with self.subTest(relation):
                self.assertEqual(
                    self.after[relation][0], self.before[relation][0],
                    f"{relation}: a column's type changed, which is a behaviour change "
                    f"for every client that reads it",
                )

    def test_fitness_estimate_is_identical_row_for_row(self):
        self.assertEqual(self.after["fitness_estimate"], self.before["fitness_estimate"])

    def test_fitness_trend_is_identical_row_for_row(self):
        self.assertEqual(self.after["fitness_trend"], self.before["fitness_trend"])

    # -- the objects came back whole --------------------------------------

    def test_the_unique_index_is_back(self):
        """Without it `refresh materialized view concurrently` cannot run at all."""
        names = [
            row[0]
            for row in self.conn.execute(
                "select indexname from pg_indexes where tablename = 'fitness_estimate'"
            ).fetchall()
        ]
        self.assertIn("fitness_estimate_activity_id_idx", names)

    def test_the_comments_are_back(self):
        columns = self.conn.execute(
            "select count(*) from pg_description d join pg_class c on c.oid = d.objoid"
            " where c.relname = 'fitness_estimate' and d.objsubid > 0"
        ).fetchone()[0]
        relation = self.conn.execute(
            "select count(*) from pg_description d join pg_class c on c.oid = d.objoid"
            " where c.relname = 'fitness_estimate' and d.objsubid = 0"
        ).fetchone()[0]
        self.assertEqual((columns, relation), (13, 1))

    def test_the_grants_are_back(self):
        for relation in ("fitness_estimate", "fitness_trend",
                         "fitness_estimate_adj", "fitness_trend_adj"):
            with self.subTest(relation):
                self.assertIs(
                    self.conn.execute(
                        "select has_table_privilege('grafana_ro', %s, 'select')", (relation,)
                    ).fetchone()[0],
                    True,
                )

    def test_the_refresh_hook_still_refreshes_it(self):
        """`REFRESH ... CONCURRENTLY` on the object the hook knows by name."""
        durations = db.refresh_views(replace(self.settings, dbname=self.name), force=True)
        self.assertIn("fitness_estimate", durations)

    # -- the dependent list was complete ----------------------------------

    def test_the_dependent_list_is_complete(self):
        names = {row[0] for row in self.conn.execute(DEPENDENT_QUERY).fetchall()}
        self.assertEqual(names, DEPENDENTS)


class DependentWalkTests(LiveDatabaseCase):
    """The walk itself, on the migrated database every other live test uses."""

    def test_the_matview_has_exactly_three_dependents(self):
        names = {row[0] for row in self.conn.execute(DEPENDENT_QUERY).fetchall()}
        self.assertEqual(names, DEPENDENTS)

    def test_every_dependent_is_readable(self):
        for relation in DEPENDENTS:
            with self.subTest(relation):
                self.conn.execute(f"select count(*) from {relation}").fetchone()


if __name__ == "__main__":
    unittest.main()
