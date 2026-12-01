-- 012_weather.sql -- the weather each outdoor run happened in, and the heat-adjusted
-- versions of the efficiency and fitness series.
--
-- Why: heat and humidity raise heart rate at the same pace, so a hot month looks
-- exactly like lost fitness in aerobic_efficiency and in the Phase 7 estimate. This
-- migration stores hourly weather per (rounded position, hour) and a small table of
-- fitted heat slopes, then publishes adjusted views so a real fitness change can be
-- told apart from a hot month.
--
-- Privacy: a position is stored at ONE DECIMAL DEGREE (about 11 km), and only ever
-- after rounding -- in the parser, before the file name and before the database.
--
-- The fit is done on DETRENDED residuals (see 012's heat_fit comments and
-- collector/heat.py): in this house fitness and the season are confounded (fitness
-- peaked in summer 2025), so a raw y-vs-dew-point fit is biased toward zero. The raw
-- slope is still computed and stored, for comparison only.

insert into analysis_config (key, value, description) values
    ('weather_home_lat', 0,
     'Home latitude for a run whose file carries no position, 1 decimal degree. '
     '0 means NOT SET (and 0,0 is never used as a location)'),
    ('weather_home_lon', 0,
     'Home longitude, 1 decimal degree. 0 means NOT SET'),
    ('weather_reference_dew_point_c', 10,
     'The dew point every adjusted value is corrected to (degrees Celsius)'),
    ('weather_fit_min_runs', 25,
     'Runs with a detrended value and a dew point before a slope is published at all'),
    ('weather_fit_min_spread_c', 4,
     'Dew-point spread (max - min, degrees Celsius) the fit needs: a single-season '
     'history has no heat to measure'),
    ('weather_fit_ci_z', 1.96,
     'z for Sen''s 95% confidence interval of the Theil-Sen slope, and for the gate'),
    ('weather_detrend_days', 30,
     'Half-width in days of the window whose median is removed from each run before '
     'fitting (the seasonal baseline)'),
    ('weather_detrend_min_runs', 5,
     'Neighbouring runs (excluding the run itself) needed inside that window, else the '
     'run is not used in the fit'),
    ('weather_retry_after_hours', 6,
     'How long a day the archive does not have yet waits before the next attempt'),
    ('weather_min_coverage', 0.5,
     'Share of a run''s seconds the hourly rows must cover before a mean is published'),
    ('weather_recent_days', 7,
     'A day the archive does not have yet is fetched from the forecast API while it is '
     'this recent'),
    ('briefing_warm_temperature_c', 24,
     'The morning briefing appends "warm: N °C" at or above this temperature'),
    ('briefing_warm_dew_point_c', 18,
     '... or at or above this dew point')
on conflict (key) do nothing;

-- ---------------------------------------------------------------------------
-- Where the run was.
-- ---------------------------------------------------------------------------
alter table runs add column start_lat numeric(4,1);
alter table runs add column start_lon numeric(5,1);

comment on column runs.start_lat is
    'Rounded start latitude, 1 decimal degree (~11 km), from the FIT file''s first '
    'position record (semicircles * 180 / 2^31), else the detail JSON''s '
    'summaryDTO.startLatitude, else NULL. Never stored unrounded.';
comment on column runs.start_lon is
    'Rounded start longitude, 1 decimal degree. See start_lat.';

-- ---------------------------------------------------------------------------
-- weather_hourly: one row per (rounded position, hour).
-- ---------------------------------------------------------------------------
create table weather_hourly (
    lat           numeric(4,1) not null,
    lon           numeric(5,1) not null,
    ts            timestamptz  not null,
    temperature_c real,
    dew_point_c   real,
    humidity_pct  real,
    wind_kmh      real,
    source_file   text         not null,
    loaded_at     timestamptz  not null default now(),
    primary key (lat, lon, ts)
);

comment on table weather_hourly is
    'Hourly weather from Open-Meteo, one row per hour at a position rounded to 0.1 '
    'degree. Rebuilt from raw/weather/<lat>_<lon>/<YYYY-MM>.json (the archive) and '
    'raw/weather_recent/<lat>_<lon>/<YYYY-MM>.json (the forecast API, for days the '
    'archive does not have yet) by `collector normalize --all`, with no network.';
comment on column weather_hourly.lat is
    'Rounded latitude (numeric, so the join with runs.start_lat is exact).';
comment on column weather_hourly.lon is 'Rounded longitude.';
comment on column weather_hourly.ts is
    'Start of the hour, as an absolute instant (Open-Meteo is asked for unixtime, so '
    'the repeated hour at the DST fall-back is two distinct rows).';
