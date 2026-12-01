"""strain_daily (011) against a real PostgreSQL, on the shape of the real data.

The fixture rebuilds the pattern the view was designed from (.227, Nov 2026):
weeks of normal mornings, then one where resting HR, HRV and breathing all move
(13 Nov), plus the two lookalike mornings that must stay quiet -- only resting HR
up (20 Oct) and only HRV down (28 Oct).
"""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from tests.livedb import live_test
from tests.test_views_live import ViewsCase

START = date(2026, 9, 1)
SICK = date(2026, 11, 13)
RHR_ONLY = date(2026, 10, 20)
HRV_ONLY = date(2026, 10, 28)
# two of the three: each proves the missing one is required
NO_HRV = date(2026, 10, 6)      # resting HR + breathing up, HRV normal
NO_RESP = date(2026, 10, 9)     # resting HR up + HRV low, breathing normal
NO_RHR = date(2026, 10, 12)     # HRV low + breathing up, resting HR normal


@live_test
class StrainViewTests(ViewsCase):
    def setUp(self) -> None:
        super().setUp()
        day = START
        while day <= SICK + timedelta(days=3):
            rhr, resp, hrv = 55, 14.0, 34 + (2 if day.toordinal() % 2 else -2)
            if day == SICK:
                rhr, resp, hrv = 60, 15.0, 27          # +5, +1, about -1.6 SD
            elif day == RHR_ONLY:
                rhr = 60                              # +5 alone
            elif day == HRV_ONLY:
                hrv = 27                              # low HRV alone
            elif day == NO_HRV:
                rhr, resp = 60, 15.0
            elif day == NO_RESP:
                rhr, hrv = 60, 27
            elif day == NO_RHR:
                resp, hrv = 15.0, 27
            self.conn.execute(
                "insert into wellness_daily (date, resting_hr_bpm, source_file) values (%s, %s, 't')",
                (day, rhr))
            self.add_sleep(day, 27000)
            self.conn.execute(
                "update sleep_daily set avg_respiration_per_min = %s where date = %s", (resp, day))
            self.add_hrv(day, hrv)
            day += timedelta(days=1)
        self.conn.commit()

    def row(self, day):
        return self.rows("select * from strain_daily where date = %s", (day,))[0]

    def test_the_illness_morning_is_strained(self):
        row = self.row(SICK)
        self.assertEqual(row["resting_hr_up_bpm"], 5)
        self.assertEqual(row["respiration_up_per_min"], 1)
        self.assertLessEqual(row["hrv_z"], -1.4)
        self.assertTrue(row["strained"])

    def test_the_hrv_threshold_is_the_one_tuned_on_real_data(self):
        # 013: -1.4 missed the confirmed illness morning (HRV at -1.37 SD).
        value = self.rows("select analysis_cfg('strain_hrv_z_max') as v")[0]["v"]
        self.assertEqual(value, -1.3)

    def test_one_signal_alone_is_not_strain(self):
        self.assertFalse(self.row(RHR_ONLY)["strained"])
        self.assertFalse(self.row(HRV_ONLY)["strained"])

    def test_two_of_three_is_not_strain_each_condition_is_required(self):
        for day in (NO_HRV, NO_RESP, NO_RHR):
            with self.subTest(day=day):
                self.assertFalse(self.row(day)["strained"])

    def test_normal_mornings_are_quiet(self):
        strained = self.rows("select date from strain_daily where strained order by date")
        self.assertEqual([r["date"] for r in strained], [SICK])

    def test_too_little_history_is_not_rated(self):
        early = self.row(START + timedelta(days=5))      # 5 days of history < 14
        self.assertIsNone(early["resting_hr_up_bpm"])
        self.assertFalse(early["strained"])

    def test_thresholds_come_from_the_config_table(self):
        self.set_config(strain_rhr_up_bpm=6)
        self.assertFalse(self.row(SICK)["strained"])

    def test_the_briefing_facts_carry_the_printed_deltas(self):
        from collector.briefing import facts as facts_module

        facts = facts_module.gather(self.conn, SICK)
        self.assertEqual((facts.strain_rhr_up, facts.strain_resp_up), ("+5", "+1"))
        quiet = facts_module.gather(self.conn, RHR_ONLY)
        self.assertIsNone(quiet.strain_rhr_up)


if __name__ == "__main__":
    unittest.main()
