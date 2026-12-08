-- 016_fitness_shared_hr_max.sql -- one HR_max derivation, not two.
--
-- 014 published analysis_hr_max() / analysis_hr_max_ok() and deliberately left
-- 009_fitness.sql alone, because dropping and recreating a materialized view that the
-- Phase 7 oracle measures is risk without benefit while the two copies are still kept
-- equal by tests. This migration finishes the job: fitness_estimate is recreated on the
-- functions, and the copy of the derivation inside it is deleted.
--
-- The output must be IDENTICAL, and that is not a hope:
--   * `analysis_hr_max()` is the same SQL as the deleted CTE (the override, then the
--     SECOND-highest runs.max_hr_bpm over the whole history, NULL below
--     fitness_hr_max_min_runs runs);
--   * `analysis_hr_max_ok()` is the same band (fitness_hr_max_min_bpm..max) that
--     `windows_ok` filtered on and that the 'implausible max HR' reason tested, and it is
--     a strict boolean, so a NULL HR_max still reads as false;
--   * tests/test_views_oracle.py (Phase 7) has to pass unchanged, and
--     tests/test_fitness_migration_live.py snapshots every row and column of
--     fitness_estimate and fitness_trend before and after this file is applied.
--
-- Postgres has no `create or replace` for a materialized view, so everything that reads it
-- is dropped first and recreated here verbatim from where it came from:
--     fitness_trend          (009)
--     fitness_estimate_adj   (012)
--     fitness_trend_adj      (012, over fitness_estimate_adj)
-- The grants, the column comments and the unique index (needed for REFRESH ...
-- CONCURRENTLY) are re-issued, and the refresh hook in collector/db.py needs no change:
-- the object keeps its name and its dependencies.
--
-- UNCONFIRMED at write time: that the dependent list above is complete. The migration is
-- preceded by a live test that walks pg_depend/pg_rewrite and fails if a fourth object
-- reads the matview.

-- ---------------------------------------------------------------------------
-- 1. Drop the dependents, innermost first, then the materialized view.
-- ---------------------------------------------------------------------------

drop view if exists fitness_trend_adj;
drop view if exists fitness_estimate_adj;
drop view if exists fitness_trend;
drop materialized view if exists fitness_estimate;

-- ---------------------------------------------------------------------------
-- 2. The matview, now on the shared functions. Everything except the derivation is
--    byte-for-byte what 009 said.
-- ---------------------------------------------------------------------------

