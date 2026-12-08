"""Heart-rate zones against **real Postgres**.

Two things are checked here, and they are different questions:

* **`ZoneArithmeticTests`** — is a zone minute computed correctly? Every expected number
  is written by hand from `docs/PHASE9_PLAN.md` §2.3–§2.4, never copied from the view.
  `fitness_hr_max_bpm` is pinned to 200 so the boundaries are the round numbers
  100/120/140/160/180 and the arithmetic fits on a page.
* **`DerivationDriftTests`** — do `analysis_hr_max()` / `analysis_hr_max_ok()` still say
  what `009_fitness.sql`'s own derivation says? `014` deliberately did *not* move the
  fitness estimate onto the functions, so there are two copies of that SQL and this is
  what keeps them equal: five fixture histories, each asserting the value **and** the
  verdict against the CTE recomputed from `009`.
"""

from __future__ import annotations

import os
import unittest
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from collector import db
from tests.livedb import LiveDatabaseCase, connect_as

LA = ZoneInfo("America/Los_Angeles")

# Phase 10: the embedded copy of 009's `hr_max_history` CTE is gone. 016 put
# `fitness_estimate` itself on `analysis_hr_max()` / `analysis_hr_max_ok()`, so there is
# one derivation in the database and nothing left to compare against a paraphrase.


class ZonesCase(LiveDatabaseCase):
    """Fixtures: one run, an explicit list of ``(t_s, hr)`` samples."""

    def add_run(self, activity_id, local_moment, *, indoor=False, moving_s=1800,
                max_hr_bpm=None, distance_m=6000.0):
        start_utc = local_moment.astimezone(ZoneInfo("UTC"))
        self.conn.execute(
            "insert into runs (activity_id, type_key, indoor, start_time, start_time_local, "
            "duration_s, moving_duration_s, distance_m, avg_hr_bpm, max_hr_bpm, "
            "avg_speed_m_per_s, source_file) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 3.0, 'test')",
            (
                activity_id,
                "treadmill_running" if indoor else "running",
                indoor,
                start_utc,
                local_moment.replace(tzinfo=None),
                moving_s,
                moving_s,
                distance_m,
                140.0,
                max_hr_bpm,
            ),
        )
        self.conn.commit()

    def add_samples(self, activity_id, samples):
        """``samples``: ``[(t_s, hr_or_None), ...]``, written as given (no averaging)."""
        with self.conn.cursor() as cur:
            with cur.copy(
                "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, source_file) "
                "from stdin"
            ) as copy:
                for t_s, hr in samples:
                    copy.write_row((activity_id, t_s, hr, 3.0, "test"))
        self.conn.commit()

    def refresh(self) -> None:
        """A materialized view only moves on refresh."""
        db.refresh_views(self.scratch_settings, force=True)

    def zones(self, activity_id):
        """``{zone: seconds}`` for one run; a run with no rows gives ``{}``."""
        rows = self.rows(
            "select zone, seconds from run_hr_zones where activity_id = %s order by zone",
            (activity_id,),
        )
        return {row["zone"]: row["seconds"] for row in rows}

    def evening(self, day: date = date(2026, 3, 2)) -> datetime:
        return datetime.combine(day, time(9, 0), tzinfo=LA)

    def pin_standard_zones(self) -> None:
        """The arithmetic tests are about HOW a zone minute is counted, so they pin the
        textbook 50/60/70/80/90 % model; 015 moved the live boundaries to the watch's."""
        self.set_config(hr_zone_1_pct=0.50, hr_zone_2_pct=0.60, hr_zone_3_pct=0.70,
                        hr_zone_4_pct=0.80, hr_zone_5_pct=0.90)


