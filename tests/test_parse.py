"""Offline checks for the raw JSON -> row parsing of Phase 2.

Every fixture below is *made up*: the field names and nesting copy the shape of
the captured samples, the values are invented. No real health data is read here.
Run from the repository root, no network and no third-party packages:

    python3 -m unittest
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timezone

from collector import parse
from collector.normalize import TABLES
from tests.fixtures import activity_row, run_detail, sleep_payload


class ScalarTests(unittest.TestCase):
    def test_epoch_millis_becomes_utc(self):
        self.assertEqual(
            parse.epoch_ms(1709528400000),
            datetime(2024, 3, 4, 5, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(parse.epoch_ms(None))
        self.assertIsNone(parse.epoch_ms("not a number"))

    def test_both_gmt_spellings_parse(self):
        self.assertEqual(
            parse.utc_time("2024-03-05T15:30:00.0"),
            datetime(2024, 3, 5, 15, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parse.utc_time("2024-03-05 15:30:00"),
            datetime(2024, 3, 5, 15, 30, tzinfo=timezone.utc),
        )
        self.assertIsNone(parse.utc_time(""))

    def test_local_time_keeps_the_wall_clock(self):
        parsed = parse.local_time("2024-03-05 07:30:00")
        self.assertEqual(parsed, datetime(2024, 3, 5, 7, 30))
        self.assertIsNone(parsed.tzinfo)

    def test_pace_is_none_without_speed(self):
        self.assertAlmostEqual(parse.pace_s_per_km(2.5), 400.0)
        self.assertIsNone(parse.pace_s_per_km(0))
        self.assertIsNone(parse.pace_s_per_km(None))

    def test_fit_epoch_counts_from_1989(self):
        self.assertEqual(parse.fit_epoch(0), datetime(1989, 12, 31, tzinfo=timezone.utc))
        self.assertEqual(
            parse.fit_epoch(60), datetime(1989, 12, 31, 0, 1, tzinfo=timezone.utc)
        )


class SleepTests(unittest.TestCase):
    def test_a_night_maps_field_by_field(self):
        row = parse.sleep_row(sleep_payload(), "sleep/2024-03-04.json")
        self.assertEqual(row["date"], date(2024, 3, 4))
        self.assertEqual(row["bedtime"], datetime(2024, 3, 4, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(row["total_s"], 28800)
        self.assertEqual(row["deep_s"], 5400)
        self.assertEqual(row["light_s"], 14400)
        self.assertEqual(row["rem_s"], 9000)
        self.assertEqual(row["awake_s"], 600)
        self.assertEqual(row["awake_count"], 3)
        self.assertEqual(row["score"], 81)
        self.assertEqual(row["score_qualifier"], "GOOD")
        self.assertEqual(row["avg_sleep_hr_bpm"], 57.0)
        self.assertEqual(row["avg_respiration_per_min"], 14.5)
        self.assertEqual(row["avg_spo2_pct"], 96.0)
        self.assertEqual(row["source_file"], "sleep/2024-03-04.json")

    def test_a_payload_without_a_date_is_not_a_row(self):
        # Garmin answers an all-null record for a day the watch was not worn.
        self.assertIsNone(parse.sleep_row({"calendarDate": None}, "sleep/x.json"))
        self.assertIsNone(parse.sleep_row({}, "sleep/x.json"))

    def test_missing_values_stay_null(self):
        row = parse.sleep_row(
            sleep_payload(avgHeartRate=None, sleepScores=None), "sleep/2024-03-04.json"
        )
        self.assertIsNone(row["avg_sleep_hr_bpm"])
        self.assertIsNone(row["score"])
        self.assertIsNone(row["score_qualifier"])

    def test_summaries_skip_dates_that_have_a_per_day_file(self):
        payload = [
            sleep_payload(calendarDate="2024-03-04"),
            sleep_payload(calendarDate="2024-03-05", sleepTimeSeconds=25200),
        ]
        rows = parse.sleep_rows_from_summaries(
            payload, "sleep_summaries/2024-03.json", skip_dates={date(2024, 3, 4)}
        )
        self.assertEqual([row["date"] for row in rows], [date(2024, 3, 5)])
        self.assertEqual(rows[0]["total_s"], 25200)
        self.assertEqual(rows[0]["source_file"], "sleep_summaries/2024-03.json")

    def test_a_summaries_payload_that_is_not_a_list_fails_loudly(self):
        with self.assertRaises(parse.ParseError):
            parse.sleep_rows_from_summaries({"data": []}, "sleep_summaries/2024-03.json")


class HrvTests(unittest.TestCase):

    def test_an_empty_month_returned_as_null_has_no_rows(self):
        # Garmin answers a month with no HRV (before the watch recorded it) with
        # JSON null; seen live on .227 for 2023-03..05. That is "no rows", not a
        # broken file, or every normalize --all would report failed= forever.
        self.assertEqual(parse.hrv_rows(None, "hrv_summaries/2023-03.json"), [])
        self.assertEqual(parse.hrv_rows({"hrvSummaries": None}, "hrv_summaries/2023-03.json"), [])

    def test_an_unexpected_shape_is_still_an_error(self):
        with self.assertRaises(parse.ParseError):
            parse.hrv_rows({"somethingElse": []}, "hrv_summaries/2023-03.json")
        with self.assertRaises(parse.ParseError):
            parse.hrv_rows("not json structure", "hrv_summaries/2023-03.json")

    def payload(self) -> dict:
        return {
            "hrvSummaries": [
                {
                    "calendarDate": "2024-03-04",
                    "lastNightAvg": 44,
                    "weeklyAvg": 41,
                    "lastNight5MinHigh": 66,
                    "status": "BALANCED",
                    "feedbackPhrase": "HRV_BALANCED_4",
                    "baseline": {
                        "balancedLow": 35,
                        "balancedUpper": 47,
                        "lowUpper": 31,
                        "markerValue": 0.4,
                    },
                }
            ],
            "userProfilePk": 1234567,
        }

    def test_the_month_file_is_a_wrapper_object(self):
        rows = parse.hrv_rows(self.payload(), "hrv_summaries/2024-03.json")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["date"], date(2024, 3, 4))
        self.assertEqual(row["last_night_avg_ms"], 44.0)
        self.assertEqual(row["weekly_avg_ms"], 41.0)
        self.assertEqual(row["last_night_5min_high_ms"], 66.0)
        self.assertEqual(row["baseline_balanced_low_ms"], 35.0)
        self.assertEqual(row["baseline_balanced_upper_ms"], 47.0)
        self.assertEqual(row["baseline_low_upper_ms"], 31.0)
        self.assertEqual(row["status"], "BALANCED")
        self.assertEqual(row["feedback_phrase"], "HRV_BALANCED_4")

    def test_a_bare_list_is_accepted_too(self):
        rows = parse.hrv_rows(self.payload()["hrvSummaries"], "hrv_summaries/2024-03.json")
        self.assertEqual([row["date"] for row in rows], [date(2024, 3, 4)])

    def test_a_payload_without_entries_fails_loudly(self):
        with self.assertRaises(parse.ParseError):
            parse.hrv_rows({"nothing": []}, "hrv_summaries/2024-03.json")


class WellnessTests(unittest.TestCase):
    def daily_summaries(self) -> dict:
        return {
            "data": [
                {"calendarDate": "2024-03-04", "heartRate": {"restingValue": 49}},
                {"calendarDate": "2024-03-05", "heartRate": {"restingValue": 52}},
            ]
        }

    def body_battery(self) -> list:
        return [
            {"date": "2024-03-04", "bodyBatteryValuesArray": [[1709528400000, 71], [1709582400000, 12]]},
            {"date": "2024-03-05", "bodyBatteryValuesArray": []},
        ]

    def stress(self) -> list:
        return [
            {
                "calendarDate": "2024-03-04",
                "values": {
                    "overallStressLevel": 27,
                    "highStressDuration": 600,
                    "lowStressDuration": 1200,
                    "mediumStressDuration": 300,
                    "restStressDuration": 2400,
                },
            }
        ]

    def parts(self) -> dict:
        return {
            "daily_summaries": (
                "daily_summaries/2024-03.json",
                parse.resting_hr_by_date(self.daily_summaries(), "daily_summaries/2024-03.json"),
            ),
            "body_battery": (
                "body_battery/2024-03.json",
                parse.body_battery_by_date(self.body_battery(), "body_battery/2024-03.json"),
            ),
            "stress": (
                "stress/2024-03.json",
                parse.avg_stress_by_date(self.stress(), "stress/2024-03.json"),
            ),
        }

    def test_the_three_sources_merge_per_day(self):
        rows = parse.wellness_rows(self.parts())
        by_date = {row["date"]: row for row in rows}
        self.assertEqual(
            by_date[date(2024, 3, 4)],
            {
                "date": date(2024, 3, 4),
                "resting_hr_bpm": 49,
                "body_battery_high": 71,
                "body_battery_low": 12,
                "avg_stress": 27,
                "source_file": "daily_summaries/2024-03.json,"
                "body_battery/2024-03.json,"
                "stress/2024-03.json",
            },
        )
        # 2024-03-05 has no stress entry and an empty Body Battery array.
        self.assertEqual(by_date[date(2024, 3, 5)]["resting_hr_bpm"], 52)
        self.assertIsNone(by_date[date(2024, 3, 5)]["body_battery_high"])
        self.assertIsNone(by_date[date(2024, 3, 5)]["avg_stress"])
        self.assertEqual(
            by_date[date(2024, 3, 5)]["source_file"],
            "daily_summaries/2024-03.json,body_battery/2024-03.json",
        )

    def test_stress_uses_garmins_own_daily_average(self):
        by_date = parse.avg_stress_by_date(self.stress(), "stress/2024-03.json")
        self.assertEqual(by_date[date(2024, 3, 4)], {"avg_stress": 27})

    def test_body_battery_high_and_low_are_the_extremes_of_the_curve(self):
        by_date = parse.body_battery_by_date(self.body_battery(), "body_battery/2024-03.json")
        self.assertEqual(by_date[date(2024, 3, 4)]["body_battery_high"], 71)
        self.assertEqual(by_date[date(2024, 3, 4)]["body_battery_low"], 12)

    def test_a_wrong_shape_fails_loudly(self):
        with self.assertRaises(parse.ParseError):
            parse.resting_hr_by_date([], "daily_summaries/2024-03.json")
        with self.assertRaises(parse.ParseError):
            parse.body_battery_by_date({"data": []}, "body_battery/2024-03.json")
        with self.assertRaises(parse.ParseError):
            parse.avg_stress_by_date({"data": []}, "stress/2024-03.json")


class ActivityAndRunTests(unittest.TestCase):
    def test_every_activity_type_is_kept(self):
        payload = [
            activity_row(),
            activity_row(
                activityId=41000000002,
                activityType={"typeKey": "road_biking"},
                elevationGain=None,
            ),
        ]
        rows = parse.activity_rows(payload, "activities/2024-03.json")
        self.assertEqual([row["activity_id"] for row in rows], [41000000001, 41000000002])
        self.assertEqual(rows[0]["type_key"], "running")
        self.assertEqual(rows[0]["start_time"], datetime(2024, 3, 5, 15, 30, tzinfo=timezone.utc))
        self.assertEqual(rows[0]["start_time_local"], datetime(2024, 3, 5, 7, 30))
        self.assertEqual(rows[0]["activity_training_load"], 88.5)
        self.assertEqual(rows[0]["elevation_gain_m"], 22.5)
        self.assertIsNone(rows[1]["elevation_gain_m"])

    def test_rows_without_an_id_or_type_are_skipped(self):
        rows = parse.activity_rows(
            [{"activityId": None, "activityType": {"typeKey": "running"}}, {"activityId": 1}],
            "activities/2024-03.json",
        )
        self.assertEqual(rows, [])

    def test_a_run_maps_field_by_field(self):
        row = parse.run_row(run_detail(), "activity/41000000001.json")
        self.assertEqual(row["activity_id"], 41000000001)
        self.assertEqual(row["type_key"], "running")
        self.assertFalse(row["indoor"])
        self.assertEqual(row["start_time"], datetime(2024, 3, 5, 15, 30, tzinfo=timezone.utc))
        self.assertEqual(row["start_time_local"], datetime(2024, 3, 5, 7, 30))
        self.assertEqual(row["duration_s"], 1800.5)
        self.assertEqual(row["moving_duration_s"], 1750.0)
        self.assertEqual(row["distance_m"], 5000.0)
        self.assertEqual(row["avg_hr_bpm"], 141.0)
        self.assertEqual(row["max_hr_bpm"], 168.0)
        self.assertEqual(row["avg_speed_m_per_s"], 2.5)
        self.assertEqual(row["avg_pace_s_per_km"], 400.0)
        self.assertEqual(row["avg_cadence_spm"], 158.5)
        self.assertEqual(row["stride_length_cm"], 95.0)
        self.assertEqual(row["ground_contact_time_ms"], 320.0)
        self.assertEqual(row["vertical_oscillation_cm"], 7.4)
        self.assertEqual(row["vertical_ratio_pct"], 9.1)
        self.assertEqual(row["avg_power_w"], 301.0)
        self.assertEqual(row["aerobic_te"], 3.6)
        self.assertEqual(row["anaerobic_te"], 0.4)
        self.assertEqual(row["training_effect_label"], "TEMPO")
        self.assertEqual(row["activity_training_load"], 101.5)
        self.assertIsNone(row["elev_gain_m"])  # summaryDTO has no elevation here
        # Phase 9: the watch's own answers, absent here -- stored as NULL, never 0,
        # because 0 would read as "no effort" instead of "no answer".
        self.assertIsNone(row["rpe_raw"])
        self.assertIsNone(row["feel_raw"])
        self.assertEqual(row["source_file"], "activity/41000000001.json")

    def test_the_watch_s_effort_answers_are_stored_raw(self):
        """docs/PHASE9_PLAN.md §0 and §3.1: 10-100 and 0-100 as Garmin gives them.

        The rescale to 1-10 lives in runs_overview, so these two numbers must stay
        exactly what the file says -- that is what makes them auditable.
        """
        detail = run_detail()
        detail["summaryDTO"] = {**detail["summaryDTO"],
                                "directWorkoutRpe": 60, "directWorkoutFeel": 50}
        row = parse.run_row(detail, "activity/41000000001.json")
        self.assertEqual(row["rpe_raw"], 60)
        self.assertEqual(row["feel_raw"], 50)

    def test_an_effort_answer_of_null_is_no_answer(self):
        detail = run_detail()
        detail["summaryDTO"] = {**detail["summaryDTO"],
                                "directWorkoutRpe": None, "directWorkoutFeel": None}
        row = parse.run_row(detail, "activity/41000000001.json")
        self.assertIsNone(row["rpe_raw"])
        self.assertIsNone(row["feel_raw"])

    def test_one_answer_without_the_other_is_kept(self):
        """They are parsed independently: a future run may carry one and not the other."""
        detail = run_detail()
        detail["summaryDTO"] = {**detail["summaryDTO"], "directWorkoutRpe": 80}
        row = parse.run_row(detail, "activity/41000000001.json")
        self.assertEqual(row["rpe_raw"], 80)
        self.assertIsNone(row["feel_raw"])

    def test_a_feel_value_off_the_scale_is_kept_but_not_worded(self):
        """33 is stored as 33; runs_overview gives it no label rather than rounding it
        into somebody else's word (the view's CASE has no branch for it)."""
        detail = run_detail()
        detail["summaryDTO"] = {**detail["summaryDTO"], "directWorkoutFeel": 33}
        self.assertEqual(parse.run_row(detail, "x.json")["feel_raw"], 33)

    def test_treadmill_runs_are_indoor(self):
        detail = run_detail(activityTypeDTO={"typeKey": "treadmill_running"})
        row = parse.run_row(detail, "activity/41000000001.json")
        self.assertTrue(row["indoor"])

    def test_a_non_run_detail_is_not_a_row(self):
        detail = run_detail(activityTypeDTO={"typeKey": "road_biking"})
        self.assertIsNone(parse.run_row(detail, "activity/41000000001.json"))

    def test_a_detail_that_cannot_be_identified_fails_loudly(self):
        # None means "positively not a run", which normalize acts on by deleting a
        # stale `runs` row. Anything unidentifiable must raise instead.
        for broken in (
            run_detail(activityTypeDTO={}),
            {"activityId": 41000000001, "summaryDTO": {}},
            run_detail(activityId=None),
        ):
            with self.assertRaises(parse.ParseError):
                parse.run_row(broken, "activity/41000000001.json")

    def test_elevation_falls_back_to_the_activity_list_row(self):
        row = parse.run_row(
            run_detail(),
            "activity/41000000001.json",
            elev_gain_fallback=(22.5, "activities/2024-03.json"),
        )
        self.assertEqual(row["elev_gain_m"], 22.5)
        self.assertEqual(
            row["source_file"], "activity/41000000001.json,activities/2024-03.json"
        )

    def test_summary_elevation_wins_over_the_fallback(self):
        detail = run_detail()
        detail["summaryDTO"] = dict(detail["summaryDTO"], elevationGain=31.0)
        row = parse.run_row(
            detail,
            "activity/41000000001.json",
            elev_gain_fallback=(22.5, "activities/2024-03.json"),
        )
        self.assertEqual(row["elev_gain_m"], 31.0)
        self.assertEqual(row["source_file"], "activity/41000000001.json")

    def test_a_null_fallback_does_not_join_the_source_list(self):
        row = parse.run_row(
            run_detail(),
            "activity/41000000001.json",
            elev_gain_fallback=(None, "activities/2024-03.json"),
        )
        self.assertIsNone(row["elev_gain_m"])
        self.assertEqual(row["source_file"], "activity/41000000001.json")


class DownsampleTests(unittest.TestCase):
    def records(self, times: list[int]) -> list[dict]:
        return [{"t_s": second, "hr_bpm": 100 + second} for second in times]

    def test_one_row_per_mark_keeping_the_nearest_record(self):
        rows = parse.downsample_records(self.records([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]))
        self.assertEqual([row["t_s"] for row in rows], [0, 5, 10])
        # Nothing is averaged: each row is the record at (or nearest) the mark.
        self.assertEqual([row["hr_bpm"] for row in rows], [100, 105, 110])

    def test_the_nearest_record_wins(self):
        # 4 s is nearest 5, 9 s is nearest 10; 6/7 and 11 lose to them (ties go
        # to the earlier record, so 9 beats 11 for the mark at 10).
        rows = parse.downsample_records(self.records([4, 6, 7, 9, 11]))
        self.assertEqual([row["t_s"] for row in rows], [5, 10])
        self.assertEqual(rows[0]["hr_bpm"], 104)
        self.assertEqual(rows[1]["hr_bpm"], 109)

    def test_records_are_never_averaged(self):
        rows = parse.downsample_records(
            [{"t_s": 4, "hr_bpm": 140}, {"t_s": 6, "hr_bpm": 160}]
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["t_s"], 5)
        self.assertEqual(rows[0]["hr_bpm"], 140)  # the nearer record, not the mean

    def test_an_exact_tie_keeps_the_earlier_record(self):
        rows = parse.downsample_records(
            [{"t_s": 4, "hr_bpm": 140}, {"t_s": 6, "hr_bpm": 160}]
        )
        self.assertEqual(rows[0]["hr_bpm"], 140)

    def test_marks_past_the_last_record_are_not_invented(self):
        # 3 s maps to the mark at 5, which is past the end of the activity.
        rows = parse.downsample_records(self.records([0, 1, 2, 3]))
        self.assertEqual([row["t_s"] for row in rows], [0])

    def test_no_records_means_no_rows(self):
        self.assertEqual(parse.downsample_records([]), [])

    def test_a_bad_step_is_rejected(self):
        with self.assertRaises(parse.ParseError):
            parse.downsample_records(self.records([0]), step_s=0)


class FitScaleTests(unittest.TestCase):
    """FIT values are taken exactly as fitdecode reports them; nothing is re-scaled."""

    class FieldDef:
        def __init__(self, scale=None, offset=None):
            self.scale = scale
            self.offset = offset

    class Field:
        def __init__(self, value, raw_value, scale=None, offset=None):
            self.value = value
            self.raw_value = raw_value
            self.field_def = FitScaleTests.FieldDef(scale, offset)

    def test_a_cooked_value_is_left_alone(self):
        field = self.Field(2.5, 2500, scale=1000)
        self.assertEqual(parse._field_value(field, "enhanced_speed"), 2.5)

    def test_an_expanded_component_is_not_scaled_twice(self):
        # fitdecode expands avg_speed into enhanced_avg_speed and reports the
        # already-scaled number as both value and raw_value. Cooking it again
        # here once turned 2.0 m/s into 0.002 m/s.
        field = self.Field(2.0, 2.0, scale=1000)
        self.assertEqual(parse._field_value(field, "enhanced_avg_speed"), 2.0)

    def test_altitude_is_passed_through_as_fitdecode_reports_it(self):
        # fitdecode applies altitude's scale 5 / offset 500 itself (raw 5000 -> 500 m).
        field = self.Field(500.0, 5000, scale=5, offset=500)
        self.assertEqual(parse._field_value(field, "enhanced_altitude"), 500.0)

    def test_a_missing_value_stays_none(self):
        self.assertIsNone(parse._field_value(self.Field(None, None), "heart_rate"))


class ColumnContractTests(unittest.TestCase):
    """Every row dict must carry exactly the columns of its table."""

    def assert_columns(self, table: str, row: dict) -> None:
        columns, _key = TABLES[table]
        self.assertEqual(set(row), set(columns), f"{table} columns drifted")

    def test_sleep(self):
        self.assert_columns("sleep_daily", parse.sleep_row(sleep_payload(), "s"))

    def test_hrv(self):
        rows = parse.hrv_rows(
            {"hrvSummaries": [{"calendarDate": "2024-03-04", "lastNightAvg": 40}]}, "h"
        )
        self.assert_columns("hrv_daily", rows[0])

    def test_wellness(self):
        rows = parse.wellness_rows(
            {
                "stress": (
                    "stress/2024-03.json",
                    parse.avg_stress_by_date(
                        [{"calendarDate": "2024-03-04", "values": {"overallStressLevel": 30}}],
                        "stress/2024-03.json",
                    ),
                )
            }
        )
        self.assert_columns("wellness_daily", rows[0])

    def test_activities(self):
        self.assert_columns(
            "activities", parse.activity_rows([activity_row()], "activities/2024-03.json")[0]
        )

    def test_runs(self):
        self.assert_columns("runs", parse.run_row(run_detail(), "activity/1.json"))


if __name__ == "__main__":
    unittest.main()
