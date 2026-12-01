"""The week's facts: one query over the Phase 4 views, already phrased.

Nothing here computes a metric. Every number comes from a view that has its own
tests (``sleep_vs_baseline``, ``hrv_vs_baseline``, ``training_load``,
``weekly_volume``, ``runs_overview``, ``fitness_trend``); this module only picks the
row it needs, formats it the way a sentence writes it, and turns every absence into
either a phrase or ``None`` -- never into a zero, and never into ``None`` in the text.

The load guard is read, not re-derived: ``readiness_daily.load_light`` already knows
that a chronic load under ``readiness_acwr_min_chronic`` means "not rated", and the
weekly message must not invent a second copy of that rule.

``from_row`` is pure -- a dict in, facts out -- so the formatting rules are pinned
without a database; ``gather`` is the thin query around it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..briefing.facts import (
    _decimal,
    fmt_hours,
    fmt_pace,
    fmt_pct,
    fmt_threshold,
    fmt_two_places,
)

__all__ = [
    "FACTS_SQL",
    "THRESHOLD_SQL",
    "WeeklyFacts",
    "fmt_delta",
    "gather",
    "week_bounds",
]


def _split(outdoor: str, treadmill: str) -> str:
    """'5.5 km outdoor' / '2.0 km treadmill' / both -- never a '0.0 km' half."""
    parts = [f"{km} km {kind}" for km, kind in ((outdoor, "outdoor"), (treadmill, "treadmill"))
             if km not in ("0", "0.0")]
    return ", ".join(parts) or "0.0 km"


#: One row, always: every optional part is a ``left join lateral ... on true``, so a
#: week with no runs still produces a row full of NULLs rather than no row at all.
FACTS_SQL = """
with bounds as (
    select %(week_start)s::date     as week_start,
           %(week_start)s::date + 6 as week_end,
           -- point-in-time facts (load, HRV, consistency, fitness) are read at the
           -- week's end OR today, whichever is earlier: a week still in progress
           -- (a dry run on Friday) has no rows for its Sunday yet
           least(%(week_start)s::date + 6,
                 (now() at time zone analysis_tz())::date) as as_of
)
select b.week_start,
       b.week_end,
       coalesce(v.runs, 0)                        as runs,
       coalesce(v.distance_km, 0)                 as distance_km,
       coalesce(v.outdoor_km, 0)                  as outdoor_km,
       coalesce(v.treadmill_km, 0)                as treadmill_km,
       prev.avg_km                                as previous_4w_avg_km,
       longest.activity_id                        as longest_activity_id,
       longest.distance_km                        as longest_km,
       longest.avg_pace_s_per_km                  as longest_pace_s_per_km,
       t.chronic_load,
       t.acwr,
       rd.load_light,
       sl.nights                                  as sleep_nights,
       sl.avg_hours,
       sl.avg_ratio,
       c.bed_sd_min,
       h.week_mean_ms,
       h.previous_week_ms,
       h.low_ms,
       h.high_ms,
       h.band,
       f.trend_vo2max_est                         as fitness_est,
       f.four_weeks_ago                           as fitness_4w_ago,
       coalesce(f.heat_adjusted, false)           as heat_adjusted
  from bounds b
  left join weekly_volume v on v.week_start = b.week_start
  left join lateral (
      select avg(p.distance_km) as avg_km
        from weekly_volume p
       where p.week_start between b.week_start - 28 and b.week_start - 7
  ) prev on true
  left join lateral (
      select ro.activity_id, ro.distance_km, ro.avg_pace_s_per_km
        from runs_overview ro
       where ro.local_date between b.week_start and b.week_end
       order by ro.distance_km desc nulls last
       limit 1
  ) longest on true
  left join training_load   t  on t.date  = b.as_of
  left join readiness_daily rd on rd.date = b.as_of
  left join lateral (
      select count(*) filter (where s.total_s is not null) as nights,
             avg(s.total_s) / 3600.0                       as avg_hours,
             avg(s.total_ratio)                            as avg_ratio
        from sleep_vs_baseline s
       where s.date between b.week_start and b.week_end
  ) sl on true
  left join sleep_consistency c on c.date = b.as_of
  left join lateral (
      select x.week_mean_ms,
             (select y.week_mean_ms
                from hrv_vs_baseline y
               where y.date = b.week_start - 1)                    as previous_week_ms,
             x.base_mean_ms - analysis_cfg('readiness_hrv_yellow_sd') * x.base_sd_ms
                 as low_ms,
             x.base_mean_ms + analysis_cfg('readiness_hrv_yellow_sd') * x.base_sd_ms
                 as high_ms,
             -- The band of the number we PRINT (the 7-day mean), not the view's band,
             -- which is last night's: on .227 (2026-11-28) a 30 ms week inside
             -- 28-37 read "below 28-37" because last night alone was low.
             case
               when x.week_mean_ms is null or x.base_sd_ms is null then null
               when x.week_mean_ms < x.base_mean_ms - analysis_cfg('readiness_hrv_red_sd') * x.base_sd_ms
                 then 'red'
               when x.week_mean_ms < x.base_mean_ms - analysis_cfg('readiness_hrv_yellow_sd') * x.base_sd_ms
                 then 'yellow'
               else 'green'
             end as band
        from hrv_vs_baseline x
       where x.date = b.as_of
  ) h on true
  left join lateral (
      -- Phase 8: the ADJUSTED trend, which equals the observed one when the heat gate
      -- is off, so the message never has to branch on the gate itself.
      select y.trend_vo2max_est_adj                     as trend_vo2max_est,
             y.heat_adjusted,
             (select z.trend_vo2max_est_adj
                from fitness_trend_adj z
               where z.date = b.as_of - 28)              as four_weeks_ago
        from fitness_trend_adj y
       where y.date = b.as_of
  ) f on true