class ZoneArithmeticTests(ZonesCase):
    """docs/PHASE9_PLAN.md §2.3-§2.4, with HR_max pinned to 200."""

    def setUp(self) -> None:
        super().setUp()
        # 0.50/0.60/0.70/0.80/0.90 x 200 -> 100/120/140/160/180, and the override means
        # the derivation never runs, so these tests are about zones and nothing else.
        self.set_config(fitness_hr_max_bpm=200)
        self.pin_standard_zones()

    def test_the_worked_example(self):
        """13 samples, 5 s each: 25 s in zone 0, 15 in zone 1, 0 in zone 2,
        15 in zone 3, 0 in zone 4, 10 in zone 5. Total 65 s."""
        self.add_run(1, self.evening())
        self.add_samples(1, [
            (0, 90), (5, 90), (10, 90), (15, 90), (20, 90),        # < 100      -> zone 0
            (25, 115), (30, 115), (35, 115),                        # 100..120   -> zone 1
            (40, 145), (45, 145), (50, 145),                        # 140..160   -> zone 3
            (55, 185), (60, 185),                                   # >= 180     -> zone 5
        ])
        self.refresh()

        self.assertEqual(
            self.zones(1),
            {0: 25.0, 1: 15.0, 2: 0.0, 3: 15.0, 4: 0.0, 5: 10.0},
        )
        self.assertEqual(sum(self.zones(1).values()), 65.0)
        self.assertEqual(self.scalar("select hr_max_bpm from run_hr_zones where activity_id = 1 limit 1"), 200.0)

    def test_a_sample_on_a_boundary_belongs_to_the_upper_zone(self):
        """Mutation 1: `<` -> `<=` would move the 120 and the 100 down a band."""
        self.add_run(1, self.evening(), moving_s=20)
        self.add_samples(1, [(0, 100), (5, 120), (10, 140), (15, 160), (20, 180)])
        self.refresh()

        self.assertEqual(
            self.zones(1),
            # 100 -> zone 1, 120 -> zone 2, 140 -> zone 3, 160 -> zone 4, 180 -> zone 5,
            # 5 s each.
            {0: 0.0, 1: 5.0, 2: 5.0, 3: 5.0, 4: 5.0, 5: 5.0},
        )

    def test_a_pause_counts_the_gap_cap_not_the_pause(self):
        """Mutation 2: without `least(...)` the 60 s hole would count 60 s, not 10."""
        self.add_run(1, self.evening(), moving_s=65)
        self.add_samples(1, [(0, 130), (5, 130), (65, 130)])
        self.refresh()

        # 5 s + min(60, 10) = 10 s + 5 s
        self.assertEqual(self.zones(1), {0: 0.0, 1: 0.0, 2: 20.0, 3: 0.0, 4: 0.0, 5: 0.0})

    def test_the_last_sample_counts_five_seconds(self):
        """Mutations 3 and 4: 0 and 10 both give a different total than 5."""
        self.add_run(1, self.evening(), moving_s=5)
        self.add_samples(1, [(0, 130), (5, 130)])
        self.refresh()

        self.assertEqual(self.zones(1)[2], 10.0)     # 5 s + the closing 5 s

    def test_a_sample_without_a_pulse_is_not_counted(self):
        """Mutation 5, the quiet one: a NULL in the CASE falls through to `else` and
        would be filed as zone 5 -- a missing pulse reported as a max-effort sample."""
        self.add_run(1, self.evening(), moving_s=15)
        self.add_samples(1, [(0, 130), (5, None), (10, 130), (15, 130)])
        self.refresh()

        zones = self.zones(1)
        self.assertEqual(zones[2], 15.0)             # 0, 10 and 15 s -- not the NULL
        self.assertEqual(zones[5], 0.0)

    def test_the_top_of_the_scale_stays_in_zone_five(self):
        """Mutation 8: `else 4` would file a 200 bpm sample as zone 4."""
        self.add_run(1, self.evening(), moving_s=5)
        self.add_samples(1, [(0, 250), (5, 250)])
        self.refresh()

        self.assertEqual(self.zones(1)[5], 10.0)
        self.assertEqual(self.zones(1)[4], 0.0)

    def test_an_empty_band_is_zero_not_null(self):
        """Mutation 7: `sum(case ... end)` would give NULL, and a stacked panel would
        lose the band instead of drawing a zero."""
        self.add_run(1, self.evening(), moving_s=5)
        self.add_samples(1, [(0, 90), (5, 90)])
        self.refresh()

        zones = self.zones(1)
        self.assertEqual(len(zones), 6)               # mutation 6 drops zone 0
        for zone in range(1, 6):
            self.assertIsNotNone(zones[zone])
            self.assertEqual(zones[zone], 0.0)
        self.assertEqual(zones[0], 10.0)

    def test_a_run_with_no_pulse_at_all_has_no_rows(self):
        """D1: "we cannot say" is not "you spent zero minutes in every zone"."""
        self.add_run(1, self.evening(), moving_s=10)
        self.add_samples(1, [(0, None), (5, None), (10, None)])
        self.refresh()

        self.assertEqual(self.zones(1), {})
        self.assertEqual(self.scalar("select count(*) from run_hr_zones where activity_id = 1"), 0)

    def test_an_implausible_hr_max_produces_no_rows(self):
        """Mutation 9 / D1: the band is a gate, not decoration. 240 is outside
        fitness_hr_max_max_bpm (210), so no run is zoned at all."""
        self.conn.execute("update analysis_config set value = 0 where key = 'fitness_hr_max_bpm'")
        self.conn.commit()
        for index in range(25):                      # enough runs for the derivation
            self.add_run(100 + index, self.evening() + timedelta(days=index), max_hr_bpm=240)
        self.add_samples(100, [(0, 130), (5, 130)])
        self.refresh()

        self.assertEqual(self.scalar("select analysis_hr_max()"), 240.0)
        self.assertIs(self.scalar("select analysis_hr_max_ok()"), False)
        self.assertEqual(self.zones(100), {})

    def test_a_missing_hr_max_is_false_not_null(self):
        """A strict boolean, so `where analysis_hr_max_ok()` and an assertion agree."""
        self.conn.execute("update analysis_config set value = 0 where key = 'fitness_hr_max_bpm'")
        self.conn.commit()
        self.add_run(1, self.evening(), max_hr_bpm=190)   # 1 run, min is 20

        self.assertIsNone(self.scalar("select analysis_hr_max()"))
        self.assertIs(self.scalar("select analysis_hr_max_ok()"), False)


