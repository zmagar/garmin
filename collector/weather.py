"""The weather fetch: Open-Meteo, one request per (rounded position, month).

Two endpoints, one file per month per rounded position:

* the **archive** (`archive-api.open-meteo.com`) is the source of record, but it lags
  by days, so a month the archive does not have yet is recorded as ``pending``;
* the **forecast** endpoint (`api.open-meteo.com/v1/forecast`, with ``past_days``)
  fills in a *recent* month so the morning briefing can talk about yesterday. Its
  files live under ``raw/weather_recent/``, and ``normalize`` reads that directory
  **first**, so the archive overwrites a recent value once it catches up.

Nothing here decides what the weather was for a run -- that is `per_run_weather`
(migration 012). This module only turns a plan into files, politely and idempotently,
and records every attempt so a month the archive lacks is retried after a delay
instead of on every cycle.

No new dependency: the request is ``urllib.request``, like ``briefing/llm.py``.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import parse
from .storage import atomic_write_json

__all__ = [
    "SERIES",
    "TIER_ARCHIVE",
    "TIER_RECENT",
    "WeatherStats",
    "Wanted",
    "build_url",
    "fetch",
    "month_path",
    "plan",
    "run",
    "run_wanted",
]

log = logging.getLogger("collector.weather")

#: The four hourly series, and the unit each arrives in.
SERIES = "temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m"

TIER_ARCHIVE = "archive"
TIER_RECENT = "recent"

#: How much of the response body is read at most (a month of hourly data, four series).
MAX_BYTES = 4 * 1024 * 1024

#: HTTP statuses worth another try later. Anything else 4xx is a request we got wrong.
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True)
class Wanted:
    """One request to make: a rounded position, a month, and which endpoint."""

    lat: float
    lon: float
    month: date          # the first day of the month
    tier: str            # archive | recent


@dataclass
class WeatherStats:
    """What one weather pass did. ``failed`` is what the caller counts as a failure."""

    planned: int = 0
    fetched: int = 0
    cached: int = 0
    pending: int = 0
    failed: int = 0
    rejected: int = 0
    requests: int = 0
    skipped_backoff: int = 0

    def line(self) -> str:
        return (
            f"weather: planned={self.planned} fetched={self.fetched} cached={self.cached} "
            f"pending={self.pending} failed={self.failed} rejected={self.rejected}"
        )


def month_path(raw_dir: Path | str, lat: float, lon: float, month: date,
               tier: str = TIER_ARCHIVE) -> Path:
    """``raw/weather/<lat>_<lon>/<YYYY-MM>.json`` (or ``raw/weather_recent/...``).

    One decimal always, so ``37.8`` and ``-122.4`` name the same directory every
    time and ``0.0`` (never ``-0.0``) is what a zero coordinate writes.
    """
    directory = "weather" if tier == TIER_ARCHIVE else "weather_recent"
    return (
        Path(raw_dir)
        / directory
        / f"{lat:.1f}_{lon:.1f}"
        / f"{month.strftime('%Y-%m')}.json"
    )


def build_url(
    base: str,
    wanted: Wanted,
    *,
    timezone_name: str,
    today: date,
) -> str:
    """The exact request URL for one unit of work.

    ``timeformat=unixtime`` matters: the repeated hour at the DST fall-back then has
    two distinct epochs instead of one ambiguous wall clock. The recent tier asks for
    the smallest ``past_days`` window that contains the month's last day.
    """
    month_end = (wanted.month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    params = {
        "latitude": f"{wanted.lat:.1f}",
        "longitude": f"{wanted.lon:.1f}",
        "hourly": SERIES,
        "timezone": timezone_name,
        "timeformat": "unixtime",
    }
    if wanted.tier == TIER_RECENT:
        params["past_days"] = str(max(1, min(7, (today - month_end).days + 1)))
        params["forecast_days"] = "0"
    else:
        params["start_date"] = wanted.month.isoformat()
        params["end_date"] = month_end.isoformat()
    return f"{base}?{urllib.parse.urlencode(params)}"


def fetch(
    url: str,
    *,
    timeout_s: float,
    opener: Callable[..., Any] | None = None,
) -> bytes:
    """One GET, bounded. Raises :class:`WeatherError` with a short reason."""
    opener = opener or urllib.request.urlopen
    request = urllib.request.Request(url, headers={"User-Agent": "garmin-collector"})
    try:
        with opener(request, timeout=timeout_s) as response:
            return response.read(MAX_BYTES)
    except urllib.error.HTTPError as exc:
        raise WeatherError("rejected" if exc.code not in _RETRY_STATUS else "failed",
                           f"http:{exc.code}") from None
    except TimeoutError:
        raise WeatherError("failed", "timeout") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise WeatherError("failed", "timeout") from None
        raise WeatherError("failed", f"conn:{type(exc.reason).__name__}") from None
    except OSError as exc:  # pragma: no cover - socket-level failure
        raise WeatherError("failed", f"conn:{type(exc).__name__}") from None


class WeatherError(RuntimeError):
    """A request that did not produce a payload, and why (one short token)."""

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}:{detail}" if detail else kind)
        self.kind = kind          # rejected | failed
        self.detail = detail


def run_wanted(
    raw_dir: Path | str,
    wanted: Wanted,
    payload: bytes,
    *,
    zone: Any,
) -> str:
    """Write the payload, or report ``pending`` when it carries no hours.

    Returns the outcome token. A month with no usable hour is **not** cached: the
    archive will publish it later, and a file of nulls would be indistinguishable from
    a genuinely calm month for the rest of time.
    """
    path = month_path(raw_dir, wanted.lat, wanted.lon, wanted.month, wanted.tier)
    document = json.loads(payload.decode("utf-8", "replace"))
    try:
        rows = parse.weather_hours(
            document,
            str(path.relative_to(Path(raw_dir))),
            lat=wanted.lat,
            lon=wanted.lon,
            zone=zone,
        )
    except parse.ParseError as exc:
        raise WeatherError("rejected", str(exc)[:120]) from None
    if not rows:
        return "pending"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, document)
    return "fetched"


def _month_end(month: date) -> date:
    """The last day of ``month`` (given as its first day)."""
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def plan(
    rows: list[dict[str, Any]],
    raw_dir: Path | str,
    *,
    now: datetime,
    today: date,
    retry_after_hours: float,
    recent_days: int,
) -> list[Wanted]:
    """Which requests are worth making, newest month first.

    ``rows`` comes from :func:`wanted` -- one row per (position, month) that has
    outdoor runs. A row is dropped when its file already exists, or when its last
    attempt failed recently (the backoff), or when its request was rejected outright.
    """
    out: list[Wanted] = []
    backoff = timedelta(hours=retry_after_hours)
    for row in rows:
        lat, lon = float(row["lat"]), float(row["lon"])
        month = row["month"]
        tier = TIER_ARCHIVE
        outcome = row.get("last_outcome")
        attempted = row.get("last_attempt_at")
        month_end = _month_end(month)
        if month_path(raw_dir, lat, lon, month, TIER_ARCHIVE).exists():
            # A file is final only when it was fetched once the month was over and
            # settled (recent_days after its last day). A month fetched while still
            # running holds hours up to that moment, so later runs in the same month
            # would otherwise never get weather; refetch it, at most once a backoff.
            # No log row means a file put there by hand: trusted as it is.
            if attempted is None:
                continue
            settled = (
                outcome == "fetched"
                and (attempted.date() - month_end).days > recent_days
            )
            if settled or now - attempted < backoff:
                continue
            out.append(Wanted(lat=lat, lon=lon, month=month, tier=tier))
            continue
        if outcome == "rejected":
            continue
        if outcome in ("pending", "failed") and attempted is not None:
            if now - attempted < backoff:
                continue
            # The archive does not have this month: take the recent tier instead,
            # but only while the month is still fresh enough for the forecast API.
            if (today - month_end).days <= recent_days:
                tier = TIER_RECENT
                if month_path(raw_dir, lat, lon, month, TIER_RECENT).exists():
                    continue
        out.append(Wanted(lat=lat, lon=lon, month=month, tier=tier))
    return out


def wanted(
    conn: Any,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Months with outdoor runs, with their rounded position and last request outcome."""
    query = """
        with cfg as (
            select nullif(analysis_cfg('weather_home_lat'), 0) as home_lat,
                   nullif(analysis_cfg('weather_home_lon'), 0) as home_lon
        ),
        positioned as (
            select round(coalesce(r.start_lat, c.home_lat), 1) as lat,
                   round(coalesce(r.start_lon, c.home_lon), 1) as lon,
                   r.start_time_local::date                     as local_date
              from runs r
              cross join cfg c
             where r.indoor is not true
               and r.start_time is not null
               and r.start_time_local is not null
        )
        select p.lat,
               p.lon,
               date_trunc('month', p.local_date)::date as month,
               l.outcome                               as last_outcome,
               l.last_attempt_at                       as last_attempt_at
          from positioned p
          left join weather_request_log l
            on l.lat = p.lat and l.lon = p.lon
           and l.month = date_trunc('month', p.local_date)::date
         where p.lat is not null and p.lon is not null
         group by p.lat, p.lon, date_trunc('month', p.local_date)::date,
                  l.outcome, l.last_attempt_at
         order by month desc, p.lat, p.lon
    """
    if limit:
        query += " limit %(limit)s"
    with conn.cursor() as cur:
        cur.execute(query, {"limit": limit} if limit else {})
        names = [column.name for column in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def from_month(rows: list[dict[str, Any]], since: date | None) -> list[dict[str, Any]]:
    """The rows whose month contains ``since`` or comes after it (all when ``None``)."""
    if since is None:
        return rows
    first = since.replace(day=1)
    return [row for row in rows if row["month"] >= first]


def thresholds(conn: Any) -> tuple[float, int]:
    """``(retry_after_hours, recent_days)`` from ``analysis_config``."""
    with conn.cursor() as cur:
        cur.execute(
            "select analysis_cfg('weather_retry_after_hours')::numeric, "
            "       analysis_cfg('weather_recent_days')::int"
        )
        row = cur.fetchone()
    return float(row[0]), int(row[1])


def record(
    conn: Any,
    wanted_row: Wanted,
    *,
    outcome: str,
    detail: str | None = None,
) -> None:
    """Upsert the request log: attempts, when, and what came back."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            "insert into weather_request_log "
            "  (lat, lon, month, attempts, last_attempt_at, outcome, detail) "
            "values (%s, %s, %s, 1, now(), %s, %s) "
            "on conflict (lat, lon, month) do update "
            "   set attempts = weather_request_log.attempts + 1, "
            "       last_attempt_at = now(), "
            "       outcome = excluded.outcome, "
            "       detail = excluded.detail",
            (wanted_row.lat, wanted_row.lon, wanted_row.month, outcome, detail),
        )


def run(
    *,
    conn: Any,
    settings: Any,
    raw_dir: Path | str,
    zone: Any,
    timezone_name: str,
    today: date,
    metrics: Any = None,
    limit: int | None = None,
    max_requests: int | None = None,
    since: date | None = None,
    should_stop: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    opener: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> WeatherStats:
    """Make the requests that are due, spaced and budgeted. Never raises for HTTP."""
    stats = WeatherStats()
    clock = now or datetime.now(timezone.utc)
    retry_after_hours, recent_days = thresholds(conn)
    rows = from_month(wanted(conn, limit=limit), since)
    pending = plan(
        rows,
        raw_dir,
        now=clock,
        today=today,
        retry_after_hours=retry_after_hours,
        recent_days=recent_days,
    )
    stats.skipped_backoff = len(rows) - len(pending)
    budget = settings.max_requests if max_requests is None else max_requests
    pending = pending[: max(0, budget)]
    stats.planned = len(pending)

    for index, item in enumerate(pending):
        if should_stop is not None and should_stop():
            break
        if index:
            sleep(settings.spacing_s)
        url = build_url(
            settings.forecast_url if item.tier == TIER_RECENT else settings.base_url,
            item,
            timezone_name=timezone_name,
            today=today,
        )
        log.debug("weather: GET %s", url)
        outcome, detail = "failed", None
        stats.requests += 1
        try:
            payload = fetch(url, timeout_s=settings.timeout_s, opener=opener)
            outcome = run_wanted(raw_dir, item, payload, zone=zone)
        except WeatherError as exc:
            outcome, detail = exc.kind, exc.detail
        except (OSError, ValueError) as exc:
            outcome, detail = "failed", type(exc).__name__
        record(conn, item, outcome=outcome, detail=detail)
        setattr(stats, outcome, getattr(stats, outcome) + 1)
        if metrics is not None:
            metrics.count_weather_request(outcome)
        if outcome in ("failed", "rejected"):
            log.warning(
                "weather: %s %s %s (%s)", item.tier, item.month, _where(item), detail or ""
            )

    log.info("%s", stats.line())
    return stats


def _where(item: Wanted) -> str:
    return f"{item.lat:.1f},{item.lon:.1f}"
