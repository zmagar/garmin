"""Phase 1 sync: Garmin Personal API -> raw JSON + FIT store.

Layout under ``RAW_DIR`` (default ``raw``, mounted at ``/app/raw`` in the
container). Every range endpoint is stored on a fixed calendar-month grid, so a
given date always lands in the same file whichever ``--since`` asked for it::

    sleep_summaries/<YYYY-MM>.json   range endpoint, whole calendar month
    hrv_summaries/<YYYY-MM>.json     range endpoint, whole calendar month
    body_battery/<YYYY-MM>.json      range endpoint, whole calendar month
    daily_summaries/<YYYY-MM>.json   range endpoint, whole calendar month
    stress/<YYYY-MM>.json            range endpoint, whole calendar month
    activities/<YYYY-MM>.json        whole activity list for the month
    sleep/<date>.json                legacy, no longer fetched
    activity/<activity_id>.json      per-run detail
    fit/<activity_id>.fit            per-run FIT, unzipped from the ZIP

Fetch rules
-----------
Month files (the five range endpoints and ``activities``):

* the name is ``<YYYY-MM>`` and the file covers the 1st..last day of that month;
* a sync for ``[since, until]`` touches every month overlapping it, but never
  requests a date after ``today``: the end of the month is clipped to today;
* fetched when missing, and when ``--force`` is given;
* fetched while the month's clipped end is inside the last ``REFRESH_DAYS`` days
  (default 2, i.e. today and yesterday), because the watch is still writing
  those nights and activities;
* fetched once more after the month has ended when the stored file was written
  while the month was still open -- this is what fills in the final days of a
  month that was first fetched mid-month. The file's mtime is the marker: a
  refetch moves it past the month end, so this can only ever happen once;
* otherwise skipped without any HTTP request.

Per-day ``sleep/<date>.json`` is **legacy**: since Phase 3 the single-day sleep
endpoint is no longer fetched, because 54 nights on `.227` showed it is identical
to the ``sleep_summaries`` entry for the same date. ``normalize`` still reads any
files already on disk, and they still win over the summaries. Per-run files
(``activity/<id>.json``, ``fit/<id>.fit``) are immutable -- a run's detail and
FIT do not change once written, so only ``--force`` replaces them -- and a run is
only fetched when its own date is inside ``[since, until]``, not merely when its
month is in the plan.

Activity search is month-scoped: every month gets its own search call with
``startDate``/``endDate``, so a month's file is a stable, self-contained list.
A month is paged (``ACTIVITY_PAGE_LIMIT`` per request) only when a page comes
back full, and the pages are concatenated into that one file.

``stress`` is the one endpoint that will not take a 31-day range: it rejects
anything over 28 days with HTTP 400. Its month file is therefore built from two
requests -- the 1st..15th and the 16th..month end, both far below the limit --
whose day arrays are concatenated in date order. Either half failing means the
month file is not written, so it stays missing and is retried next run as a
single failed file (with ``--force`` it keeps whatever version is on disk).
"""

from __future__ import annotations

import io
import logging
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from garmin.client import HttpError

from .storage import atomic_write_bytes, atomic_write_json, read_json

__all__ = [
    "MonthSpan",
    "SyncStats",
    "month_end",
    "month_spans",
    "month_start",
    "one_line",
    "refresh_sleep_summaries",
    "sync",
]

log = logging.getLogger("collector.sync")

#: An activity is a run when its ``activityType.typeKey`` contains this fragment
#: (covers ``running``, ``trail_running`` and ``treadmill_running``).
RUN_TYPE_FRAGMENT = "running"

#: Safety stop for paging inside one month; the whole history is ~800 activities.
MAX_ITEMS_PER_FILE = 5000

#: Refuse to decompress a FIT member larger than this (a normal run is ~75 kB).
MAX_FIT_BYTES = 50 * 1024 * 1024

#: HTTP statuses that mean "this one file is unavailable", not "stop the run".
#: 401/403 (auth) and 429 (throttling) are deliberately absent: those must abort.
CONTAINED_STATUSES = frozenset({400, 404, 410, 422})

