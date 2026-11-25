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

from collector import metrics as metrics_module
from collector.metrics import (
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