class WeeklyZoneTests(ZonesCase):
    """docs/PHASE9_PLAN.md §2.6 — ISO weeks, treadmill in the same series."""

    def setUp(self) -> None:
        super().setUp()
        self.set_config(fitness_hr_max_bpm=200)
        self.pin_standard_zones()

    def test_weeks_start_on_monday_and_mix_treadmill_with_outdoor(self):
        # Monday 2026-03-02 and Wednesday 2026-03-04 are one ISO week; the following
        # Monday is the next one.
        self.add_run(1, datetime.combine(date(2026, 3, 2), time(9, 0), tzinfo=LA),
                     moving_s=10)
        self.add_run(2, datetime.combine(date(2026, 3, 4), time(9, 0), tzinfo=LA),
                     indoor=True, moving_s=10)
        self.add_run(3, datetime.combine(date(2026, 3, 9), time(9, 0), tzinfo=LA),
                     moving_s=10)
        for activity_id in (1, 2, 3):
            # 130 bpm for 10 s: two samples of 5 s, zone 2.
            self.add_samples(activity_id, [(0, 130), (5, 130)])
        self.refresh()

        rows = self.rows(
            "select to_char(week_start, 'YYYY-MM-DD') as week, zone, seconds, minutes, runs "
            "  from weekly_hr_zones where zone = 2 order by week_start"
        )
        self.assertEqual(
            [(row["week"], row["seconds"], row["minutes"], row["runs"]) for row in rows],
            [("2026-03-02", 20.0, 0.3, 2),      # outdoor + treadmill, 10 s each
             ("2026-03-09", 10.0, 0.2, 1)],
        )

    def test_grafana_ro_can_read_both_objects(self):
        """The two objects are granted, so the panels can read them as grafana_ro."""
        password = os.environ.get("GRAFANA_RO_PASSWORD", "").strip()
        if not password:
            self.skipTest("GRAFANA_RO_PASSWORD is not set, so grafana_ro cannot log in")

        self.add_run(1, self.evening(), moving_s=5)
        self.add_samples(1, [(0, 130), (5, 130)])
        self.refresh()

        conn = connect_as(self.settings, self.name, "grafana_ro", password)
        try:
            for sql, expected in (
                ("select count(*) from run_hr_zones", 6),
                ("select count(*) from weekly_hr_zones", 6),   # six bands, five of them 0 s
                ("select count(*) from runs_overview where rpe is null", 1),
            ):
                with conn.cursor() as cur:
                    cur.execute(sql)
                    self.assertEqual(cur.fetchone()[0], expected)
                conn.rollback()
        finally:
            conn.close()


