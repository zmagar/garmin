"""Checks for ``monitoring/garmin-rules.yml``.

The alert rules are the one deliverable that Prometheus validates, not Python —
so this module does two things instead of one:

* it pins the file's shape (names, thresholds, the scrape job) with plain text
  assertions, so a typo in a threshold fails here instead of after a reload on
  ``.244``;
* it pins the **arithmetic** behind ``GarminWatchNotSyncing``: ``kind="sleep"``
  is a ``calendarDate`` mapped to UTC midnight, which in Pacific time is 16:00 the
  previous day, so a 36 h threshold fires every morning and 48 h does not.

No YAML library is imported (the suite stays standard-library only), so the file
is read as text.
"""

from __future__ import annotations

import re
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

MONITORING = Path(__file__).resolve().parent.parent / "monitoring"
RULES = MONITORING / "garmin-rules.yml"
RULE_TESTS = MONITORING / "garmin-rules.test.yml"
PACIFIC = ZoneInfo("America/Los_Angeles")


def sleep_epoch(day: date) -> float:
    """How ``garmin_latest_data_timestamp_seconds{kind="sleep"}`` represents a date."""
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()


def age_hours(now: datetime, newest: date) -> float:
    """``time() - garmin_latest_data_timestamp_seconds{kind="sleep"}``, in hours."""
    return (now.timestamp() - sleep_epoch(newest)) / 3600.0


class BriefingRuleTests(unittest.TestCase):
    """GarminBriefingMissed: the comparison the collector's two epochs allow."""

    def setUp(self) -> None:
        self.text = RULES.read_text(encoding="utf-8")
        self.rule = self.text.split("GarminBriefingMissed", 1)[1].split("- alert:", 1)[0]

    def test_it_compares_the_last_send_to_todays_window_start(self):
        self.assertIn("garmin_last_briefing_timestamp_seconds", self.rule)
        self.assertIn("garmin_briefing_window_start_timestamp_seconds", self.rule)

    def test_it_also_waits_for_the_deadline(self):
        self.assertIn("time() > garmin_briefing_deadline_timestamp_seconds", self.rule)

    def test_the_naive_comparison_is_not_used(self):
        """`last < deadline` fires every morning after a normal 07:00 briefing."""
        self.assertNotIn(
            "garmin_last_briefing_timestamp_seconds < garmin_briefing_deadline_timestamp_seconds",
            self.rule,
        )

    def test_it_has_no_time_zone_in_it(self):
        for banned in ("hour(", "month(", "days_in_month", "America/Los_Angeles"):
            self.assertNotIn(banned, self.rule)

    def test_it_waits_five_minutes_after_the_deadline(self):
        self.assertIn("for: 5m", self.rule)
        self.assertIn("severity: warning", self.rule)


class RuleFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = RULES.read_text(encoding="utf-8")

    def test_the_file_exists_and_names_a_garmin_group(self):
        self.assertIn("groups:", self.text)
        self.assertIn("- name: garmin", self.text)

    def test_all_seven_rules_are_present(self):
        names = set(re.findall(r"- alert: (\w+)", self.text))
        self.assertEqual(
            names,
            {
                "GarminCollectorStale",
                "GarminFilesFailing",
                "GarminApiKeyExpiring",
                "GarminWatchNotSyncing",
                "GarminScrapeDown",
                "GarminBriefingMissed",
                "GarminWeeklyMissed",
            },
        )

    def test_the_thresholds_are_the_documented_ones(self):
        self.assertIn("time() - garmin_last_run_success_timestamp_seconds > 6 * 3600", self.text)
        self.assertIn("increase(garmin_files_failed_total[6h]) > 0", self.text)
        self.assertIn(
            "garmin_api_key_expiry_timestamp_seconds - time() < 14 * 86400", self.text
        )
        self.assertIn('up{job="garmin"} == 0', self.text)

    def test_the_watch_rule_uses_48_hours_and_requires_the_collector_to_be_healthy(self):
        rule = self.text.split("GarminWatchNotSyncing", 1)[1].split("- alert:", 1)[0]
        self.assertIn("> 48 * 3600", rule)
        self.assertIn('kind="sleep"', rule)
        self.assertIn("garmin_last_run_success_timestamp_seconds < 6 * 3600", rule)

    def test_every_rule_has_a_severity_and_a_summary(self):
        self.assertEqual(self.text.count("severity:"), self.text.count("- alert:"))
        self.assertEqual(self.text.count("summary:"), self.text.count("- alert:"))


