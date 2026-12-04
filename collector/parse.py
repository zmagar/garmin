"""Pure parsing: raw Garmin JSON / FIT -> row dicts for the normalized tables.

Nothing here touches a database, a network or the clock, so every function is
unit-tested offline (``python3 -m unittest``). Row dicts use exactly the column
names of the table they belong to, minus ``loaded_at`` (the database fills that
in).

Two conversions are made here and they are the only ones -- each is announced by
the column name it feeds:

* ``*_pace_s_per_km`` = ``1000 / speed``;
* FIT cadence is recorded per leg (rpm); ``cadence_spm`` / ``*_cadence_spm`` are
  ``2 * (cadence + fractional_cadence)``, i.e. steps/min, matching the API's own
  ``averageRunCadence``.

Everything else is stored exactly as Garmin sent it; a value Garmin marks as
missing stays ``None`` (SQL NULL) and is never turned into a zero.
"""

from __future__ import annotations

import io
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

__all__ = [
    "FIT_EPOCH",
    "INDOOR_TYPE_KEYS",
    "ParseError",
    "RUN_TYPE_FRAGMENT",
    "SAMPLE_STEP_S",
    "WELLNESS_READERS",
    "activity_rows",
    "avg_stress_by_date",
    "body_battery_by_date",
    "downsample_records",
    "epoch_ms",
    "fit_epoch",
    "fit_frames",
    "hrv_rows",
    "iso_date",
    "local_time",
    "pace_s_per_km",
    "ROUND_POSITION_DP",
    "SEMICIRCLE_DEGREES",
    "fit_position",
    "parse_fit",
    "resting_hr_by_date",
    "round_position",
    "run_row",
    "sleep_row",
    "sleep_rows_from_summaries",
    "utc_time",
    "weather_hours",
    "wellness_rows",
]

#: Same rule as ``collector.sync``: any ``typeKey`` containing this is a run.
RUN_TYPE_FRAGMENT = "running"

#: Activity types whose distance/pace come from a wrist sensor, no GPS.
INDOOR_TYPE_KEYS = frozenset({"treadmill_running"})

#: ``run_samples`` keeps one FIT record per this many seconds.
SAMPLE_STEP_S = 5

#: A FIT position is a signed 32-bit semicircle: degrees = value * 180 / 2**31.
SEMICIRCLE_DEGREES = 180.0 / 2**31

#: Positions are stored at one decimal degree -- about 11 km -- and only ever after
#: rounding. It happens here, in the parser, so no unrounded coordinate can reach a
#: file name, a URL or the database.
ROUND_POSITION_DP = 1

#: FIT timestamps count seconds from 1989-12-31T00:00:00Z.
FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)

class ParseError(ValueError):
    """A raw payload does not have the shape this endpoint is documented to return."""


# --------------------------------------------------------------------------
# scalar helpers -- every one of them answers None for "not there", never 0
# --------------------------------------------------------------------------


def _mapping(value: Any) -> Mapping[str, Any]:
    """Return ``value`` as a mapping, or an empty one."""
    return value if isinstance(value, Mapping) else {}


def _number(value: Any) -> float | int | None:
    """Return ``value`` if it is a real number (bools are not), else ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _float(value: Any) -> float | None:
    number = _number(value)
    return None if number is None else float(number)


def _int(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(round(number))


def epoch_ms(value: Any) -> datetime | None:
    """Convert an epoch-milliseconds field to an aware UTC datetime."""
    number = _number(value)
    if number is None:
        return None
    try:
        return datetime.fromtimestamp(number / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def utc_time(value: Any) -> datetime | None:
    """Parse a ``*GMT`` timestamp string as aware UTC.

    The API uses two spellings, both seen in the samples:
    ``"2026-11-09T00:37:30.0"`` (activity detail) and
    ``"2026-10-27 19:25:32"`` (activity search list).
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace(" ", "T", 1) if "T" not in value else value.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def local_time(value: Any) -> datetime | None:
    """Parse a ``*Local`` timestamp as a naive wall clock (no offset in the payload)."""
    parsed = utc_time(value)
    return None if parsed is None else parsed.replace(tzinfo=None)


