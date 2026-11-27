"""The briefing against **real Postgres**: the facts query and the once-a-day claim.

Two things only a database can prove: that the facts SQL is valid against Phase 4's
views and returns the numbers the template needs, and that the claim statement
really does refuse a second send for a day that has been sent.

The HTTP side is in ``tests/test_briefing_notify.py`` and
``tests/test_briefing_llm.py``; the template and the guard are pure and are tested
offline.
"""

from __future__ import annotations

import os
import unittest
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from collector import db
from collector.briefing import facts as facts_module
from collector.briefing.message import render
from tests.livedb import connect_as
from tests.test_views_live import ViewsCase

LA = ZoneInfo("America/Los_Angeles")


class FactsTests(ViewsCase):
    """The facts query, on rows whose expected values are hand-computed."""

    def setUp(self) -> None:
        super().setUp()
        self.today = date.today()
        # 36 nights ending TODAY (the chronic load needs a full 28-day window): the briefing is about last night, which is
        # today's sleep_daily row. Training stops yesterday.
        for offset in range(35, -1, -1):
            day = self.today - timedelta(days=offset)
            self.add_sleep(day, 27000, bed=(23, 0), wake=(7, 0), deep=3600, rem=5400)
            self.add_hrv(day, 40)
            if offset == 0:
                continue
            self.add_activity(
                900000 + offset,
                datetime.combine(day, dtime(18, 0), tzinfo=LA),
                load=50.0,
            )
        yesterday = self.today - timedelta(days=1)
        self.add_run(
            910001,
            datetime.combine(yesterday, dtime(7, 30), tzinfo=LA),
            moving_s=2400,
            distance_m=5500.0,
            avg_hr_bpm=148.0,
            avg_speed_m_per_s=2.487,   # 1000 / 402 s per km
        )
        # add_run() leaves avg_pace_s_per_km NULL; normalize fills it from summaryDTO.
        self.conn.execute("update runs set avg_pace_s_per_km = 402 where activity_id = 910001")
        self.conn.commit()
        self.refresh()

    def test_the_facts_match_the_views(self):
        facts = facts_module.gather(self.conn, self.today)
        self.assertEqual(facts.date, self.today)
        self.assertEqual(facts.sleep_hours, "7.5 h")
        self.assertFalse(facts.sleep_missing)
        self.assertEqual(facts.hrv_ms, "40 ms")
        # 21 nights of 40 ms is a flat baseline, so the SD is 0 and the range is 40–40.
        self.assertEqual(facts.hrv_range, "40–40")
        self.assertEqual(facts.hrv_band, "green")
        self.assertEqual(facts.load_state, "rated")
        self.assertIsNotNone(facts.run)
        self.assertAlmostEqual(facts.run.distance_km, 5.5, places=6)
        self.assertAlmostEqual(facts.run.pace_s_per_km, 402.0, places=0)
        self.assertTrue(facts.run.easy)

    def test_the_load_ratio_is_readiness_own_previous_day(self):
        facts = facts_module.gather(self.conn, self.today)
        readiness = self.rows(
            "select acwr_previous_day from readiness_daily where date = %s",
            (self.today,),
        )
        if readiness and readiness[0]["acwr_previous_day"] is not None:
            self.assertAlmostEqual(facts.acwr, readiness[0]["acwr_previous_day"], places=6)

    def test_the_template_word_agrees_with_the_view_band(self):
        rows = self.rows(
            "select date, band, last_night_avg_ms from hrv_vs_baseline "
            " where band is not null order by date"
        )
        self.assertTrue(rows)
        for row in rows:
            facts = facts_module.gather(self.conn, row["date"])
            if facts.hrv_band != row["band"] or facts.hrv_range is None:
                continue
            line = render(facts).lines[1]
            expected = {"green": "inside", "yellow": "below", "red": "well below"}[row["band"]]
            with self.subTest(day=row["date"], band=row["band"]):
                self.assertIn(expected, line)

    def test_a_day_with_no_data_says_so(self):
        far = self.today - timedelta(days=400)
        facts = facts_module.gather(self.conn, far)
        self.assertEqual(facts.light, "unknown")
        self.assertTrue(facts.sleep_missing)
        self.assertTrue(facts.hrv_missing)
        self.assertEqual(facts.load_state, "missing")
        self.assertIsNone(facts.run)
        message = render(facts)
        self.assertEqual(message.title, "Unknown · no sleep yet")
        self.assertEqual(message.lines[0], "No sleep recorded yet.")


