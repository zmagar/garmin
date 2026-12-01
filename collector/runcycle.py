"""One ``collector run`` cycle: a sync, then an incremental normalize.

The window is chosen, not given: ``min(today - 2 d, last successful sync - 1 d)``,
never older than ``today - 62 d``. ``today - 2 d`` is the Phase 1 refresh window
(the watch is still writing those nights); ``last success - 1 d`` closes the gap
when the collector has been down for longer than that; the 62-day cap stops a long
outage from turning into an accidental backfill.

A cycle holds the session-level collector lock (``pg_try_advisory_lock``) for its
whole duration, so a manual ``run`` and a scheduled one can never work at the same
time. What happens on a conflict depends on the caller: ``serve`` skips the slot
(and counts it in ``garmin_slots_skipped_total``), a manual command exits 1 at once.

Nothing here is retried inside a cycle -- the next scheduled slot is the retry.
The database is reached only through a *store* object (``collector.db.DbStateStore``
in production, an in-memory double in the tests), so the whole failure matrix is
unit-tested offline.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from garmin_personal_api import GarminPersonalApiError

from garmin.client import AuthError, ClientConfigError, TransportError

from . import db as _db
from .config import ConfigError, DbSettings
from .metrics import STAGE_NORMALIZE, STAGE_STATE, STAGE_SYNC
from .sync import SyncError

__all__ = [
    "BUSY_MESSAGE",
    "MAX_LOOKBACK_DAYS",
    "MIN_LOOKBACK_DAYS",
    "POLICY_FAIL",
    "POLICY_SKIP",
    "CycleResult",
    "StageOutcome",
    "SyncError",
    "choose_since",
    "local_now",
    "run_cycle",
]

log = logging.getLogger("collector.run")

#: The Phase 1 refresh window: the watch is still writing today's and yesterday's
#: files, so a cycle always re-reads at least that far back.
MIN_LOOKBACK_DAYS = 2

#: How far back a cycle may reach, so a long outage cannot become a backfill.
MAX_LOOKBACK_DAYS = 62

#: What to do when another collector job holds the lock. ``serve`` skips the slot;
#: a hand-run command refuses immediately instead of queueing behind a backfill.
POLICY_SKIP = "skip"
POLICY_FAIL = "fail"
BUSY_MESSAGE = "another collector job is running (scheduler or backfill); try again later"

#: Errors that mean "this stage cannot continue" (as opposed to a single file
#: Garmin refused, which is counted in ``failed=`` and does not stop the cycle).
#: ``DbError`` is what ``db.connect()`` raises when the database is unreachable,
#: and the driver's own errors are what the state queries raise -- without both,
#: a dead database would escape the state-stage branch entirely.
#: ``database_errors()`` is empty when psycopg is not installed, which keeps this
#: constant safe to build at import time.
_FATAL_ERRORS: tuple[type[BaseException], ...] = (
    ClientConfigError,
    AuthError,
    ConfigError,
    SyncError,
    TransportError,
    GarminPersonalApiError,
    OSError,
    _db.DbError,
    *_db.database_errors(),
)


def choose_since(
    today: date,
    last_successful_sync_date: date | None,
    *,
    floor_days: int = MIN_LOOKBACK_DAYS,
    cap_days: int = MAX_LOOKBACK_DAYS,
) -> date:
    """The first date this cycle re-reads.

    ``min(today - floor_days, last_successful_sync_date - 1 day)``, clamped so it
    is never earlier than ``today - cap_days``. A state date in the future (the
    clock moved back) is treated as today.
    """
    candidates = [today - timedelta(days=floor_days)]
    if last_successful_sync_date is not None:
        previous = min(last_successful_sync_date, today) - timedelta(days=1)
        candidates.append(previous)
    return max(today - timedelta(days=cap_days), min(candidates))


def _one_line(text: Any, limit: int = 300) -> str:
    return " ".join(str(text).split())[:limit]


def local_now() -> datetime:
    """Now, in the container's timezone (``TZ``), tz-aware."""
    return datetime.now().astimezone()