def iso_date(value: Any) -> date | None:
    """Parse a ``calendarDate``-style ``YYYY-MM-DD`` string."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def fit_epoch(value: Any) -> datetime | None:
    """Convert a FIT timestamp to an aware UTC datetime.

    ``fitdecode`` already turns real FIT ``date_time`` values into datetimes;
    only values below 0x10000000 (relative times, rare) arrive as seconds.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    number = _number(value)
    if number is None:
        return None
    try:
        return FIT_EPOCH + timedelta(seconds=float(number))
    except (OverflowError, ValueError):
        return None


def round_position(value: Any, *, limit: float = 180.0) -> float | None:
    """One decimal degree, and never negative zero.

    ``round()`` rounds half to even on the binary value, which is fine for a privacy
    grid; the ``+ 0.0`` exists because ``-0.0`` formats as ``-0.0`` and would create a
    second directory for the same place. ``limit`` is 90 for a latitude and 180 for a
    longitude, so a swapped pair is rejected instead of stored.
    """
    number = _float(value)
    if number is None:
        return None
    rounded = round(number + 0.0, ROUND_POSITION_DP)
    if abs(rounded) > limit:
        return None
    return 0.0 if rounded == 0 else rounded


def semicircles_to_degrees(value: Any) -> float | None:
    """``position_lat``/``position_long`` -> degrees. 2**31 semicircles = 180 degrees."""
    number = _float(value)
    if number is None:
        return None
    return number * SEMICIRCLE_DEGREES


def fit_position(data: bytes) -> tuple[float | None, float | None]:
    """The first record's position from a FIT file, in degrees (not rounded).

    The FIT is the only place an outdoor run's own position is reliably recorded, so
    it is the first source; a file whose records carry no GPS yields ``(None, None)``
    (a treadmill run records none, which is the honest answer).
    """
    for name, fields in fit_frames(data):
        if name != "record":
            continue
        lat = semicircles_to_degrees(fields.get("position_lat"))
        lon = semicircles_to_degrees(fields.get("position_long"))
        if lat is not None and lon is not None:
            return lat, lon
    return None, None


def pace_s_per_km(speed_m_per_s: Any) -> float | None:
    """Seconds per kilometre from metres per second; ``None`` when speed is 0/absent."""
    speed = _float(speed_m_per_s)
    if not speed or speed <= 0:
        return None
    return 1000.0 / speed


# --------------------------------------------------------------------------
# sleep -- raw/sleep/<date>.json and the entries of raw/sleep_summaries/
# --------------------------------------------------------------------------


def sleep_row(entry: Any, source_file: str) -> dict[str, Any] | None:
    """One ``sleep_daily`` row from a ``dailySleep`` object.

    Returns ``None`` when the payload has no ``calendarDate``: that is Garmin's
    "no data for this night" record (``samples/sleep_5y_ago.json`` is all nulls),
    and a row without a key would be a row of invented nulls.
    """
    payload = _mapping(entry)
    day = iso_date(payload.get("calendarDate"))
    if day is None:
        return None
    overall = _mapping(_mapping(payload.get("sleepScores")).get("overall"))
    return {
        "date": day,
        "bedtime": epoch_ms(payload.get("sleepStartTimestampGMT")),
        "wake_time": epoch_ms(payload.get("sleepEndTimestampGMT")),
        "total_s": _int(payload.get("sleepTimeSeconds")),
        "deep_s": _int(payload.get("deepSleepSeconds")),
        "light_s": _int(payload.get("lightSleepSeconds")),
        "rem_s": _int(payload.get("remSleepSeconds")),
        "awake_s": _int(payload.get("awakeSleepSeconds")),
        "awake_count": _int(payload.get("awakeCount")),
        "score": _int(overall.get("value")),
        "score_qualifier": overall.get("qualifierKey")
        if isinstance(overall.get("qualifierKey"), str)
        else None,
        "avg_sleep_hr_bpm": _float(payload.get("avgHeartRate")),
        "avg_sleep_stress": _float(payload.get("avgSleepStress")),
        "avg_respiration_per_min": _float(payload.get("averageRespirationValue")),
        "avg_spo2_pct": _float(payload.get("averageSpO2Value")),
        "source_file": source_file,
    }


