"""The heat fit: how much a degree of dew point costs, and whether to believe it.

The fit is Theil-Sen on **detrended** residuals. Detrending is what makes it honest:
in this house fitness and the season are confounded (fitness peaked in summer 2025), so
a raw value-vs-dew-point fit is biased toward zero, because the hot runs are also the
fit ones. Each run's residual is its value minus the median of the *same metric's*
runs inside ``weather_detrend_days`` of it, excluding itself:

    y_resid = y - median(y of the same metric within ±weather_detrend_days days,
                         excluding this run)
    slope   = Theil-Sen slope of y_resid against dew point
    intercept = median(y_resid - slope * x)
    y_adj   = y + slope * (weather_reference_dew_point_c - x)

The raw slope is computed too, and stored next to the detrended one purely so the
verify doc can show what the confound did on real data.

Three pieces, deliberately separate so each is testable on its own: :func:`compute`
(the SQL, read-only), :func:`classify` (the pure gate), :func:`store` (the upsert).
:func:`refit` is the three in order.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "FIT_SQL",
    "FitRow",
    "classify",
    "compute",
    "refit",
    "store",
]

log = logging.getLogger("collector.heat")

#: The two metrics that get a heat slope. Every value is a run's; every x a dew point.
METRICS = ("efficiency", "vo2max")

#: One statement. Slope, CI and the two R² are aggregates over the same rows, so a
#: number can never come from a different sample than its interval.
FIT_SQL = """
with cfg as (
    select analysis_cfg('weather_detrend_days')::int      as detrend_days,
           analysis_cfg('weather_detrend_min_runs')       as detrend_min_runs,
           analysis_cfg('weather_fit_min_runs')           as min_runs,
           analysis_cfg('weather_fit_min_spread_c')       as min_spread,
           analysis_cfg('weather_fit_ci_z')               as ci_z,
           analysis_cfg('weather_reference_dew_point_c')   as reference_value
),
points as (
    select 'efficiency'::text as metric,
           a.activity_id, a.local_date,
           a.m_per_min_per_bpm::numeric as y,
           w.dew_point_c::numeric       as x,
           w.temperature_c::numeric     as x_temp
      from aerobic_efficiency a
      join per_run_weather w using (activity_id)
     where a.m_per_min_per_bpm is not null
       and w.dew_point_c is not null
       and w.temperature_c is not null
    union all
    select 'vo2max'::text, f.activity_id, f.local_date,
           f.vo2max_est::numeric, w.dew_point_c::numeric, w.temperature_c::numeric
      from fitness_estimate f
      join per_run_weather w using (activity_id)
     where f.vo2max_est is not null
       and w.dew_point_c is not null
       and w.temperature_c is not null
),
detrended as (
    select p.metric, p.activity_id, p.local_date, p.y, p.x, p.x_temp,
           (select (percentile_cont(0.5) within group (order by q.y))::numeric
              from points q
             where q.metric = p.metric
               and q.activity_id <> p.activity_id
               and q.local_date between p.local_date - c.detrend_days
                                    and p.local_date + c.detrend_days) as neigh_median,
           (select count(*)
              from points q
             where q.metric = p.metric
               and q.activity_id <> p.activity_id
               and q.local_date between p.local_date - c.detrend_days
                                    and p.local_date + c.detrend_days) as neigh_n
      from points p
      cross join cfg c
),
fit_points as (
    select metric, activity_id, x, y, y - neigh_median as y_resid
      from detrended
     where neigh_n >= (select detrend_min_runs from cfg)
),
pairs_adj as (
    select p.metric,
           (q.y_resid - p.y_resid) / nullif(q.x - p.x, 0) as slope
      from fit_points p
      join fit_points q on q.metric = p.metric and q.x > p.x
),
pairs_raw as (
    select p.metric,
           (q.y - p.y) / nullif(q.x - p.x, 0) as slope
      from points p
      join points q on q.metric = p.metric and q.x > p.x
),
ranked_adj as (
    select metric, slope,
           row_number() over (partition by metric order by slope) as rn,
           count(*)    over (partition by metric)                 as n_pairs
      from pairs_adj
),
ranked_raw as (
    select metric, slope,
           row_number() over (partition by metric order by slope) as rn,
           count(*)    over (partition by metric)                 as n_pairs
      from pairs_raw
),
-- Sen's CI: C = z * sqrt(Var S), Var S = [n(n-1)(2n+5) - sum t(t-1)(2t+5)] / 18 over
-- the POINTS (t = sizes of groups with equal x); ranks run over the pairs that exist
-- (pairs with equal x have no slope), clamped into 1..n_pairs.
adj_bounds as (
    select s.metric, s.slope, k.n_pairs,
           greatest(1, ((k.n_pairs - k.c) / 2)::int)          as rn_lo,
           least(k.n_pairs, ((k.n_pairs + k.c) / 2 + 1)::int) as rn_hi
      from (select metric,
                   (percentile_cont(0.5) within group (order by slope))::numeric as slope
              from ranked_adj group by metric) s
      join lateral (
          select sum(t.t) as n,
                 sum(t.t * (t.t - 1) * (2 * t.t + 5)) as ties
            from (select count(*) as t from fit_points fp
                   where fp.metric = s.metric group by fp.x) t
      ) np on true
      join lateral (
          select count(*) as n_pairs from pairs_adj pa where pa.metric = s.metric
      ) npp on true
      cross join lateral (
          select npp.n_pairs as n_pairs,
                 round(c.ci_z * sqrt((np.n * (np.n - 1) * (2 * np.n + 5) - np.ties) / 18.0))::int as c
            from cfg c
      ) k
),
adj_ci as (
    select b.metric, b.slope,
           (select r.slope from ranked_adj r
             where r.metric = b.metric and r.rn = b.rn_lo) as ci_low,
           (select r.slope from ranked_adj r
             where r.metric = b.metric and r.rn = b.rn_hi) as ci_high
      from adj_bounds b
),
raw_bounds as (
    select s.metric, k.n_pairs,
           greatest(1, ((k.n_pairs - k.c) / 2)::int)          as rn_lo,
           least(k.n_pairs, ((k.n_pairs + k.c) / 2 + 1)::int) as rn_hi,
           s.slope
      from (select metric,
                   (percentile_cont(0.5) within group (order by slope))::numeric as slope
              from ranked_raw group by metric) s
      join lateral (
          select sum(t.t) as n,
                 sum(t.t * (t.t - 1) * (2 * t.t + 5)) as ties
            from (select count(*) as t from points fp
                   where fp.metric = s.metric group by fp.x) t
      ) np on true
      join lateral (
          select count(*) as n_pairs from pairs_raw pa where pa.metric = s.metric
      ) npp on true
      cross join lateral (
          select npp.n_pairs as n_pairs,
                 round(c.ci_z * sqrt((np.n * (np.n - 1) * (2 * np.n + 5) - np.ties) / 18.0))::int as c
            from cfg c
      ) k
),
raw_ci as (
    select b.metric, b.slope as raw_slope,
           (select r.slope from ranked_raw r
             where r.metric = b.metric and r.rn = b.rn_lo)  as raw_ci_low,
           (select r.slope from ranked_raw r
             where r.metric = b.metric and r.rn = b.rn_hi)  as raw_ci_high
      from raw_bounds b
),
summary as (
    select fp.metric,
           count(*)                                            as n_runs,
           max(fp.x) - min(fp.x)                               as spread,
           (percentile_cont(0.5) within group (order by fp.y))::numeric as center_y,
           -- R² of both predictors on the residuals: reported, never used to choose
           power(sum(fp.x * fp.y_resid) - sum(fp.x) * sum(fp.y_resid) / count(*), 2)
             / nullif((sum(fp.x * fp.x) - sum(fp.x)^2 / count(*))
                    * (sum(fp.y_resid * fp.y_resid)
                       - sum(fp.y_resid)^2 / count(*)), 0)     as r2_dew_point
      from fit_points fp
     group by fp.metric
),
summary_temp as (
    select p.metric,
           power(sum(p.x_temp * (p.y - p.neigh_median)) - sum(p.x_temp) * sum((p.y - p.neigh_median)) / count(*), 2)
             / nullif((sum(p.x_temp * p.x_temp) - sum(p.x_temp)^2 / count(*))
                    * (sum((p.y - p.neigh_median) * (p.y - p.neigh_median))
                       - sum((p.y - p.neigh_median))^2 / count(*)), 0)      as r2_temperature
      from detrended p
     where p.neigh_n >= (select detrend_min_runs from cfg)
     group by p.metric
),
intercepts as (
    select ci.metric,
           (select (percentile_cont(0.5) within group (order by fp.y_resid - ci.slope * fp.x))::numeric
              from fit_points fp where fp.metric = ci.metric)  as intercept
      from adj_ci ci
)
select s.metric,
       s.n_runs,
       ci.slope,
       i.intercept,
       ci.ci_low,
       ci.ci_high,
       s.spread,
       s.center_y,
       s.r2_dew_point,
       t.r2_temperature,
       rc.raw_slope,
       rc.raw_ci_low,
       rc.raw_ci_high,
       c.reference_value,
       c.detrend_days,
       c.min_runs,
       c.min_spread
  from summary s
  join adj_ci  ci using (metric)
  join intercepts i using (metric)
  join raw_ci  rc using (metric)
  join summary_temp t using (metric)
  cross join cfg c
 order by s.metric
