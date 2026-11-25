"""Every Phase 4 view against **real Postgres**, with hand-computed expectations.

Each expected number below is written by hand from the formula and the fixture —
never copied from the view's own output. The windows are shrunk with
``UPDATE analysis_config`` so the arithmetic fits on a page; production uses
28/60/14 (see ``docs/PHASE4_PLAN.md`` §4).

``tests/test_views_oracle.py`` is the other half: ~2 years of generated rows, with
the same rules recomputed independently in Python and compared row by row. This
module is the one that tells you *which* number is wrong.
"""

from __future__ import annotations

import os
import unittest
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from collector import db
from tests.livedb import LiveDatabaseCase, connect_as

LA = ZoneInfo("America/Los_Angeles")
UTC = ZoneInfo("UTC")

VIEWS = (
    "sleep_vs_baseline",
    "sleep_consistency",
    "hrv_vs_baseline",
    "daily_load",
    "training_load",
    "weekly_volume",
    "aerobic_efficiency",
    "readiness_daily",
)


def bedtime_local(wake_date: date, hour: int, minute: int = 0) -> datetime:
    """Local bedtime for a night that ended on ``wake_date``.

    ``hour >= 12`` means the evening before (23:00), ``hour < 12`` the small hours
    of the wake date (01:00) — the two sides of midnight the views have to handle.
    """
    day = wake_date - timedelta(days=1) if hour >= 12 else wake_date
    return datetime.combine(day, time(hour, minute), tzinfo=LA)


def to_utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC)


class ViewsCase(LiveDatabaseCase):
    """Insert helpers, so each test reads as a fixture and an expectation."""

    def add_sleep(self, wake_date, total_s, *, bed=(23, 0), wake=(7, 0), deep=None, rem=None):
        wake_local = datetime.combine(wake_date, time(*wake), tzinfo=LA)
        self.conn.execute(
            "insert into sleep_daily "
            "(date, bedtime, wake_time, total_s, deep_s, rem_s, source_file) "
            "values (%s, %s, %s, %s, %s, %s, 'test')",
            (
                wake_date,
                to_utc(bedtime_local(wake_date, *bed)),
                to_utc(wake_local),
                total_s,
                deep,
                rem,
            ),
        )
        self.conn.commit()

    def add_hrv(self, day, last_night_ms, **extra):
        self.conn.execute(
            "insert into hrv_daily (date, last_night_avg_ms, weekly_avg_ms, "
            "baseline_balanced_low_ms, baseline_balanced_upper_ms, status, source_file) "
            "values (%s, %s, %s, %s, %s, %s, 'test')",
            (
                day,
                last_night_ms,
                extra.get("weekly_avg_ms"),
                extra.get("baseline_balanced_low_ms"),
                extra.get("baseline_balanced_upper_ms"),
                extra.get("status"),
            ),
        )
        self.conn.commit()

    def add_activity(self, activity_id, local_moment, *, load=None, type_key="running",
                     duration_s=1800, distance_m=None, avg_hr_bpm=None, local=True):
        """Insert one ``activities`` row; ``local=False`` leaves start_time_local out."""
        start_utc = to_utc(local_moment)
        self.conn.execute(
            "insert into activities (activity_id, type_key, start_time, start_time_local, "
            "duration_s, distance_m, avg_hr_bpm, activity_training_load, source_file) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, 'test')",
            (
                activity_id,
                type_key,
                start_utc,
                None if not local else local_moment.replace(tzinfo=None),
                duration_s,
                distance_m,
                avg_hr_bpm,
                load,
            ),
        )
        self.conn.commit()

    def add_run(self, activity_id, local_moment, *, indoor=False, moving_s=1800,
                distance_m=6000.0, avg_hr_bpm=140.0, avg_speed_m_per_s=3.0, type_key=None):
        start_utc = to_utc(local_moment)
        self.conn.execute(
            "insert into runs (activity_id, type_key, indoor, start_time, start_time_local, "
            "duration_s, moving_duration_s, distance_m, avg_hr_bpm, max_hr_bpm, "
            "avg_speed_m_per_s, source_file) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'test')",
            (
                activity_id,
                type_key or ("treadmill_running" if indoor else "running"),
                indoor,
                start_utc,
                local_moment.replace(tzinfo=None),
                moving_s,
                moving_s,
                distance_m,
                avg_hr_bpm,
                avg_hr_bpm,
                avg_speed_m_per_s,
            ),
        )
        self.conn.commit()

    def add_samples(self, activity_id, *, duration_s, first, second):
        """5-second samples: ``first``/``second`` are ``(speed, hr)`` for each half."""
        rows = []
        half = duration_s / 2
        for t_s in range(0, duration_s + 1, 5):
            speed, hr = first if t_s <= half else second
            rows.append((activity_id, t_s, hr, speed, "test"))
        with self.conn.cursor() as cur:
            with cur.copy(
                "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, source_file) "
                "from stdin"
            ) as copy:
                for row in rows:
                    copy.write_row(row)
        self.conn.commit()

    def refresh(self) -> None:
        """The materialized views only change on refresh."""
        db.refresh_views(self.scratch_settings, force=True)