def sleep_rows_from_summaries(
    payload: Any,
    source_file: str,
    skip_dates: Iterable[date] = (),
) -> list[dict[str, Any]]:
    """``sleep_daily`` rows from one ``dailySleepSummariesByDate`` month file.

    The response is a JSON array with one entry per day. Dates in ``skip_dates``
    are left out: those have their own ``raw/sleep/<date>.json``, and the
    per-day file always wins.
    """
    if not isinstance(payload, list):
        raise ParseError(
            f"sleep summaries {source_file}: expected a JSON array, got "
            f"{type(payload).__name__}"
        )
    skip = set(skip_dates)
    rows: list[dict[str, Any]] = []
    for entry in payload:
        row = sleep_row(entry, source_file)
        if row is None or row["date"] in skip:
            continue
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# HRV -- raw/hrv_summaries/<YYYY-MM>.json (a wrapper object)
# --------------------------------------------------------------------------


def hrv_rows(payload: Any, source_file: str) -> list[dict[str, Any]]:
    """``hrv_daily`` rows from one HRV month file.

    The month response is ``{"hrvSummaries": [...], "userProfilePk": N}``; a bare
    array is accepted too, because the per-day endpoint is documented to return
    the entries unwrapped.

    A month with no HRV at all (before the watch recorded it) comes back as JSON
    ``null`` -- seen on .227 for 2023-03..05 -- and means "no rows", not a broken
    file. ``{"hrvSummaries": null}`` is read the same way. Any other shape is
    still a ParseError.
    """
    if payload is None:
        return []
    if isinstance(payload, Mapping):
        if "hrvSummaries" in payload and payload["hrvSummaries"] is None:
            return []
        entries = payload.get("hrvSummaries")
    else:
        entries = payload
    if not isinstance(entries, list):
        raise ParseError(
            f"hrv summaries {source_file}: expected an object with an "
            f"'hrvSummaries' array, got {type(payload).__name__}"
        )
    rows: list[dict[str, Any]] = []
    for entry in entries:
        summary = _mapping(entry)
        day = iso_date(summary.get("calendarDate"))
        if day is None:
            continue
        baseline = _mapping(summary.get("baseline"))
        status = summary.get("status")
        phrase = summary.get("feedbackPhrase")
        rows.append(
            {
                "date": day,
                "last_night_avg_ms": _float(summary.get("lastNightAvg")),
                "weekly_avg_ms": _float(summary.get("weeklyAvg")),
                "last_night_5min_high_ms": _float(summary.get("lastNight5MinHigh")),
                "baseline_balanced_low_ms": _float(baseline.get("balancedLow")),
                "baseline_balanced_upper_ms": _float(baseline.get("balancedUpper")),
                "baseline_low_upper_ms": _float(baseline.get("lowUpper")),
                "status": status if isinstance(status, str) else None,
                "feedback_phrase": phrase if isinstance(phrase, str) else None,
                "source_file": source_file,
            }
        )
    return rows


# --------------------------------------------------------------------------
# wellness -- three month files merged into one row per day
# --------------------------------------------------------------------------


def resting_hr_by_date(payload: Any, source_file: str) -> dict[date, dict[str, Any]]:
    """Resting heart rate per day from ``daily_summaries/<YYYY-MM>.json``.

    The response is a wrapper object ``{"data": [...]}``; the value is
    ``data[].heartRate.restingValue``.
    """
    if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), list):
        raise ParseError(
            f"daily summaries {source_file}: expected an object with a 'data' "
            f"array, got {type(payload).__name__}"
        )
    out: dict[date, dict[str, Any]] = {}
    for entry in payload["data"]:
        row = _mapping(entry)
        day = iso_date(row.get("calendarDate"))
        if day is None:
            continue
        out[day] = {"resting_hr_bpm": _int(_mapping(row.get("heartRate")).get("restingValue"))}
    return out