comment on column weather_hourly.temperature_c is
    'Air temperature at 2 m, degrees Celsius (Open-Meteo temperature_2m).';
comment on column weather_hourly.dew_point_c is
    'Dew point at 2 m, degrees Celsius (dew_point_2m). THE predictor: it carries '
    'temperature and humidity in one number.';
comment on column weather_hourly.humidity_pct is
    'Relative humidity at 2 m, per cent (relative_humidity_2m). Context only.';
comment on column weather_hourly.wind_kmh is
    'Wind speed at 10 m, km/h (wind_speed_10m, Open-Meteo''s default unit).';
comment on column weather_hourly.source_file is
    'The raw file this row came from, relative to raw/. Normalize reads '
    'raw/weather_recent/ FIRST and raw/weather/ second, so the archive overwrites a '
    'recent-API value for the same hour once it catches up.';

-- ---------------------------------------------------------------------------
-- weather_request_log: what has been asked for, and when, so a day the archive does
-- not have yet is retried after a delay instead of every cycle.
-- ---------------------------------------------------------------------------
create table weather_request_log (
    lat             numeric(4,1) not null,
    lon             numeric(5,1) not null,
    month           date         not null,
    attempts        smallint     not null default 1,
    last_attempt_at timestamptz  not null default now(),
    outcome         text         not null,
    detail          text,
    primary key (lat, lon, month),
    constraint weather_request_log_outcome
        check (outcome in ('fetched', 'cached', 'pending', 'failed', 'rejected')),
    constraint weather_request_log_month
        check (month = date_trunc('month', month)::date)
);

comment on table weather_request_log is
    'One row per (rounded position, month) the collector has asked about: attempts, '
    'when, and the last outcome. Drives the pending backoff -- a month the archive '
    'does not have yet is retried after weather_retry_after_hours, not every cycle -- '
    'and is the restore source for garmin_weather_requests_total.';
comment on column weather_request_log.month is
    'First day of the month the request covered; always date_trunc(''month'', month).';
comment on column weather_request_log.outcome is
    'fetched (wrote a file), cached (a file was already there), pending (the archive '
    'has no data for those days yet), failed (HTTP/timeout), rejected (4xx: the '
    'request itself is wrong and will never succeed).';

-- ---------------------------------------------------------------------------
-- heat_fit: the fitted slope per metric. Two rows, overwritten wholesale by
-- `collector heat-fit` after every normalize. Never typed into code.
-- ---------------------------------------------------------------------------
create table heat_fit (
    metric             text         primary key,
    predictor          text         not null,
    n_runs             integer      not null,
    slope              numeric      not null,
    intercept          numeric      not null,
    ci_low             numeric      not null,
    ci_high            numeric      not null,
    slope_pct_per_unit numeric,
    center_y           numeric,
    reference_value    numeric      not null,
    spread             numeric      not null,
    r2_dew_point       numeric,
    r2_temperature     numeric,
    raw_slope          numeric,
    raw_ci_low         numeric,
    raw_ci_high        numeric,
    detrend_days       numeric      not null,
    gate_on            boolean      not null,
    gate_reason        text         not null,
    computed_at        timestamptz  not null default now(),
    constraint heat_fit_metric check (metric in ('efficiency', 'vo2max')),
    constraint heat_fit_predictor check (predictor in ('dew_point_c', 'temperature_c'))
);

comment on table heat_fit is
    'The fitted heat slope per metric, from the runs that pass the fit''s own '
    'conditions. Two rows: efficiency (aerobic_efficiency, easy runs) and vo2max (the '
    'Phase 7 estimate). Rewritten by `collector heat-fit`, which runs after every '
    'normalize; nothing else writes it and no threshold lives in code.';
comment on column heat_fit.predictor is
    'Always dew_point_c (decided 2026-11-30). temperature_c is still fitted, but only '
    'so r2_temperature can be reported next to r2_dew_point.';
comment on column heat_fit.slope is
    'Theil-Sen slope of DETRENDED value against dew point: units of the metric per '
    'degree Celsius. Negative means heat costs efficiency. This is the number the '
    'adjustment uses.';
comment on column heat_fit.intercept is
    'median(residual - slope*dew_point), the Theil-Sen line''s own intercept.';
comment on column heat_fit.ci_low is
    'Lower bound of Sen''s 95% confidence interval of the slope (order statistics of '
    'the pairwise slopes, z from weather_fit_ci_z).';
comment on column heat_fit.slope_pct_per_unit is
    'slope / center_y * 100: the sentence "+1 C dew point = x % of efficiency".';