class SleepBaselineTests(ViewsCase):
    """docs/PHASE4_PLAN.md §4.1 — the worked example, six nights."""

    def setUp(self) -> None:
        super().setUp()
        # The plan's worked examples: a 5-night baseline and a 5-night spread
        # window, with 3 as the "never guess" minimum (production: 28/14/14).
        self.set_config(sleep_baseline_nights=5, sleep_consistency_nights=5,
                        min_baseline_nights=3)
        self.add_sleep(date(2026, 1, 1), 25200, bed=(23, 0), wake=(7, 0), deep=3600, rem=5400)
        self.add_sleep(date(2026, 1, 2), 28800, bed=(23, 30), wake=(7, 30), deep=4200, rem=6000)
        self.add_sleep(date(2026, 1, 3), 21600, bed=(0, 15), wake=(6, 45), deep=3000, rem=4800)
        self.add_sleep(date(2026, 1, 4), 27000, bed=(22, 45), wake=(8, 0), deep=3900, rem=5700)
        self.add_sleep(date(2026, 1, 5), 30600, bed=(23, 15), wake=(7, 15), deep=4500, rem=6300)
        self.add_sleep(date(2026, 1, 6), 23400, bed=(1, 0), wake=(6, 30), deep=3300, rem=5100)

    def test_sleep_vs_baseline_worked_example(self):
        row = self.rows("select * from sleep_vs_baseline where date = %s", (date(2026, 1, 6),))[0]

        self.assertEqual(row["total_s"], 23400)
        self.assertEqual(row["deep_rem_s"], 8400)              # 3300 + 5100
        self.assertEqual(row["nights_in_baseline"], 5)
        # median(25200, 28800, 21600, 27000, 30600) = 27000
        self.assertEqual(row["baseline_total_s"], 27000)
        self.assertAlmostEqual(row["total_ratio"], 23400 / 27000, places=6)      # 0.866667
        # median(9000, 10200, 7800, 9600, 10800) = 9600
        self.assertEqual(row["baseline_deep_rem_s"], 9600)
        self.assertAlmostEqual(row["deep_rem_ratio"], 8400 / 9600, places=6)     # 0.875
        self.assertEqual(row["bed_offset_min"], 780)                             # 01:00 -> 780
        self.assertEqual(row["baseline_bed_offset_min"], 675)                    # median of 660,690,735,645,675
        self.assertEqual(row["bed_offset_delta_min"], 105)                       # went to bed 105 min later

    def test_bedtimes_either_side_of_midnight_are_60_minutes_apart(self):
        offsets = {
            row["date"]: row["bed_offset_min"]
            for row in self.rows("select date, bed_offset_min from sleep_vs_baseline")
        }
        self.assertEqual(offsets[date(2026, 1, 2)], 690)   # 23:30
        self.assertEqual(offsets[date(2026, 1, 3)], 735)   # 00:15 -> 45 min later, not 22h45 earlier

    def test_a_thin_baseline_is_null_not_guessed(self):
        row = self.rows("select * from sleep_vs_baseline where date = %s", (date(2026, 1, 3),))[0]
        self.assertEqual(row["nights_in_baseline"], 2)          # two recorded nights, min is 3
        for column in ("baseline_total_s", "total_ratio", "baseline_deep_rem_s",
                       "deep_rem_ratio", "baseline_bed_offset_min", "bed_offset_delta_min"):
            self.assertIsNone(row[column], column)

        first = self.rows("select * from sleep_vs_baseline where date = %s", (date(2026, 1, 1),))[0]
        self.assertEqual(first["nights_in_baseline"], 0)
        self.assertIsNone(first["baseline_total_s"])

    def test_a_night_without_stages_does_not_count_toward_the_deep_rem_baseline(self):
        # Five nights with stages, then a sixth with a total but no breakdown: the
        # deep+REM median still comes from the nights that have the values.
        self.add_sleep(date(2026, 1, 7), 27000, bed=(23, 0), wake=(7, 0), deep=None, rem=None)
        row = self.rows("select * from sleep_vs_baseline where date = %s", (date(2026, 1, 7),))[0]
        self.assertEqual(row["deep_rem_s"], None)                # 3300+5100 is the previous night
        self.assertIsNone(row["deep_rem_ratio"])
        self.assertEqual(row["nights_in_baseline"], 5)           # the window did include six rows
        self.assertIsNotNone(row["baseline_total_s"])            # totals are unaffected

    def test_sleep_consistency_worked_example(self):
        row = self.rows("select * from sleep_consistency where date = %s", (date(2026, 1, 6),))[0]
        # bed offsets 2026-01-02..06 = 690, 735, 645, 675, 780
        self.assertEqual(row["nights"], 5)
        self.assertEqual(row["bed_mean_offset_min"], 705)                     # 3525/5
        self.assertAlmostEqual(row["bed_sd_min"], 53.033009, places=5)         # stddev_samp
        # wake offsets 2026-01-02..06 = 1170, 1125, 1200, 1155, 1110
        self.assertEqual(row["wake_mean_offset_min"], 1152)                   # 5760/5
        self.assertAlmostEqual(row["wake_sd_min"], 35.812009, places=5)

    def test_sleep_consistency_needs_the_minimum_nights(self):
        row = self.rows("select * from sleep_consistency where date = %s", (date(2026, 1, 1),))[0]
        self.assertEqual(row["nights"], 1)
        self.assertIsNone(row["bed_sd_min"])
        self.assertIsNone(row["wake_mean_offset_min"])


