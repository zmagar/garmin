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
    "BRIEFING_CHECK_RESULTS",
    "BRIEFING_FALLBACK_REASONS",
    "BRIEFING_SOURCES",
    "DEFAULT_METRICS_PORT",
    "LATEST_DATA_KINDS",
    "Metrics",
    "MetricsUnavailable",
    "STAGE_NORMALIZE",
    "STAGE_STATE",
    "STAGE_SYNC",
    "STAGES",
    "WEEKLY_CHECK_RESULTS",
    "WEATHER_OUTCOMES",
]

log = logging.getLogger("collector.metrics")

#: Port the scheduler serves ``/metrics`` on. Overridable with ``METRICS_PORT``.
DEFAULT_METRICS_PORT = 9466

STAGE_SYNC = "sync"
STAGE_NORMALIZE = "normalize"
STAGE_STATE = "state"

#: Label values of ``garmin_weather_requests_total``: one per attempt.
WEATHER_OUTCOMES = ("fetched", "cached", "pending", "failed", "rejected")

#: Label values of ``garmin_briefings_sent_total``.
BRIEFING_SOURCES = ("template", "llm")
#: Label values of ``garmin_briefing_llm_fallbacks_total``.
BRIEFING_FALLBACK_REASONS = (
    "timeout",
    "http",
    "conn",
    "parse",
    "empty",
    "length",
    "light",
    "number",
    "refused",
)
#: Label values of ``garmin_briefing_checks_total``: the 15-minute tick's outcome.
BRIEFING_CHECK_RESULTS = (
    "waiting",
    "sent",
    "already_sent",
    "gave_up",
    "failed",
    "skipped_busy",
    "skipped_overrun",
)

