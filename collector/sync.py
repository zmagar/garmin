"""Phase 1 sync: Garmin Personal API -> raw JSON + FIT store.

Layout under ``RAW_DIR`` (default ``raw``, mounted at ``/app/raw`` in the
container)::

    sleep_summaries/<start>_<end>.json   range endpoint, <= 28-day chunk
    hrv_summaries/<start>_<end>.json     range endpoint, <= 28-day chunk
    body_battery/<start>_<end>.json      range endpoint, <= 28-day chunk
    daily_summaries/<start>_<end>.json   range endpoint, <= 28-day chunk
    stress/<start>_<end>.json            range endpoint, <= 28-day chunk
    sleep/<date>.json                    single night, one file per date
    activities/<start>_<end>.json        whole activity list for the chunk
    activity/<activity_id>.json          per-run detail
    fit/<activity_id>.fit                per-run FIT, unzipped from the ZIP

Fetch rules
-----------
Range files and per-day sleep files (all of which describe a *date range*):

* fetched when missing;
* fetched when ``--force`` is given;
* fetched when the range reaches into the last ``REFRESH_DAYS`` days (default 2,
  i.e. today and yesterday), because the watch is still writing those nights and
  activities; a stale-but-recent file is therefore refreshed on every run;
* otherwise skipped without any HTTP request.

Per-run files (``activity/<id>.json``, ``fit/<id>.fit``) are immutable: a run's
detail and FIT do not change once written, so only ``--force`` replaces them.

Activity search is date-scoped: every chunk gets its own search call with
``startDate``/``endDate``, so a chunk's file is a stable, self-contained list.
A chunk is paged (``ACTIVITY_PAGE_LIMIT`` per request) only when a page comes
back full, and the pages are concatenated into that one file. Only runs inside
``[since, until]`` get a detail file and a FIT, so ``ls raw/fit | wc -l`` equals
the number of runs in the requested window.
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

__all__ = ["CHUNK_DAYS", "SyncStats", "chunks", "sync"]

log = logging.getLogger("collector.sync")

#: Range endpoints are requested in chunks of at most this many days.
CHUNK_DAYS = 28

#: An activity is a run when its ``activityType.typeKey`` contains this fragment
#: (covers ``running``, ``trail_running`` and ``treadmill_running``).
RUN_TYPE_FRAGMENT = "running"

#: Safety stop for paging inside one chunk; the whole history is ~800 activities.
MAX_ITEMS_PER_CHUNK = 5000

#: Refuse to decompress a FIT member larger than this (a normal run is ~75 kB).
MAX_FIT_BYTES = 50 * 1024 * 1024

#: HTTP statuses that mean "this one file is unavailable", not "stop the run".
#: 401/403 (auth) and 429 (throttling) are deliberately absent: those must abort.
CONTAINED_STATUSES = frozenset({400, 404, 410, 422})

RangeFetch = Callable[[Any, date, date], Any]

#: (directory under RAW_DIR, fetch call taking (client, start, end), label)
RANGE_ENDPOINTS: tuple[tuple[str, RangeFetch, str], ...] = (
    ("sleep_summaries", lambda client, s, e: client.sleep_summaries(s, e), "sleep summaries"),
    ("hrv_summaries", lambda client, s, e: client.hrv_summaries(s, e), "hrv summaries"),
    ("body_battery", lambda client, s, e: client.body_battery(s, e), "body battery"),
    ("daily_summaries", lambda client, s, e: client.daily_summaries(s, e), "daily summaries"),
    ("stress", lambda client, s, e: client.stress(s, e), "stress"),
)


class SyncError(RuntimeError):
    """The data Garmin returned cannot be stored as-is."""


@dataclass
class SyncStats:
    """What one sync run did.

    ``failed`` counts individual files that Garmin refused (4xx) or returned in
    an unusable shape. Those are logged and skipped so one bad run cannot block
    the rest of the range; the run still exits non-zero.
    """

    written: int = 0
    skipped: int = 0
    runs: int = 0
    failed: int = 0


#: Returned by :func:`_guarded` when a single file was skipped after an error.
MISSING = object()


def chunks(since: date, until: date, days: int = CHUNK_DAYS) -> Iterator[tuple[date, date]]:
    """Yield inclusive ``(start, end)`` chunks of at most ``days`` days."""
    cursor = since
    while cursor <= until:
        end = min(cursor + timedelta(days=days - 1), until)
        yield cursor, end
        cursor = end + timedelta(days=1)


def _recent_window_start(today: date, refresh_days: int) -> date | None:
    """First date that counts as "recent", or ``None`` when the rule is off."""
    if refresh_days <= 0:
        return None
    return today - timedelta(days=refresh_days - 1)


def _decide(
    path: Path,
    *,
    start: date,
    end: date,
    force: bool,
    today: date,
    refresh_days: int,
) -> tuple[bool, str]:
    """Return ``(should_fetch, reason)`` for one date-range raw file."""
    if force:
        return True, "forced"
    if not path.exists():
        return True, "missing"
    recent_start = _recent_window_start(today, refresh_days)
    if recent_start is not None and end >= recent_start:
        return True, "recent"
    return False, "exists"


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


def _one_line(text: Any, limit: int = 200) -> str:
    """Collapse an error body to a single short line for the log."""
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
            _one_line(exc.response_text),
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
    """Fetch every page of the activity search for one chunk and concatenate them."""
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
        if len(collected) >= MAX_ITEMS_PER_CHUNK:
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
) -> SyncStats:
    """Fetch ``[since, until]`` from Garmin into ``raw_dir``. Re-running is safe."""
    if since > until:
        raise SyncError(f"--since {since} is after --until {until}")
    if page_limit < 1:
        raise SyncError("ACTIVITY_PAGE_LIMIT must be at least 1")

    today = today or date.today()
    raw_dir = Path(raw_dir)
    stats = SyncStats()
    plan = list(chunks(since, until))
    log.info(
        "sync %s..%s: %d chunk(s), refresh_days=%d, force=%s",
        since,
        until,
        len(plan),
        refresh_days,
        force,
    )

    # 1. Range endpoints, one file per chunk per endpoint.
    for start, end in plan:
        for directory, fetch, label in RANGE_ENDPOINTS:
            path = raw_dir / directory / f"{start}_{end}.json"
            should, reason = _decide(
                path,
                start=start,
                end=end,
                force=force,
                today=today,
                refresh_days=refresh_days,
            )
            if not should:
                _skip(path, stats, raw_dir, reason)
                continue
            payload = _guarded(
                stats, f"{label} {start}..{end}", lambda: fetch(client, start, end)
            )
            if payload is not MISSING:
                _write_json(path, payload, stats, raw_dir, reason)

    # 2. Single-day sleep, one file per date (kept until the summaries prove complete).
    cursor = since
    while cursor <= until:
        path = raw_dir / "sleep" / f"{cursor}.json"
        should, reason = _decide(
            path,
            start=cursor,
            end=cursor,
            force=force,
            today=today,
            refresh_days=refresh_days,
        )
        if should:
            payload = _guarded(
                stats, f"daily sleep {cursor}", lambda: client.sleep_day(cursor)
            )
            if payload is not MISSING:
                _write_json(path, payload, stats, raw_dir, reason)
        else:
            _skip(path, stats, raw_dir, reason)
        cursor += timedelta(days=1)

    # 3. Activity lists per chunk, then detail + FIT for runs inside the window.
    for start, end in plan:
        path = raw_dir / "activities" / f"{start}_{end}.json"
        should, reason = _decide(
            path,
            start=start,
            end=end,
            force=force,
            today=today,
            refresh_days=refresh_days,
        )
        if should:
            activities = _guarded(
                stats,
                f"activity list {start}..{end}",
                lambda: _fetch_activity_list(client, start, end, page_limit),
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
            if not isinstance(activity, dict):
                log.warning("non-object row in %s; ignored", path.relative_to(raw_dir))
                continue
            if not _is_run(activity):
                continue
            activity_date = _activity_date(activity)
            if activity_date is None or not (since <= activity_date <= until):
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
    fit_stored = not should  # already on disk
    if should:
        fit = _guarded(
            stats,
            f"fit {activity_id}",
            lambda: _extract_fit(client.activity_fit(activity_id), activity_id),
        )
        if fit is not MISSING:
            _write_bytes(fit_path, fit, stats, raw_dir, reason)
            fit_stored = True
    else:
        _skip(fit_path, stats, raw_dir, reason)
    if fit_stored:
        stats.runs += 1