def body_battery_by_date(payload: Any, source_file: str) -> dict[date, dict[str, Any]]:
    """Body Battery high/low per day from ``body_battery/<YYYY-MM>.json``.

    High and low are the max and min of Garmin's own ``bodyBatteryValuesArray``
    (a list of ``[epoch_ms, level]`` points) — no smoothing, and they agree with
    ``daily_summaries[].bodyBattery.maxValue/minValue`` on every checked day.
    """
    if not isinstance(payload, list):
        raise ParseError(
            f"body battery {source_file}: expected a JSON array, got "
            f"{type(payload).__name__}"
        )
    out: dict[date, dict[str, Any]] = {}
    for entry in payload:
        row = _mapping(entry)
        day = iso_date(row.get("date")) or iso_date(row.get("calendarDate"))
        if day is None:
            continue
        levels = [
            level
            for point in row.get("bodyBatteryValuesArray") or []
            if isinstance(point, (list, tuple)) and len(point) >= 2
            for level in [_number(point[1])]
            if level is not None
        ]
        out[day] = {
            "body_battery_high": _int(max(levels)) if levels else None,
            "body_battery_low": _int(min(levels)) if levels else None,
        }
    return out


def avg_stress_by_date(payload: Any, source_file: str) -> dict[date, dict[str, Any]]:
    """Average stress per day from ``stress/<YYYY-MM>.json``.

    The response is a flat array of ``{calendarDate, values}`` and ``values`` is
    an object whose ``overallStressLevel`` is Garmin's own daily average.
    """
    if not isinstance(payload, list):
        raise ParseError(
            f"stress {source_file}: expected a JSON array, got {type(payload).__name__}"
        )
    out: dict[date, dict[str, Any]] = {}
    for entry in payload:
        row = _mapping(entry)
        day = iso_date(row.get("calendarDate"))
        if day is None:
            continue
        out[day] = {"avg_stress": _int(_mapping(row.get("values")).get("overallStressLevel"))}
    return out


#: Reader for each wellness month file, keyed by the raw/ directory name.
WELLNESS_READERS = {
    "daily_summaries": resting_hr_by_date,
    "body_battery": body_battery_by_date,
    "stress": avg_stress_by_date,
}


def wellness_rows(
    parts: Mapping[str, tuple[str, Mapping[date, Mapping[str, Any]]]],
) -> list[dict[str, Any]]:
    """Merge the already-parsed wellness sources of ONE month into rows.

    ``parts`` maps ``daily_summaries`` / ``body_battery`` / ``stress`` to
    ``(source_file, {date: {column: value}})``, i.e. exactly what
    :func:`resting_hr_by_date`, :func:`body_battery_by_date` and
    :func:`avg_stress_by_date` return. A day is present when any file has an
    entry for it; a file that does not exist leaves its columns NULL and is not
    listed in ``source_file``.
    """
    merged: dict[date, dict[str, Any]] = {}
    contributors: dict[date, list[str]] = {}
    for kind in ("daily_summaries", "body_battery", "stress"):
        part = parts.get(kind)
        if part is None:
            continue
        source_file, by_date = part
        for day, values in by_date.items():
            merged.setdefault(day, {}).update(values)
            files = contributors.setdefault(day, [])
            if source_file not in files:
                files.append(source_file)

    rows: list[dict[str, Any]] = []
    for day in sorted(merged):
        values = merged[day]
        rows.append(
            {
                "date": day,
                "resting_hr_bpm": values.get("resting_hr_bpm"),
                "body_battery_high": values.get("body_battery_high"),
                "body_battery_low": values.get("body_battery_low"),
                "avg_stress": values.get("avg_stress"),
                "source_file": ",".join(contributors[day]),
            }
        )
    return rows