class WatchNotSyncingArithmeticTests(unittest.TestCase):
    """Would the rule stay quiet on a normal morning, and still fire when it should?"""

    THRESHOLD_H = 48

    def test_a_normal_morning_is_quiet(self):
        # 07:00 Pacific on a Tuesday; the newest night the collector has is
        # yesterday's, because last night uploads when the phone syncs.
        now = datetime(2026, 11, 24, 7, 0, tzinfo=PACIFIC)
        newest = date(2026, 11, 23)
        age = age_hours(now, newest)

        self.assertAlmostEqual(age, 39.0, places=6)
        self.assertLess(age, self.THRESHOLD_H)

    def test_the_old_36_hour_threshold_would_have_fired_every_morning(self):
        now = datetime(2026, 11, 24, 7, 0, tzinfo=PACIFIC)
        age = age_hours(now, date(2026, 11, 23))
        self.assertGreater(age, 36.0)  # the bug this replaced

    def test_two_missed_nights_do_fire(self):
        now = datetime(2026, 11, 24, 7, 0, tzinfo=PACIFIC)
        age = age_hours(now, date(2026, 11, 22))
        self.assertAlmostEqual(age, 63.0, places=6)
        self.assertGreater(age, self.THRESHOLD_H)

    def test_summer_time_does_not_flip_the_answer(self):
        # PDT is UTC-7, so UTC midnight is 17:00 the day before: the age becomes
        # 38 h instead of 39 h -- still well inside the 48 h window.
        now = datetime(2026, 7, 14, 7, 0, tzinfo=PACIFIC)
        age = age_hours(now, date(2026, 7, 13))
        self.assertAlmostEqual(age, 38.0, places=6)
        self.assertLess(age, self.THRESHOLD_H)

    def test_a_late_evening_with_the_night_present_is_quiet(self):
        # 23:00 and last night's sleep is in: its calendarDate is today, so the
        # age is 23:00 - 16:00 the day before = 31 h.
        now = datetime(2026, 11, 24, 23, 0, tzinfo=PACIFIC)
        age = age_hours(now, date(2026, 11, 24))
        self.assertAlmostEqual(age, 31.0, places=6)
        self.assertLess(age, self.THRESHOLD_H)

    def test_a_whole_missing_day_does_fire(self):
        # Same evening, but today's night never arrived: 55 h, outside the window.
        # That is a real problem (two nights in flight), not a morning artefact.
        now = datetime(2026, 11, 24, 23, 0, tzinfo=PACIFIC)
        age = age_hours(now, date(2026, 11, 23))
        self.assertAlmostEqual(age, 55.0, places=6)
        self.assertGreater(age, self.THRESHOLD_H)


class PromtoolTestFileTests(unittest.TestCase):
    """``garmin-rules.test.yml`` is validated by promtool on .227, not here.

    What *can* be checked without promtool: that the file is there, that it points
    at the right rule file, that it covers the three rules the phase promised, and
    that every annotation it expects appears **verbatim** in the rules file —
    promtool compares annotations exactly, so a one-character drift would fail on
    .227 with a confusing message.
    """

    def setUp(self) -> None:
        self.tests = RULE_TESTS.read_text(encoding="utf-8")
        self.rules = RULES.read_text(encoding="utf-8")

    def test_the_file_exists_and_loads_the_right_rules(self):
        self.assertIn("rule_files:", self.tests)
        self.assertIn("- garmin-rules.yml", self.tests)
        self.assertIn("evaluation_interval:", self.tests)

    def test_it_covers_the_three_promised_rules(self):
        for name in (
            "GarminWatchNotSyncing",
            "GarminCollectorStale",
            "GarminApiKeyExpiring",
        ):
            self.assertIn(f"alertname: {name}", self.tests, name)

    def test_every_expected_annotation_appears_verbatim_in_the_rules(self):
        expected = re.findall(r'^\s+(summary|description): "(.*)"$', self.tests, re.MULTILINE)
        self.assertGreaterEqual(len(expected), 6)  # 3 rules x (summary + description)
        for field, value in expected:
            self.assertIn(
                f'{field}: "{value}"',
                self.rules,
                f"{field} drifted from garmin-rules.yml: {value[:60]}...",
            )

    def test_it_asserts_both_quiet_and_firing(self):
        self.assertIn("exp_alerts: []", self.tests)      # the quiet cases
        self.assertIn("exp_alerts:\n          - exp_labels:", self.tests)  # firing
        # The 48 h boundary is the whole point of the watch rule.
        self.assertIn("eval_time: 40h", self.tests)      # 39 h in flight -> quiet
        self.assertIn("eval_time: 52h", self.tests)      # 51 h stale -> firing

    def test_the_verify_doc_runs_it(self):
        root = Path(__file__).resolve().parent.parent
        doc = (root / "docs" / "PHASE3_VERIFY.md").read_text(encoding="utf-8")
        self.assertIn("test rules /m/garmin-rules.test.yml", doc)
        # One version in the repo: the doc names the same promtool that CI downloads and
        # that .244 runs. Read from ci.yml rather than typed twice, so the two cannot
        # drift back apart.
        workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        version = re.search(r"^\s+version=(\d+\.\d+\.\d+)$", workflow, re.MULTILINE)
        self.assertIsNotNone(version, "ci.yml has no promtool version pin")
        self.assertIn(f"prom/prometheus:v{version.group(1)}", doc)