#: The stress endpoint refuses ranges longer than 28 days (29+ answers 400 with an
#: empty body), so one month is asked for as two halves meeting at this day.
STRESS_SPLIT_DAY = 16

RangeFetch = Callable[[Any, date, date], Any]


def _month_halves(start: date, end: date) -> list[tuple[date, date]]:
    """Split ``[start, end]`` into the <= 16-day halves the stress endpoint allows.

    A whole month becomes ``1st..15th`` and ``16th..end``; a month clipped before
    the 16th, or a window that starts in the second half, stays one request.
    """
    split = date(start.year, start.month, STRESS_SPLIT_DAY)
    if start >= split:
        return [(start, end)]
    halves = [(start, min(end, split - timedelta(days=1)))]
    if end >= split:
        halves.append((split, end))
    return halves


def _sorted_by_date(entries: list[Any]) -> list[Any]:
    """Return day entries in ``calendarDate`` order, when every entry has one."""
    stamps: list[str] = []
    for entry in entries:
        stamp = entry.get("calendarDate") if isinstance(entry, dict) else None
        if not isinstance(stamp, str) or len(stamp) < 10:
            return entries  # not the shape we expect: keep the API's own order
        stamps.append(stamp[:10])
    order = sorted(range(len(entries)), key=lambda index: stamps[index])
    return [entries[index] for index in order]


def _fetch_stress(client: Any, start: date, end: date) -> Any:
    """Fetch one month of stress and merge its halves into a single day array.

    ``stress`` rejects ranges over 28 days, so the month is requested as
    ``1st..15th`` and ``16th..end`` and the two arrays are concatenated in date
    order into the one ``stress/<YYYY-MM>.json``. Either half failing propagates
    out of here, so the month file is not written at all and the next run retries
    it as a single failed file.
    """
    merged: list[Any] = []
    for half_start, half_end in _month_halves(start, end):
        payload = client.stress(half_start, half_end)
        if not isinstance(payload, list):
            # Includes a null body: writing the other half alone would look like a
            # complete month and never be retried, so this fails the whole file.
            raise SyncError(
                f"stress {half_start}..{half_end} returned "
                f"{type(payload).__name__}, expected a list"
            )
        merged.extend(payload)
    return _sorted_by_date(merged)


#: (directory under RAW_DIR, fetch call taking (client, start, end), label)
RANGE_ENDPOINTS: tuple[tuple[str, RangeFetch, str], ...] = (
    ("sleep_summaries", lambda client, s, e: client.sleep_summaries(s, e), "sleep summaries"),
    ("hrv_summaries", lambda client, s, e: client.hrv_summaries(s, e), "hrv summaries"),
    ("body_battery", lambda client, s, e: client.body_battery(s, e), "body battery"),
    ("daily_summaries", lambda client, s, e: client.daily_summaries(s, e), "daily summaries"),
    ("stress", _fetch_stress, "stress"),
)


class SyncError(RuntimeError):
    """The data Garmin returned cannot be stored as-is."""


@dataclass
class SyncStats:
    """What one sync run did.

    ``failed`` counts individual files that Garmin refused (4xx) or returned in
    an unusable shape. Those are logged and skipped so one bad file cannot block
    the rest of the range; the run still exits non-zero.
    """

    written: int = 0
    skipped: int = 0
    runs: int = 0
    failed: int = 0
    #: Set when ``should_stop`` asked the run to give up between files (SIGTERM).
    stopped: bool = False


@dataclass(frozen=True)
class MonthSpan:
    """One calendar month's worth of a range endpoint.

    ``start``/``end`` are the month's own first and last day and decide the file
    name; ``request_end`` is ``end`` clipped to today and is what gets asked for.
    """

    start: date
    end: date
    request_end: date

    @property
    def name(self) -> str:
        """File name of this month, ``<YYYY-MM>.json``."""
        return f"{self.start:%Y-%m}.json"

    @property
    def label(self) -> str:
        """``YYYY-MM-DD..YYYY-MM-DD`` of the requested range, for log lines."""
        return f"{self.start}..{self.request_end}"