create materialized view fitness_estimate as
with cfg as (
    -- fitness_hr_max_bpm, fitness_hr_max_min_runs, fitness_hr_max_min_bpm and
    -- fitness_hr_max_max_bpm used to be read here. They are read by analysis_hr_max()
    -- and analysis_hr_max_ok() now, which is the point of this migration -- so the
    -- matview no longer names them and cannot drift from the zones.
    select analysis_cfg('fitness_rest_window_days')      as rest_window_days,
           analysis_cfg('fitness_rest_days_min')         as rest_days_min,
           analysis_cfg('fitness_warmup_s')              as warmup_s,
           analysis_cfg('fitness_window_s')              as window_s,
           analysis_cfg('fitness_window_min_samples')    as min_samples,
           analysis_cfg('fitness_window_span_s')         as min_span_s,
           analysis_cfg('fitness_speed_cv_max')          as speed_cv_max,
           analysis_cfg('fitness_hr_range_max_bpm')      as hr_range_max,
           analysis_cfg('fitness_hrr_min')               as hrr_min,
           analysis_cfg('fitness_hrr_max')               as hrr_max,
           analysis_cfg('fitness_speed_min_m_per_s')     as speed_min,
           analysis_cfg('fitness_speed_max_m_per_s')     as speed_max,
           analysis_cfg('fitness_grade_min')             as grade_min,
           analysis_cfg('fitness_grade_max')             as grade_max,
           analysis_cfg('fitness_min_distance_m')        as min_distance_m,
           analysis_cfg('fitness_min_windows')           as min_windows
),
-- The HR_max derivation used to live here as its own CTE (hr_max_history). It is
-- analysis_hr_max() now -- published in 014, and the same value the heart-rate zones are
-- computed from -- so this database has ONE derivation instead of two.
per_run as (
    select r.activity_id,
           r.local_date,
           r.indoor,
           c.*,
           rest.hr_rest_bpm,
           rest.rest_days,
           -- hr_max_derived_bpm is GONE: it was never published and the only way to keep
           -- it was to duplicate the derivation this migration exists to remove. The
           -- question it answered ("did the override win?") is analysis_cfg's to answer.
           --
           -- The cast is not decoration. 009's column was **double precision** and printed
           -- '185.0'; analysis_hr_max() returns numeric, which printed '185' -- the same
           -- quantity, a different stored row, and a different type for everything that
           -- reads the table. Casting back to double precision restores both. Measured,
           -- not guessed: tests/test_fitness_migration_live.py compares the type
           -- (pg_attribute/format_type) and the text of every column on every row before
           -- and after this migration, and the first run of that comparison is what found
           -- this.
           h.hr_max_bpm::double precision
      from (select runs.*, runs.start_time_local::date as local_date from runs) r  -- runs has no local_date column
     cross join cfg c
     cross join lateral (select analysis_hr_max() as hr_max_bpm) h
     cross join lateral (
         select percentile_cont(0.5) within group (order by w.resting_hr_bpm) as hr_rest_bpm,
                count(*)                                                      as rest_days
           from wellness_daily w
          where w.resting_hr_bpm is not null
            and w.date between r.local_date - c.rest_window_days::int
                           and r.local_date - 1
     ) rest
     where r.start_time_local is not null
),
-- One row per sample of an outdoor run, tagged with the window it belongs to.
samples as (
    select s.activity_id,
           floor(s.t_s / p.window_s)::int as window_no,
           s.t_s, s.hr_bpm, s.speed_m_per_s, s.distance_m, s.altitude_m
      from run_samples s
      join per_run p using (activity_id)
     where p.indoor is not true
),
window_stats as (
    select activity_id, window_no,
           min(t_s)                                        as t_first,
           max(t_s) - min(t_s)                             as span_s,
           count(*)                                        as samples,
           count(altitude_m)                               as altitude_samples,
           count(hr_bpm)                                   as hr_samples,
           count(speed_m_per_s)                            as speed_samples,
           avg(hr_bpm)                                     as hr_bpm,
           avg(speed_m_per_s) * 60                         as speed_m_min,
           stddev_samp(speed_m_per_s)                      as speed_sd,
           max(hr_bpm) - min(hr_bpm)                       as hr_span,
           max(distance_m) - min(distance_m)               as distance_m,
           -- Grade = least-squares slope of altitude over distance (m/m): signed
           -- (downhill negative), exact on a straight ramp, and every sample
           -- weighs in, so one GPS altitude step cannot make a cliff. Replaces a
           -- smoothed first-minus-last that read a 1.67 % ramp as 1.53 %.
           regr_slope(altitude_m, distance_m)              as grade
      from samples
     group by activity_id, window_no
),
windows_ok as (
    select w.*,
           p.local_date,
           p.hr_rest_bpm, p.hr_max_bpm,
           p.hrr_min, p.hrr_max, p.min_windows,
           case when p.hr_max_bpm > p.hr_rest_bpm
                then (w.hr_bpm - p.hr_rest_bpm) / (p.hr_max_bpm - p.hr_rest_bpm)
           end                                             as hrr
      from window_stats w                          -- w.* already carries grade
      join per_run p using (activity_id)
     -- A run that fails the per-run gates gets NO estimate (it used to be estimated
     -- and labelled 'no resting heart rate' at the same time).
     where p.rest_days >= p.rest_days_min
       and analysis_hr_max_ok()                      -- the same band, as a function
       and p.hr_max_bpm >= p.hr_rest_bpm + 20
       and w.t_first >= p.warmup_s
       and w.span_s >= p.min_span_s
       and w.samples >= p.min_samples
       and w.altitude_samples = w.samples           -- a grade needs altitude everywhere
       and w.hr_samples = w.samples                 -- and an intensity needs a pulse
       and w.speed_samples = w.samples
       and w.distance_m >= p.min_distance_m
       and w.speed_m_min / 60 between p.speed_min and p.speed_max
       -- regr_slope is NULL when distance does not change: such a window is dropped
       and w.grade between p.grade_min and p.grade_max
       and w.speed_sd / nullif(w.speed_m_min / 60, 0) <= p.speed_cv_max
       and w.hr_span <= p.hr_range_max
),
window_estimates as (
    select w.activity_id,
           w.local_date,
           w.min_windows,
           w.hr_bpm,
           w.speed_m_min,
           w.grade,
           w.hr_max_bpm,
           w.hr_rest_bpm,
           (0.2 * w.speed_m_min + 0.9 * w.speed_m_min * w.grade + 3.5) as vo2_ml_kg_min,
           ((0.2 * w.speed_m_min + 0.9 * w.speed_m_min * w.grade + 3.5) - 3.5)
               / w.hrr + 3.5                                           as vo2max_est
      from windows_ok w
     where w.hrr between w.hrr_min and w.hrr_max
),
per_run_estimate as (
    select activity_id,
           min(local_date)                                    as local_date,
           count(*)                                           as valid_windows,
           percentile_cont(0.5) within group (order by vo2max_est)::numeric
                                                              as vo2max_est,
           avg(vo2_ml_kg_min)                                 as vo2_avg_ml_kg_min,
           avg(hr_bpm)                                        as hr_avg_bpm,
           avg(speed_m_min)                                   as speed_avg_m_min,
           avg(grade)                                         as grade_avg,
           max(hr_max_bpm)                                    as hr_max_bpm,
           max(hr_rest_bpm)                                   as hr_rest_bpm,
           max(min_windows)                                   as min_windows
      from window_estimates
     group by activity_id
)
select r.activity_id,
       r.local_date,
       r.indoor,
       e.valid_windows,
       -- round() has no (double precision, int) overload: cast first, or the
       -- whole view fails to plan.
       -- no number from fewer than fitness_min_windows windows (it used to print
       -- one next to 'not enough steady windows')
       case when e.valid_windows >= e.min_windows
            then round(e.vo2max_est, 1) end                   as vo2max_est,
       round(e.vo2_avg_ml_kg_min::numeric, 1)                 as vo2_avg_ml_kg_min,
       round(e.hr_avg_bpm::numeric, 0)                        as hr_avg_bpm,
       round(e.speed_avg_m_min::numeric, 1)                   as speed_avg_m_min,
       round(e.grade_avg::numeric, 3)                         as grade_avg,
       e.hr_max_bpm,
       e.hr_rest_bpm,
       r.max_hr_bpm                                           as garmin_max_hr_bpm,
       case
           when r.indoor then 'treadmill'
           when p.rest_days is null or p.rest_days < p.rest_days_min
               then 'no resting heart rate'
           when p.hr_max_bpm is null
               then 'no max heart rate'
           when not analysis_hr_max_ok()
               then 'implausible max HR'
           when e.valid_windows is null
               then 'no steady window'
           when e.valid_windows < e.min_windows
               then 'not enough steady windows'
       end                                                    as skipped_reason
  from (select runs.*, runs.start_time_local::date as local_date from runs) r  -- runs has no local_date column
  join per_run p using (activity_id)
  left join per_run_estimate e using (activity_id)
 where r.start_time_local is not null;