class WatchZoneTests(ZonesCase):
    """015: the boundaries are the watch's (Garmin Connect, checked 2026-12-04), so with
    HR_max 181 every edge lands where Garmin puts it: Z1 108-129, Z2 130-147,
    Z3 148-149, Z4 150-162, Z5 163+ bpm."""

    def test_the_watchs_boundaries_in_bpm(self):
        self.set_config(fitness_hr_max_bpm=181)
        self.add_run(1, self.evening())
        hrs = [107, 108, 129, 130, 147, 148, 149, 150, 162, 163]   # 5 s each, last too
        self.add_samples(1, [(5 * i, hr) for i, hr in enumerate(hrs)])
        self.refresh()
        self.assertEqual(
            self.zones(1),
            {0: 5.0, 1: 10.0, 2: 10.0, 3: 10.0, 4: 10.0, 5: 5.0},
        )

    def test_the_migration_left_the_watchs_values(self):
        values = {row["key"]: float(row["value"]) for row in self.rows(
            "select key, value from analysis_config where key like 'hr\\_zone\\__\\_pct'")}
        self.assertEqual(values, {"hr_zone_1_pct": 0.5966, "hr_zone_2_pct": 0.7182,
                                  "hr_zone_3_pct": 0.8176, "hr_zone_4_pct": 0.8287,
                                  "hr_zone_5_pct": 0.9005})


class EffortWordingTests(ZonesCase):
    """015: the watch's word for feel 50 is "Normal", and rpe prints as one decimal."""

    def test_feel_50_is_normal_and_rpe_has_one_decimal(self):
        self.add_run(1, self.evening())
        self.conn.execute("update runs set rpe_raw = 50, feel_raw = 50 where activity_id = 1")
        self.conn.commit()
        row = self.rows("select rpe::text as rpe, feel_label from runs_overview where activity_id = 1")[0]
        self.assertEqual((row["rpe"], row["feel_label"]), ("5.0", "normal"))


