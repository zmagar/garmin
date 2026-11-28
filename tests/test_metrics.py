"""Metrics against the **real** ``prometheus_client`` (never a fake).

Phase 2 shipped three bugs that fakes hid, so every behaviour that depends on a
third-party library also has a test that runs against that library. These skip
when it is not installed, and ``docs/PHASE3_VERIFY.md`` runs the suite inside the
image where "skipped" is a failure.

What a fake would have hidden and is pinned here: the exact exposition names
(``prometheus_client`` appends ``_total`` to a ``Counter``), the metric types, the
label values, that ``Counter.inc``/``Gauge.set`` are used the way the library
allows, that a second construction would raise ``Duplicated timeseries``, and the
registry-scoped ``generate_latest`` output.
"""

from __future__ import annotations

import importlib.util
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace

from collector import metrics as metrics_module
from collector.metrics import (
    BRIEFING_CHECK_RESULTS,
    BRIEFING_FALLBACK_REASONS,
    BRIEFING_SOURCES,
    DEFAULT_METRICS_PORT,
    LATEST_DATA_KINDS,
    STAGES,
    Metrics,
    MetricsUnavailable,
    utc_midnight_epoch,
)

HAVE_PROMETHEUS = importlib.util.find_spec("prometheus_client") is not None


def exposition(metrics: Metrics) -> str:
    """The /metrics text for this object's registry."""
    prometheus = metrics_module._prometheus()
    return prometheus.generate_latest(metrics._registry).decode("utf-8")


def sample_value(text: str, name: str, labels: str = "") -> float | None:
    """Value of one sample line, e.g. ``garmin_run_failures_total{stage="sync"}``."""
    wanted = f"{name}{labels}"
    for line in text.splitlines():
        if line.startswith(wanted + " "):
            return float(line.split(" ", 1)[1])
    return None


def sample_type(text: str, name: str) -> str | None:
    for line in text.splitlines():
        if line.startswith(f"# TYPE {name} "):
            return line.split()[-1]
    return None


@unittest.skipUnless(HAVE_PROMETHEUS, "prometheus_client is not installed here")
class MetricsExpositionTests(unittest.TestCase):
    def build(self, **kwargs) -> Metrics:
        prometheus = metrics_module._prometheus()
        return Metrics(registry=prometheus.CollectorRegistry(), **kwargs)

    def test_every_required_metric_exists_with_the_right_type(self):
        text = exposition(self.build())

        expected = {
            "garmin_last_run_success_timestamp_seconds": "gauge",
            "garmin_last_run_attempt_timestamp_seconds": "gauge",
            "garmin_run_duration_seconds": "gauge",
            "garmin_run_failures_total": "counter",
            "garmin_files_failed_total": "counter",
            "garmin_api_requests_total": "counter",
            "garmin_slots_skipped_total": "counter",
            "garmin_latest_data_timestamp_seconds": "gauge",
        }
        for name, kind in expected.items():
            self.assertEqual(sample_type(text, name), kind, name)

    def test_a_cycle_updates_the_gauges(self):
        metrics = self.build()
        metrics.record_attempt(1000.0)
        metrics.record_success(999.0)
        metrics.record_duration(42.5)
        text = exposition(metrics)

        self.assertEqual(sample_value(text, "garmin_last_run_attempt_timestamp_seconds"), 1000.0)
        self.assertEqual(sample_value(text, "garmin_last_run_success_timestamp_seconds"), 999.0)
        self.assertEqual(sample_value(text, "garmin_run_duration_seconds"), 42.5)

    def test_the_success_gauge_reads_zero_before_the_first_success(self):
        # This is the real library's behaviour and it is why the success time is
        # persisted: a label-less Gauge is exported as 0 from creation, not as an
        # absent series. Without `restore_success()` at startup,
        # GarminCollectorStale would fire after every restart.
        text = exposition(self.build())
        self.assertEqual(sample_value(text, "garmin_last_run_success_timestamp_seconds"), 0.0)

    def test_failures_are_labelled_per_stage(self):
        metrics = self.build()
        metrics.count_failure("sync")
        metrics.count_failure("sync")
        metrics.count_failure("normalize")
        metrics.count_failure("state")
        text = exposition(metrics)

        for stage in STAGES:
            expected = {"sync": 2.0, "normalize": 1.0, "state": 1.0}[stage]
            self.assertEqual(
                sample_value(text, "garmin_run_failures_total", f'{{stage="{stage}"}}'),
                expected,
                stage,
            )

    def test_an_unknown_stage_is_refused(self):
        with self.assertRaises(ValueError):
            self.build().count_failure("everything")

    def test_file_and_request_counters_accumulate(self):
        metrics = self.build()
        metrics.count_files_failed(3)
        metrics.count_files_failed(0)
        metrics.count_files_failed(-1)
        metrics.count_api_requests(7)
        metrics.count_slots_skipped(2)
        text = exposition(metrics)

        self.assertEqual(sample_value(text, "garmin_files_failed_total"), 3.0)
        self.assertEqual(sample_value(text, "garmin_api_requests_total"), 7.0)
        self.assertEqual(sample_value(text, "garmin_slots_skipped_total"), 2.0)

    def test_latest_data_is_labelled_by_kind(self):
        metrics = self.build()
        metrics.set_latest_data("sleep", 1.7e9)
        metrics.set_latest_data("activity", 1.8e9)
        text = exposition(metrics)

        self.assertEqual(
            sample_value(text, "garmin_latest_data_timestamp_seconds", '{kind="sleep"}'), 1.7e9
        )
        self.assertEqual(
            sample_value(text, "garmin_latest_data_timestamp_seconds", '{kind="activity"}'),
            1.8e9,
        )
        for kind in LATEST_DATA_KINDS:
            self.assertIsNotNone(sample_type(text, "garmin_latest_data_timestamp_seconds"), kind)

    def test_missing_data_leaves_the_series_untouched(self):
        metrics = self.build()
        metrics.set_latest_data("sleep", None)
        text = exposition(metrics)
        # No series at all: an empty database must not look like 1970.
        self.assertIsNone(
            sample_value(text, "garmin_latest_data_timestamp_seconds", '{kind="sleep"}')
        )

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(ValueError):
            self.build().set_latest_data("temperature", 1.0)


