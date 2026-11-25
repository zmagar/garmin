"""Prometheus metrics for the collector.

One object, ``Metrics``, owns the prometheus objects **and** an integer mirror of
every counter. The mirror is what makes counters survive a restart: ``serve``
reads ``collector_state``, calls :meth:`Metrics.restore` (which does
``counter.inc(stored)``), and writes :meth:`Metrics.snapshot` back after every
cycle. ``rate()`` and ``increase()`` therefore never see a spurious reset.

``prometheus_client`` is imported on demand, so the rest of the package — and the
offline test suite — works without it; constructing ``Metrics`` without the
library installed raises :class:`MetricsUnavailable` with a one-line message.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, datetime, timezone
from typing import Any

__all__ = [
    "DEFAULT_METRICS_PORT",
    "LATEST_DATA_KINDS",
    "Metrics",
    "MetricsUnavailable",
    "STAGE_NORMALIZE",
    "STAGE_STATE",
    "STAGE_SYNC",
    "STAGES",
]

log = logging.getLogger("collector.metrics")

#: Port the scheduler serves ``/metrics`` on. Overridable with ``METRICS_PORT``.
DEFAULT_METRICS_PORT = 9466

STAGE_SYNC = "sync"
STAGE_NORMALIZE = "normalize"
STAGE_STATE = "state"

#: Label values of ``garmin_run_failures_total``; ``state`` means the database
#: itself could not be read, so no data stage even started.
STAGES: tuple[str, ...] = (STAGE_SYNC, STAGE_NORMALIZE, STAGE_STATE)

#: Label values of ``garmin_latest_data_timestamp_seconds``.
LATEST_DATA_KINDS: tuple[str, ...] = ("sleep", "activity")

#: Counter mirror keys, in the order of ``collector_state``'s columns.
_COUNTER_KEYS: tuple[str, ...] = (
    "sync_failures",
    "normalize_failures",
    "state_failures",
    "files_failed",
    "api_requests",
    "slots_skipped",
)


class MetricsUnavailable(RuntimeError):
    """``prometheus_client`` is not installed, so no metrics can be recorded."""


def _prometheus() -> Any:
    """Import ``prometheus_client`` on demand, with a message naming the fix."""
    try:
        import prometheus_client
    except ImportError:  # pragma: no cover - only without the dependency
        raise MetricsUnavailable(
            "prometheus_client is not installed, so metrics are unavailable "
            "(pip install prometheus-client, or run inside the collector image)"
        ) from None
    return prometheus_client


def utc_midnight_epoch(value: date) -> float:
    """Epoch seconds of ``value`` at 00:00 UTC.

    Dates (``GARMIN_API_KEY_EXPIRES``, ``sleep_daily.date``) are pinned to UTC on
    purpose: the same date must produce the same timestamp whatever the container
    timezone is.
    """
    return datetime(
        value.year, value.month, value.day, tzinfo=timezone.utc
    ).timestamp()


class Metrics:
    """The collector's metrics, plus the counter mirrors that persist them."""

    def __init__(
        self,
        *,
        registry: Any = None,
        api_key_expires: date | None = None,
    ) -> None:
        prometheus = _prometheus()
        # A private registry, not prometheus_client.REGISTRY: the default one also
        # carries python_info/process_* (interpreter version, open file
        # descriptors, start time), which nothing here needs and which would
        # publish host fingerprinting on a LAN endpoint.
        self._registry = prometheus.CollectorRegistry() if registry is None else registry
        self._prometheus = prometheus

        gauge = prometheus.Gauge
        counter = prometheus.Counter
        self._last_success = gauge(
            "garmin_last_run_success_timestamp_seconds",
            "End of the last cycle with no fatal error in any stage (epoch seconds). "
            "0 until the first success after a fresh install.",
            registry=self._registry,
        )
        self._last_attempt = gauge(
            "garmin_last_run_attempt_timestamp_seconds",
            "End of the last cycle, successful or not (epoch seconds).",
            registry=self._registry,
        )
        self._duration = gauge(
            "garmin_run_duration_seconds",
            "How long the last cycle took, in seconds.",
            registry=self._registry,
        )
        # prometheus_client appends _total to a Counter, so the name passed here
        # is the base name and the exposition carries ..._total.
        self._failures = counter(
            "garmin_run_failures",
            "Cycles that failed, by stage.",
            ["stage"],
            registry=self._registry,
        )
        self._files_failed = counter(
            "garmin_files_failed",
            "Individual files counted in a run's failed= total.",
            registry=self._registry,
        )
        self._api_requests = counter(
            "garmin_api_requests",
            "HTTP requests sent to the Garmin Personal API.",
            registry=self._registry,
        )
        self._slots_skipped = counter(
            "garmin_slots_skipped",
            "Scheduled slots skipped because the previous cycle was still running.",
            registry=self._registry,
        )
        self._latest_data = gauge(
            "garmin_latest_data_timestamp_seconds",
            "Newest data in the database, by kind (epoch seconds).",
            ["kind"],
            registry=self._registry,
        )
        # Created only when the date is configured: with no series at all, the
        # "expires soon" rule cannot fire on a 0.
        self._api_key_expiry = None
        if api_key_expires is not None:
            self._api_key_expiry = gauge(
                "garmin_api_key_expiry_timestamp_seconds",
                "Garmin Personal API key expiry from GARMIN_API_KEY_EXPIRES "
                "(epoch seconds).",
                registry=self._registry,
            )
            self._api_key_expiry.set(utc_midnight_epoch(api_key_expires))

        self._mirrors: dict[str, int] = {name: 0 for name in _COUNTER_KEYS}

    # -- recording ---------------------------------------------------------

    def record_attempt(self, epoch: float) -> None:
        """End of a cycle, whatever happened."""
        self._last_attempt.set(epoch)

    def record_success(self, epoch: float) -> None:
        """End of a cycle with no fatal error in any stage."""
        self._last_success.set(epoch)

    def record_duration(self, seconds: float) -> None:
        self._duration.set(max(0.0, seconds))

    def count_failure(self, stage: str) -> None:
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage!r}; expected one of {STAGES}")
        self._failures.labels(stage=stage).inc()
        self._mirrors[f"{stage}_failures"] += 1

    def count_files_failed(self, count: int) -> None:
        if count <= 0:
            return
        self._files_failed.inc(count)
        self._mirrors["files_failed"] += int(count)

    def count_api_requests(self, count: int) -> None:
        if count <= 0:
            return
        self._api_requests.inc(count)
        self._mirrors["api_requests"] += int(count)

    def count_slots_skipped(self, count: int = 1) -> None:
        if count <= 0:
            return
        self._slots_skipped.inc(count)
        self._mirrors["slots_skipped"] += int(count)

    def set_latest_data(self, kind: str, epoch: float | None) -> None:
        """Publish the newest data of ``kind``; ``None`` leaves the series alone."""
        if kind not in LATEST_DATA_KINDS:
            raise ValueError(f"unknown kind {kind!r}; expected one of {LATEST_DATA_KINDS}")
        if epoch is None:
            return
        self._latest_data.labels(kind=kind).set(epoch)

    # -- persistence -------------------------------------------------------

    def snapshot(self) -> dict[str, int]:
        """The counters as absolute values, ready for ``collector_state``."""
        return dict(self._mirrors)

    def restore_success(self, when: datetime | None) -> None:
        """Re-apply the persisted success time after a restart.

        Needed because a label-less Gauge is exported as **0**, not as "absent",
        from the moment it is created: without this, a restart would read as
        1970 and ``GarminCollectorStale`` would fire before the first cycle.
        Only a truly fresh install (no state row) reads 0.
        """
        if when is None:
            return
        if when.tzinfo is None:
            # A timestamptz always comes back aware; a naive value would silently
            # be read as local time and skew the alert by the UTC offset.
            when = when.replace(tzinfo=timezone.utc)
        self._last_success.set(when.timestamp())

    def restore(self, counters: Mapping[str, int]) -> None:
        """Re-apply persisted counter values after a restart."""
        for stage in STAGES:
            self._add(stage, self._failures.labels(stage=stage), counters.get(f"{stage}_failures"))
        self._add("files_failed", self._files_failed, counters.get("files_failed"))
        self._add("api_requests", self._api_requests, counters.get("api_requests"))
        self._add("slots_skipped", self._slots_skipped, counters.get("slots_skipped"))

    def _add(self, key: str, metric: Any, stored: int | None) -> None:
        value = int(stored or 0)
        if value <= 0:
            return
        metric.inc(value)
        self._mirrors[key] = value

    # -- serving -----------------------------------------------------------

    def start_server(
        self, port: int = DEFAULT_METRICS_PORT, addr: str = "0.0.0.0"
    ) -> tuple[Any, Any]:
        """Serve ``/metrics`` in a background thread (the library's own server).

        Returns the library's ``(server, thread)`` pair; the caller ignores it in
        production and uses it to find the port when started with ``port=0``.

        It binds ``0.0.0.0`` **inside the container**, which is required for
        Docker's port publishing to reach it. The LAN-only exposure comes from
        ``docker-compose.yml`` (``192.168.0.227:9466:9466``) and nothing else --
        if you ever run ``python -m collector serve`` on a host directly, that
        host's every interface serves ``/metrics``.
        """
        server, thread = self._prometheus.start_http_server(
            port, addr=addr, registry=self._registry
        )
        log.info(
            "metrics: serving on %s:%d", addr, server.server_address[1]
        )
        return server, thread