"""


@dataclass(frozen=True)
class FitRow:
    """One metric's fitted slope, and what the gate decided about it."""

    metric: str
    predictor: str
    n_runs: int
    slope: float
    intercept: float
    ci_low: float
    ci_high: float
    slope_pct_per_unit: float | None
    center_y: float | None
    reference_value: float
    spread: float
    r2_dew_point: float | None
    r2_temperature: float | None
    raw_slope: float | None
    raw_ci_low: float | None
    raw_ci_high: float | None
    detrend_days: float
    gate_on: bool
    gate_reason: str

    def sentence(self) -> str:
        """The fit in words, for `heat-fit --dry-run` and the verify doc."""
        if not self.gate_on:
            return f"{self.metric}: adjustment off ({self.gate_reason})"
        percent = self.slope_pct_per_unit
        return (
            f"{self.metric}: +1 °C dew point = {percent:+.2f}% "
            f"(95% CI {self.ci_low:+.4f} to {self.ci_high:+.4f} per °C, "
            f"n={self.n_runs}, spread {self.spread:.1f} °C)"
        )


def classify(
    *,
    n_runs: int,
    spread: float,
    ci_low: float,
    ci_high: float,
    min_runs: float,
    min_spread: float,
) -> tuple[bool, str]:
    """The honesty gate. Four conditions, in order, so the reason is specific.

    1. enough runs to separate heat from fitness;
    2. enough dew-point spread for there to be any heat to measure;
    3. Sen's CI excludes zero (the actual test of ``slope != 0``);
    4. and the slope is **negative**: a significant positive slope is a real finding
       (fitness, wind, course) but it is not a heat effect, so adjusting with it would
       hide the very thing this phase is measuring.
    """
    if n_runs < min_runs:
        return False, "too few runs"
    if spread < min_spread:
        return False, "not enough spread"
    if ci_low * ci_high <= 0:
        return False, "slope not significant"
    if ci_high >= 0:
        return False, "slope not negative"
    return True, "ok"