comment on column heat_fit.center_y is
    'Median of the observed metric over the runs in the fit: the typical value the '
    'percentage is relative to.';
comment on column heat_fit.spread is
    'Dew-point spread (max - min) over the runs in the fit, degrees Celsius.';
comment on column heat_fit.raw_slope is
    'The same fit WITHOUT detrending, reported for comparison only (verify batch 6). '
    'In this house it is biased toward zero by the season/fitness confound.';
comment on column heat_fit.detrend_days is
    'Half-width in days of the window whose median was removed before fitting.';
comment on column heat_fit.gate_on is
    'True only when all four gate conditions hold (enough runs, enough spread, the CI '
    'excludes zero, and the slope is negative). When false every *_adj value equals '
    'the observed one.';
comment on column heat_fit.gate_reason is
    'ok, too few runs, not enough spread, slope not significant or slope not negative.';

-- ---------------------------------------------------------------------------
-- per_run_weather: the run, mapped onto the hours it covered.
-- ---------------------------------------------------------------------------
create or replace view per_run_weather as
with cfg as (
    -- 0 is "not set": 0,0 is a real place and a terrible default, so it can never be
    -- mistaken for a configured home.
    select nullif(analysis_cfg('weather_home_lat'), 0) as home_lat,
           nullif(analysis_cfg('weather_home_lon'), 0) as home_lon
),
spans as (
    select r.activity_id,
           r.indoor,
           r.start_time,
           r.start_time
             + make_interval(secs => coalesce(r.moving_duration_s::double precision,
                                              r.duration_s::double precision, 0)) as end_time,
           round(coalesce(r.start_lat, c.home_lat), 1) as lat,
           round(coalesce(r.start_lon, c.home_lon), 1) as lon,
           case when r.start_lat is not null and r.start_lon is not null then 'run'
                when c.home_lat is not null and c.home_lon is not null then 'home'
                else 'none' end as position_source
      from runs r
      cross join cfg c
     where r.start_time is not null
),
overlap as (
    select s.activity_id,
           w.ts, w.temperature_c, w.dew_point_c, w.humidity_pct, w.wind_kmh,
           extract(epoch from (
               least(w.ts + interval '1 hour', s.end_time) - greatest(w.ts, s.start_time)
           ))::numeric as overlap_s
      from spans s
      join weather_hourly w
        on w.lat = s.lat
       and w.lon = s.lon
       -- half-open hourly buckets: a run that ends on the hour does not borrow the
       -- next hour's weather
       and w.ts < s.end_time
       and w.ts + interval '1 hour' > s.start_time
     where s.indoor is not true
),
means as (
    select s.activity_id,
           s.indoor,
           s.position_source,
           s.start_time,
           (s.start_time at time zone analysis_tz())::date          as local_date,
           extract(epoch from (s.end_time - s.start_time))         as span_s,
           count(o.ts)                                             as hours,
           coalesce(sum(o.overlap_s), 0)                           as covered_s,
           sum(o.temperature_c::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.temperature_c is not null), 0)
                                                                   as temperature_c,
           sum(o.dew_point_c::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.dew_point_c is not null), 0)
                                                                   as dew_point_c,
           sum(o.humidity_pct::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.humidity_pct is not null), 0)
                                                                   as humidity_pct,
           sum(o.wind_kmh::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.wind_kmh is not null), 0)
                                                                   as wind_kmh
      from spans s
      left join overlap o using (activity_id)
     group by s.activity_id, s.indoor, s.position_source, s.start_time, s.end_time
),
gated as (
    select m.*,
           m.covered_s >= analysis_cfg('weather_min_coverage') * nullif(m.span_s, 0)
                                                               as covered_enough
      from means m
)
select activity_id,
       indoor,
       position_source,
       local_date,
       start_time,
       hours,
       covered_s,
       case when covered_enough then temperature_c end          as temperature_c,
       case when covered_enough then dew_point_c   end          as dew_point_c,
       case when covered_enough then humidity_pct  end          as humidity_pct,
       case when covered_enough then wind_kmh      end          as wind_kmh,
       case when indoor then 'indoor'
            when position_source = 'none' then 'no position'
            when coalesce(covered_s, 0) <= 0 then 'no data yet'
            when not covered_enough then 'partial coverage'
       end                                                      as weather_note
  from gated;

comment on view per_run_weather is
    'One row per run: its weather, time-weighted over the hourly rows that overlap it, '
    'at a position rounded to 0.1 degree. weather_note says why a run has no numbers '
    '(indoor, no position, no data yet, partial coverage), so an absent value is never '
    'mistaken for a cold day.';
