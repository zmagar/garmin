"""The facts: row -> sentences, and the formatting rules that make them.

No database here: ``Facts.from_rows`` takes the rows the views return, so the
formatting rules can be pinned one by one. The real query runs in
``tests/test_briefing_live.py``.
"""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from collector.briefing import facts as facts_module


def row(**overrides):
    """One facts row, as ``FACTS_SQL`` returns it, with everything present."""
    base = {
        "date": date(2026, 11, 26),
        "light": "yellow",
        "reasons": ["HRV below normal range"],
        "load_light": "green",
        "acwr_previous_day": Decimal("1.42"),
        "chronic_load_previous_day": Decimal("41"),
        "total_s": 27000,
        "total_ratio": Decimal("1.06"),
        "deep_rem_ratio": Decimal("0.91"),
        "bed_offset_delta_min": Decimal("70"),
        "nights_in_baseline": 28,
        "last_night_avg_ms": 27,
        "base_mean_ms": Decimal("35.5"),
        "base_sd_ms": Decimal("4.5"),
        "band": "yellow",
        "hrv_low_ms": Decimal("31.0"),
        "hrv_high_ms": Decimal("40.0"),
        "acute_load": Decimal("58"),
        "chronic_load": Decimal("41"),
        "acwr": Decimal("1.42"),
        "days_in_window": 28,
        "acwr_yellow": Decimal("1.3"),
        "acwr_red": Decimal("1.5"),
        "acwr_min_chronic": Decimal("15"),
        "local_today": date(2026, 11, 26),
    }
    base.update(overrides)
    return base


def run_row(**overrides):
    base = {
        "activity_id": 25014881498,
        "local_date": date(2026, 11, 25),
        "distance_km": 5.5,
        "avg_pace_s_per_km": 402.0,
        "avg_hr_bpm": 148.0,
        "indoor": False,
        "drift_pct": 8.6,
        "easy": True,
    }
    base.update(overrides)
    return base


class HoursTests(unittest.TestCase):
    def test_seconds_become_hours_with_one_decimal(self):
        self.assertEqual(facts_module.fmt_hours(27000), "7.5 h")

    def test_a_whole_number_of_hours_drops_the_decimal(self):
        self.assertEqual(facts_module.fmt_hours(25200), "7 h")

    def test_a_missing_night_is_none_not_zero(self):
        self.assertIsNone(facts_module.fmt_hours(None))


class PaceTests(unittest.TestCase):
    def test_seconds_become_minutes_and_seconds(self):
        self.assertEqual(facts_module.fmt_pace(402), "6:42")

    def test_the_rounding_happens_before_the_split(self):
        # 359.6 s is 5:59.6: rounding the parts separately would say 5:60.
        self.assertEqual(facts_module.fmt_pace(359.6), "6:00")
        self.assertEqual(facts_module.fmt_pace(59.7), "1:00")

    def test_a_missing_pace_is_none(self):
        self.assertIsNone(facts_module.fmt_pace(None))

    def test_seconds_are_zero_padded(self):
        self.assertEqual(facts_module.fmt_pace(361), "6:01")


class PercentageTests(unittest.TestCase):
    def test_a_ratio_becomes_a_percentage(self):
        self.assertEqual(facts_module.fmt_pct(Decimal("1.06")), "106%")

    def test_it_rounds_to_a_whole_percent(self):
        self.assertEqual(facts_module.fmt_pct(Decimal("0.876")), "88%")
        self.assertEqual(facts_module.fmt_pct(Decimal("0.874")), "87%")


class ThresholdTests(unittest.TestCase):
    def test_a_trailing_zero_goes(self):
        self.assertEqual(facts_module.fmt_threshold(Decimal("1.30")), "1.3")

    def test_an_acwr_keeps_two_places(self):
        self.assertEqual(facts_module.fmt_two_places(Decimal("1.4285")), "1.43")
        self.assertEqual(facts_module.fmt_two_places(Decimal("1.4")), "1.4")