@unittest.skipUnless(HAVE_PROMETHEUS, "prometheus_client is not installed here")
class ApiKeyExpiryTests(unittest.TestCase):
    def build(self, **kwargs) -> Metrics:
        prometheus = metrics_module._prometheus()
        return Metrics(registry=prometheus.CollectorRegistry(), **kwargs)

    def test_the_gauge_is_absent_when_the_date_is_not_configured(self):
        text = exposition(self.build())
        self.assertIsNone(sample_type(text, "garmin_api_key_expiry_timestamp_seconds"))
        self.assertIsNone(sample_value(text, "garmin_api_key_expiry_timestamp_seconds"))

    def test_the_gauge_is_utc_midnight_of_the_configured_date(self):
        metrics = self.build(api_key_expires=date(2027, 1, 15))
        text = exposition(metrics)
        self.assertEqual(
            sample_value(text, "garmin_api_key_expiry_timestamp_seconds"),
            utc_midnight_epoch(date(2027, 1, 15)),
        )
        # 2027-01-15T00:00:00Z, not local midnight: 1799971200.
        self.assertEqual(utc_midnight_epoch(date(2027, 1, 15)), 1799971200.0)


@unittest.skipUnless(HAVE_PROMETHEUS, "prometheus_client is not installed here")
class CounterPersistenceTests(unittest.TestCase):
    def build(self) -> Metrics:
        prometheus = metrics_module._prometheus()
        return Metrics(registry=prometheus.CollectorRegistry())

    def test_counters_keep_their_value_across_a_restart(self):
        before = self.build()
        before.count_failure("sync")
        before.count_files_failed(4)
        before.count_api_requests(9)
        before.count_slots_skipped(1)
        snapshot = before.snapshot()
        self.assertEqual(
            snapshot,
            {
                "sync_failures": 1,
                "normalize_failures": 0,
                "state_failures": 0,
                "files_failed": 4,
                "api_requests": 9,
                "slots_skipped": 1,
            },
        )

        after = self.build()
        after.restore(snapshot)
        text = exposition(after)

        self.assertEqual(
            sample_value(text, "garmin_run_failures_total", '{stage="sync"}'), 1.0
        )
        self.assertEqual(sample_value(text, "garmin_files_failed_total"), 4.0)
        self.assertEqual(sample_value(text, "garmin_api_requests_total"), 9.0)
        self.assertEqual(sample_value(text, "garmin_slots_skipped_total"), 1.0)
        # ... and the mirror keeps counting from there.
        after.count_api_requests(2)
        self.assertEqual(after.snapshot()["api_requests"], 11)

    def test_restoring_nothing_changes_nothing(self):
        metrics = self.build()
        metrics.restore({})
        self.assertEqual(metrics.snapshot()["api_requests"], 0)

    def test_a_restart_restores_the_success_time(self):
        before = datetime(2026, 11, 24, 17, 17, 30, tzinfo=timezone.utc)
        after = self.build()
        after.restore_success(before)
        text = exposition(after)
        self.assertEqual(
            sample_value(text, "garmin_last_run_success_timestamp_seconds"),
            before.timestamp(),
        )

    def test_a_fresh_install_has_nothing_to_restore(self):
        metrics = self.build()
        metrics.restore_success(None)
        self.assertEqual(
            sample_value(
                exposition(metrics), "garmin_last_run_success_timestamp_seconds"
            ),
            0.0,
        )

    def test_the_default_registry_is_private_not_the_global_one(self):
        # prometheus_client.REGISTRY also carries python_info/process_* (version,
        # open fds, start time). The LAN endpoint must not publish them.
        metrics = Metrics()
        text = exposition(metrics)
        self.assertNotIn("python_info", text)
        self.assertNotIn("process_start_time_seconds", text)
        self.assertIn("garmin_last_run_attempt_timestamp_seconds", text)

    def test_a_second_construction_on_the_same_registry_is_a_loud_error(self):
        prometheus = metrics_module._prometheus()
        registry = prometheus.CollectorRegistry()
        Metrics(registry=registry)
        with self.assertRaises(ValueError):
            Metrics(registry=registry)