class DerivationDriftTests(ZonesCase):
    """§5.3 — the two copies of the HR_max derivation must not drift apart."""

    def add_history(self, max_hrs):
        for index, max_hr in enumerate(max_hrs):
            self.add_run(1000 + index, self.evening() + timedelta(days=index), max_hr_bpm=max_hr)

    def add_steady_minutes(self, activity_id, *, minutes=7, start_s=300, speed=3.0,
                           hr=150.0, step_s=5):
        """``minutes`` of continuous steady running, with distance and altitude.

        ``add_samples`` writes speed only, enough for the zone arithmetic but not for a
        fitness estimate: 009 needs a distance and an altitude on **every** sample (a
        grade is a slope of one over the other), and `fitness_min_windows` is **5**, so a
        single window publishes nothing. Seven minutes from the 300 s warm-up is seven
        valid 60-second windows; the full gate table is in
        tests/test_fitness_migration_live.py's ``add_steady_minutes``.
        """
        rows = []
        distance, altitude = 0.0, 100.0
        for index in range(minutes * 60 // step_s + 1):
            rows.append((activity_id, start_s + index * step_s, round(hr), speed,
                         distance, altitude, "test"))
            distance += speed * step_s
            altitude += 0.25
        with self.conn.cursor() as cur:
            with cur.copy(
                "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, distance_m, "
                "altitude_m, source_file) from stdin"
            ) as copy:
                for row in rows:
                    copy.write_row(row)
        self.conn.commit()

    def add_resting_hr(self, days):
        """Resting HR from 10 days before the first run to after the last, so
        fitness_estimate's first gate ('no resting heart rate') passes and the HR_max
        gates are the ones that decide."""
        first = self.evening().date() - timedelta(days=10)
        for offset in range(days + 12):
            self.conn.execute(
                "insert into wellness_daily (date, resting_hr_bpm, source_file) "
                "values (%s, 50, 'test')",
                (first + timedelta(days=offset),),
            )
        self.conn.commit()                           # refresh_views reads on its own connection

    def verdict(self):
        """``(analysis_hr_max(), analysis_hr_max_ok())``."""
        return (
            self.scalar("select analysis_hr_max()"),
            self.scalar("select analysis_hr_max_ok()"),
        )

    def test_normal_history_takes_the_second_highest(self):
        self.add_history([150 + index % 40 for index in range(25)] + [191, 189])
        value, ok = self.verdict()
        self.assertEqual(value, 189.0)               # not the 191 spike
        self.assertIs(ok, True)

    def test_the_override_wins(self):
        self.add_history([150 + index % 40 for index in range(25)] + [191, 189])
        self.set_config(fitness_hr_max_bpm=185)
        value, ok = self.verdict()
        self.assertEqual(value, 185.0)
        self.assertIs(ok, True)

    def test_fewer_runs_than_the_minimum_gives_no_value(self):
        self.add_history([191, 189, 187])
        value, ok = self.verdict()
        self.assertIsNone(value)
        self.assertIs(ok, False)

    def test_an_implausibly_low_history_fails_the_gate_but_still_derives(self):
        self.add_history([120] * 25)
        value, ok = self.verdict()
        self.assertEqual(value, 120.0)
        self.assertIs(ok, False)                     # below fitness_hr_max_min_bpm = 150

    def test_an_implausibly_high_history_fails_the_gate_but_still_derives(self):
        self.add_history([240] * 25)
        value, ok = self.verdict()
        self.assertEqual(value, 240.0)
        self.assertIs(ok, False)                     # above fitness_hr_max_max_bpm = 210

    def test_the_verdict_matches_the_matviews_skipped_reasons(self):
        """The same three situations, read from fitness_estimate instead: no row value
        when there is no HR_max, and the published reason when the band is missed."""
        self.add_history([120] * 25)
        self.add_resting_hr(25)
        self.refresh()
        reasons = {row["skipped_reason"] for row in self.rows(
            "select distinct skipped_reason from fitness_estimate")}
        self.assertEqual(reasons, {"implausible max HR"})
        self.assertIs(self.scalar("select analysis_hr_max_ok()"), False)

    def test_the_published_hr_max_is_the_functions_value(self):
        """016 made this true by construction; the assertion is what would catch a later
        migration quietly reintroducing a private copy.

        Only rows with an estimate are compared: ``fitness_estimate.hr_max_bpm`` is the
        max over the run's *valid windows*, so a run with no valid window carries NULL
        there even though ``analysis_hr_max()`` is not NULL -- NULL is "distinct from"
        everything, and comparing it would count the unestimated rows as disagreements.
        One steady window is seeded so the comparison is over something, and the count of
        such rows is asserted, so the test cannot pass on an empty set.
        """
        self.add_history([150 + index % 40 for index in range(25)] + [191, 189])
        self.add_resting_hr(27)
        # run 1000 is one of the history runs; give it seven windows the gates accept.
        self.add_steady_minutes(1000)
        self.refresh()

        estimated = self.scalar(
            "select count(*) from fitness_estimate where vo2max_est is not null"
        )
        self.assertGreater(estimated, 0, "no estimate was published, so this proves nothing")
        self.assertEqual(
            self.scalar(
                "select count(*) from fitness_estimate"
                " where vo2max_est is not null"
                "   and hr_max_bpm is distinct from analysis_hr_max()"
            ),
            0,
        )
        self.assertEqual(
            self.scalar(
                "select distinct hr_max_bpm from fitness_estimate"
                " where vo2max_est is not null"
            ),
            189.0,
        )

    def test_a_plausible_history_passes_the_matviews_hr_gates_too(self):
        """The other side of the same verdict: with a usable HR_max the matview gets
        past every HR gate (these runs have no samples, so the next reason is the
        missing steady window), and the function says ok."""
        self.add_history([150 + index % 40 for index in range(25)] + [191, 189])
        self.add_resting_hr(27)
        self.refresh()
        reasons = {row["skipped_reason"] for row in self.rows(
            "select distinct skipped_reason from fitness_estimate")}
        self.assertEqual(reasons, {"no steady window"})
        self.assertIs(self.scalar("select analysis_hr_max_ok()"), True)


if __name__ == "__main__":
    unittest.main()