# --------------------------------------------------------------------------
# activities -- every row of raw/activities/<YYYY-MM>.json
# --------------------------------------------------------------------------


def activity_rows(payload: Any, source_file: str) -> list[dict[str, Any]]:
    """``activities`` rows from one activity-search month file (all types)."""
    if not isinstance(payload, list):
        raise ParseError(
            f"activity list {source_file}: expected a JSON array, got "
            f"{type(payload).__name__}"
        )
    rows: list[dict[str, Any]] = []
    for entry in payload:
        row = _mapping(entry)
        activity_id = _int(row.get("activityId"))
        type_key = _mapping(row.get("activityType")).get("typeKey")
        if activity_id is None or not isinstance(type_key, str) or not type_key:
            continue
        rows.append(
            {
                "activity_id": activity_id,
                "type_key": type_key,
                "start_time": epoch_ms(row.get("beginTimestamp"))
                or utc_time(row.get("startTimeGMT")),
                "start_time_local": local_time(row.get("startTimeLocal")),
                "duration_s": _float(row.get("duration")),
                "distance_m": _float(row.get("distance")),
                "avg_hr_bpm": _float(row.get("averageHR")),
                "elevation_gain_m": _float(row.get("elevationGain")),
                "activity_training_load": _float(row.get("activityTrainingLoad")),
                "source_file": source_file,
            }
        )
    return rows


# --------------------------------------------------------------------------
# runs -- raw/activity/<id>.json -> summaryDTO
# --------------------------------------------------------------------------


def run_row(
    detail: Any,
    source_file: str,
    *,
    elev_gain_fallback: tuple[float | None, str] | None = None,
    fit_position: tuple[float | None, float | None] | None = None,
) -> dict[str, Any] | None:
    """One ``runs`` row from an activity detail document.

    Returns ``None`` for a document that is positively not a run (its
    ``activityTypeDTO.typeKey`` says so) and raises :class:`ParseError` when the
    payload cannot be identified at all, so an unexpected 200 body can never be
    mistaken for "this activity stopped being a run". ``elev_gain_fallback`` is
    ``(value, source_file)`` from the activity-search row of the same activity:
    it is used only when ``summaryDTO`` has no ``elevationGain`` (the field name
    is unconfirmed, and the only detail sample is a treadmill run with none).
    """
    document = _mapping(detail)
    type_key = _mapping(document.get("activityTypeDTO")).get("typeKey")
    if not isinstance(type_key, str) or not type_key:
        # Tell "not a run" apart from "not an activity document at all": the first
        # is a None row, the second must fail loudly, because normalize deletes a
        # stale `runs` row when a re-read detail is no longer a run.
        raise ParseError(
            f"{source_file}: activityTypeDTO.typeKey is missing, so this cannot "
            f"be classified as a run"
        )
    activity_id = _int(document.get("activityId"))
    if activity_id is None:
        raise ParseError(f"{source_file}: activityId is missing")
    if RUN_TYPE_FRAGMENT not in type_key.lower():
        return None
    summary = _mapping(document.get("summaryDTO"))

    elev_gain = _float(summary.get("elevationGain"))
    source_files = [source_file]
    if elev_gain is None and elev_gain_fallback is not None:
        fallback_value, fallback_source = elev_gain_fallback
        if fallback_value is not None:
            elev_gain = fallback_value
            if fallback_source not in source_files:
                source_files.append(fallback_source)

    avg_speed = _float(summary.get("averageSpeed"))
    label = summary.get("trainingEffectLabel")
    # The run's own position, rounded here so nothing unrounded exists downstream.
    # Order: the FIT (the only reliable record), then the detail's summaryDTO, then
    # NULL -- the home fallback is resolved by the view, not baked in here.
    lat = lon = None
    if fit_position is not None and fit_position[0] is not None:
        lat, lon = fit_position
    else:
        lat = _float(summary.get("startLatitude"))
        lon = _float(summary.get("startLongitude"))
        if lat is None or lon is None:
            lat = lon = None
    return {
        "start_lat": round_position(lat, limit=90.0),
        "start_lon": round_position(lon, limit=180.0),
        "activity_id": activity_id,
        "type_key": type_key,
        "indoor": type_key.lower() in INDOOR_TYPE_KEYS,
        "start_time": utc_time(summary.get("startTimeGMT")),
        "start_time_local": local_time(summary.get("startTimeLocal")),
        "duration_s": _float(summary.get("duration")),
        "moving_duration_s": _float(summary.get("movingDuration")),
        "distance_m": _float(summary.get("distance")),
        "avg_hr_bpm": _float(summary.get("averageHR")),
        "max_hr_bpm": _float(summary.get("maxHR")),
        "avg_speed_m_per_s": avg_speed,
        "max_speed_m_per_s": _float(summary.get("maxSpeed")),
        "avg_pace_s_per_km": pace_s_per_km(avg_speed),
        "elev_gain_m": elev_gain,
        "avg_cadence_spm": _float(summary.get("averageRunCadence")),
        "max_cadence_spm": _float(summary.get("maxRunCadence")),
        "stride_length_cm": _float(summary.get("strideLength")),
        "ground_contact_time_ms": _float(summary.get("groundContactTime")),
        "vertical_oscillation_cm": _float(summary.get("verticalOscillation")),
        "vertical_ratio_pct": _float(summary.get("verticalRatio")),
        "avg_power_w": _float(summary.get("averagePower")),
        "aerobic_te": _float(summary.get("trainingEffect")),
        "anaerobic_te": _float(summary.get("anaerobicTrainingEffect")),
        "training_effect_label": label if isinstance(label, str) else None,
        "activity_training_load": _float(summary.get("activityTrainingLoad")),
        # The watch's own answers to "how hard was that?" and "how did it feel?".
        # Stored exactly as Garmin records them (raw/activity/<id>.json) and rescaled
        # only in runs_overview, so the number can always be checked against the file.
        # RPE arrives as 10-100 (the 1-10 answer x10); feel as 0-100 in steps of 25.
        "rpe_raw": _int(summary.get("directWorkoutRpe")),
        "feel_raw": _int(summary.get("directWorkoutFeel")),
        "source_file": ",".join(source_files),
    }


