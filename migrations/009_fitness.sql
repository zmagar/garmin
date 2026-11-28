-- 009_fitness.sql -- a running-fitness estimate from the runs we already store.
--
-- Garmin's own VO2 max is not in the API. What we can compute is an ESTIMATE per
-- run from three published pieces, applied to 60-second windows of an outdoor run:
--
--   1. the ACSM running equation       VO2      = 0.2*v + 0.9*v*grade + 3.5
--      (v in m/min, grade as a fraction; ACSM's Guidelines for Exercise Testing
--      and Prescription, running equation)
--   2. heart-rate reserve               %HRR     = (HR - HR_rest) / (HR_max - HR_rest)
--      (Karvonen)
--   3. %HRR ~= %VO2R                    VO2max   = (VO2 - 3.5) / %HRR + 3.5
--      (Swain & Leutholtz, Metabolic Calculations, ACSM resource manual)
--
-- The result is noisy by construction, so it is published as a trend (a 28-day
-- rolling median) and labelled an estimate in every column comment and in the
-- dashboard panel. It is NOT a measurement and it is not Garmin's number.
--
-- Every threshold is an analysis_config row below, so tuning the filters means
-- editing a number rather than a view.

insert into analysis_config (key, value, description) values
    ('fitness_hr_max_bpm',            0, 'HR_max used by the estimate. 0 = derive it from the '
                                        'data (the second-highest runs.max_hr_bpm over the whole '
                                        'history, so a single cadence-lock spike is ignored)'),
    ('fitness_hr_max_min_runs',      20, 'Runs with max_hr_bpm needed before a derived HR_max is '
                                         'trusted; below this a run gets no estimate'),
    ('fitness_hr_max_min_bpm',      150, 'A derived HR_max below this is implausible: no estimate '
                                         'is produced until fitness_hr_max_bpm is set'),
    ('fitness_hr_max_max_bpm',      210, 'A derived HR_max above this is implausible'),
    ('fitness_rest_window_days',      7, 'Days before a run the resting heart rate is taken over'),
    ('fitness_rest_days_min',         3, 'Nights of resting HR needed before a run is estimated'),
    ('fitness_warmup_s',            300, 'Windows starting before this many seconds are ignored '
                                         '(heart rate lags the effort)'),
    ('fitness_window_s',             60, 'Length of one estimation window'),
    ('fitness_window_min_samples',   10, 'Samples a window needs (5 s samples: 10 of 13)'),
    ('fitness_window_span_s',        50, 'Seconds a window must span to be used'),
    ('fitness_speed_cv_max',       0.05, 'Maximum coefficient of variation of speed in a window'),
    ('fitness_hr_range_max_bpm',      8, 'Maximum max-min heart rate inside a window'),
    ('fitness_hrr_min',            0.55, 'Lowest %HRR a window may have (below is not steady effort)'),
    ('fitness_hrr_max',            0.85, 'Highest %HRR a window may have (above is not steady state)'),
    ('fitness_speed_min_m_per_s',   2.2, 'Slowest speed a window may average (m/s). 2.2 m/s is '
                                         'about 134 m/min, where the ACSM running equation applies'),
    ('fitness_speed_max_m_per_s',   6.0, 'Fastest speed a window may average (m/s)'),
    ('fitness_grade_min',         -0.02, 'Lowest signed grade a window may have. ACSM is for level '
                                         'and uphill running: a downhill window is excluded'),
    ('fitness_grade_max',          0.15, 'Largest signed grade a window may have (GPS altitude is '
                                         'noisy)'),
    ('fitness_min_distance_m',       50, 'Distance a window must cover for a usable grade'),
    ('fitness_min_windows',           5, 'Valid windows a run needs before it gets an estimate'),
    ('fitness_trend_window_days',    28, 'Rolling window of the fitness trend median'),
    ('fitness_trend_min_runs',        3, 'Estimates needed in the rolling window before a trend '
                                         'is published')
on conflict (key) do nothing;