create unique index fitness_estimate_activity_id_idx
    on fitness_estimate (activity_id);          -- REFRESH ... CONCURRENTLY needs it


comment on materialized view fitness_estimate is
    'One row per run: an ESTIMATE of VO2 max (ml/kg/min) from the ACSM running '
    'equation and Swain''s %HRR ~= %VO2R over the run''s valid 60-second windows. '
    'Materialized: refresh with `collector refresh-views` (the normalize hook does '
    'it automatically when runs, run_samples or wellness_daily change).';
comment on column fitness_estimate.activity_id is
    'runs.activity_id. Unique: the view holds one row per run, including runs that '
    'produced no estimate (see skipped_reason).';
comment on column fitness_estimate.local_date is
    'runs.start_time_local date -- the local date the run happened on.';
comment on column fitness_estimate.indoor is
    'runs.indoor. A treadmill run is never estimated: its speed comes from the wrist.';
comment on column fitness_estimate.valid_windows is
    'How many 60-second windows passed every filter. NULL when the run was never '
    'examined (treadmill) or could not be (no resting HR, no max HR).';
comment on column fitness_estimate.vo2max_est is
    'ESTIMATE, not a measurement: median of the run''s valid windows, each computed '
    'as (VO2 - 3.5) / %HRR + 3.5 where VO2 = 0.2*v + 0.9*v*grade + 3.5 (v in m/min). '
    'Null when the run has fewer than fitness_min_windows valid windows.';