@dataclass(frozen=True)
class StageOutcome:
    """What one stage of a cycle did.

    ``ran`` says the stage started, ``fatal`` that it could not continue at all,
    ``failed_files`` what it counted in ``failed=``, ``stopped`` that a shutdown
    request interrupted it, ``changed_tables`` which tables normalize actually
    wrote (that is what decides whether a materialized view needs refreshing).
    """

    ran: bool = False
    fatal: bool = False
    failed_files: int = 0
    requests: int = 0
    written: int = 0
    runs: int = 0
    error: str | None = None
    stopped: bool = False
    changed_tables: frozenset[str] = frozenset()

    def text(self) -> str:
        if not self.ran:
            return "skipped"
        if self.fatal:
            return "fatal"
        if self.failed_files:
            return f"partial({self.failed_files})"
        return "ok"


@dataclass
class CycleResult:
    """The outcome of one cycle, and the numbers its summary line reports."""

    since: date | None = None
    sync: StageOutcome = field(default_factory=StageOutcome)
    normalize: StageOutcome | None = None
    #: The weather fetch and its own normalize pass; contained, never fatal.
    weather: StageOutcome | None = None
    #: The heat refit; contained, never fatal.
    heat: StageOutcome | None = None
    duration_s: float = 0.0
    stopped: bool = False
    busy_policy: str = POLICY_FAIL
    fatal_stage: str | None = None
    advance_to: date | None = None
    error: str | None = None
    #: Another collector job held the lock, so this cycle did nothing at all.
    busy: bool = False
    #: When this cycle counted as successful (persisted, so a restart can restore
    #: the gauge instead of leaving it at 0).
    success_at: datetime | None = None

    @property
    def success(self) -> bool:
        """No fatal error in any stage.

        Contained per-file failures still count as success here (that is what
        ``garmin_files_failed_total`` is for); the exit code is stricter.
        """
        if self.stopped or self.fatal_stage is not None:
            return False
        stages = [stage for stage in (self.sync, self.normalize) if stage is not None]
        return bool(stages) and all(stage.ran and not stage.fatal for stage in stages)

    @property
    def exit_code(self) -> int:
        """``0`` only when both stages ran and nothing failed, not even one file."""
        if self.busy:
            # The scheduler counts a skipped slot as normal; a hand-run command
            # must exit non-zero, because the user asked for work that did not run.
            return 0 if self.busy_policy == POLICY_SKIP else 1
        if self.stopped:
            return 0
        if self.fatal_stage is not None or self.normalize is None:
            return 1
        stages = (self.sync, self.normalize)
        clean = all(stage.ran and not stage.fatal and not stage.failed_files for stage in stages)
        return 0 if clean else 1

    def line(self) -> str:
        """One machine-readable summary line for stdout."""
        if self.busy:
            return f"run: skipped ({BUSY_MESSAGE}) exit={self.exit_code}"
        normalize = "skipped" if self.normalize is None else self.normalize.text()
        return (
            f"run: since={self.since} sync={self.sync.text()} "
            f"normalize={normalize} result={'ok' if self.success else 'failed'} "
            f"duration_s={self.duration_s:.1f} exit={self.exit_code}"
        )


@contextlib.contextmanager
def _default_store() -> Iterator[Any]:
    """Connect for one cycle; a fresh connection keeps a long-lived scheduler sane."""
    from . import db

    settings = DbSettings.from_env()
    with db.connect(settings) as conn:
        yield db.DbStateStore(conn, settings=settings)


def _default_client_factory(settings: Any) -> Callable[[], Any]:
    from garmin.client import GarminClient

    return lambda: GarminClient(
        api_key=settings.api_key,
        token_cache_file=settings.token_cache_file,
        spacing_s=settings.spacing_s,
        max_attempts=settings.max_attempts,
        timeout_s=settings.timeout_s,
    )