comment on column per_run_weather.position_source is
    'run (the file carried a position), home (analysis_config fallback) or none.';
comment on column per_run_weather.covered_s is
    'Seconds of the run that fall inside an hour row we have.';
comment on column per_run_weather.dew_point_c is
    'Time-weighted mean dew point over the run, degrees Celsius. The analysis input.';
comment on column per_run_weather.weather_note is
    'NULL when the run has weather. Otherwise why not: indoor, no position, no data '
    'yet, partial coverage.';

-- ---------------------------------------------------------------------------
-- The adjusted series. When the gate is off, *_adj equals the observed value.
-- ---------------------------------------------------------------------------
create or replace view aerobic_efficiency_adj as
select e.activity_id,
       e.local_date,
       e.moving_duration_s,
       e.avg_hr_bpm,
       e.m_per_min_per_bpm,
       e.rolling_median_m_per_min_per_bpm,
       w.dew_point_c,
       w.temperature_c,
       w.weather_note,
       coalesce(f.gate_on, false)                              as gate_on,
       case when f.gate_on
            then e.m_per_min_per_bpm
                 + f.slope * (f.reference_value - w.dew_point_c)
            else e.m_per_min_per_bpm end                       as m_per_min_per_bpm_adj
  from aerobic_efficiency e
  left join per_run_weather w using (activity_id)
  left join lateral (
      select * from heat_fit
       where metric = 'efficiency' and predictor = 'dew_point_c'
       order by computed_at desc limit 1
  ) f on true;

comment on view aerobic_efficiency_adj is
    'aerobic_efficiency plus the run''s dew point and its heat-adjusted value: the '
    'observed value corrected to weather_reference_dew_point_c with the fitted slope. '
    'When heat_fit.gate_on is false the adjusted column is identical to the observed '
    'one.';

create or replace view fitness_estimate_adj as
select f.activity_id,
       f.local_date,
       f.indoor,
       f.vo2max_est,
       f.valid_windows,
       w.dew_point_c,
       w.temperature_c,
       w.weather_note,
       coalesce(h.gate_on, false)                              as gate_on,
       case when h.gate_on
            then f.vo2max_est + h.slope * (h.reference_value - w.dew_point_c)
            else f.vo2max_est end                              as vo2max_est_adj
  from fitness_estimate f
  left join per_run_weather w using (activity_id)
  left join lateral (
      select * from heat_fit
       where metric = 'vo2max' and predictor = 'dew_point_c'
       order by computed_at desc limit 1
  ) h on true;

comment on view fitness_estimate_adj is
    'fitness_estimate plus the run''s dew point and its heat-adjusted VO2 estimate. '
    'Same gate as aerobic_efficiency_adj: when it is off, the adjusted column is the '
    'observed one.';

create or replace view fitness_trend_adj as
with days as (
    select generate_series(
               coalesce((select min(local_date) from fitness_estimate_adj),
                        (now() at time zone analysis_tz())::date),
               (now() at time zone analysis_tz())::date,
               interval '1 day'
           )::date as date
),
per_day as (
    select d.date,
           count(a.activity_id)                                         as estimates,
           (percentile_cont(0.5) within group (order by a.vo2max_est_adj))::numeric
                                                                        as median_adj,
           bool_or(coalesce(a.gate_on, false))                          as heat_adjusted
      from days d
      left join fitness_estimate_adj a
        on a.local_date between d.date - (analysis_cfg('fitness_trend_window_days')::int - 1)
                            and d.date
       and a.vo2max_est_adj is not null
     group by d.date
)
select date,
       estimates,
       round(median_adj, 1)                                as median_vo2max_est_adj,
       case when estimates >= analysis_cfg('fitness_trend_min_runs')
            then round(median_adj, 1) end                  as trend_vo2max_est_adj,
       coalesce(heat_adjusted, false)                      as heat_adjusted
  from per_day;

comment on view fitness_trend_adj is
    'The Phase 7 fitness trend re-derived over the heat-adjusted estimates: per local '
    'day, the rolling 28-day median and the published value (NULL below '
    'fitness_trend_min_runs). heat_adjusted says whether the numbers behind that day '
    'were corrected at all.';
comment on column fitness_trend_adj.heat_adjusted is
    'True when at least one estimate in the window was heat-adjusted (gate on).';

grant select on per_run_weather to grafana_ro;
grant select on aerobic_efficiency_adj to grafana_ro;
grant select on fitness_estimate_adj to grafana_ro;
grant select on fitness_trend_adj to grafana_ro;
grant select on weather_hourly to grafana_ro;
grant select on heat_fit to grafana_ro;