class InstallDocsTests(unittest.TestCase):
    """The .244 install path, as it actually is (learned 2026-11-24)."""

    def setUp(self) -> None:
        self.text = RULES.read_text(encoding="utf-8")

    def test_the_rules_file_lives_in_the_mounted_prometheus_directory(self):
        # The whole ./prometheus directory is bind-mounted, so no compose change.
        self.assertIn("/opt/docker/monitoring/prometheus/garmin-rules.yml", self.text)
        self.assertIn("/etc/prometheus/garmin-rules.yml", self.text)
        self.assertIn("scp -P 3142 monitoring/garmin-rules.yml alex@192.168.0.244:", self.text)

    def test_never_docker_cp(self):
        self.assertIn("Never `docker cp`", self.text)

    def test_the_reload_uses_the_lifecycle_endpoint_on_host_port_9091(self):
        self.assertIn("curl -X POST http://localhost:9091/-/reload", self.text)
        self.assertIn("--web.enable-lifecycle", self.text)
        self.assertIn("9090 belongs to Cockpit", self.text)
        self.assertNotIn("kill -HUP", self.text)

    def test_the_validation_uses_the_running_container(self):
        self.assertIn(
            "docker exec prometheus promtool check config /etc/prometheus/prometheus.yml",
            self.text,
        )

    def test_the_scrape_target_is_the_collector_on_227(self):
        self.assertIn("192.168.0.227:9466", self.text)
        self.assertIn("- job_name: garmin", self.text)


if __name__ == "__main__":
    unittest.main()


class WeeklyRuleTests(unittest.TestCase):
    """GarminWeeklyMissed: the same two-epoch comparison, one week at a time."""

    def setUp(self) -> None:
        self.text = RULES.read_text(encoding="utf-8")
        self.rule = self.text.split("GarminWeeklyMissed", 1)[1]

    def test_it_compares_the_last_send_to_this_weeks_window_start(self):
        self.assertIn("garmin_last_weekly_timestamp_seconds", self.rule)
        self.assertIn("garmin_weekly_window_start_timestamp_seconds", self.rule)
        self.assertIn("garmin_weekly_deadline_timestamp_seconds", self.rule)

    def test_the_comparison_is_not_inverted(self):
        # The Phase 6 trap, in one assertion: a send *after* the window opened is
        # success, so the alert fires when the last send is BEFORE it.
        index = self.rule.index("garmin_last_weekly_timestamp_seconds")
        self.assertIn("<", self.rule[index : index + 80])
        self.assertNotIn(">", self.rule[index : index + 80].split(")")[0])

    def test_no_time_zone_leaks_into_the_expression(self):
        expression = self.rule.split("expr:", 1)[1].split("for:", 1)[0]
        for token in ("hour(", "current_date", "now()", "America/"):
            self.assertNotIn(token, expression)

    def test_it_is_a_warning_with_both_annotations(self):
        self.assertIn("severity: warning", self.rule)
        self.assertIn("summary:", self.rule)
        self.assertIn("description:", self.rule)

    def test_the_promtool_cases_cover_both_seasons(self):
        cases = RULE_TESTS.read_text(encoding="utf-8")
        weekly = cases.split("weekly ------", 1)[1]
        self.assertIn("garmin_weekly_window_start_timestamp_seconds", weekly)
        # winter (02:00Z) and summer (01:00Z) openings of the same wall clock
        self.assertIn("values: '0x2000'", weekly)
        self.assertIn("values: '3600x2000'", weekly)
        # a send at 18:05, a week-old send, and an evaluation before the window
        self.assertIn("values: '300x2000'", weekly)
        self.assertIn("values: '-604800x2000'", weekly)
        self.assertIn("eval_time: 61200s", weekly)
