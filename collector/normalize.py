"""raw/ -> Postgres: file walking, per-file transactions, counters.

The database is reached only through a *sink* object -- ``collector.db.DbSink``
in production, an in-memory double in the tests -- so this module imports no
driver and the whole flow (including the incremental rules) is unit-tested
offline.

Incremental rules
-----------------
``watermark`` is the ``normalize_state.last_success_at`` of the previous
successful run, i.e. the wall clock at which that run *started*. In the default
mode a source file is processed when its mtime is newer than the watermark;
``--all`` / ``--since`` process everything. Three rules keep the result a
function of what is on disk right now, and never of what was read this time:

* **wellness** is rebuilt a whole month at a time. The three month files of a
  month (daily summaries, Body Battery, stress) form one unit: if any of them
  changed, all three are re-read, so a changed file can never NULL the columns
  that another, unchanged file supplied. If one of them cannot be read the whole
  month is skipped and counted as failed, rather than written partial. A file
  that is *absent* (deleted, or never fetched) leaves its columns NULL and is
  named in a warning, because `raw/` is the source of truth: `--all` restores it
  from whichever files are there.
* **sleep** keeps the per-day file authoritative: a date that has a
  ``raw/sleep/<date>.json`` is never taken from ``sleep_summaries/``.
* **a re-read FIT is authoritative for its lap and sample rows**: they are
  pruned for that activity before the new rows go in, in the same transaction, so
  a run whose FIT lost records does not keep stale ``run_laps``/``run_samples``.
  ``runs`` is pruned the same way when its detail file is re-read — unless
  ``--since`` filtered the row out, in which case nothing is deleted.

What a file may not do is abort the run: an unreadable or wrongly-shaped file is
logged and counted in ``failed=``. (A row whose keys do not match its table is a
programming error, not a data problem, and does abort — see :func:`_write`.)
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import parse
from .parse import ParseError

__all__ = ["RunStats", "TABLES", "WELLNESS_SOURCES", "run"]

log = logging.getLogger("collector.normalize")

#: table -> (columns in insertion order, natural key). ``loaded_at`` is added by
#: the database, so it is not listed here; a row dict must carry exactly the
#: columns of its table.
TABLES: Mapping[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "sleep_daily": (
        (
            "date",
            "bedtime",
            "wake_time",
            "total_s",
            "deep_s",
            "light_s",
            "rem_s",
            "awake_s",
            "awake_count",
            "score",
            "score_qualifier",
            "avg_sleep_hr_bpm",
            "avg_sleep_stress",
            "avg_respiration_per_min",
            "avg_spo2_pct",
            "source_file",
        ),
        ("date",),
    ),
    "hrv_daily": (
        (
            "date",
            "last_night_avg_ms",
            "weekly_avg_ms",
            "last_night_5min_high_ms",
            "baseline_balanced_low_ms",
            "baseline_balanced_upper_ms",
            "baseline_low_upper_ms",
            "status",
            "feedback_phrase",
            "source_file",
        ),
        ("date",),
    ),
    "wellness_daily": (
        (
            "date",
            "resting_hr_bpm",
            "body_battery_high",
            "body_battery_low",
            "avg_stress",
            "source_file",
        ),
        ("date",),
    ),
    "activities": (
        (
            "activity_id",
            "type_key",
            "start_time",
            "start_time_local",
            "duration_s",
            "distance_m",
            "avg_hr_bpm",
            "elevation_gain_m",
            "activity_training_load",
            "source_file",
        ),
        ("activity_id",),
    ),
    "runs": (
        (
            "activity_id",
            "type_key",
            "indoor",
            "start_time",
            "start_time_local",
            "start_lat",
            "start_lon",
            "duration_s",
            "moving_duration_s",
            "distance_m",
            "avg_hr_bpm",
            "max_hr_bpm",
            "avg_speed_m_per_s",
            "max_speed_m_per_s",
            "avg_pace_s_per_km",
            "elev_gain_m",
            "avg_cadence_spm",
            "max_cadence_spm",
            "stride_length_cm",
            "ground_contact_time_ms",
            "vertical_oscillation_cm",
            "vertical_ratio_pct",
            "avg_power_w",
            "aerobic_te",
            "anaerobic_te",
            "training_effect_label",
            "activity_training_load",
            "rpe_raw",
            "feel_raw",
            "source_file",
        ),
        ("activity_id",),
    ),
    "run_laps": (
        (
            "activity_id",
            "lap_no",
            "start_time",
            "elapsed_s",
            "duration_s",
            "distance_m",
            "avg_hr_bpm",
            "max_hr_bpm",
            "avg_speed_m_per_s",
            "max_speed_m_per_s",
            "avg_pace_s_per_km",
            "avg_cadence_spm",
            "max_cadence_spm",
            "avg_power_w",
            "max_power_w",
            "total_ascent_m",
            "total_descent_m",
            "source_file",
        ),
        ("activity_id", "lap_no"),
    ),
    "weather_hourly": (
        (
            "lat",
            "lon",
            "ts",
            "temperature_c",
            "dew_point_c",
            "humidity_pct",
            "wind_kmh",
            "source_file",
        ),
        ("lat", "lon", "ts"),
    ),
    "run_samples": (
        (
            "activity_id",
            "t_s",
            "hr_bpm",
            "speed_m_per_s",
            "cadence_spm",
            "distance_m",
            "power_w",
            "altitude_m",
            "source_file",
        ),
        ("activity_id", "t_s"),
    ),
}

#: The three month files that make up ``wellness_daily``, in source order.
WELLNESS_SOURCES = ("daily_summaries", "body_battery", "stress")


@dataclass
class RunStats:
    """What one ``normalize`` run did.

    ``files`` counts raw files written from, ``rows`` the rows parsed out of
    them, ``changed`` the rows the database actually inserted or updated (0 on a
    second identical run), ``removed`` the stale rows pruned before an upsert and
    ``failed`` the files that could not be read or parsed. A failed file never
    aborts the run. ``stopped`` records that a shutdown request ended the walk
    early (the files already written stay written; they are atomic).
    ``changed_by_table`` is the same ``changed`` count per table, which is what
    decides whether a materialized view needs refreshing.
    """

    files: int = 0
    rows: int = 0
    failed: int = 0
    changed: int = 0
    removed: int = 0
    stopped: bool = False
    changed_by_table: dict[str, int] = field(default_factory=dict)

    def line(self) -> str:
        """The one machine-readable summary line."""
        return f"normalized: files={self.files} rows={self.rows} failed={self.failed}"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _one_line(text: Any, limit: int = 200) -> str:
    return " ".join(str(text).split())[:limit]


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _files(directory: Path, suffix: str, *, depth: int = 0) -> list[Path]:
    """Regular files with ``suffix``, sorted; hidden files (our atomic writes) skipped.

    ``depth`` is how many directory levels sit between ``directory`` and the files:
    0 for the flat sources, 1 for weather (``raw/weather/<lat>_<lon>/<YYYY-MM>.json``).
    """
    if not directory.is_dir():
        return []
    return sorted(
        path
        for path in directory.glob("*/" * depth + f"*{suffix}")
        if path.is_file() and not path.name.startswith(".")
    )


def _relative(path: Path, raw_dir: Path) -> str:
    """Path relative to ``raw/``, as stored in ``source_file``."""
    try:
        return path.relative_to(raw_dir).as_posix()
    except ValueError:  # pragma: no cover - only if raw_dir is not a parent
        return path.as_posix()


def _date_from_name(name: str) -> date | None:
    try:
        return date.fromisoformat(name)
    except ValueError:
        return None


def _run_position(raw_dir: Path, activity_id: int) -> tuple[float | None, float | None] | None:
    """The run's own position from its FIT file, when one is on disk.

    The FIT comes first because it is the only file that records GPS reliably; the
    detail's ``summaryDTO`` is the fallback, and the configured home is the view's
    last resort. A missing or unreadable FIT is deliberately not an error here: the
    FIT pass reports it, and the position simply comes from the detail.
    """
    path = raw_dir / "fit" / f"{activity_id}.fit"
    if not path.exists():
        return None
    try:
        return parse.fit_position(path.read_bytes())
    except Exception as exc:  # fitdecode missing, or a corrupt file
        log.debug("normalize: no position from %s (%s)", path.name, type(exc).__name__)
        return None


def _position_from_dir(path: Path) -> tuple[float, float] | None:
    """``.../37.8_-122.4/2026-11.json`` -> ``(37.8, -122.4)``, or ``None``.

    The directory name is the position the request was made for, so it is the only
    place the coordinates of a weather file are recorded. A name that is not two
    one-decimal numbers is refused rather than guessed.
    """
    parts = path.parent.name.split("_")
    if len(parts) != 2:
        return None
    try:
        lat, lon = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if f"{lat:.1f}" != parts[0] or f"{lon:.1f}" != parts[1]:
        return None
    if abs(lat) > 90.0 or abs(lon) > 180.0:
        return None
    return lat, lon


def _activity_id_from_name(name: str) -> int | None:
    if not name.isascii() or not name.isdecimal():
        return None
    value = int(name)
    return value if value > 0 else None


def _modified_since(path: Path, watermark: datetime | None) -> bool:
    """True when ``path`` was written after the last successful run."""
    if watermark is None:
        return True
    try:
        modified = path.stat().st_mtime
    except OSError:
        return False
    return datetime.fromtimestamp(modified, tz=timezone.utc) > watermark


#: Which pass a raw directory belongs to, for ``normalize(only=...)``. A directory
#: that is not listed is its own group (so a new source is never silently skipped).
DIR_GROUPS: Mapping[str, str] = {
    "activities": "activities",
    "activity": "runs",
    "fit": "runs",
    "sleep": "sleep",
    "sleep_summaries": "sleep",
    "hrv_summaries": "hrv",
    "daily_summaries": "wellness",
    "body_battery": "wellness",
    "stress": "wellness",
    "weather": "weather",
    "weather_recent": "weather",
}


def _selected(
    path: Path, *, all_: bool, since: date | None, watermark: datetime | None
) -> bool:
    if all_ or since is not None:
        return True
    return _modified_since(path, watermark)


def _keep(value: Any, since: date | None) -> bool:
    """``--since`` floor: keep a row whose date is on or after ``since``."""
    if since is None:
        return True
    if isinstance(value, datetime):
        return value.date() >= since
    if isinstance(value, date):
        return value >= since
    return False


def _write(
    sink: Any,
    stats: RunStats,
    source: str,
    items: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    *,
    files: int = 1,
    prune: Sequence[tuple[str, Mapping[str, Any], tuple[str, Any] | None]] = (),
) -> None:
    """Write one source unit's rows in a single transaction and count them.

    ``files`` is how many raw files went into it: 1 for a file that maps to its
    own rows, 3 for a wellness month, which is rebuilt from all of its month
    files at once. ``prune`` lists ``(table, where, above)`` selections to delete
    in the same transaction (see :meth:`collector.db.DbSink.prune`), which is how
    a re-read FIT stays authoritative for its own laps and samples without
    disturbing the rows it still describes.
    """
    stats.files += files
    for table, rows in items:
        columns, _key = TABLES[table]
        stats.rows += len(rows)
        for row in rows:
            missing = set(columns) - set(row)
            unexpected = set(row) - set(columns)
            if missing or unexpected:
                raise ParseError(
                    f"{source}: {table} row does not match the table "
                    f"(missing={sorted(missing)}, unexpected={sorted(unexpected)})"
                )
    if not any(rows for _table, rows in items) and not prune:
        return  # nothing to write: no transaction, no surprise commit
    changed = 0
    removed = 0
    with sink.transaction():
        for table, where, above in prune:
            removed += sink.prune(table, where, above)
        for table, rows in items:
            if not rows:
                continue
            columns, key = TABLES[table]
            table_changed = sink.upsert(table, columns, key, rows)
            changed += table_changed
            if table_changed:
                stats.changed_by_table[table] = (
                    stats.changed_by_table.get(table, 0) + table_changed
                )
    stats.changed += changed
    stats.removed += removed
    parsed = sum(len(rows) for _table, rows in items)
    log.info(
        "%s: %d row(s) parsed, %d changed, %d stale removed",
        source,
        parsed,
        changed,
        removed,
    )


def _stop_requested(should_stop: Callable[[], bool] | None, stats: RunStats) -> bool:
    """True when a shutdown was requested; marks the stats so callers can tell."""
    if should_stop is None or not should_stop():
        return False
    if not stats.stopped:
        log.info("stop requested: ending normalize after %d file(s)", stats.files)
        stats.stopped = True
    return True


def _fail(stats: RunStats, what: str, exc: BaseException) -> None:
    stats.failed += 1
    log.error("%s: %s: %s", what, type(exc).__name__, _one_line(exc))


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------


def run(
    *,
    sink: Any,
    raw_dir: Path | str,
    since: date | None = None,
    all_: bool = False,
    watermark: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
    only: Sequence[str] | None = None,
    zone: Any = None,
) -> RunStats:
    """Load ``raw_dir`` into the database through ``sink``. Re-running is safe.

    ``only`` restricts the pass to named groups (``"weather"`` is what the cycle's
    second pass asks for, so the fetched files land in the same cycle without
    re-reading the whole store). ``None`` means everything, which is the default and
    the Phase 2 contract: nothing changes for a caller that does not ask.

    ``zone`` is the tzinfo used to read a weather file whose ``hourly.time`` came back
    as local wall-clock strings instead of epochs; it defaults to UTC because that is
    the honest reading of a timestamp with no offset.
    """
    raw_dir = Path(raw_dir)
    if not raw_dir.is_dir():
        raise ParseError(f"raw directory {raw_dir} does not exist")
    groups = None if only is None else {str(name) for name in only}
    zone = zone or timezone.utc
    stats = RunStats()
    selection = {"all_": all_, "since": since, "watermark": watermark}

    def _group_files(directory: Path, suffix: str, *, depth: int = 0) -> list[Path]:
        """The files of one source, or none when ``only`` excludes that pass."""
        if groups is not None and DIR_GROUPS.get(directory.name, directory.name) not in groups:
            return []
        return _files(directory, suffix, depth=depth)


    # 0. Hourly weather, one file per (rounded position, month). `weather_recent` is
    #    read FIRST and `weather` second, so the archive overwrites a forecast-API
    #    value for the same hour once it catches up (migrations/012_weather.sql).
    for directory in ("weather_recent", "weather"):
        for path in _group_files(raw_dir / directory, ".json", depth=1):
            if _stop_requested(should_stop, stats):
                return stats
            if not _selected(path, **selection):
                continue
            relative = _relative(path, raw_dir)
            position = _position_from_dir(path)
            if position is None:
                _fail(stats, relative, ParseError(f"{path.parent.name} is not <lat>_<lon>"))
                continue
            lat, lon = position
            try:
                rows = parse.weather_hours(
                    _read_json(path), relative, lat=lat, lon=lon, zone=zone
                )
            except (OSError, ValueError) as exc:
                _fail(stats, relative, exc)
                continue
            _write(sink, stats, relative, [("weather_hourly", rows)])

    # 1. Activity lists. Every month file is read on every run (it is the
    #    activity-id -> start date + elevation index that `runs` falls back to),
    #    but only the selected ones are written.
    index: dict[int, tuple[date | None, float | None, str]] = {}
    for path in _group_files(raw_dir / "activities", ".json"):
        relative = _relative(path, raw_dir)
        try:
            rows = parse.activity_rows(_read_json(path), relative)
        except (OSError, ValueError) as exc:
            _fail(stats, relative, exc)
            continue
        for row in rows:
            started = row["start_time"]
            index[row["activity_id"]] = (
                started.date() if isinstance(started, datetime) else None,
                row["elevation_gain_m"],
                relative,
            )
        if not _selected(path, **selection):
            continue
        _write(
            sink,
            stats,
            relative,
            [("activities", [row for row in rows if _keep(row["start_time"], since)])],
        )

    # 2. Run details.
    for path in _group_files(raw_dir / "activity", ".json"):
        if _stop_requested(should_stop, stats):
            return stats
        if not _selected(path, **selection):
            continue
        relative = _relative(path, raw_dir)
        activity_id = _activity_id_from_name(path.stem)
        if activity_id is None:
            stats.failed += 1
            log.error("%s: file name is not an activity id; skipped", relative)
            continue
        try:
            detail = _read_json(path)
        except (OSError, ValueError) as exc:
            _fail(stats, relative, exc)
            continue
        entry = index.get(activity_id)
        fallback = None if entry is None else (entry[1], entry[2])
        try:
            row = parse.run_row(
                detail,
                relative,
                elev_gain_fallback=fallback,
                fit_position=_run_position(raw_dir, activity_id),
            )
        except (OSError, ValueError) as exc:
            _fail(stats, relative, exc)
            continue
        rows = [] if row is None or not _keep(row["start_time"], since) else [row]
        # A re-read detail is authoritative for its activity: drop the old row so
        # a detail that is no longer a run cannot leave a stale `runs` entry.
        # `row is None` only when the document says it is not a run -- a payload
        # that cannot be identified raises ParseError above and is counted in
        # `failed=`, so an unexpected 200 body can never delete good data. Not
        # under --since, where the row may have been filtered out on purpose (the
        # FIT step prunes unconditionally instead: it skips before reading when
        # its date is outside the window, so it never touches a filtered run).
        _write(
            sink,
            stats,
            relative,
            [("runs", rows)],
            prune=()
            if since is not None or rows
            else (("runs", {"activity_id": activity_id}, None),),
        )

    # 3. FIT files: laps and 5 s samples in one transaction.
    for path in _group_files(raw_dir / "fit", ".fit"):
        if _stop_requested(should_stop, stats):
            return stats
        if not _selected(path, **selection):
            continue
        relative = _relative(path, raw_dir)
        activity_id = _activity_id_from_name(path.stem)
        if activity_id is None:
            stats.failed += 1
            log.error("%s: file name is not an activity id; skipped", relative)
            continue
        entry = index.get(activity_id)
        if since is not None and entry is not None and entry[0] is not None:
            if entry[0] < since:
                continue
        try:
            laps, samples = parse.parse_fit(path.read_bytes(), activity_id, relative)
        except (OSError, ValueError) as exc:
            _fail(stats, relative, exc)
            continue
        _write(
            sink,
            stats,
            relative,
            [("run_laps", laps), ("run_samples", samples)],
            # The file is authoritative for its own rows: a shorter FIT must not
            # leave the tail of the previous one behind.
            prune=(
                ("run_laps", {"activity_id": activity_id}, ("lap_no", len(laps))),
                (
                    "run_samples",
                    {"activity_id": activity_id},
                    ("t_s", max((row["t_s"] for row in samples), default=-1)),
                ),
            ),
        )

    # 4. Per-day sleep. These dates own their row: the summaries never touch them.
    sleep_paths = _group_files(raw_dir / "sleep", ".json")
    per_day_dates = {
        day for day in (_date_from_name(path.stem) for path in sleep_paths) if day
    }
    for path in sleep_paths:
        if _stop_requested(should_stop, stats):
            return stats
        if not _selected(path, **selection):
            continue
        relative = _relative(path, raw_dir)
        try:
            row = parse.sleep_row(_read_json(path), relative)
        except (OSError, ValueError) as exc:
            _fail(stats, relative, exc)
            continue
        rows = [] if row is None or not _keep(row["date"], since) else [row]
        _write(sink, stats, relative, [("sleep_daily", rows)])

    # 5. Sleep summaries, for the dates that have no per-day file.
    for path in _group_files(raw_dir / "sleep_summaries", ".json"):
        if not _selected(path, **selection):
            continue
        relative = _relative(path, raw_dir)
        try:
            rows = parse.sleep_rows_from_summaries(
                _read_json(path), relative, skip_dates=per_day_dates
            )
        except (OSError, ValueError) as exc:
            _fail(stats, relative, exc)
            continue
        _write(
            sink,
            stats,
            relative,
            [("sleep_daily", [row for row in rows if _keep(row["date"], since)])],
        )

    # 6. HRV.
    for path in _group_files(raw_dir / "hrv_summaries", ".json"):
        if _stop_requested(should_stop, stats):
            return stats
        if not _selected(path, **selection):
            continue
        relative = _relative(path, raw_dir)
        try:
            rows = parse.hrv_rows(_read_json(path), relative)
        except (OSError, ValueError) as exc:
            _fail(stats, relative, exc)
            continue
        _write(
            sink,
            stats,
            relative,
            [("hrv_daily", [row for row in rows if _keep(row["date"], since)])],
        )

    # 7. Wellness: one month at a time, all three files read together.
    months: dict[str, dict[str, Path]] = {}
    for kind in WELLNESS_SOURCES:
        for path in _group_files(raw_dir / kind, ".json"):
            months.setdefault(path.stem, {})[kind] = path
    for month in sorted(months):
        if _stop_requested(should_stop, stats):
            return stats
        paths = months[month]
        if not any(_selected(path, **selection) for path in paths.values()):
            continue
        parts: dict[str, tuple[str, Mapping[date, Mapping[str, Any]]]] = {}
        broken = False
        for kind, path in sorted(paths.items()):
            relative = _relative(path, raw_dir)
            try:
                parts[kind] = (
                    relative,
                    parse.WELLNESS_READERS[kind](_read_json(path), relative),
                )
            except (OSError, ValueError) as exc:
                _fail(stats, relative, exc)
                broken = True
        if broken:
            # Writing the other two would NULL the columns of the file we could
            # not read. Skip the month: the next run retries all three.
            log.error("wellness %s: skipped, one of its month files is unusable", month)
            continue
        missing = [kind for kind in WELLNESS_SOURCES if kind not in parts]
        if missing:
            # raw/ is the source of truth: a file that is not on disk leaves its
            # columns NULL (never a stale value). Loud, because deleting a month
            # file by accident would otherwise show up only as missing data.
            log.warning(
                "wellness %s: no %s file, those columns will be NULL for this month "
                "(fetch it again, or run `normalize --all` once it is back)",
                month,
                ", ".join(missing),
            )
        rows = [row for row in parse.wellness_rows(parts) if _keep(row["date"], since)]
        _write(
            sink,
            stats,
            f"wellness {month}",
            [("wellness_daily", rows)],
            files=len(parts),
        )

    log.info("normalize: %s", stats.line())
    return stats