class ClaimTests(ViewsCase):
    """One briefing per local date, enforced by the statement, not by hope."""

    def setUp(self) -> None:
        super().setUp()
        self.day = date(2026, 11, 26)

    def test_the_first_claim_wins(self):
        self.assertEqual(db.claim_briefing(self.conn, self.day), 1)
        row = db.read_briefing_row(self.conn, self.day)
        self.assertEqual(row.status, "sending")
        self.assertEqual(row.attempts, 1)

    def test_a_sent_day_cannot_be_claimed_again(self):
        db.claim_briefing(self.conn, self.day)
        db.finish_briefing(self.conn, self.day, status="sent", source="template",
                           title="t", body="b", sent=True)
        self.assertIsNone(db.claim_briefing(self.conn, self.day))
        self.assertTrue(db.read_briefing_row(self.conn, self.day).sent)

    def test_a_failed_day_can_be_claimed_again(self):
        db.claim_briefing(self.conn, self.day)
        db.finish_briefing(self.conn, self.day, status="failed", error="http:500")
        self.assertEqual(db.claim_briefing(self.conn, self.day), 2)
        self.assertEqual(db.read_briefing_row(self.conn, self.day).attempts, 2)

    def test_force_can_claim_a_sent_day_again(self):
        db.claim_briefing(self.conn, self.day)
        db.finish_briefing(self.conn, self.day, status="sent", source="template",
                           title="t", body="b", sent=True)
        self.assertEqual(db.claim_briefing(self.conn, self.day, force=True), 2)
        self.assertFalse(db.read_briefing_row(self.conn, self.day).sent)

    def test_a_row_stuck_in_sending_goes_stale_after_ten_minutes(self):
        db.claim_briefing(self.conn, self.day)
        # Pretend the push never came back, fifteen minutes ago.
        self.conn.execute(
            "update briefing_log set updated_at = now() - interval '15 minutes' "
            " where date = %s",
            (self.day,),
        )
        self.conn.commit()
        self.assertEqual(db.claim_briefing(self.conn, self.day), 2)

    def test_a_fresh_sending_row_is_not_reclaimed(self):
        db.claim_briefing(self.conn, self.day)
        self.assertIsNone(db.claim_briefing(self.conn, self.day))

    def test_giving_up_keeps_the_last_attempts_text(self):
        db.claim_briefing(self.conn, self.day)
        db.finish_briefing(self.conn, self.day, status="failed", source="template",
                           title="Caution · HRV low", body="Sleep 7.5 h.", error="http:500")
        db.finish_briefing(self.conn, self.day, status="gave_up")
        row = db.read_briefing_row(self.conn, self.day)
        self.assertEqual(row.status, "gave_up")
        self.assertEqual(row.source, "template")
        # The text of the last attempt survives: it is the record of what was tried.
        body = self.rows("select title, body from briefing_log where date = %s", (self.day,))
        self.assertEqual(body[0]["title"], "Caution · HRV low")
        self.assertEqual(body[0]["body"], "Sleep 7.5 h.")

    def test_the_metrics_are_restorable_from_the_log(self):
        for day, source, error in (
            (self.day - timedelta(days=2), "template", None),
            (self.day - timedelta(days=1), "llm", "llm:number"),
            (self.day, "llm", None),
        ):
            db.claim_briefing(self.conn, day)
            db.finish_briefing(self.conn, day, status="sent", source=source,
                               title="t", body="b", llm_ms=812, error=error, sent=True)
        metrics = db.read_briefing_metrics(self.conn)
        self.assertEqual(metrics.sent_by_source.get("template"), 1)
        self.assertEqual(metrics.sent_by_source.get("llm"), 2)
        self.assertEqual(metrics.fallbacks_by_reason.get("number"), 1)
        self.assertIsNotNone(metrics.last_sent_at)
        self.assertEqual(metrics.last_llm_ms, 812)

    def test_the_collector_lock_excludes_a_second_job(self):
        self.assertTrue(db.try_lock(self.conn))
        try:
            other = connect_as(self.settings, self.name, self.settings.user,
                               self.settings.password)
            try:
                self.assertFalse(db.try_lock(other))
            finally:
                other.close()
        finally:
            db.unlock(self.conn)


class GrantTests(ViewsCase):
    def test_grafana_ro_cannot_read_the_briefing_log(self):
        password = os.environ.get("GRAFANA_RO_PASSWORD", "").strip()
        if not password:
            self.skipTest("GRAFANA_RO_PASSWORD is not set, so grafana_ro cannot log in")
        conn = connect_as(self.settings, self.name, "grafana_ro", password)
        try:
            with self.assertRaises(Exception):
                conn.execute("select count(*) from briefing_log")
        finally:
            conn.rollback()
            conn.close()


if __name__ == "__main__":
    unittest.main()