# --------------------------------------------------------------------------
# Weather -- Open-Meteo hourly series
# --------------------------------------------------------------------------

#: The four series the weather module asks for, and the column each becomes.
WEATHER_SERIES = {
    "temperature_2m": "temperature_c",
    "dew_point_2m": "dew_point_c",
    "relative_humidity_2m": "humidity_pct",
    "wind_speed_10m": "wind_kmh",
}


def weather_hours(
    payload: Any,
    source_file: str,
    *,
    lat: float,
    lon: float,
    zone: Any,
) -> list[dict[str, Any]]:
    """One row per hour for a ``weather_hourly`` upsert.

    ``zone`` is the tzinfo ISO times are read in -- used only when the response
    ignored ``timeformat=unixtime`` and sent local wall-clock strings, which is the
    case the plan marks UNCONFIRMED, so it is handled rather than assumed away.

    Returns ``[]`` for a day where every hour is null: that is the archive's "not
    published yet", and the caller turns it into ``pending`` instead of writing a file
    of nulls. A payload without an ``hourly`` object raises :class:`ParseError`.
    """
    hourly = payload.get("hourly") if isinstance(payload, Mapping) else None
    if not isinstance(hourly, Mapping):
        raise ParseError(f"{source_file}: no 'hourly' object in the response")
    stamps = hourly.get("time")
    if not isinstance(stamps, list):
        raise ParseError(f"{source_file}: 'hourly.time' is not a list")

    rows: list[dict[str, Any]] = []
    for index, stamp in enumerate(stamps):
        ts = _hour_instant(stamp, zone)
        if ts is None:
            continue
        row: dict[str, Any] = {
            "lat": lat,
            "lon": lon,
            "ts": ts,
            "source_file": source_file,
        }
        present = False
        for series, column in WEATHER_SERIES.items():
            values = hourly.get(series)
            value = (
                _float(values[index])
                if isinstance(values, list) and index < len(values)
                else None
            )
            row[column] = value
            present = present or value is not None
        if present:
            rows.append(row)
    return rows