def compute(conn: Any) -> list[dict[str, Any]]:
    """Run the fit; one row per metric, no side effects."""
    with conn.cursor() as cur:
        cur.execute(FIT_SQL)
        names = [column.name for column in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def _decimal(value: Any) -> float | None:
    return None if value is None else float(value)


def store(conn: Any, rows: list[FitRow]) -> int:
    """Upsert the fitted rows. Two rows, one statement each, in one transaction."""
    written = 0
    with conn.transaction(), conn.cursor() as cur:
        for row in rows:
            cur.execute(
                "insert into heat_fit (metric, predictor, n_runs, slope, intercept, "
                "  ci_low, ci_high, slope_pct_per_unit, center_y, reference_value, "
                "  spread, r2_dew_point, r2_temperature, raw_slope, raw_ci_low, "
                "  raw_ci_high, detrend_days, gate_on, gate_reason, computed_at) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "        %s, %s, %s, %s, %s) "
                "on conflict (metric) do update set "
                "  predictor = excluded.predictor, n_runs = excluded.n_runs, "
                "  slope = excluded.slope, intercept = excluded.intercept, "
                "  ci_low = excluded.ci_low, ci_high = excluded.ci_high, "
                "  slope_pct_per_unit = excluded.slope_pct_per_unit, "
                "  center_y = excluded.center_y, "
                "  reference_value = excluded.reference_value, "
                "  spread = excluded.spread, r2_dew_point = excluded.r2_dew_point, "
                "  r2_temperature = excluded.r2_temperature, "
                "  raw_slope = excluded.raw_slope, raw_ci_low = excluded.raw_ci_low, "
                "  raw_ci_high = excluded.raw_ci_high, "
                "  detrend_days = excluded.detrend_days, "
                "  gate_on = excluded.gate_on, gate_reason = excluded.gate_reason, "
                "  computed_at = excluded.computed_at",
                (
                    row.metric, row.predictor, row.n_runs, row.slope, row.intercept,
                    row.ci_low, row.ci_high, row.slope_pct_per_unit, row.center_y,
                    row.reference_value, row.spread, row.r2_dew_point, row.r2_temperature,
                    row.raw_slope, row.raw_ci_low, row.raw_ci_high, row.detrend_days,
                    row.gate_on, row.gate_reason, datetime.now(timezone.utc),
                ),
            )
            written += 1
    return written