class HrvBaselineTests(ViewsCase):
    """docs/PHASE4_PLAN.md §4.3 — the worked example, six nights."""

    def setUp(self) -> None:
        super().setUp()
        self.set_config(hrv_baseline_nights=5, hrv_week_nights=3, min_baseline_nights=3)
        for day, value in enumerate([62, 58, 71, 65, 60], start=1):
            self.add_hrv(date(2026, 1, day), value)
        self.add_hrv(
            date(2026, 1, 6), 48,
            weekly_avg_ms=57, baseline_balanced_low_ms=32,
            baseline_balanced_upper_ms=42, status="LOW",
        )

    def test_hrv_vs_baseline_worked_example(self):
        row = self.rows("select * from hrv_vs_baseline where date = %s", (date(2026, 1, 6),))[0]

        self.assertEqual(row["last_night_avg_ms"], 48)
        self.assertAlmostEqual(row["week_mean_ms"], (65 + 60 + 48) / 3, places=6)  # 57.6667
        self.assertEqual(row["week_nights"], 3)
        self.assertEqual(row["nights_in_baseline"], 5)
        self.assertAlmostEqual(row["base_mean_ms"], 63.2, places=6)                # 316/5
        self.assertAlmostEqual(row["base_sd_ms"], 5.069517, places=5)
        # 63.2 - 2*5.0695 = 53.061: 48 is below it, so red
        self.assertEqual(row["band"], "red")

    def test_the_band_is_yellow_between_the_two_thresholds(self):
        # 01-07's own baseline is 01-02..01-06 = 58, 71, 65, 60, 48 ->
        # mean 60.4, sd 8.5615, so yellow is [43.277, 51.8385).
        self.add_hrv(date(2026, 1, 7), 50)
        row = self.rows("select * from hrv_vs_baseline where date = %s", (date(2026, 1, 7),))[0]
        self.assertEqual(row["band"], "yellow")
        self.assertAlmostEqual(row["base_mean_ms"], 60.4, places=6)
        self.assertAlmostEqual(row["base_sd_ms"], 8.561538, places=5)

    def test_a_green_night_is_a_green_night(self):
        self.add_hrv(date(2026, 1, 7), 70)   # above mean - 1 sd = 51.84
        row = self.rows("select * from hrv_vs_baseline where date = %s", (date(2026, 1, 7),))[0]
        self.assertEqual(row["band"], "green")

    def test_a_thin_baseline_leaves_the_base_columns_and_the_band_null(self):
        row = self.rows("select * from hrv_vs_baseline where date = %s", (date(2026, 1, 3),))[0]
        self.assertEqual(row["nights_in_baseline"], 2)
        self.assertIsNone(row["base_mean_ms"])
        self.assertIsNone(row["base_sd_ms"])
        self.assertIsNone(row["band"])
        self.assertAlmostEqual(row["week_mean_ms"], (62 + 58 + 71) / 3, places=6)  # 63.6667

    def test_garmins_own_numbers_come_through_untouched(self):
        row = self.rows("select * from hrv_vs_baseline where date = %s", (date(2026, 1, 6),))[0]
        self.assertEqual(row["garmin_weekly_avg_ms"], 57)
        self.assertEqual(row["garmin_baseline_low_ms"], 32)
        self.assertEqual(row["garmin_baseline_high_ms"], 42)
        self.assertEqual(row["garmin_status"], "LOW")