def run_cycle(
    *,
    settings: Any,
    metrics: Any,
    store_factory: Callable[[], Any] | None = None,
    sync_fn: Callable[..., Any] | None = None,
    normalize_fn: Callable[..., Any] | None = None,
    client_factory: Callable[[], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
    should_stop: Callable[[], bool] | None = None,
    busy_policy: str = POLICY_FAIL,
    zone_name: str | None = None,
) -> CycleResult:
    """Do one sync + normalize cycle and record everything it did.

    ``busy_policy`` decides what a lock conflict does: ``POLICY_SKIP`` (the
    scheduler) reports it so the slot can be counted and nothing else happens,
    ``POLICY_FAIL`` (a hand-run ``run``) exits 1 with :data:`BUSY_MESSAGE`.
    """
    if busy_policy not in (POLICY_SKIP, POLICY_FAIL):
        raise ValueError(f"unknown busy_policy {busy_policy!r}")
    clock = clock or local_now
    store_factory = store_factory or _default_store
    started = clock()
    result = CycleResult(busy_policy=busy_policy)
    try:
        try:
            with store_factory() as store:
                _cycle(store, settings=settings, metrics=metrics, result=result,
                       sync_fn=sync_fn, normalize_fn=normalize_fn,
                       client_factory=client_factory, today=started.date(),
                       clock=clock, should_stop=should_stop, zone_name=zone_name)
        except _FATAL_ERRORS as exc:
            # Could not even reach the database: no stage ran, which is its own
            # label so the cause is visible instead of looking like a hung cycle.
            metrics.count_failure(STAGE_STATE)
            result.fatal_stage = STAGE_STATE
            result.error = _one_line(exc)
            log.error("run: database unavailable: %s", result.error)
        return result
    finally:
        finished = clock()
        result.duration_s = max(0.0, (finished - started).total_seconds())
        if not result.busy:
            # A skipped slot is not an attempt: no cycle ran. `serve` counts it in
            # garmin_slots_skipped_total instead, and GarminCollectorStale stays
            # quiet because success does not advance either way.
            metrics.record_duration(result.duration_s)
            metrics.record_attempt(finished.timestamp())
            if result.success and result.success_at is not None:
                # Exactly the instant that was persisted, so the gauge and the
                # database cannot disagree after a restart.
                metrics.record_success(result.success_at.timestamp())


def _cycle(
    store: Any,
    *,
    settings: Any,
    metrics: Any,
    result: CycleResult,
    sync_fn: Callable[..., Any] | None,
    normalize_fn: Callable[..., Any] | None,
    client_factory: Callable[[], Any] | None,
    today: date,
    clock: Callable[[], datetime],
    should_stop: Callable[[], bool] | None,
    zone_name: str | None = None,
) -> None:
    """Steps 1-4 of a cycle, with a store that is already connected."""
    try:
        if not store.try_lock():
            # Another job (the other service, or a hand-run backfill) is working.
            result.busy = True
            log.warning("run: %s", BUSY_MESSAGE)
            return
    except _FATAL_ERRORS as exc:
        metrics.count_failure(STAGE_STATE)
        result.fatal_stage = STAGE_STATE
        result.error = _one_line(exc)
        log.error("run: cannot take the collector lock: %s", result.error)
        return

    try:
        _cycle_locked(
            store,
            settings=settings,
            metrics=metrics,
            result=result,
            sync_fn=sync_fn,
            normalize_fn=normalize_fn,
            client_factory=client_factory,
            today=today,
            clock=clock,
            should_stop=should_stop,
            zone_name=zone_name,
        )
    finally:
        # Session-level locks die with the connection, but an explicit release
        # keeps a reused connection from blocking the next job.
        try:
            store.unlock()
        except _FATAL_ERRORS as exc:  # pragma: no cover - connection already gone
            log.warning("run: cannot release the collector lock: %s", _one_line(exc))


def _cycle_locked(
    store: Any,
    *,
    settings: Any,
    metrics: Any,
    result: CycleResult,
    sync_fn: Callable[..., Any] | None,
    normalize_fn: Callable[..., Any] | None,
    client_factory: Callable[[], Any] | None,
    today: date,
    clock: Callable[[], datetime],
    should_stop: Callable[[], bool] | None,
    zone_name: str | None = None,
) -> None:
    """The cycle proper, with the collector lock already held."""
    if should_stop is not None and should_stop():
        result.stopped = True
        _persist_state(store=store, metrics=metrics, result=result, clock=clock)
        return

    try:
        state = store.read()
    except _FATAL_ERRORS as exc:
        metrics.count_failure(STAGE_STATE)
        result.fatal_stage = STAGE_STATE
        result.error = _one_line(exc)
        log.error("run: cannot read collector_state: %s", result.error)
        # No _persist_state here on purpose: if the state row cannot be read, the
        # write is going to fail for the same reason, and a second error per
        # cycle would only add noise.
        return

    since = choose_since(today, state.last_successful_sync_date)
    result.since = since
    log.info(
        "run: since=%s until=%s last_successful_sync=%s",
        since,
        today,
        state.last_successful_sync_date,
    )

    try:
        result.sync = _sync_stage(
            settings=settings,
            since=since,
            today=today,
            sync_fn=sync_fn,
            client_factory=client_factory,
            should_stop=should_stop,
        )
    except _FATAL_ERRORS as exc:  # pragma: no cover - _sync_stage catches these
        result.sync = StageOutcome(ran=True, fatal=True, error=_one_line(exc))
    metrics.count_api_requests(result.sync.requests)
    metrics.count_files_failed(result.sync.failed_files)
    if result.sync.fatal:
        metrics.count_failure(STAGE_SYNC)
        result.fatal_stage = STAGE_SYNC
        result.error = result.sync.error
    elif result.sync.failed_files:
        metrics.count_failure(STAGE_SYNC)
    if result.sync.stopped or result.sync.fatal:
        result.stopped = result.sync.stopped
        # The counters still have to survive a restart: a fatal sync increments
        # garmin_run_failures_total{stage="sync"}, and that increment is persisted
        # here rather than only living in the process.
        _persist_state(store=store, metrics=metrics, result=result, clock=clock)
        return

    try:
        result.normalize = _normalize_stage(
            store=store,
            settings=settings,
            normalize_fn=normalize_fn,
            should_stop=should_stop,
            zone_name=zone_name,
        )
    except _FATAL_ERRORS as exc:  # pragma: no cover - _normalize_stage catches these
        result.normalize = StageOutcome(ran=True, fatal=True, error=_one_line(exc))
    metrics.count_files_failed(result.normalize.failed_files)
    if result.normalize.fatal:
        metrics.count_failure(STAGE_NORMALIZE)
        result.fatal_stage = STAGE_NORMALIZE
        result.error = result.normalize.error
    elif result.normalize.failed_files:
        metrics.count_failure(STAGE_NORMALIZE)
    if result.normalize.stopped:
        result.stopped = True

    if not result.normalize.fatal:
        # Weather, then a weather-only normalize pass so files fetched in *this*
        # cycle reach the database before the views and the fit read them.
        result.weather = _weather_stage(
            store=store,
            settings=settings,
            today=today,
            metrics=metrics,
            should_stop=should_stop,
            zone_name=zone_name,
        )
        # Only when something was actually written: otherwise the first pass already
        # covered every file and a second walk would be pure cost.
        if result.weather.ran and not result.weather.stopped and result.weather.written:
            second = _normalize_stage(
                store=store,
                settings=settings,
                normalize_fn=normalize_fn,
                should_stop=should_stop,
                only=("weather",),
                zone_name=zone_name,
            )
            # StageOutcome is frozen (the Phase 6 lesson): build a new one rather than
            # mutating the stage that already succeeded.
            result.normalize = replace(
                result.normalize,
                changed_tables=frozenset(
                    set(result.normalize.changed_tables) | set(second.changed_tables)
                ),
                written=result.normalize.written + second.written,
                failed_files=result.normalize.failed_files + second.failed_files,
            )
        _refresh_views(store=store, result=result)
        result.heat = _heat_stage(store=store, metrics=metrics)
        _publish_latest_data(store=store, metrics=metrics)
        _publish_weather_metrics(store=store, metrics=metrics)

    # The window only narrows when the range itself was clean: with a contained
    # failure the next cycle re-reads the same days (free for files on disk), so
    # the bad one gets retried.
    if result.sync.ran and not result.sync.fatal and not result.sync.failed_files:
        result.advance_to = today

    _persist_state(store=store, metrics=metrics, result=result, clock=clock)


def _sync_stage(
    *,
    settings: Any,
    since: date,
    today: date,
    sync_fn: Callable[..., Any] | None,
    client_factory: Callable[[], Any] | None,
    should_stop: Callable[[], bool] | None,
) -> StageOutcome:
    """Fetch the window. A fatal error here ends the cycle before normalize."""
    if sync_fn is None:
        from .sync import sync as sync_fn  # local import: keeps offline imports light
    factory = client_factory or _default_client_factory(settings)
    requests = 0
    try:
        with factory() as client:
            try:
                stats = sync_fn(
                    client=client,
                    since=since,
                    until=today,
                    raw_dir=settings.raw_dir,
                    force=False,
                    refresh_days=settings.refresh_days,
                    page_limit=settings.page_limit,
                    today=today,
                    should_stop=should_stop,
                )
            finally:
                requests = int(getattr(client, "requests_made", 0) or 0)
    except _FATAL_ERRORS as exc:
        log.error("run: sync failed: %s", _one_line(exc))
        return StageOutcome(ran=True, fatal=True, error=_one_line(exc), requests=requests)
    return StageOutcome(
        ran=True,
        failed_files=int(getattr(stats, "failed", 0) or 0),
        requests=requests,
        written=int(getattr(stats, "written", 0) or 0),
        runs=int(getattr(stats, "runs", 0) or 0),
        stopped=bool(getattr(stats, "stopped", False)),
    )


def _normalize_stage(
    *,
    store: Any,
    settings: Any,
    normalize_fn: Callable[..., Any] | None,
    should_stop: Callable[[], bool] | None,
    only: tuple[str, ...] | None = None,
    zone_name: str | None = None,
) -> StageOutcome:
    """Load whatever is in ``raw/``; incremental, so it picks up this sync's files."""
    if normalize_fn is None:
        from .normalize import run as normalize_fn
    try:
        extra: dict[str, Any] = {}
        if only is not None:
            extra["only"] = only
        if zone_name:
            extra["zone"] = _zone(zone_name)
        stats = normalize_fn(
            sink=store.sink(),
            raw_dir=settings.raw_dir,
            watermark=store.normalize_watermark(),
            should_stop=should_stop,
            **extra,
        )
    except _FATAL_ERRORS as exc:
        log.error("run: normalize failed: %s", _one_line(exc))
        return StageOutcome(ran=True, fatal=True, error=_one_line(exc))
    return StageOutcome(
        ran=True,
        failed_files=int(getattr(stats, "failed", 0) or 0),
        written=int(getattr(stats, "rows", 0) or 0),
        stopped=bool(getattr(stats, "stopped", False)),
        changed_tables=frozenset(getattr(stats, "changed_by_table", None) or ()),
    )


def refresh_sleep_stage(
    *,
    store: Any,
    settings: Any,
    day: date,
    metrics: Any | None = None,
    client_factory: Callable[[], Any] | None = None,
    normalize_fn: Callable[..., Any] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> StageOutcome:
    """The morning check's data step: refresh this month's sleep, then normalize.

    One Garmin request for ``sleep_summaries``, one file rewritten, and the existing
    incremental normalize (the watermark selects exactly the file that was just
    written). ``store`` must already hold the collector lock -- callers run inside
    it, so a hand-run ``backfill`` and this cannot interleave.
    """
    from .sync import refresh_sleep_summaries

    factory = client_factory or _default_client_factory(settings)
    requests = 0
    try:
        with factory() as client:
            try:
                stats = refresh_sleep_summaries(
                    client=client, raw_dir=settings.raw_dir, day=day
                )
            finally:
                requests = int(getattr(client, "requests_made", 0) or 0)
    except _FATAL_ERRORS as exc:
        log.error("morning: sleep refresh failed: %s", _one_line(exc))
        if metrics is not None:
            metrics.count_api_requests(requests)
        return StageOutcome(ran=True, fatal=True, error=_one_line(exc), requests=requests)

    outcome = _normalize_stage(
        store=store, settings=settings, normalize_fn=normalize_fn, should_stop=should_stop
    )
    # StageOutcome is frozen: build a new one. (In-place += raised "cannot assign
    # to field 'requests'" on .227 on 2026-11-27 and every morning check died.)
    outcome = dataclasses.replace(
        outcome,
        requests=outcome.requests + requests,
        written=outcome.written + int(getattr(stats, "written", 0) or 0),
        failed_files=outcome.failed_files + int(getattr(stats, "failed", 0) or 0),
    )
    if metrics is not None:
        metrics.count_api_requests(outcome.requests)
        metrics.count_files_failed(outcome.failed_files)
    if not outcome.fatal:
        store.refresh_views(outcome.changed_tables)
    return outcome


def _zone(name: str) -> Any:
    """A tzinfo for reading weather files whose timestamps came back as local text."""
    from zoneinfo import ZoneInfo

    try:
        return ZoneInfo(name)
    except Exception:  # pragma: no cover - a bad zone name is a config error
        return None


def _weather_stage(
    *,
    store: Any,
    settings: Any,
    today: date,
    metrics: Any,
    should_stop: Callable[[], bool] | None,
    zone_name: str | None,
) -> StageOutcome:
    """Fetch the weather that is due. Contained: pending is normal, failure is not fatal."""
    from .config import WeatherSettings
    from .weather import run as weather_run

    try:
        conn = store.connection()
        stats = weather_run(
            conn=conn,
            settings=WeatherSettings.from_env(),
            raw_dir=settings.raw_dir,
            zone=_zone(zone_name or "UTC"),
            timezone_name=zone_name or "UTC",
            today=today,
            metrics=metrics,
            should_stop=should_stop,
        )
    except Exception as exc:  # contained on purpose: weather is enrichment
        log.error("run: weather failed: %s", _one_line(exc))
        return StageOutcome(ran=True, fatal=False, error=_one_line(exc))
    return StageOutcome(
        ran=True,
        failed_files=stats.failed + stats.rejected,
        requests=stats.requests,
        written=stats.fetched,
        stopped=bool(should_stop is not None and should_stop()),
    )


def _heat_stage(*, store: Any, metrics: Any) -> StageOutcome:
    """Refit the heat slope. Contained: the previous row stays if this fails."""
    from .heat import refit

    try:
        rows = refit(store.connection())
    except Exception as exc:  # contained on purpose: the last good slope stays
        log.error("run: heat fit failed: %s", _one_line(exc))
        return StageOutcome(ran=True, fatal=False, error=_one_line(exc))
    if metrics is not None and rows:
        metrics.restore_heat(rows)
    return StageOutcome(ran=True, written=len(rows))


def _publish_weather_metrics(*, store: Any, metrics: Any) -> None:
    """How many outdoor runs have no weather numbers right now."""
    if metrics is None:
        return
    try:
        with store.connection().cursor() as cur:
            cur.execute(
                "select count(*) from per_run_weather where weather_note is not null "
                "  and weather_note <> 'indoor'"
            )
            metrics.set_weather_missing(int(cur.fetchone()[0]))
    except Exception as exc:  # pragma: no cover - a metric must never break a cycle
        log.debug("run: cannot publish the weather gauge (%s)", type(exc).__name__)


def _refresh_views(*, store: Any, result: CycleResult) -> None:
    """Refresh the materialized views this normalize made stale.

    Not fatal: the rows are loaded and the views are only stale until the next
    refresh, so the cycle stays green and the error line names the fix
    (``collector refresh-views --force``).
    """
    stage = result.normalize
    if stage is None or stage.fatal or not stage.changed_tables:
        return
    try:
        store.refresh_views(stage.changed_tables)
    except _FATAL_ERRORS as exc:
        log.error(
            "run: cannot refresh the analysis views (run `collector refresh-views "
            "--force`): %s",
            _one_line(exc),
        )


def _publish_latest_data(*, store: Any, metrics: Any) -> None:
    """Publish the newest night and activity -- "collector broken" vs "watch stale"."""
    try:
        latest = store.latest_data()
    except _FATAL_ERRORS as exc:
        log.warning("run: cannot read the latest data timestamps: %s", _one_line(exc))
        return
    for kind, epoch in latest.items():
        metrics.set_latest_data(kind, epoch)


def _persist_state(
    *, store: Any, metrics: Any, result: CycleResult, clock: Callable[[], datetime]
) -> None:
    """Write the counter mirrors, the new window and the success time back.

    ``result.success_at`` is only set once the row is actually written, so the
    gauge in the ``finally`` cannot claim an instant the database does not know:
    after a restart the restored value must be the same number a scrape would have
    seen. A failed write therefore means no success stamp at all (and
    ``GarminCollectorStale`` firing is then the honest signal that the state row
    is unreachable).
    """
    success_at = clock() if result.success else None
    try:
        store.write(
            last_successful_sync_date=result.advance_to,
            counters=metrics.snapshot(),
            last_run_success_at=success_at,
        )
    except _FATAL_ERRORS as exc:
        log.error("run: cannot write collector_state: %s", _one_line(exc))
        return
    result.success_at = success_at


def describe_failures(result: CycleResult) -> Mapping[str, int]:
    """Per-stage failed-file counts, for logging in the CLI."""
    counts = {}
    for name, stage in (("sync", result.sync), ("normalize", result.normalize)):
        if stage is not None and stage.failed_files:
            counts[name] = stage.failed_files
    return counts