comment on column fitness_estimate.vo2_avg_ml_kg_min is
    'Mean oxygen COST of the run''s valid windows, in ml/kg/min -- not a VO2 max.';
comment on column fitness_estimate.hr_avg_bpm is
    'Mean heart rate across the valid windows (bpm).';
comment on column fitness_estimate.speed_avg_m_min is
    'Mean speed across the valid windows (m/min).';
comment on column fitness_estimate.grade_avg is
    'Mean signed grade of the valid windows (m/m, negative downhill).';
comment on column fitness_estimate.hr_max_bpm is
    'The HR_max the estimate used: fitness_hr_max_bpm when it is not 0, otherwise '
    'the second-highest runs.max_hr_bpm over the whole history.';
comment on column fitness_estimate.hr_rest_bpm is
    'Median wellness_daily.resting_hr_bpm over the days before the run.';
comment on column fitness_estimate.garmin_max_hr_bpm is
    'This run''s own runs.max_hr_bpm, as Garmin recorded it -- for the verify step '
    'that prints the top five.';
comment on column fitness_estimate.skipped_reason is
    'Why there is no estimate: treadmill, no resting heart rate, no max heart rate, '
    'implausible max HR, no steady window, not enough steady windows.';

grant select on fitness_estimate to grafana_ro;

-- ---------------------------------------------------------------------------
-- 3. The dependents, recreated verbatim from 009 and 012.
-- ---------------------------------------------------------------------------

create view fitness_trend as
with days as (
    select generate_series(
               coalesce((select min(local_date) from fitness_estimate),
                        (now() at time zone analysis_tz())::date),
               (now() at time zone analysis_tz())::date,
               interval '1 day'
           )::date as date
),
per_day as (
    select d.date,
           count(f.activity_id)                                      as estimates,
           percentile_cont(0.5) within group (order by f.vo2max_est) as median_vo2max_est
      from days d
      left join fitness_estimate f
        on f.local_date between d.date - (analysis_cfg('fitness_trend_window_days')::int - 1)
                            and d.date
       and f.vo2max_est is not null
     group by d.date
)
select date,
       estimates,
       round(median_vo2max_est::numeric, 1) as median_vo2max_est,
       case when estimates >= analysis_cfg('fitness_trend_min_runs')
            then round(median_vo2max_est::numeric, 1) end  as trend_vo2max_est
  from per_day;

comment on view fitness_trend is
    'One row per local day from the first estimate to today: how many runs in the '
    'rolling window have an estimate, their median, and the published trend (NULL '
    'until fitness_trend_min_runs estimates are in the window).';
comment on column fitness_trend.date is
    'The local date the trend is as of. Runs on or before this date and inside the '
    'rolling window count.';
comment on column fitness_trend.estimates is
    'Estimates in the last fitness_trend_window_days days, ending today.';
comment on column fitness_trend.median_vo2max_est is
    'Median of those estimates (ml/kg/min), shown even below the minimum run count '
    'so the panel can draw it before it is trustworthy.';
comment on column fitness_trend.trend_vo2max_est is
    'The published ESTIMATE: the median, or NULL below fitness_trend_min_runs '
    'estimates. Never a number derived from fewer runs than that.';

grant select on fitness_trend to grafana_ro;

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

grant select on fitness_estimate_adj to grafana_ro;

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

grant select on fitness_trend_adj to grafana_ro;

-- ---------------------------------------------------------------------------
-- 4. Populate it. A `create materialized view` never fills itself, and the refresh hook
--    only runs after a normalize, so a deploy would otherwise leave the panel empty until
--    the next sync. Plain REFRESH, not CONCURRENTLY: that cannot run in a transaction.
-- ---------------------------------------------------------------------------

refresh materialized view fitness_estimate;
