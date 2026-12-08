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
from datetime import timedelta
from pathlib import Path

from collector import db
from collector.config import DbSettings
from tests.livedb import (
    LiveDatabaseCase,
    connect,
    create_scratch_database,
    drop_scratch_database,
    live_test,
)
from tests.test_views_oracle import FIRST_DAY, generate, load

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


def snapshot(conn, relation: str) -> tuple[list[str], list[tuple[str, ...]]]:
    """Column names and every row, values as text, in primary-key order.

    ``str()`` on every value keeps a numeric from being compared as a float and a date
    from being compared as a datetime: this is about *identical*, not *close*.
    """
    with conn.cursor() as cur:
        cur.execute(f"select * from {relation} order by 1")
        names = [column.name for column in cur.description]
        rows = [tuple(str(value) for value in row) for row in cur.fetchall()]
    return names, rows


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

        # 2. The Phase 7 oracle's fixture, plus the resting heart rates it omits.
        cls.data = generate(seed=7, first=FIRST_DAY, last=FIRST_DAY + timedelta(days=120))
        load(cls.conn, cls.data)
        days = (cls.data["sleep"][-1]["date"] - cls.data["sleep"][0]["date"]).days + 1
        with cls.conn.cursor() as cur:
            cur.executemany(
                "insert into wellness_daily (date, resting_hr_bpm, source_file)"
                " values (%s, 50, 'fitness-migration') on conflict (date) do nothing",
                [(cls.data["sleep"][0]["date"] + timedelta(days=index),) for index in range(days)],
            )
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
        self.assertGreater(len(self.after["fitness_estimate"][1]), 0)
        published = self.conn.execute(
            "select count(*) from fitness_estimate where vo2max_est is not null"
        ).fetchone()[0]
        self.assertGreater(published, 0, "no estimate was produced, so the gate is untested")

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