class BedtimeTests(unittest.TestCase):
    def test_later_and_earlier(self):
        self.assertEqual(facts_module.fmt_minutes(70), "70 min later")
        self.assertEqual(facts_module.fmt_minutes(-70), "70 min earlier")

    def test_exactly_on_time(self):
        self.assertEqual(facts_module.fmt_minutes(0), "on time")


class FromRowsTests(unittest.TestCase):
    def test_everything_present(self):
        facts = facts_module.Facts.from_rows(row(), run_row())
        self.assertEqual(facts.light, "yellow")
        self.assertEqual(facts.sleep_hours, "7.5 h")
        self.assertEqual(facts.sleep_pct, "106%")
        self.assertEqual(facts.deep_rem, "deep+REM 91%")
        self.assertEqual(facts.bedtime, "70 min later")
        self.assertEqual(facts.hrv_ms, "27 ms")
        self.assertEqual(facts.hrv_range, "31–40")
        self.assertFalse(facts.sleep_missing)
        self.assertEqual(facts.load_state, "rated")
        self.assertEqual(facts.acwr_yellow, "1.3")
        self.assertEqual(facts.acwr_red, "1.5")
        self.assertEqual(facts.run.distance_km, 5.5)
        self.assertEqual(facts.run.pace_s_per_km, 402.0)

    def test_no_sleep_row_at_all(self):
        facts = facts_module.Facts.from_rows(
            row(total_s=None, total_ratio=None, deep_rem_ratio=None,
                bed_offset_delta_min=None, light="unknown", load_light="unknown")
        )
        self.assertTrue(facts.sleep_missing)
        self.assertIsNone(facts.sleep_hours)
        self.assertIsNone(facts.deep_rem)
        self.assertIsNone(facts.bedtime)

    def test_no_readiness_row_at_all(self):
        facts = facts_module.Facts.from_rows(
            {"date": date(2026, 11, 26), "acwr_yellow": Decimal("1.3"),
             "acwr_red": Decimal("1.5")}
        )
        self.assertEqual(facts.light, "unknown")
        self.assertEqual(facts.load_state, "missing")
        self.assertTrue(facts.sleep_missing)
        self.assertTrue(facts.hrv_missing)
        self.assertIsNone(facts.run)

    def test_the_load_guard_is_the_views_own_verdict(self):
        # load_light=unknown with a ratio present is exactly the 006 guard.
        guarded = facts_module.Facts.from_rows(
            row(load_light="unknown", acwr=Decimal("1.42"))
        )
        self.assertEqual(guarded.load_state, "guarded")
        missing = facts_module.Facts.from_rows(row(load_light="unknown", acwr=None))
        self.assertEqual(missing.load_state, "missing")

    def test_the_hrv_range_is_the_views_edges(self):
        facts = facts_module.Facts.from_rows(
            row(hrv_low_ms=Decimal("31.4"), hrv_high_ms=Decimal("40.5"))
        )
        self.assertEqual(facts.hrv_range, "31–41")

    def test_no_baseline_leaves_the_range_out(self):
        facts = facts_module.Facts.from_rows(
            row(band=None, base_mean_ms=None, base_sd_ms=None,
                hrv_low_ms=None, hrv_high_ms=None)
        )
        self.assertIsNone(facts.hrv_range)
        self.assertIsNone(facts.hrv_band)

    def test_the_run_is_optional(self):
        self.assertIsNone(facts_module.Facts.from_rows(row()).run)

    def test_no_rendered_string_contains_none_or_nan(self):
        from collector.briefing.message import render

        for data in (row(), row(total_s=None, total_ratio=None, deep_rem_ratio=None,
                                bed_offset_delta_min=None),
                     {"date": date(2026, 11, 26), "acwr_yellow": Decimal("1.3"),
                      "acwr_red": Decimal("1.5")}):
            facts = facts_module.Facts.from_rows(data, run_row())
            text = f"{render(facts).title}\n{render(facts).body}"
            self.assertNotIn("None", text)
            self.assertNotIn("nan", text.lower())
        # The optional phrases are simply absent, not the string "None".
        optional = facts_module.Facts.from_rows(row(bed_offset_delta_min=Decimal("5")))
        self.assertIsNone(optional.bedtime)


if __name__ == "__main__":
    unittest.main()