def _hour_instant(stamp: Any, zone: Any) -> datetime | None:
    """A ``hourly.time`` entry as an aware instant: epoch seconds or a local string."""
    if isinstance(stamp, bool):
        return None
    if isinstance(stamp, (int, float)):
        try:
            return datetime.fromtimestamp(float(stamp), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(stamp, str) and stamp.strip():
        try:
            parsed = datetime.fromisoformat(stamp.strip())
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        return parsed.astimezone(timezone.utc)
    return None


# --------------------------------------------------------------------------
# FIT -- lap and record messages
# --------------------------------------------------------------------------

def _load_fitdecode() -> Any:
    """Import ``fitdecode`` on demand, so JSON parsing works without it installed."""
    try:
        import fitdecode
    except ImportError:  # pragma: no cover - exercised only when the dep is absent
        raise ParseError(
            "fitdecode is not installed, so FIT files cannot be parsed "
            "(pip install fitdecode, or run inside the collector image)"
        ) from None
    return fitdecode


def _field_value(field: Any, name: str) -> Any:
    """Return one FIT field value exactly as ``fitdecode`` reports it.

    ``fitdecode`` applies each field's profile scale and offset itself, including
    for component-expanded fields such as ``enhanced_avg_speed`` (whose
    ``raw_value`` is already the scaled number). Re-applying a scale here would
    divide those values a second time, so nothing is cooked in this module.
    """
    return getattr(field, "value", None)


def fit_frames(data: bytes) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(message_name, {field_name: value})`` for every FIT data message."""
    fitdecode = _load_fitdecode()
    with fitdecode.FitReader(io.BytesIO(data)) as reader:
        for frame in reader:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            fields: dict[str, Any] = {}
            for field in getattr(frame, "fields", ()) or ():
                name = getattr(field, "name", None)
                if not name or name in fields:
                    continue
                fields[str(name)] = _field_value(field, str(name))
            yield str(frame.name), fields


def _first(*values: Any) -> Any:
    """First value that is not ``None``."""
    for value in values:
        if value is not None:
            return value
    return None


def _speed(fields: Mapping[str, Any]) -> float | None:
    """Speed in m/s, preferring the 32-bit ``enhanced_*`` field."""
    return _float(_first(fields.get("enhanced_speed"), fields.get("speed")))


def _altitude(fields: Mapping[str, Any]) -> float | None:
    """Altitude in m, preferring the 32-bit ``enhanced_*`` field."""
    return _float(_first(fields.get("enhanced_altitude"), fields.get("altitude")))


def _cadence_spm(fields: Mapping[str, Any], *, fractional: bool) -> int | None:
    """Steps per minute from the FIT's per-leg rpm (``x2``).

    FIT records running cadence for one leg and puts the half-step in
    ``fractional_cadence``, so ``spm = 2 * (cadence + fractional_cadence)``. The
    product is a whole number for every value the FIT format can hold.
    """
    cadence = _float(fields.get("cadence"))
    if cadence is None:
        return None
    extra = _float(fields.get("fractional_cadence")) if fractional else None
    return int(round(2.0 * (cadence + (extra or 0.0))))


def downsample_records(
    records: Sequence[Mapping[str, Any]],
    step_s: int = SAMPLE_STEP_S,
) -> list[dict[str, Any]]:
    """Keep the record nearest each ``step_s`` mark — no averaging, no filling.

    Each record must carry ``t_s`` (whole seconds since the activity start). A
    mark keeps the record with the smallest distance to it; the earlier record
    wins a tie. Marks beyond the last record are not emitted, so no sample is
    ever invented past the end of the activity.
    """
    if step_s < 1:
        raise ParseError(f"downsample step must be at least 1 s, got {step_s}")
    if not records:
        return []
    span = max(int(record["t_s"]) for record in records)
    best: dict[int, tuple[int, Mapping[str, Any]]] = {}
    for record in records:
        seconds = int(record["t_s"])
        mark = ((seconds + step_s // 2) // step_s) * step_s
        if mark > span:
            continue
        distance = abs(seconds - mark)
        current = best.get(mark)
        if current is None or distance < current[0]:
            best[mark] = (distance, record)
    rows: list[dict[str, Any]] = []
    for mark in sorted(best):
        row = dict(best[mark][1])
        row["t_s"] = mark
        rows.append(row)
    return rows


def parse_fit(
    data: bytes,
    activity_id: int,
    source_file: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(laps, samples)`` for one ``raw/fit/<activity_id>.fit``."""
    session_start: datetime | None = None
    first_record: datetime | None = None
    raw_laps: list[Mapping[str, Any]] = []
    raw_records: list[tuple[datetime | None, Mapping[str, Any]]] = []

    for name, fields in fit_frames(data):
        if name == "session" and session_start is None:
            session_start = fit_epoch(
                _first(fields.get("start_time"), fields.get("timestamp"))
            )
        elif name == "lap":
            raw_laps.append(fields)
        elif name == "record":
            stamp = fit_epoch(fields.get("timestamp"))
            if first_record is None:
                first_record = stamp
            raw_records.append((stamp, fields))

    start = session_start or first_record
    laps = [
        _lap_row(fields, activity_id, index, source_file)
        for index, fields in enumerate(raw_laps, start=1)
    ]

    records: list[dict[str, Any]] = []
    if start is not None:
        for stamp, fields in raw_records:
            if stamp is None:
                continue
            seconds = int(round((stamp - start).total_seconds()))
            if seconds < 0:
                continue
            records.append(
                {
                    "activity_id": activity_id,
                    "t_s": seconds,
                    "hr_bpm": _int(fields.get("heart_rate")),
                    "speed_m_per_s": _speed(fields),
                    "cadence_spm": _cadence_spm(fields, fractional=True),
                    "distance_m": _float(fields.get("distance")),
                    "power_w": _int(fields.get("power")),
                    "altitude_m": _altitude(fields),
                    "source_file": source_file,
                }
            )
    return laps, downsample_records(records)


def _lap_row(
    fields: Mapping[str, Any],
    activity_id: int,
    lap_no: int,
    source_file: str,
) -> dict[str, Any]:
    """One ``run_laps`` row from a FIT ``lap`` message."""
    avg_speed = _float(_first(fields.get("enhanced_avg_speed"), fields.get("avg_speed")))
    max_speed = _float(_first(fields.get("enhanced_max_speed"), fields.get("max_speed")))
    # In a running lap fitdecode resolves these FIT sub-fields to *_running_cadence.
    cadence = _float(_first(fields.get("avg_running_cadence"), fields.get("avg_cadence")))
    max_cadence = _float(_first(fields.get("max_running_cadence"), fields.get("max_cadence")))
    return {
        "activity_id": activity_id,
        "lap_no": lap_no,
        "start_time": fit_epoch(fields.get("start_time")),
        "elapsed_s": _float(fields.get("total_elapsed_time")),
        "duration_s": _float(fields.get("total_timer_time")),
        "distance_m": _float(fields.get("total_distance")),
        "avg_hr_bpm": _int(fields.get("avg_heart_rate")),
        "max_hr_bpm": _int(fields.get("max_heart_rate")),
        "avg_speed_m_per_s": avg_speed,
        "max_speed_m_per_s": max_speed,
        "avg_pace_s_per_km": pace_s_per_km(avg_speed),
        "avg_cadence_spm": None if cadence is None else int(round(2.0 * cadence)),
        "max_cadence_spm": None if max_cadence is None else int(round(2.0 * max_cadence)),
        "avg_power_w": _float(fields.get("avg_power")),
        "max_power_w": _float(fields.get("max_power")),
        "total_ascent_m": _int(fields.get("total_ascent")),
        "total_descent_m": _int(fields.get("total_descent")),
        "source_file": source_file,
    }