#: Label values of ``garmin_weekly_checks_total``: the Sunday tick's outcome. The
#: weekly summary has no "waiting" state -- a week's data is in the database by the
#: time it is due.
WEEKLY_CHECK_RESULTS = (
    "sent",
    "already_sent",
    "gave_up",
    "failed",
    "skipped_busy",
    "skipped_overrun",
)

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

        self._last_briefing = gauge(
            "garmin_last_briefing_timestamp_seconds",
            "When the last briefing was sent (epoch seconds). Restored from "
            "briefing_log, because a label-less Gauge reads 0 until it is set and 0 "
            "would fire GarminBriefingMissed after every restart.",
            registry=self._registry,
        )
        self._briefing_window_start = gauge(
            "garmin_briefing_window_start_timestamp_seconds",
            "Today's 06:00 local, as epoch seconds. The briefing-missed rule compares "
            "the last send against this, so PromQL never has to know a time zone.",
            registry=self._registry,
        )
        self._briefing_deadline = gauge(
            "garmin_briefing_deadline_timestamp_seconds",
            "Today's 10:45 local, as epoch seconds: the deadline the missed-briefing "
            "rule counts from. 18:45 UTC in PST, 17:45 UTC in PDT.",
            registry=self._registry,
        )
        self._briefings_sent = counter(
            "garmin_briefings_sent",
            "Briefings sent, by the text that was sent.",
            ["source"],
            registry=self._registry,
        )
        self._briefing_fallbacks = counter(
            "garmin_briefing_llm_fallbacks",
            "Model replies thrown away in favour of the template, by reason.",
            ["reason"],
            registry=self._registry,
        )
        self._briefing_llm_duration = gauge(
            "garmin_briefing_llm_duration_seconds",
            "How long the last Ollama call took, in seconds.",
            registry=self._registry,
        )
        self._briefing_checks = counter(
            "garmin_briefing_checks",
            "Morning checks run, by outcome. Not persisted: it is a liveness signal "
            "for this process, so a restart correctly starts a new morning.",
            ["result"],
            registry=self._registry,
        )

        self._last_weekly = gauge(
            "garmin_last_weekly_timestamp_seconds",
            "When the last weekly summary was sent (epoch seconds). Restored from "
            "weekly_log, because a label-less Gauge reads 0 until it is set and 0 "
            "would fire GarminWeeklyMissed after every restart.",
            registry=self._registry,
        )
        self._weekly_window_start = gauge(
            "garmin_weekly_window_start_timestamp_seconds",
            "This Sunday's 18:00 local, as epoch seconds. The weekly-missed rule "
            "compares the last send against this, so PromQL never has to know a "
            "time zone.",
            registry=self._registry,
        )
        self._weekly_deadline = gauge(
            "garmin_weekly_deadline_timestamp_seconds",
            "This Sunday's 21:15 local, as epoch seconds: the deadline the "
            "missed-weekly rule counts from. 05:15 UTC Monday in PST, 04:15 UTC in "
            "PDT.",
            registry=self._registry,
        )
        self._weeklies_sent = counter(
            "garmin_weeklies_sent",
            "Weekly summaries sent, by the text that was sent.",
            ["source"],
            registry=self._registry,
        )
        self._weekly_fallbacks = counter(
            "garmin_weekly_llm_fallbacks",
            "Weekly model replies thrown away in favour of the template, by reason.",
            ["reason"],
            registry=self._registry,
        )
        self._weekly_llm_duration = gauge(
            "garmin_weekly_llm_duration_seconds",
            "How long the last weekly Ollama call took, in seconds.",
            registry=self._registry,
        )
        self._weekly_checks = counter(
            "garmin_weekly_checks",
            "Weekly checks run, by outcome. Not persisted: it is a liveness signal "
            "for this process, so a restart correctly starts a new week.",
            ["result"],
            registry=self._registry,
        )

        self._weather_requests = counter(
            "garmin_weather_requests",
            "Weather requests made, by what came back. pending means the archive does "
            "not have that month yet (retried after weather_retry_after_hours).",
            ["outcome"],
            registry=self._registry,
        )
        self._weather_missing = gauge(
            "garmin_weather_missing",
            "Outdoor runs with no weather numbers right now (pending data, no position "
            "or partial coverage).",
            registry=self._registry,
        )
        self._heat_slope = gauge(
            "garmin_heat_slope",
            "The fitted heat slope per metric, in metric units per degree Celsius of "
            "dew point (negative = heat costs). Restored from heat_fit at startup.",
            ["metric"],
            registry=self._registry,
        )
        self._heat_active = gauge(
            "garmin_heat_adjustment_active",
            "1 when the heat adjustment passed its gate for this metric, else 0. "
            "Restored from heat_fit: 0 is a meaningful value, not an absent one.",
            ["metric"],
            registry=self._registry,
        )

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

    def set_briefing_window(self, *, start_epoch: float, deadline_epoch: float) -> None:
        """Publish today's window: the 06:00 that opens it and the 10:45 deadline."""
        self._briefing_window_start.set(start_epoch)
        self._briefing_deadline.set(deadline_epoch)

    def record_briefing_sent(self, source: str, epoch: float) -> None:
        if source not in BRIEFING_SOURCES:
            raise ValueError(f"unknown briefing source {source!r}")
        self._briefings_sent.labels(source=source).inc()
        self._last_briefing.set(epoch)

    def count_briefing_fallback(self, reason: str) -> None:
        if reason not in BRIEFING_FALLBACK_REASONS:
            raise ValueError(f"unknown briefing fallback reason {reason!r}")
        self._briefing_fallbacks.labels(reason=reason).inc()

    def record_briefing_llm_duration(self, seconds: float) -> None:
        self._briefing_llm_duration.set(max(0.0, seconds))

    def count_briefing_check(self, result: str) -> None:
        if result not in BRIEFING_CHECK_RESULTS:
            raise ValueError(f"unknown briefing check result {result!r}")
        self._briefing_checks.labels(result=result).inc()

    def set_weekly_window(self, *, start_epoch: float, deadline_epoch: float) -> None:
        """Publish this week's window: the 18:00 that opens it and the 21:15 deadline."""
        self._weekly_window_start.set(start_epoch)
        self._weekly_deadline.set(deadline_epoch)

    def record_weekly_sent(self, source: str, epoch: float) -> None:
        if source not in BRIEFING_SOURCES:
            raise ValueError(f"unknown weekly source {source!r}")
        self._weeklies_sent.labels(source=source).inc()
        self._last_weekly.set(epoch)

    def count_weekly_fallback(self, reason: str) -> None:
        if reason not in BRIEFING_FALLBACK_REASONS:
            raise ValueError(f"unknown weekly fallback reason {reason!r}")
        self._weekly_fallbacks.labels(reason=reason).inc()

    def record_weekly_llm_duration(self, seconds: float) -> None:
        self._weekly_llm_duration.set(max(0.0, seconds))

    def count_weekly_check(self, result: str) -> None:
        if result not in WEEKLY_CHECK_RESULTS:
            raise ValueError(f"unknown weekly check result {result!r}")
        self._weekly_checks.labels(result=result).inc()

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

    def restore_briefing(self, metrics: Any) -> None:
        """Re-apply the briefing numbers after a restart, from ``briefing_log``.

        The log is the counter: one row per day, so ``count(*) where status='sent'``
        is exactly what this process would have counted, and a fallback is a row
        whose ``error`` starts with ``llm:``. ``--force`` resends the same row, so a
        restart counts rows rather than sends -- a testing-only path.
        """
        if metrics is None:
            return
        for source, count in getattr(metrics, "sent_by_source", {}).items():
            if source in BRIEFING_SOURCES and count:
                self._briefings_sent.labels(source=source).inc(int(count))
        for reason, count in getattr(metrics, "fallbacks_by_reason", {}).items():
            if reason in BRIEFING_FALLBACK_REASONS and count:
                self._briefing_fallbacks.labels(reason=reason).inc(int(count))
        last_sent = getattr(metrics, "last_sent_at", None)
        if last_sent is not None:
            if last_sent.tzinfo is None:
                last_sent = last_sent.replace(tzinfo=timezone.utc)
            self._last_briefing.set(last_sent.timestamp())
        llm_ms = getattr(metrics, "last_llm_ms", None)
        if llm_ms is not None:
            self._briefing_llm_duration.set(max(0.0, int(llm_ms) / 1000.0))

    def count_weather_request(self, outcome: str) -> None:
        if outcome not in WEATHER_OUTCOMES:
            raise ValueError(f"unknown weather outcome {outcome!r}")
        self._weather_requests.labels(outcome=outcome).inc()

    def set_weather_missing(self, count: int) -> None:
        self._weather_missing.set(max(0, int(count)))

    def set_heat(self, metric: str, *, slope: float, active: bool) -> None:
        self._heat_slope.labels(metric=metric).set(slope)
        self._heat_active.labels(metric=metric).set(1.0 if active else 0.0)

    def restore_weather(self, counts: Any) -> None:
        """Re-apply the weather counters from ``weather_request_log``."""
        if counts is None:
            return
        for outcome, count in dict(counts).items():
            if outcome in WEATHER_OUTCOMES and count:
                self._weather_requests.labels(outcome=outcome).inc(int(count))

    def restore_heat(self, rows: Any) -> None:
        """Publish the slopes and gate states already stored in ``heat_fit``."""
        if rows is None:
            return
        for row in rows:
            if isinstance(row, dict):
                self.set_heat(
                    str(row["metric"]), slope=float(row["slope"]),
                    active=bool(row["gate_on"]),
                )
            else:
                self.set_heat(
                    str(row.metric), slope=float(row.slope), active=bool(row.gate_on)
                )

    def restore_weekly(self, metrics: Any) -> None:
        """Re-apply the weekly numbers after a restart, from ``weekly_log``.

        The same reasoning as :meth:`restore_briefing`: the log is the counter, so
        ``count(*) where status='sent'`` is what this process would have counted.
        """
        if metrics is None:
            return
        for source, count in getattr(metrics, "sent_by_source", {}).items():
            if source in BRIEFING_SOURCES and count:
                self._weeklies_sent.labels(source=source).inc(int(count))
        for reason, count in getattr(metrics, "fallbacks_by_reason", {}).items():
            if reason in BRIEFING_FALLBACK_REASONS and count:
                self._weekly_fallbacks.labels(reason=reason).inc(int(count))
        last_sent = getattr(metrics, "last_sent_at", None)
        if last_sent is not None:
            if last_sent.tzinfo is None:
                last_sent = last_sent.replace(tzinfo=timezone.utc)
            self._last_weekly.set(last_sent.timestamp())
        llm_ms = getattr(metrics, "last_llm_ms", None)
        if llm_ms is not None:
            self._weekly_llm_duration.set(max(0.0, int(llm_ms) / 1000.0))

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