#: Returned by :func:`_guarded` when a single file was skipped after an error.
MISSING = object()


def month_start(day: date) -> date:
    """First day of ``day``'s month."""
    return day.replace(day=1)


def month_end(day: date) -> date:
    """Last day of ``day``'s month (handles leap Februaries)."""
    first = month_start(day)
    return (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def month_spans(since: date, until: date, today: date) -> Iterator[MonthSpan]:
    """Yield one :class:`MonthSpan` per month overlapping ``[since, until]``.

    Months are walked oldest first. The requested end is clipped to ``today`` so
    no future date is ever sent to Garmin; months that start after today are not
    planned at all.
    """
    if since > until:
        raise SyncError(f"--since {since} is after --until {until}")
    cursor = month_start(since)
    last_month = month_start(min(until, today))
    while cursor <= last_month:
        end = month_end(cursor)
        yield MonthSpan(start=cursor, end=end, request_end=min(end, today))
        cursor = (cursor + timedelta(days=32)).replace(day=1)


def _recent_window_start(today: date, refresh_days: int) -> date | None:
    """First date that counts as "recent", or ``None`` when the rule is off."""
    if refresh_days <= 0:
        return None
    return today - timedelta(days=refresh_days - 1)


def _written_before(path: Path, day: date) -> bool:
    """True when ``path`` was last written on or before ``day`` (local time).

    Used as the "this month was stored while it was still open" marker. An
    unreadable mtime counts as stale, so the file is simply refetched.
    """
    try:
        return date.fromtimestamp(path.stat().st_mtime) <= day
    except OSError:
        return True


def _decide_month(
    path: Path,
    *,
    span: MonthSpan,
    force: bool,
    today: date,
    refresh_days: int,
) -> tuple[bool, str]:
    """Return ``(should_fetch, reason)`` for one month file."""
    if force:
        return True, "forced"
    if not path.exists():
        return True, "missing"
    recent_start = _recent_window_start(today, refresh_days)
    if recent_start is not None and span.request_end >= recent_start:
        return True, "recent"
    if span.end < today and _written_before(path, span.end):
        # Stored while the month was still running: refetch once so the final
        # days are complete. The refetch stamps a fresh mtime, so this fires once.
        return True, "incomplete"
    return False, "exists"


def refresh_sleep_summaries(
    *, client: Any, raw_dir: Path | str, day: date, today: date | None = None
) -> SyncStats:
    """Re-read **this month's** sleep and HRV summaries: two requests, two files.

    This is what the 06:00-10:00 morning check runs while it waits for the watch to
    sync. Two reasons it is not a ``sync()`` call:

    * ``sync()`` walks five range endpoints per month plus the activity lists; the
      check needs exactly one request, every 15 minutes.
    * ``sync()``'s ``_decide_month()`` is allowed to answer ``exists`` and skip (for
      example with ``REFRESH_DAYS=0``), and the check must not depend on that.

    Everything else is the Phase 1 behaviour unchanged: the same file name, the same
    atomic write, the same freshly stamped mtime -- which is what keeps the
    "stored while the month was still open" rule firing once after the month ends,
    and what lets the next ``normalize`` see exactly this one file.
    """
    raw_dir = Path(raw_dir)
    today = day if today is None else today
    if day > today:
        raise SyncError(f"cannot refresh sleep for {day}: it is in the future")
    span = MonthSpan(start=month_start(day), end=month_end(day), request_end=min(day, today))
    stats = SyncStats()
    # Sleep AND HRV: the briefing sends as soon as last night's sleep lands, and HRV
    # lives in its own month file. Refreshing only sleep meant every briefing said
    # "No HRV" -- HRV arrived with the next :17 cycle, after the push (.227,
    # 2026-11-27..30). Two requests per check instead of one.
    for endpoint, fetch, label in (
        ("sleep_summaries", lambda: client.sleep_summaries(span.start, span.request_end), "sleep summaries"),
        ("hrv_summaries", lambda: client.hrv_summaries(span.start, span.request_end), "hrv summaries"),
    ):
        path = raw_dir / endpoint / span.name
        log.info("morning refresh: %s (%s)", path.relative_to(raw_dir), span.label)
        entries = _guarded(stats, f"{label} {span.label}", fetch)
        if entries is MISSING:
            continue
        _write_json(path, entries, stats, raw_dir, "morning check")
    return stats


def _stop_requested(should_stop: Callable[[], bool] | None, stats: SyncStats) -> bool:
    """True when a shutdown was requested; marks the stats so callers can tell."""
    if should_stop is None or not should_stop():
        return False
    if not stats.stopped:
        log.info("stop requested: ending sync after %d file(s)", stats.written)
        stats.stopped = True
    return True


def _decide_immutable(path: Path, *, force: bool) -> tuple[bool, str]:
    """Return ``(should_fetch, reason)`` for a per-run file (detail JSON, FIT)."""
    if force:
        return True, "forced"
    if not path.exists():
        return True, "missing"
    return False, "exists"


def _write_json(
    path: Path, payload: Any, stats: SyncStats, raw_dir: Path, reason: str
) -> None:
    atomic_write_json(path, payload)
    stats.written += 1
    log.info(
        "write %s (%d B, %s)",
        path.relative_to(raw_dir),
        path.stat().st_size,
        reason,
    )


def _write_bytes(
    path: Path, payload: bytes, stats: SyncStats, raw_dir: Path, reason: str
) -> None:
    atomic_write_bytes(path, payload)
    stats.written += 1
    log.info(
        "write %s (%d B, %s)",
        path.relative_to(raw_dir),
        path.stat().st_size,
        reason,
    )


def _skip(path: Path, stats: SyncStats, raw_dir: Path, reason: str) -> None:
    stats.skipped += 1
    log.info("skip %s (%s)", path.relative_to(raw_dir), reason)


def one_line(text: Any, limit: int = 200) -> str:
    """Collapse text to a single short line, for log lines and error messages."""
    if not text:
        return ""
    return " ".join(str(text).split())[:limit]


def _is_client_error(exc: HttpError) -> bool:
    """True for a 4xx that is about this one file.

    Auth failures (401/403) and throttling (429) are not contained: they are
    problems with the whole run, and swallowing them would keep hammering a
    server that is already refusing us.
    """
    return (exc.status_code or 0) in CONTAINED_STATUSES


def _guarded(stats: SyncStats, what: str, produce: Callable[[], Any]) -> Any:
    """Return ``produce()``, or ``MISSING`` if this one file failed.

    A 4xx for a single file (a night Garmin has no record of, a run without a
    downloadable ZIP) or an unusable payload is logged and counted instead of
    aborting the whole range, so the remaining files still get collected and the
    next run retries exactly the missing ones. A persistent 5xx still fails the
    run: the retry budget is already spent by the time we get here.
    """
    try:
        return produce()
    except HttpError as exc:
        if not _is_client_error(exc):
            raise
        stats.failed += 1
        log.error(
            "%s: HTTP %d, skipping this file (%s)",
            what,
            exc.status_code,
            one_line(exc.response_text),
        )
        return MISSING
    except SyncError as exc:
        stats.failed += 1
        log.error("%s: %s", what, exc)
        return MISSING


def _extract_fit(zip_bytes: bytes, activity_id: Any) -> bytes:
    """Return the FIT member of a Garmin activity ZIP.

    Any problem with the archive becomes a :class:`SyncError` so that one odd
    activity cannot abort a whole range; the decompressed size is capped while
    reading, so a wrong size in the ZIP header cannot blow up memory either.
    """
    if not isinstance(zip_bytes, (bytes, bytearray)):
        raise SyncError(
            f"activity {activity_id}: download is {type(zip_bytes).__name__}, not bytes"
        )
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            members = [n for n in archive.namelist() if n.lower().endswith(".fit")]
            if not members:
                raise SyncError(
                    f"activity {activity_id}: ZIP has no .fit member "
                    f"({len(archive.namelist())} entries)"
                )
            claimed = archive.getinfo(members[0]).file_size
            if claimed > MAX_FIT_BYTES:
                raise SyncError(
                    f"activity {activity_id}: FIT member claims {claimed} B, "
                    f"over the {MAX_FIT_BYTES} B limit"
                )
            chunks: list[bytes] = []
            total = 0
            with archive.open(members[0]) as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_FIT_BYTES:
                        raise SyncError(
                            f"activity {activity_id}: FIT member is over the "
                            f"{MAX_FIT_BYTES} B limit"
                        )
                    chunks.append(chunk)
            return b"".join(chunks)
    except SyncError:
        raise
    except (
        zipfile.BadZipFile,
        RuntimeError,
        NotImplementedError,
        OSError,
        EOFError,
        ValueError,
        TypeError,
        zlib.error,
    ) as exc:
        raise SyncError(
            f"activity {activity_id}: unusable ZIP ({type(exc).__name__}: {exc})"
        ) from None


def _activity_date(activity: dict[str, Any]) -> date | None:
    """Calendar date of an activity from its search-list row (local time first)."""
    for key in ("startTimeLocal", "startTimeGMT"):
        stamp = activity.get(key)
        if isinstance(stamp, str) and len(stamp) >= 10:
            try:
                return date.fromisoformat(stamp[:10])
            except ValueError:
                continue
    return None


def _activity_id(activity: dict[str, Any]) -> str | None:
    """Return the activity ID as a plain digit string, or ``None`` if unusable.

    The ID becomes a filename, so anything that is not a positive integer is
    rejected rather than trusted.
    """
    raw = activity.get("activityId")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw) if raw > 0 else None
    if isinstance(raw, str) and raw.isascii() and raw.isdecimal() and int(raw) > 0:
        return str(int(raw))
    return None