class LoadTests(ViewsCase):
    """docs/PHASE4_PLAN.md §4.4 and §4.5."""

    def test_daily_load_is_zero_filled(self):
        self.add_activity(1, datetime(2026, 3, 2, 18, 0, tzinfo=LA), load=55.98)
        self.add_activity(2, datetime(2026, 3, 3, 7, 0, tzinfo=LA), load=None)
        self.add_activity(3, datetime(2026, 3, 4, 12, 0, tzinfo=LA), load=30.0)

        rows = {
            row["date"]: row
            for row in self.rows(
                "select * from daily_load where date between %s and %s order by date",
                (date(2026, 3, 2), date(2026, 3, 4)),
            )
        }

        self.assertEqual(sorted(rows), [date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 4)])
        self.assertEqual(rows[date(2026, 3, 2)]["activity_count"], 1)
        self.assertAlmostEqual(rows[date(2026, 3, 2)]["load_total"], 55.98, places=6)
        self.assertEqual(rows[date(2026, 3, 2)]["load_missing_count"], 0)
        # An activity with no load: the sum stays 0 but the gap is visible.
        self.assertEqual(rows[date(2026, 3, 3)]["activity_count"], 1)
        self.assertEqual(rows[date(2026, 3, 3)]["load_total"], 0)
        self.assertEqual(rows[date(2026, 3, 3)]["load_missing_count"], 1)
        self.assertAlmostEqual(rows[date(2026, 3, 4)]["load_total"], 30.0, places=6)

    def test_a_rest_day_between_two_workouts_is_a_row_of_zeros(self):
        self.add_activity(1, datetime(2026, 3, 2, 18, 0, tzinfo=LA), load=40.0)
        self.add_activity(2, datetime(2026, 3, 4, 18, 0, tzinfo=LA), load=60.0)
        rest = self.rows("select * from daily_load where date = %s", (date(2026, 3, 3),))[0]
        self.assertEqual((rest["activity_count"], rest["load_total"], rest["load_missing_count"]), (0, 0, 0))

    def test_training_load_worked_example(self):
        # 28 days: 100 on 02-01..02-21, 150 on 02-22..02-28.
        for offset in range(28):
            day = date(2026, 2, 1) + timedelta(days=offset)
            self.add_activity(offset + 1, datetime.combine(day, time(18, 0), tzinfo=LA),
                              load=100.0 if offset < 21 else 150.0)

        last = self.rows("select * from training_load where date = %s", (date(2026, 2, 28),))[0]
        self.assertEqual(last["days_in_window"], 28)
        self.assertAlmostEqual(last["acute_load"], 150.0, places=6)          # 7 x 150 / 7
        self.assertAlmostEqual(last["chronic_load"], 112.5, places=6)        # (21*100 + 7*150)/28
        self.assertAlmostEqual(last["acwr"], 150.0 / 112.5, places=6)        # 1.333333

        early = self.rows("select * from training_load where date = %s", (date(2026, 2, 27),))[0]
        self.assertEqual(early["days_in_window"], 27)
        self.assertIsNone(early["acwr"])                                     # fewer than 28 days

    def test_acwr_is_null_when_nothing_was_ever_trained(self):
        for offset in range(28):
            day = date(2026, 2, 1) + timedelta(days=offset)
            self.add_activity(offset + 1, datetime.combine(day, time(18, 0), tzinfo=LA), load=None)
        last = self.rows("select * from training_load where date = %s", (date(2026, 2, 28),))[0]
        self.assertEqual(last["days_in_window"], 28)
        self.assertIsNone(last["acwr"])      # chronic_load is 0: no division