@unittest.skipUnless(HAVE_PROMETHEUS, "prometheus_client is not installed here")
class ServerTests(unittest.TestCase):
    def test_the_server_serves_the_registry(self):
        import urllib.request

        prometheus = metrics_module._prometheus()
        metrics = Metrics(registry=prometheus.CollectorRegistry())
        metrics.record_attempt(1234.0)
        # Port 0: the library picks a free one, and we ask the server which.
        server, _thread = metrics.start_server(0, addr="127.0.0.1")
        self.addCleanup(server.shutdown)
        try:
            port = server.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
                body = response.read().decode("utf-8")
            self.assertIn("garmin_last_run_attempt_timestamp_seconds 1234.0", body)
        finally:
            server.server_close()


@unittest.skipUnless(HAVE_PROMETHEUS, "prometheus_client is not installed here")
class BriefingMetricsTests(unittest.TestCase):
    """The briefing's numbers, and the restore that makes a restart invisible."""

    def setUp(self) -> None:
        prometheus = metrics_module._prometheus()
        self.metrics = Metrics(registry=prometheus.CollectorRegistry())

    def test_the_window_is_published_as_two_epochs(self):
        self.metrics.set_briefing_window(start_epoch=1800021600.0, deadline_epoch=1800038700.0)
        text = exposition(self.metrics)
        self.assertEqual(
            sample_value(text, "garmin_briefing_window_start_timestamp_seconds"),
            1800021600.0,
        )
        self.assertEqual(
            sample_value(text, "garmin_briefing_deadline_timestamp_seconds"), 1800038700.0
        )

    def test_a_send_records_the_source_the_timestamp_and_the_duration(self):
        self.metrics.record_briefing_llm_duration(0.812)
        self.metrics.record_briefing_sent("llm", 1800025200.0)
        text = exposition(self.metrics)
        self.assertEqual(
            sample_value(text, "garmin_briefings_sent_total", '{source="llm"}'), 1.0
        )
        self.assertEqual(
            sample_value(text, "garmin_last_briefing_timestamp_seconds"), 1800025200.0
        )
        self.assertAlmostEqual(
            sample_value(text, "garmin_briefing_llm_duration_seconds"), 0.812, places=6
        )

    def test_an_unknown_label_is_rejected_loudly(self):
        with self.assertRaises(ValueError):
            self.metrics.record_briefing_sent("cloud", 1.0)
        with self.assertRaises(ValueError):
            self.metrics.count_briefing_fallback("because")
        with self.assertRaises(ValueError):
            self.metrics.count_briefing_check("nonsense")

    def test_every_check_result_has_a_label(self):
        for result in BRIEFING_CHECK_RESULTS:
            self.metrics.count_briefing_check(result)
        text = exposition(self.metrics)
        for result in BRIEFING_CHECK_RESULTS:
            self.assertEqual(
                sample_value(text, "garmin_briefing_checks_total",
                             f'{{result="{result}"}}'), 1.0
            )

    def test_the_restore_reads_the_log(self):
        class Row:
            sent_by_source = {"template": 2, "llm": 3}
            fallbacks_by_reason = {"number": 1, "timeout": 2}
            last_sent_at = datetime(2026, 11, 26, 15, 5, tzinfo=timezone.utc)
            last_llm_ms = 812

        self.metrics.restore_briefing(Row())
        text = exposition(self.metrics)
        self.assertEqual(
            sample_value(text, "garmin_briefings_sent_total", '{source="template"}'), 2.0
        )
        self.assertEqual(
            sample_value(text, "garmin_briefings_sent_total", '{source="llm"}'), 3.0
        )
        self.assertEqual(
            sample_value(text, "garmin_briefing_llm_fallbacks_total", '{reason="number"}'),
            1.0,
        )
        self.assertEqual(
            sample_value(text, "garmin_briefing_llm_fallbacks_total", '{reason="timeout"}'),
            2.0,
        )
        self.assertAlmostEqual(
            sample_value(text, "garmin_briefing_llm_duration_seconds"), 0.812, places=6
        )
        # 2026-11-26T15:05Z, and not 0 -- which is what a fresh process would say.
        self.assertEqual(
            sample_value(text, "garmin_last_briefing_timestamp_seconds"), 1795705500.0
        )

    def test_restoring_nothing_leaves_the_zero_that_would_fire_the_rule(self):
        self.metrics.restore_briefing(None)
        text = exposition(self.metrics)
        self.assertEqual(
            sample_value(text, "garmin_last_briefing_timestamp_seconds"), 0.0
        )

    def test_the_weekly_window_is_published_as_two_epochs(self):
        self.metrics.set_weekly_window(start_epoch=1795399200.0, deadline_epoch=1795410900.0)
        text = exposition(self.metrics)
        self.assertEqual(
            sample_value(text, "garmin_weekly_window_start_timestamp_seconds"),
            1795399200.0,
        )
        self.assertEqual(
            sample_value(text, "garmin_weekly_deadline_timestamp_seconds"),
            1795410900.0,
        )

    def test_a_weekly_send_records_its_source_and_duration(self):
        self.metrics.record_weekly_sent("llm", 1795400000.0)
        self.metrics.count_weekly_fallback("number")
        self.metrics.record_weekly_llm_duration(1.25)
        text = exposition(self.metrics)
        self.assertEqual(
            sample_value(text, "garmin_last_weekly_timestamp_seconds"), 1795400000.0
        )
        self.assertEqual(sample_value(text, "garmin_weekly_llm_duration_seconds"), 1.25)
        self.assertIn('garmin_weeklies_sent_total{source="llm"} 1.0', text)
        self.assertIn('garmin_weekly_llm_fallbacks_total{reason="number"} 1.0', text)

    def test_unknown_weekly_labels_are_refused(self):
        for call in (
            lambda: self.metrics.record_weekly_sent("carrier-pigeon", 1.0),
            lambda: self.metrics.count_weekly_fallback("vibes"),
            lambda: self.metrics.count_weekly_check("waiting"),
        ):
            with self.assertRaises(ValueError):
                call()

    def test_the_weekly_numbers_are_restored_from_its_log(self):
        restored = SimpleNamespace(
            sent_by_source={"template": 2, "llm": 1},
            fallbacks_by_reason={"number": 1, "nonsense": 99},
            last_sent_at=datetime(2026, 11, 22, 18, 5, tzinfo=timezone.utc),
            last_llm_ms=1500,
        )
        self.metrics.restore_weekly(restored)
        text = exposition(self.metrics)
        self.assertIn('garmin_weeklies_sent_total{source="template"} 2.0', text)
        self.assertIn('garmin_weeklies_sent_total{source="llm"} 1.0', text)
        self.assertIn('garmin_weekly_llm_fallbacks_total{reason="number"} 1.0', text)
        self.assertNotIn("nonsense", text)
        self.assertEqual(
            sample_value(text, "garmin_last_weekly_timestamp_seconds"),
            datetime(2026, 11, 22, 18, 5, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual(sample_value(text, "garmin_weekly_llm_duration_seconds"), 1.5)

    def test_restoring_no_weekly_log_leaves_the_zero(self):
        self.metrics.restore_weekly(None)
        self.assertEqual(
            sample_value(exposition(self.metrics), "garmin_last_weekly_timestamp_seconds"),
            0.0,
        )

    def test_the_sources_and_reasons_are_the_documented_ones(self):
        self.assertEqual(BRIEFING_SOURCES, ("template", "llm"))
        self.assertEqual(
            BRIEFING_FALLBACK_REASONS,
            ("timeout", "http", "conn", "parse", "empty", "length", "light", "number",
             "refused"),
        )
        # The weekly reuses both sets by name, and has no "waiting" state.
        self.assertEqual(
            metrics_module.WEEKLY_CHECK_RESULTS,
            ("sent", "already_sent", "gave_up", "failed", "skipped_busy",
             "skipped_overrun"),
        )


class MetricsUnavailableTests(unittest.TestCase):
    def test_a_missing_library_is_reported_with_a_usable_message(self):
        if HAVE_PROMETHEUS:
            self.skipTest("prometheus_client is installed here")
        with self.assertRaises(MetricsUnavailable) as caught:
            Metrics()
        self.assertIn("prometheus-client", str(caught.exception))


class DefaultsTests(unittest.TestCase):
    def test_the_documented_defaults(self):
        self.assertEqual(DEFAULT_METRICS_PORT, 9466)
        self.assertEqual(STAGES, ("sync", "normalize", "state"))
        self.assertEqual(LATEST_DATA_KINDS, ("sleep", "activity"))


if __name__ == "__main__":
    unittest.main()