def _is_run(activity: dict[str, Any]) -> bool:
    activity_type = activity.get("activityType")
    if not isinstance(activity_type, dict):
        return False
    type_key = activity_type.get("typeKey")
    return isinstance(type_key, str) and RUN_TYPE_FRAGMENT in type_key.lower()


def _fetch_activity_list(
    client: Any,
    start: date,
    end: date,
    page_limit: int,
) -> list[Any]:
    """Fetch every page of the activity search for one month and concatenate them."""
    collected: list[Any] = []
    offset = 0
    while True:
        page = client.activities(offset=offset, limit=page_limit, start=start, end=end)
        if page is None:
            page = []
        if not isinstance(page, list):
            raise SyncError(
                f"activity search {start}..{end} offset={offset} returned "
                f"{type(page).__name__}, expected a list"
            )
        collected.extend(page)
        if len(page) < page_limit:
            return collected
        offset += page_limit
        if len(collected) >= MAX_ITEMS_PER_FILE:
            log.warning(
                "activity search %s..%s stopped at %d activities (safety cap)",
                start,
                end,
                len(collected),
            )
            return collected


def sync(
    *,
    client: Any,
    since: date,
    until: date,
    raw_dir: Path,
    force: bool = False,
    refresh_days: int = 2,
    page_limit: int = 20,
    today: date | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> SyncStats:
    """Fetch ``[since, until]`` from Garmin into ``raw_dir``. Re-running is safe."""
    if since > until:
        raise SyncError(f"--since {since} is after --until {until}")
    if page_limit < 1:
        raise SyncError("ACTIVITY_PAGE_LIMIT must be at least 1")

    today = today or date.today()
    if since > today:
        raise SyncError(f"--since {since} is in the future (today is {today})")

    raw_dir = Path(raw_dir)
    stats = SyncStats()
    plan = list(month_spans(since, until, today))
    # Everything date-scoped stops at today: Garmin has nothing for tomorrow.
    last_day = min(until, today)
    log.info(
        "sync %s..%s: %d month(s) per endpoint, refresh_days=%d, force=%s",
        since,
        until,
        len(plan),
        refresh_days,
        force,
    )
    if until > today:
        log.info("--until %s is in the future; using %s", until, today)

    # 1. Range endpoints, one file per month per endpoint.
    for span in plan:
        if _stop_requested(should_stop, stats):
            return stats
        for directory, fetch, label in RANGE_ENDPOINTS:
            path = raw_dir / directory / span.name
            should, reason = _decide_month(
                path,
                span=span,
                force=force,
                today=today,
                refresh_days=refresh_days,
            )
            if not should:
                _skip(path, stats, raw_dir, reason)
                continue
            payload = _guarded(
                stats,
                f"{label} {span.label}",
                lambda: fetch(client, span.start, span.request_end),
            )
            if payload is not MISSING:
                _write_json(path, payload, stats, raw_dir, reason)

    # 2. Activity lists per month, then detail + FIT for runs inside the window.
    #    (Per-day sleep was dropped in Phase 3: over 54 nights on .227 the
    #    per-day response and the summaries entry were identical field for
    #    field, so `raw/sleep/` is now read-only legacy -- `normalize` still
    #    prefers any file that is already there.)
    for span in plan:
        if _stop_requested(should_stop, stats):
            return stats
        path = raw_dir / "activities" / span.name
        should, reason = _decide_month(
            path,
            span=span,
            force=force,
            today=today,
            refresh_days=refresh_days,
        )
        if should:
            activities = _guarded(
                stats,
                f"activity list {span.label}",
                lambda: _fetch_activity_list(
                    client, span.start, span.request_end, page_limit
                ),
            )
            if activities is MISSING:
                continue
            _write_json(path, activities, stats, raw_dir, reason)
        else:
            _skip(path, stats, raw_dir, reason)
            try:
                activities = read_json(path)
            except (OSError, ValueError) as exc:
                raise SyncError(
                    f"cannot reuse {path} ({exc}); re-run with --force to refetch it"
                ) from None
            if not isinstance(activities, list):
                raise SyncError(f"{path} is not a JSON list; re-run with --force")

        for activity in activities:
            if _stop_requested(should_stop, stats):
                return stats
            if not isinstance(activity, dict):
                log.warning("non-object row in %s; ignored", path.relative_to(raw_dir))
                continue
            if not _is_run(activity):
                continue
            activity_date = _activity_date(activity)
            if activity_date is None or not (since <= activity_date <= last_day):
                continue
            activity_id = _activity_id(activity)
            if activity_id is None:
                stats.failed += 1
                log.error(
                    "run with an unusable activityId in %s; skipped",
                    path.relative_to(raw_dir),
                )
                continue
            _fetch_run(client, activity_id, stats, raw_dir, force)

    return stats


def _fetch_run(
    client: Any,
    activity_id: Any,
    stats: SyncStats,
    raw_dir: Path,
    force: bool,
) -> None:
    """Store one run's detail JSON and unzipped FIT (immutable once written)."""
    detail_path = raw_dir / "activity" / f"{activity_id}.json"
    should, reason = _decide_immutable(detail_path, force=force)
    if should:
        detail = _guarded(
            stats, f"detail {activity_id}", lambda: client.activity(activity_id)
        )
        if detail is not MISSING:
            _write_json(detail_path, detail, stats, raw_dir, reason)
    else:
        _skip(detail_path, stats, raw_dir, reason)

    fit_path = raw_dir / "fit" / f"{activity_id}.fit"
    should, reason = _decide_immutable(fit_path, force=force)
    if should:
        fit = _guarded(
            stats,
            f"fit {activity_id}",
            lambda: _extract_fit(client.activity_fit(activity_id), activity_id),
        )
        if fit is not MISSING:
            _write_bytes(fit_path, fit, stats, raw_dir, reason)
        # A contained failure on --force keeps whatever FIT was already stored.
        fit_stored = fit is not MISSING or fit_path.exists()
    else:
        _skip(fit_path, stats, raw_dir, reason)
        fit_stored = True  # already on disk
    if fit_stored:
        stats.runs += 1