class VolumeTests(ViewsCase):
    """docs/PHASE4_PLAN.md §4.6 and §4.7."""

    def test_weekly_volume_worked_example(self):
        self.add_run(1, datetime(2026, 11, 15, 9, 0, tzinfo=LA), distance_m=6000, moving_s=2000)
        self.add_run(2, datetime(2026, 11, 16, 9, 0, tzinfo=LA), distance_m=10000, moving_s=3000)
        self.add_run(3, datetime(2026, 11, 18, 18, 0, tzinfo=LA), indoor=True,
                     distance_m=5000, moving_s=1800)
        self.add_run(4, datetime(2026, 11, 22, 9, 0, tzinfo=LA), distance_m=8000, moving_s=2700)

        rows = {row["week_start"]: row for row in self.rows("select * from weekly_volume")}

        week47 = rows[date(2026, 11, 16)]
        self.assertEqual(week47["runs"], 3)
        self.assertEqual((week47["iso_year"], week47["iso_week"]), (2026, 47))
        self.assertAlmostEqual(week47["distance_km"], 23.0, places=6)        # 10 + 5 + 8
        self.assertEqual(week47["moving_time_s"], 7500)                      # 3000 + 1800 + 2700
        self.assertAlmostEqual(week47["outdoor_km"], 18.0, places=6)         # 10 + 8
        self.assertAlmostEqual(week47["treadmill_km"], 5.0, places=6)

        week46 = rows[date(2026, 11, 9)]
        self.assertEqual(week46["runs"], 1)
        self.assertEqual(week46["iso_week"], 46)
        self.assertAlmostEqual(week46["distance_km"], 6.0, places=6)
        self.assertAlmostEqual(week46["treadmill_km"], 0.0, places=6)

    def test_a_week_without_a_run_has_no_row(self):
        self.add_run(1, datetime(2026, 11, 18, 18, 0, tzinfo=LA))
        starts = [row["week_start"] for row in self.rows("select week_start from weekly_volume")]
        self.assertEqual(starts, [date(2026, 11, 16)])

    def test_aerobic_efficiency_worked_example(self):
        self.add_run(1, datetime(2026, 4, 1, 9, 0, tzinfo=LA), avg_speed_m_per_s=3.0, avg_hr_bpm=140)
        self.add_run(2, datetime(2026, 4, 5, 9, 0, tzinfo=LA), avg_speed_m_per_s=3.1, avg_hr_bpm=145)
        self.add_run(3, datetime(2026, 4, 9, 9, 0, tzinfo=LA), avg_speed_m_per_s=2.9, avg_hr_bpm=138)
        self.add_run(4, datetime(2026, 4, 10, 9, 0, tzinfo=LA), avg_speed_m_per_s=3.4, avg_hr_bpm=160)
        self.add_run(5, datetime(2026, 4, 11, 9, 0, tzinfo=LA), indoor=True,
                     avg_speed_m_per_s=2.6, avg_hr_bpm=130)
        self.add_run(6, datetime(2026, 4, 12, 9, 0, tzinfo=LA), moving_s=900,
                     avg_speed_m_per_s=3.0, avg_hr_bpm=140)

        rows = {row["activity_id"]: row for row in self.rows("select * from aerobic_efficiency")}

        self.assertEqual(sorted(rows), [1, 2, 3])       # 4 too hard, 5 a treadmill, 6 too short
        self.assertAlmostEqual(rows[1]["m_per_min_per_bpm"], 180 / 140, places=6)   # 1.285714
        self.assertAlmostEqual(rows[2]["m_per_min_per_bpm"], 186 / 145, places=6)   # 1.282759
        self.assertAlmostEqual(rows[3]["m_per_min_per_bpm"], 174 / 138, places=6)   # 1.260870
        self.assertEqual(rows[1]["runs_in_window"], 1)
        self.assertEqual(rows[2]["runs_in_window"], 2)
        self.assertEqual(rows[3]["runs_in_window"], 3)
        self.assertIsNone(rows[1]["rolling_median_m_per_min_per_bpm"])              # below ae_min_runs
        self.assertIsNone(rows[2]["rolling_median_m_per_min_per_bpm"])
        # median(1.260870, 1.282759, 1.285714)
        self.assertAlmostEqual(
            rows[3]["rolling_median_m_per_min_per_bpm"], 186 / 145, places=6
        )

    def test_the_rolling_median_window_is_a_month(self):
        # A run 40 days earlier is outside the 28-day window and must not count.
        self.add_run(1, datetime(2026, 2, 20, 9, 0, tzinfo=LA), avg_speed_m_per_s=3.0, avg_hr_bpm=140)
        self.add_run(2, datetime(2026, 4, 1, 9, 0, tzinfo=LA), avg_speed_m_per_s=3.0, avg_hr_bpm=140)
        self.add_run(3, datetime(2026, 4, 2, 9, 0, tzinfo=LA), avg_speed_m_per_s=3.0, avg_hr_bpm=140)
        self.add_run(4, datetime(2026, 4, 3, 9, 0, tzinfo=LA), avg_speed_m_per_s=3.0, avg_hr_bpm=140)
        rows = {row["activity_id"]: row for row in self.rows("select * from aerobic_efficiency")}
        self.assertEqual(rows[4]["runs_in_window"], 3)   # 2, 3, 4 — not 1