-- ---------------------------------------------------------------------------
-- fitness_estimate: one row per run, MATERIALIZED.
--
-- Materialized for the same reason run_hr_drift is: it aggregates every 5-second
-- sample of every outdoor run, and the dashboard reads it on every refresh.
-- `collector/db.py` refreshes it through the post-normalize hook (REFRESH_TARGETS:
-- runs, run_samples, wellness_daily), so a corrected resting heart rate re-derives
-- the runs it affects and nothing else has to know.
-- ---------------------------------------------------------------------------
create materialized view fitness_estimate as
with cfg as (
    select analysis_cfg('fitness_hr_max_bpm')            as hr_max_override,
           analysis_cfg('fitness_hr_max_min_runs')       as hr_max_min_runs,
           analysis_cfg('fitness_hr_max_min_bpm')        as hr_max_min,
           analysis_cfg('fitness_hr_max_max_bpm')        as hr_max_max,
           analysis_cfg('fitness_rest_window_days')      as rest_window_days,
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
-- One row: the HR_max the data itself suggests. The SECOND highest, over the whole
-- history rather than as-of the run: one cadence-lock spike (a max_hr_bpm of 215
-- from a dropped strap) must not set HR_max for every estimate, and an as-of rule
-- starves early runs of the history they need to be estimated at all.
hr_max_history as (
    select (array_agg(max_hr_bpm order by max_hr_bpm desc))[2] as hr_max_bpm,
           count(*)                                            as runs_with_max_hr
      from runs
     where max_hr_bpm is not null
),
per_run as (
    select r.activity_id,
           r.local_date,
           r.indoor,
           c.*,
           rest.hr_rest_bpm,
           rest.rest_days,
           h.runs_with_max_hr,
           h.hr_max_bpm                                          as hr_max_derived_bpm,
           coalesce(
               nullif(c.hr_max_override, 0),
               case when h.runs_with_max_hr >= c.hr_max_min_runs then h.hr_max_bpm end
           )                                                     as hr_max_bpm
      from runs r
     cross join cfg c
     cross join hr_max_history h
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
-- Altitude smoothed with a centred 3-sample moving average BEFORE it is
-- differenced: GPS altitude is a staircase, and a raw first-minus-last turns one
-- bad sample into a cliff.
smoothed as (
    select activity_id, window_no, t_s, hr_bpm, speed_m_per_s, distance_m, altitude_m,
           avg(altitude_m) over (
               partition by activity_id, window_no
               order by t_s
               rows between 1 preceding and 1 following
           ) as altitude_smoothed_m
      from samples
),
window_stats as (
    select activity_id, window_no,
           min(t_s)                                        as t_first,
           max(t_s) - min(t_s)                             as span_s,
           count(*)                                        as samples,
           count(altitude_m)                               as altitude_samples,
           count(altitude_smoothed_m)                      as smoothed_samples,
           count(hr_bpm)                                   as hr_samples,
           count(speed_m_per_s)                            as speed_samples,
           avg(hr_bpm)                                     as hr_bpm,
           avg(speed_m_per_s) * 60                         as speed_m_min,
           stddev_samp(speed_m_per_s)                      as speed_sd,
           max(hr_bpm) - min(hr_bpm)                       as hr_span,
           max(distance_m) - min(distance_m)               as distance_m,
           -- first and last of the SMOOTHED series, in time order: the grade is
           -- signed (uphill positive, downhill negative), never a range.
           (array_agg(altitude_smoothed_m order by t_s))[1]         as altitude_first_m,
           (array_agg(altitude_smoothed_m order by t_s desc))[1]    as altitude_last_m
      from smoothed
     group by activity_id, window_no
),
windows_ok as (
    select w.*,
           p.local_date,
           p.hr_rest_bpm, p.hr_max_bpm,
           p.hrr_min, p.hrr_max, p.min_windows,
           case when p.hr_max_bpm > p.hr_rest_bpm
                then (w.hr_bpm - p.hr_rest_bpm) / (p.hr_max_bpm - p.hr_rest_bpm)
           end                                             as hrr,
           -- signed: (smoothed last - smoothed first) / distance
           (w.altitude_last_m - w.altitude_first_m) / nullif(w.distance_m, 0) as grade
      from window_stats w
      join per_run p using (activity_id)
     where w.t_first >= p.warmup_s
       and w.span_s >= p.min_span_s
       and w.samples >= p.min_samples
       and w.altitude_samples = w.samples           -- a grade needs altitude everywhere
       and w.smoothed_samples = w.samples
       and w.hr_samples = w.samples                 -- and an intensity needs a pulse
       and w.speed_samples = w.samples
       and w.distance_m >= p.min_distance_m
       and w.speed_m_min / 60 between p.speed_min and p.speed_max
       -- nullif: a window whose distance is zero is dropped, not a division by zero
       and (w.altitude_last_m - w.altitude_first_m) / nullif(w.distance_m, 0)
               between p.grade_min and p.grade_max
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
       round(e.vo2max_est, 1)                                 as vo2max_est,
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
           when p.hr_max_bpm < p.hr_max_min or p.hr_max_bpm > p.hr_max_max
               then 'implausible max HR'
           when e.valid_windows is null
               then 'no steady window'
           when e.valid_windows < e.min_windows
               then 'not enough steady windows'
       end                                                    as skipped_reason
  from runs r
  join per_run p using (activity_id)
  left join per_run_estimate e using (activity_id)
 where r.start_time_local is not null;

create unique index fitness_estimate_activity_id_idx
    on fitness_estimate (activity_id);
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

-- ---------------------------------------------------------------------------
-- fitness_trend: per local day, the rolling median. A plain view -- it is 900-odd
-- rows over the materialized estimate, and it has to reach *today* (hence now()),
-- which a materialized view could not without being refreshed daily.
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

grant select on fitness_estimate to grafana_ro;
grant select on fitness_trend to grafana_ro;