def _config(conn: Any) -> dict[str, float]:
    """The two config values a row needs even when there is nothing to fit."""
    with conn.cursor() as cur:
        cur.execute(
            "select analysis_cfg('weather_reference_dew_point_c')::numeric, "
            "       analysis_cfg('weather_detrend_days')::numeric"
        )
        row = cur.fetchone()
    return {"reference_value": float(row[0]), "detrend_days": float(row[1])}


def _unfitted(metric: str, config: dict[str, float]) -> FitRow:
    """A row for a metric with nothing to fit, so the gate is a recorded fact.

    Without it, `heat_fit` would simply have no row for that metric and the adjusted
    view would look identical to the observed one for a different reason -- which is
    exactly the kind of silence the gate exists to avoid.
    """
    return FitRow(
        metric=metric,
        predictor="dew_point_c",
        n_runs=0,
        slope=0.0,
        intercept=0.0,
        ci_low=0.0,
        ci_high=0.0,
        slope_pct_per_unit=None,
        center_y=None,
        reference_value=config["reference_value"],
        spread=0.0,
        r2_dew_point=None,
        r2_temperature=None,
        raw_slope=None,
        raw_ci_low=None,
        raw_ci_high=None,
        detrend_days=config["detrend_days"],
        gate_on=False,
        gate_reason="too few runs",
    )


def refit(conn: Any) -> list[FitRow]:
    """Compute, classify, store. Returns what was written; logs one line per metric."""
    rows: list[FitRow] = []
    for data in compute(conn):
        center = _decimal(data["center_y"])
        slope = float(data["slope"])
        gate_on, reason = classify(
            n_runs=int(data["n_runs"]),
            spread=float(data["spread"]),
            ci_low=float(data["ci_low"]),
            ci_high=float(data["ci_high"]),
            min_runs=float(data["min_runs"]),
            min_spread=float(data["min_spread"]),
        )
        rows.append(
            FitRow(
                metric=str(data["metric"]),
                predictor="dew_point_c",
                n_runs=int(data["n_runs"]),
                slope=slope,
                intercept=float(data["intercept"]),
                ci_low=float(data["ci_low"]),
                ci_high=float(data["ci_high"]),
                slope_pct_per_unit=None if not center else slope / center * 100,
                center_y=center,
                reference_value=float(data["reference_value"]),
                spread=float(data["spread"]),
                r2_dew_point=_decimal(data["r2_dew_point"]),
                r2_temperature=_decimal(data["r2_temperature"]),
                raw_slope=_decimal(data["raw_slope"]),
                raw_ci_low=_decimal(data["raw_ci_low"]),
                raw_ci_high=_decimal(data["raw_ci_high"]),
                detrend_days=float(data["detrend_days"]),
                gate_on=gate_on,
                gate_reason=reason,
            )
        )
    missing = [metric for metric in METRICS if metric not in {r.metric for r in rows}]
    if missing:
        config = _config(conn)
        rows.extend(_unfitted(metric, config) for metric in missing)
    if rows:
        store(conn, rows)
        for row in rows:
            log.info("heat-fit: %s", row.sentence())
    return rows