class DriftTests(ViewsCase):
    """docs/PHASE4_PLAN.md §4.8: the materialized view."""

    def test_run_hr_drift_worked_example(self):
        self.add_run(1, datetime(2026, 5, 4, 9, 0, tzinfo=LA), moving_s=1200)
        # 241 samples (t = 0..1200 step 5): first half 3.0 m/s @140, second 2.9 @148
        self.add_samples(1, duration_s=1200, first=(3.0, 140), second=(2.9, 148))
        self.refresh()

        row = self.rows("select * from run_hr_drift where activity_id = 1")[0]
        self.assertEqual(row["first_samples"], 121)        # t <= 600
        self.assertEqual(row["second_samples"], 120)
        self.assertAlmostEqual(row["first_ratio"], 3.0 / 140, places=9)
        self.assertAlmostEqual(row["second_ratio"], 2.9 / 148, places=9)
        self.assertAlmostEqual(row["drift_pct"], (3.0 / 140 - 2.9 / 148) / (3.0 / 140) * 100,
                               places=4)               # 8.5586

    def test_samples_without_a_heart_rate_or_a_speed_are_ignored(self):
        self.add_run(1, datetime(2026, 5, 4, 9, 0, tzinfo=LA), moving_s=1200)
        self.add_samples(1, duration_s=1200, first=(3.0, 140), second=(2.9, 148))
        self.conn.execute(
            "update run_samples set hr_bpm = null where activity_id = 1 and t_s % 200 = 0"
        )
        self.conn.execute(
            "update run_samples set speed_m_per_s = 0 where activity_id = 1 and t_s % 200 = 5"
        )
        self.conn.commit()
        self.refresh()

        row = self.rows("select * from run_hr_drift where activity_id = 1")[0]
        # t = 0..1200: t % 200 = 0 is 7 samples (0, 200, …, 1200) with a null
        # heart rate; t % 200 = 5 is 6 samples (5, 205, …, 1005) standing still.
        self.assertEqual(row["first_samples"] + row["second_samples"], 241 - 13)

    def test_treadmill_and_short_runs_are_not_drift_tested(self):
        self.add_run(1, datetime(2026, 5, 4, 9, 0, tzinfo=LA), moving_s=1200)
        self.add_samples(1, duration_s=1200, first=(3.0, 140), second=(2.9, 148))
        self.add_run(2, datetime(2026, 5, 5, 9, 0, tzinfo=LA), indoor=True, moving_s=1200)
        self.add_samples(2, duration_s=1200, first=(2.6, 130), second=(2.6, 130))
        self.add_run(3, datetime(2026, 5, 6, 9, 0, tzinfo=LA), moving_s=600)
        self.add_samples(3, duration_s=600, first=(3.0, 140), second=(3.0, 140))
        self.refresh()

        ids = [row["activity_id"] for row in self.rows("select activity_id from run_hr_drift")]
        self.assertEqual(ids, [1])

    def test_a_flat_run_has_no_drift(self):
        self.add_run(1, datetime(2026, 5, 4, 9, 0, tzinfo=LA), moving_s=1200)
        self.add_samples(1, duration_s=1200, first=(3.0, 140), second=(3.0, 140))
        self.refresh()
        row = self.rows("select * from run_hr_drift where activity_id = 1")[0]
        self.assertAlmostEqual(row["drift_pct"], 0.0, places=9)

    def test_run_hr_drift_refresh_is_concurrent(self):
        # CONCURRENTLY needs a populated view and a unique index; both exist.
        durations = db.refresh_views(self.scratch_settings, ("run_samples",), force=True)
        self.assertIn("run_hr_drift", durations)
        self.assertGreaterEqual(durations["run_hr_drift"], 0.0)

        self.add_run(9, datetime(2026, 5, 7, 9, 0, tzinfo=LA), moving_s=1200)
        self.add_samples(9, duration_s=1200, first=(3.0, 140), second=(2.5, 150))
        self.assertEqual(
            self.scalar("select count(*) from run_hr_drift where activity_id = 9"), 0
        )
        db.refresh_views(self.scratch_settings, ("runs", "run_samples"))
        self.assertEqual(self.scalar("select count(*) from run_hr_drift where activity_id = 9"), 1)

    def test_only_the_run_tables_trigger_a_refresh(self):
        # A sleep-only change must not pay for the materialized view.
        self.assertEqual(db.refresh_views(self.scratch_settings, ("sleep_daily",)), {})
        self.assertEqual(db.refresh_views(self.scratch_settings, ()), {})