"""

#: The three thresholds the message spells out. Read from ``analysis_config`` so the
#: weekly text and the readiness light can never quote different numbers.
THRESHOLD_SQL = """
select analysis_cfg('readiness_acwr_min_chronic') as acwr_min_chronic,
       analysis_cfg('readiness_acwr_yellow')      as acwr_yellow,
       analysis_cfg('readiness_acwr_red')         as acwr_red
"""


def week_bounds(day: date) -> tuple[date, date]:
    """``(Monday, Sunday)`` of the ISO week ``day`` falls in."""
    monday = day - timedelta(days=day.isoweekday() - 1)
    return monday, monday + timedelta(days=6)


def fmt_delta(current: Any, previous: Any, *, places: int) -> str | None:
    """``41 - 39 -> "up 2"``; ``0 -> "level"``; either side missing -> ``None``."""
    if current is None or previous is None:
        return None
    step = Decimal(1).scaleb(-places)
    difference = (_decimal(current) - _decimal(previous)).quantize(step, rounding=ROUND_HALF_UP)
    if difference == 0:
        return "level"
    word = "up" if difference > 0 else "down"
    return f"{word} {format(abs(difference).normalize(), 'f')}"


def _one_place(value: Any) -> str | None:
    """``32.4 -> "32.4"``, ``12.0 -> "12.0"``, ``12.34 -> "12.3"``.

    Fixed one decimal on purpose: "longest 12.0 km" reads like a distance, and a
    column of distances should line up. The estimate gets the same treatment.
    """
    if value is None:
        return None
    quantized = _decimal(value).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return format(quantized, "f")


def _whole(value: Any) -> str | None:
    if value is None:
        return None
    return str(int(_decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))


def _range(low: Any, high: Any) -> str | None:
    """``33, 48 -> "33–48"``: an en dash, as the briefing writes a range."""
    if low is None or high is None:
        return None
    return f"{_whole(low)}–{_whole(high)}"


def _vs_average(distance_km: Any, previous_avg: Any) -> str | None:
    """``+4.1 on your 4-week average`` / ``level with your 4-week average``."""
    if previous_avg is None:
        return "first week on record"
    if distance_km is None:  # pragma: no cover - the query coalesces it
        return None
    difference = (_decimal(distance_km) - _decimal(previous_avg)).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP
    )
    if difference == 0:
        return "level with your 4-week average"
    sign = "+" if difference > 0 else "−"
    return f"{sign}{format(abs(difference).normalize(), 'f')} on your 4-week average"


def _load_state(acwr: Any, chronic: Any, light: Any, guard_below: Any) -> str:
    """``rated``, ``guarded`` (the base is too small to compare) or ``missing``."""
    if acwr is None or chronic is None:
        return "missing"
    if light == "unknown":
        # The Phase 4.1 guard, read from the view rather than re-derived here.
        return "guarded"
    if guard_below is not None and _decimal(chronic) < _decimal(guard_below):
        return "guarded"
    return "rated"


@dataclass(frozen=True)
class WeeklyFacts:
    """One week, ready for the template. Every optional field is phrased or ``None``."""

    week_start: date
    week_end: date
    iso_week: int
    runs: int
    distance_km: str
    vs_average: str | None
    split: str | None                   # "30.4 km outdoor, 2.0 km treadmill"
    longest_km: str | None
    longest_pace: str | None            # "6:05"
    load_state: str                     # rated | guarded | missing
    acwr: str                           # two places, or "?"
    acwr_yellow: str
    acwr_red: str
    acwr_above_yellow: bool
    acwr_above_red: bool
    sleep_nights: int
    sleep_hours: str | None             # "7.3 h"
    sleep_pct: str | None               # "96%"
    bed_sd: str | None                  # "42 min"
    hrv_ms: str | None
    hrv_delta: str | None               # "up 2"
    hrv_range: str | None               # "33–48"
    hrv_band: str | None                # green | yellow | red
    fitness_est: str | None
    fitness_delta: str | None           # "up 1.2"
    heat_adjusted: bool = False         # the fitness numbers were heat-corrected

    @classmethod
    def from_row(
        cls,
        data: dict[str, Any],
        *,
        acwr_min_chronic: Any = None,
        acwr_yellow: Any = None,
        acwr_red: Any = None,
    ) -> "WeeklyFacts":
        """Build the facts from one ``FACTS_SQL`` row and the three thresholds."""
        outdoor = _one_place(data["outdoor_km"]) or "0"
        treadmill = _one_place(data["treadmill_km"]) or "0"
        run_count = int(data["runs"] or 0)
        return cls(
            week_start=data["week_start"],
            week_end=data["week_end"],
            iso_week=data["week_start"].isocalendar()[1],
            runs=run_count,
            distance_km=_one_place(data["distance_km"]) or "0",
            vs_average=_vs_average(data["distance_km"], data["previous_4w_avg_km"]),
            split=_split(outdoor, treadmill) if run_count else None,
            longest_km=_one_place(data["longest_km"]),
            longest_pace=fmt_pace(data["longest_pace_s_per_km"]),
            load_state=_load_state(
                data["acwr"], data["chronic_load"], data["load_light"], acwr_min_chronic
            ),
            acwr=fmt_two_places(data["acwr"]),
            acwr_yellow=fmt_threshold(acwr_yellow),
            acwr_red=fmt_threshold(acwr_red),
            acwr_above_yellow=(
                data["acwr"] is not None
                and acwr_yellow is not None
                and _decimal(data["acwr"]) > _decimal(acwr_yellow)
            ),
            acwr_above_red=(
                data["acwr"] is not None
                and acwr_red is not None
                and _decimal(data["acwr"]) > _decimal(acwr_red)
            ),
            sleep_nights=int(data["sleep_nights"] or 0),
            sleep_hours=(
                None
                if data["avg_hours"] is None
                else fmt_hours(_decimal(data["avg_hours"]) * 3600)
            ),
            sleep_pct=fmt_pct(data["avg_ratio"]),
            bed_sd=(
                None if data["bed_sd_min"] is None else f"{_whole(data['bed_sd_min'])} min"
            ),
            hrv_ms=_whole(data["week_mean_ms"]),
            hrv_delta=fmt_delta(data["week_mean_ms"], data["previous_week_ms"], places=0),
            hrv_range=_range(data["low_ms"], data["high_ms"]),
            hrv_band=data["band"],
            fitness_est=_one_place(data["fitness_est"]),
            fitness_delta=fmt_delta(data["fitness_est"], data["fitness_4w_ago"], places=1),
            heat_adjusted=bool(data.get("heat_adjusted")),
        )

    def as_dict(self) -> dict[str, Any]:
        """The fields, for ``--dry-run`` output and the tests."""
        return {
            "week_start": self.week_start.isoformat(),
            "week_end": self.week_end.isoformat(),
            "iso_week": self.iso_week,
            "runs": self.runs,
            "distance_km": self.distance_km,
            "vs_average": self.vs_average,
            "split": self.split,
            "longest_km": self.longest_km,
            "longest_pace": self.longest_pace,
            "load_state": self.load_state,
            "acwr": self.acwr,
            "sleep_nights": self.sleep_nights,
            "sleep_hours": self.sleep_hours,
            "sleep_pct": self.sleep_pct,
            "bed_sd": self.bed_sd,
            "hrv_ms": self.hrv_ms,
            "hrv_delta": self.hrv_delta,
            "hrv_range": self.hrv_range,
            "hrv_band": self.hrv_band,
            "fitness_est": self.fitness_est,
            "fitness_delta": self.fitness_delta,
        }


def _rows(cursor: Any, sql: str, params: dict) -> list[dict]:
    cursor.execute(sql, params)
    names = [column.name for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def gather(conn: Any, week_start: date) -> WeeklyFacts:
    """The week's facts: one facts row and the three thresholds it spells out."""
    with conn.cursor() as cur:
        rows = _rows(cur, FACTS_SQL, {"week_start": week_start})
        thresholds = _rows(cur, THRESHOLD_SQL, {})
    if not rows:  # pragma: no cover - the bounds CTE always yields a row
        raise LookupError(f"no facts row for the week of {week_start}")
    limits = thresholds[0] if thresholds else {}
    return WeeklyFacts.from_row(
        rows[0],
        acwr_min_chronic=limits.get("acwr_min_chronic"),
        acwr_yellow=limits.get("acwr_yellow"),
        acwr_red=limits.get("acwr_red"),
    )
