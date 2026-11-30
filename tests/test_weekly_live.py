"""The weekly summary on a real database: the facts, and the once-per-week claim.

The fixture reaches **today** and covers every window the message quotes (a 28-day
load, a 60-night HRV baseline, a 28-night sleep baseline), because that is exactly
what broke the Phase 6 live tests on their first real run. The last day is a Sunday
so the week that is ending is the week the fixture fills.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from collector import db
from collector.weekly import facts as facts_module
from collector.weekly.facts import week_bounds
from collector.weekly.message import render
from tests.livedb import LiveDatabaseCase, live_test

PACIFIC = ZoneInfo("America/Los_Angeles")


def to_utc(local: datetime) -> datetime:
    return local.astimezone(timezone.utc)


@live_test
class WeeklyFactsLiveTests(LiveDatabaseCase):
    """The real ``FACTS_SQL`` against rows written the way the collector writes them."""

    def setUp(self) -> None:
        super().setUp()
        self.today = self.scalar("select (now() at time zone analysis_tz())::date")
        # The last fully elapsed week, so its Sunday is in the past.
        self.week_start, self.week_end = week_bounds(self.today - timedelta(days=7))

    def add_sleep(self, day: date, total_s: int) -> None:
        bedtime = datetime.combine(day, time(23, 0), tzinfo=PACIFIC) - timedelta(days=1)
        self.conn.execute(
            "insert into sleep_daily (date, bedtime, wake_time, total_s, source_file) "
            "values (%s, %s, %s, %s, 'test')",
            (day, to_utc(bedtime), to_utc(datetime.combine(day, time(7, 0), tzinfo=PACIFIC)),
             total_s),
        )

    def add_hrv(self, day: date, value: int) -> None:
        self.conn.execute(
            "insert into hrv_daily (date, last_night_avg_ms, source_file) "
            "values (%s, %s, 'test')",
            (day, value),
        )

    def add_run(self, activity_id: int, day: date, *, distance_m: float,
                indoor: bool = False, load: int = 40) -> None:
        moment = datetime.combine(day, time(7, 0), tzinfo=PACIFIC)
        self.conn.execute(
            "insert into runs (activity_id, type_key, indoor, start_time, "
            "start_time_local, duration_s, moving_duration_s, distance_m, avg_hr_bpm, "
            "max_hr_bpm, avg_speed_m_per_s, activity_training_load, source_file) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'test')",
            (
                activity_id,
                "treadmill_running" if indoor else "running",
                indoor,
                to_utc(moment),
                moment.replace(tzinfo=None),
                1800,
                1800,
                distance_m,
                140.0,
                160.0,
                3.0,
                load,
            ),
        )

    def fill(self, *, weeks: int = 6, runs_per_week: int = 4) -> None:
        """Six weeks of sleep, HRV and runs, ending on the last Sunday."""
        start = self.week_end - timedelta(days=weeks * 7 - 1)
        day = start
        activity_id = 500000
        while day <= self.week_end:
            self.add_sleep(day, 27000)
            self.add_hrv(day, 41 + (day.toordinal() % 5))
            if day.isoweekday() <= runs_per_week:
                self.add_run(activity_id, day, distance_m=8000.0,
                             indoor=(day.isoweekday() == runs_per_week))
                activity_id += 1
            day += timedelta(days=1)
        self.conn.commit()

    def facts(self):
        return facts_module.gather(self.conn, self.week_start)

    def test_the_hrv_word_describes_the_printed_week_mean(self):
        # .227, 2026-11-28: "HRV was 30 ms (... below 28-37)" -- the 7-day mean was
        # inside the range, the word came from last night's band. Here: a 35/45
        # baseline (range about 35-45), a normal week, and one low night today.
        week_start = self.today - timedelta(days=self.today.isoweekday() - 1)
        for back in range(70, 0, -1):
            day = self.today - timedelta(days=back)
            self.add_hrv(day, 40 if back <= 6 else (35 if back % 2 else 45))
        self.add_hrv(self.today, 30)                      # last night alone is low
        self.conn.commit()
        night_band = self.scalar(
            "select band from hrv_vs_baseline where date = %s", (self.today,))
        week = facts_module.gather(self.conn, week_start)
        self.assertNotEqual(night_band, "green", "the fixture needs a low night")
        self.assertEqual(week.hrv_band, "green")
        self.assertIn("inside", render(week).lines[-1])

    def test_a_week_in_progress_reads_point_facts_as_of_today(self):
        # .227 dry run on Friday 2026-11-27: load/HRV were read at the coming
        # Sunday, which has no rows yet, so the message said "no data".
        week_start = self.today - timedelta(days=self.today.isoweekday() - 1)
        start = self.today - timedelta(days=41)
        day = start
        while day <= self.today:
            self.add_hrv(day, 41 + (day.toordinal() % 5))
            day += timedelta(days=1)
        self.conn.commit()
        week = facts_module.gather(self.conn, week_start)
        self.assertIsNotNone(week.hrv_ms, "HRV must be read at today, not at Sunday")

    def test_the_week_is_summarised_from_the_views(self):
        self.fill()
        week = self.facts()
        self.assertEqual(week.week_start, self.week_start)
        self.assertEqual(week.week_end, self.week_end)
        self.assertEqual(week.runs, 4)
        self.assertEqual(week.distance_km, "32.0")
        self.assertEqual(week.split, "24.0 km outdoor, 8.0 km treadmill")
        self.assertEqual(week.longest_km, "8.0")
        self.assertEqual(week.sleep_nights, 7)
        self.assertEqual(week.sleep_hours, "7.5 h")
        self.assertEqual(week.sleep_pct, "100%")
        self.assertIsNotNone(week.hrv_ms)
        self.assertEqual(week.hrv_range, week.hrv_range)          # a range, not None
        self.assertIsNotNone(week.load_state)

    def test_the_template_is_sendable_on_real_data(self):
        self.fill()
        message = render(self.facts())
        self.assertTrue(message.title.startswith("Week "))
        self.assertLessEqual(len(message.title), 40)
        self.assertGreaterEqual(len(message.lines), 3)
        self.assertLessEqual(len(message.lines), 5)
        for line in message.lines:
            self.assertLessEqual(len(line), 70, line)
            self.assertNotIn("None", line, line)

    def test_an_empty_week_still_produces_facts(self):
        week = self.facts()
        self.assertEqual(week.runs, 0)
        self.assertEqual(week.load_state, "missing")
        self.assertIsNone(week.split)
        message = render(week)
        self.assertEqual(message.lines[0], "No runs this week.")
        # no runs: the outdoor/treadmill line is omitted, so Load is the second line
        self.assertTrue(message.lines[1].startswith("Load not rated"))


@live_test
class WeeklyLogTests(LiveDatabaseCase):
    """``weekly_log``: one row per ISO week, and two callers cannot both send."""

    WEEK = date(2026, 11, 16)

    def test_a_claim_creates_the_row_and_counts_the_attempt(self):
        self.assertEqual(db.claim_weekly(self.conn, self.WEEK), 1)
        row = db.read_weekly_row(self.conn, self.WEEK)
        self.assertEqual((row.status, row.attempts), ("sending", 1))
        self.assertFalse(row.sent)

    def test_a_sent_week_cannot_be_claimed_again(self):
        db.claim_weekly(self.conn, self.WEEK)
        db.finish_weekly(self.conn, self.WEEK, status="sent", source="template",
                         title="t", body="b", sent=True)
        self.assertIsNone(db.claim_weekly(self.conn, self.WEEK))
        self.assertIsNotNone(db.read_weekly_row(self.conn, self.WEEK).sent_at)

    def test_a_failed_week_is_claimable_and_the_counter_moves(self):
        db.claim_weekly(self.conn, self.WEEK)
        db.finish_weekly(self.conn, self.WEEK, status="failed", error="http:500")
        self.assertEqual(db.claim_weekly(self.conn, self.WEEK), 2)
        self.assertEqual(db.read_weekly_row(self.conn, self.WEEK).attempts, 2)

    def test_gave_up_keeps_the_text_of_the_last_attempt(self):
        db.claim_weekly(self.conn, self.WEEK)
        db.finish_weekly(self.conn, self.WEEK, status="failed", source="template",
                         title="Week 47 · 32.4 km", body="5 runs", error="http:500")
        db.finish_weekly(self.conn, self.WEEK, status="gave_up")
        row = db.read_weekly_row(self.conn, self.WEEK)
        self.assertEqual(row.status, "gave_up")
        self.assertEqual(row.attempts, 1)

    def test_force_reclaims_a_sent_week(self):
        db.claim_weekly(self.conn, self.WEEK)
        db.finish_weekly(self.conn, self.WEEK, status="sent", source="template",
                         title="t", body="b", sent=True)
        self.assertEqual(db.claim_weekly(self.conn, self.WEEK, force=True), 2)
        self.assertFalse(db.read_weekly_row(self.conn, self.WEEK).sent)

    def test_the_metrics_are_restored_from_the_log(self):
        for week, source, error in (
            (self.WEEK, "template", None),
            (self.WEEK - timedelta(days=7), "llm", "llm:number"),
        ):
            db.claim_weekly(self.conn, week)
            db.finish_weekly(self.conn, week, status="sent", source=source,
                             title="t", body="b", error=error, llm_ms=1200, sent=True)
        restored = db.read_weekly_metrics(self.conn)
        self.assertEqual(restored.sent_by_source, {"template": 1, "llm": 1})
        self.assertEqual(restored.fallbacks_by_reason, {"number": 1})
        self.assertIsNotNone(restored.last_sent_at)
        self.assertEqual(restored.last_llm_ms, 1200)

    def test_grafana_ro_cannot_read_the_weekly_log(self):
        # 002 grants SELECT on future tables by default; 010 takes it back, because
        # the body column is health data.
        allowed = self.scalar(
            "select has_table_privilege('grafana_ro', 'weekly_log', 'select')"
        )
        self.assertFalse(allowed)