class ReadinessTests(ViewsCase):
    """docs/PHASE4_PLAN.md §4.9."""

    def setUp(self) -> None:
        super().setUp()
        self.set_config(
            sleep_baseline_nights=5, hrv_baseline_nights=5, hrv_week_nights=3,
            min_baseline_nights=3,
        )
        for day, total in enumerate([25200, 28800, 21600, 27000, 30600], start=1):
            deep, rem = 3600, 5400
            self.add_sleep(date(2026, 1, day), total, deep=deep, rem=rem)
        self.add_sleep(date(2026, 1, 6), 23400, deep=3300, rem=5100)
        # HRV from the 2nd, so the 1st has no HRV row at all ("no data").
        for day, value in zip(range(2, 7), [58, 71, 65, 60, 48]):
            self.add_hrv(date(2026, 1, day), value)
        # 28 days of load ending 01-05, so acwr(01-05) = 1.3333 and the 6th sees it.
        for offset in range(28):
            day = date(2025, 12, 9) + timedelta(days=offset)
            self.add_activity(100 + offset, datetime.combine(day, time(18, 0), tzinfo=LA),
                              load=100.0 if day <= date(2025, 12, 29) else 150.0)

    def test_the_previous_days_load_ratio_is_the_one_used(self):
        # 21 days at 100, 7 at 150 -> 150 / 112.5 = 1.3333 on 2026-01-05.
        row = self.rows("select * from training_load where date = %s", (date(2026, 1, 5),))[0]
        self.assertAlmostEqual(row["acwr"], 150.0 / 112.5, places=6)

    def test_readiness_daily_worked_example(self):
        row = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 6),))[0]

        self.assertAlmostEqual(row["sleep_ratio"], 23400 / 27000, places=6)   # 0.8667
        self.assertEqual(row["sleep_light"], "yellow")     # >= 0.75, < 0.90
        self.assertEqual(row["hrv_light"], "red")
        self.assertAlmostEqual(row["acwr_previous_day"], 150.0 / 112.5, places=6)
        self.assertEqual(row["load_light"], "yellow")      # > 1.3, <= 1.5
        self.assertEqual(row["light"], "red")              # the worst of the three
        self.assertEqual(
            row["reasons"],
            ["sleep 87% of usual", "HRV well below normal range", "load ratio 1.33"],
        )

    def test_unknown_inputs_never_darken_the_light(self):
        row = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 3),))[0]

        self.assertEqual(row["sleep_light"], "unknown")    # 2 nights < min_baseline_nights
        self.assertEqual(row["hrv_light"], "unknown")
        self.assertEqual(row["load_light"], "unknown")     # 25 days of history, needs 28
        self.assertEqual(row["light"], "unknown")
        self.assertEqual(
            row["reasons"],
            ["sleep no baseline yet", "HRV no baseline yet", "load no baseline yet"],
        )

    def test_says_no_data_when_the_row_is_missing(self):
        row = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 1),))[0]
        self.assertIn("HRV no data", row["reasons"])
        self.assertNotIn("HRV no baseline yet", row["reasons"])

    def test_reasons_are_empty_only_when_all_three_are_green(self):
        self.set_config(readiness_sleep_ok_ratio=0.5, readiness_acwr_yellow=9.0,
                        readiness_hrv_yellow_sd=9.0, readiness_hrv_red_sd=9.0)
        row = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 6),))[0]
        self.assertEqual((row["sleep_light"], row["hrv_light"], row["load_light"]),
                         ("green", "green", "green"))
        self.assertEqual(row["light"], "green")
        self.assertEqual(row["reasons"], [])

    def test_a_green_light_can_still_carry_a_reason(self):
        # Starve only the sleep baseline (a 2-night window under a 3-night minimum):
        # sleep is unknown, HRV and load are green, so the light is green and the
        # reason still names the gap.
        self.set_config(sleep_baseline_nights=2, readiness_acwr_yellow=9.0,
                        readiness_hrv_yellow_sd=9.0, readiness_hrv_red_sd=9.0)
        row = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 6),))[0]
        self.assertEqual((row["sleep_light"], row["hrv_light"], row["load_light"]),
                         ("unknown", "green", "green"))
        self.assertEqual(row["light"], "green")
        self.assertEqual(row["reasons"], ["sleep no baseline yet"])

    def test_thresholds_come_from_the_config_table(self):
        before = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 6),))[0]
        self.assertEqual(before["load_light"], "yellow")
        # Move the yellow threshold above the actual ratio: the same row goes green.
        self.set_config(readiness_acwr_yellow=1.34)
        after = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 6),))[0]
        self.assertEqual(after["load_light"], "green")
        self.assertNotIn("load ratio 1.33", after["reasons"])

    def test_a_tiny_chronic_base_is_not_rated(self):
        # A comeback after a layoff: the ratio is real, but the base is too small to
        # mean anything, so load goes unknown (never darkens the light) with its own reason.
        self.set_config(readiness_acwr_min_chronic=200)       # chronic here is 112.5
        row = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 6),))[0]
        self.assertAlmostEqual(row["chronic_load_previous_day"], 112.5, places=6)
        self.assertAlmostEqual(row["acwr_previous_day"], 150.0 / 112.5, places=6)
        self.assertEqual(row["load_light"], "unknown")
        self.assertIn("load too little recent training to compare", row["reasons"])
        self.assertNotIn("load ratio 1.33", row["reasons"])

    def test_the_min_chronic_guard_is_strictly_below(self):
        self.set_config(readiness_acwr_min_chronic=112.5)     # equal: still rated
        row = self.rows("select * from readiness_daily where date = %s", (date(2026, 1, 6),))[0]
        self.assertEqual(row["load_light"], "yellow")
        self.assertIn("load ratio 1.33", row["reasons"])


class ComebackAfterLayoffTests(ViewsCase):
    """The case that caught this on .227 (2026-11-24): a few runs in October, two
    weeks off, then one easy 5 km run gave ACWR 1.56 then 2.64 and a red morning."""

    def setUp(self) -> None:
        super().setUp()
        # Two runs ~4 weeks earlier, nothing after, then one comeback run.
        for activity_id, day, load in ((1, date(2026, 1, 2), 90.0),
                                       (2, date(2026, 1, 4), 75.0),
                                       (3, date(2026, 2, 2), 108.5)):
            self.add_activity(activity_id, datetime.combine(day, time(7, 0), tzinfo=LA), load=load)
        self.add_sleep(date(2026, 2, 3), 27000)

    def row(self):
        return self.rows("select * from readiness_daily where date = %s", (date(2026, 2, 3),))[0]

    def test_the_ratio_itself_is_still_red_territory(self):
        tl = self.rows("select * from training_load where date = %s", (date(2026, 2, 2),))[0]
        self.assertGreater(tl["acwr"], 1.5)          # 15.5 / 3.875: only the comeback run is in the 28-day window
        self.assertLess(tl["chronic_load"], 15)

    def test_readiness_does_not_go_red_on_the_comeback_run(self):
        row = self.row()
        self.assertEqual(row["load_light"], "unknown")
        self.assertNotEqual(row["light"], "red")
        self.assertIn("load too little recent training to compare", row["reasons"])

    def test_without_the_guard_it_would_have_been_red(self):
        self.set_config(readiness_acwr_min_chronic=0)
        self.assertEqual(self.row()["load_light"], "red")


class ConfigAndFunctionTests(ViewsCase):
    def test_analysis_noon_minutes_and_delta(self):
        self.assertEqual(
            self.scalar("select analysis_noon_minutes(%s)", (datetime(2026, 1, 6, 23, 30, tzinfo=LA),)),
            690,
        )
        self.assertEqual(
            self.scalar("select analysis_noon_minutes(%s)", (datetime(2026, 1, 7, 0, 30, tzinfo=LA),)),
            750,
        )
        self.assertEqual(self.scalar("select analysis_noon_delta(750, 690)"), 60)
        self.assertEqual(self.scalar("select analysis_noon_delta(690, 750)"), -60)
        self.assertEqual(self.scalar("select analysis_noon_delta(780, 675)"), 105)
        self.assertEqual(self.scalar("select analysis_noon_delta(675, 780)"), -105)
        # 23:59 and 00:01 are two minutes apart, not 23h58.
        self.assertEqual(self.scalar("select analysis_noon_delta(719, 721)"), -2)
        # Seconds are dropped, not rounded: 23:30:59 is still 690.
        self.assertEqual(
            self.scalar("select analysis_noon_minutes(%s)",
                        (datetime(2026, 1, 6, 23, 30, 59, tzinfo=LA),)),
            690,
        )
        self.assertIsNone(self.scalar("select analysis_noon_minutes(null)"))

    def test_the_local_time_zone_comes_from_config(self):
        self.add_sleep(date(2026, 1, 6), 28800, bed=(23, 30), wake=(7, 30), deep=3600, rem=5400)
        los_angeles = self.rows("select * from sleep_vs_baseline")[0]["bed_offset_min"]
        self.assertEqual(los_angeles, 690)                 # 23:30 local

        self.conn.execute("update analysis_config_text set value = 'UTC' where key = 'time_zone'")
        self.conn.commit()
        utc = self.rows("select * from sleep_vs_baseline")[0]["bed_offset_min"]
        self.assertEqual(utc, 1170)                        # 23:30 PST = 07:30 UTC -> 1170

    def test_an_activity_without_a_local_time_falls_back_to_the_configured_zone(self):
        # 23:30 local on 01-15 is 07:30 UTC on 01-16: the local date decides.
        self.add_activity(1, datetime(2026, 1, 15, 23, 30, tzinfo=LA), load=10.0, local=False)
        day = self.scalar("select min(date) from daily_load")
        self.assertEqual(day, date(2026, 1, 15))

        self.conn.execute("update analysis_config_text set value = 'UTC' where key = 'time_zone'")
        self.conn.commit()
        day = self.scalar("select min(date) from daily_load")
        self.assertEqual(day, date(2026, 1, 16))

    def test_the_shipped_thresholds_are_self_consistent(self):
        # min_baseline_nights must not exceed the window it gates, or that view is
        # permanently NULL (docs/PHASE4_PLAN.md §2, the guard rail).
        config = {
            row["key"]: float(row["value"])
            for row in self.rows("select key, value from analysis_config")
        }
        minimum = config["min_baseline_nights"]
        for window in ("sleep_baseline_nights", "hrv_baseline_nights", "sleep_consistency_nights"):
            self.assertLessEqual(minimum, config[window], window)


class PermissionsTests(ViewsCase):
    def test_grafana_ro_can_select_every_view(self):
        password = os.environ.get("GRAFANA_RO_PASSWORD", "").strip()
        if not password:
            self.skipTest("GRAFANA_RO_PASSWORD is not set, so grafana_ro cannot log in")

        conn = connect_as(self.settings, self.name, "grafana_ro", password)
        try:
            for relation in (*VIEWS, "run_hr_drift", "analysis_config", "analysis_config_text"):
                with conn.cursor() as cur:
                    cur.execute(f"select count(*) from {relation}")
                    cur.fetchone()
                conn.rollback()
        finally:
            conn.close()

    def test_grafana_ro_cannot_write(self):
        password = os.environ.get("GRAFANA_RO_PASSWORD", "").strip()
        if not password:
            self.skipTest("GRAFANA_RO_PASSWORD is not set, so grafana_ro cannot log in")

        conn = connect_as(self.settings, self.name, "grafana_ro", password)
        try:
            with self.assertRaises(Exception):
                conn.execute("insert into sleep_daily (date, source_file) values ('2026-01-01', 'x')")
        finally:
            conn.rollback()
            conn.close()


class EmptyDatabaseTests(ViewsCase):
    def test_every_view_survives_an_empty_database(self):
        self.refresh()   # the materialized view keeps its rows across a truncate
        for relation in (*VIEWS, "run_hr_drift"):
            self.assertEqual(self.rows(f"select * from {relation}"), [], relation)


if __name__ == "__main__":
    unittest.main()
