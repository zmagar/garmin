-- 005_analysis_views.sql -- the derived numbers. Read-only; nothing here writes.
-- Every "local" value goes through analysis_tz(); the server is UTC and the
-- session time zone is never used. Activities are the one exception: they bucket
-- by Garmin's own start_time_local so the numbers line up with Garmin Connect
-- (see the comment on daily_load.date).

-- --------------------------------------------------------------------------
-- Sleep
-- --------------------------------------------------------------------------

create or replace view sleep_vs_baseline as
with nights as (
    select
        s.date,
        s.total_s,
        case when s.deep_s is not null and s.rem_s is not null
             then s.deep_s + s.rem_s
        end as deep_rem_s,
        analysis_noon_minutes(s.bedtime) as bed_offset_min
    from sleep_daily s
),
baseline as (
    select
        n.date,
        b.nights,
        b.total_nights,
        b.deep_rem_nights,
        b.bed_nights,
        b.total_s        as baseline_total_s,
        b.deep_rem_s     as baseline_deep_rem_s,
        b.bed_offset_min as baseline_bed_offset_min
    from nights n
    left join lateral (
        -- percentile_cont returns double precision; every caller of these values
        -- is numeric (integer arithmetic, analysis_noon_delta), so cast here.
        select
            count(*)                        as nights,
            count(p.total_s)                as total_nights,
            count(p.deep_rem_s)             as deep_rem_nights,
            count(p.bed_offset_min)         as bed_nights,
            (percentile_cont(0.5) within group (order by p.total_s))::numeric
                as total_s,
            (percentile_cont(0.5) within group (order by p.deep_rem_s))::numeric
                as deep_rem_s,
            (percentile_cont(0.5) within group (order by p.bed_offset_min))::numeric
                as bed_offset_min
        from (
            select total_s, deep_rem_s, bed_offset_min
            from nights
            where date < n.date
            order by date desc
            limit (analysis_cfg('sleep_baseline_nights')::int)
        ) p
    ) b on true
)
select
    n.date,
    n.total_s,
    n.deep_rem_s,
    b.nights as nights_in_baseline,
    case when b.total_nights >= analysis_cfg('min_baseline_nights')
         then b.baseline_total_s end as baseline_total_s,
    case when b.total_nights >= analysis_cfg('min_baseline_nights')
              and b.baseline_total_s > 0
         then n.total_s / b.baseline_total_s end as total_ratio,
    case when b.deep_rem_nights >= analysis_cfg('min_baseline_nights')
         then b.baseline_deep_rem_s end as baseline_deep_rem_s,
    case when b.deep_rem_nights >= analysis_cfg('min_baseline_nights')
              and b.baseline_deep_rem_s > 0
         then n.deep_rem_s / b.baseline_deep_rem_s end as deep_rem_ratio,
    n.bed_offset_min,
    case when b.bed_nights >= analysis_cfg('min_baseline_nights')
         then b.baseline_bed_offset_min end as baseline_bed_offset_min,
    case when b.bed_nights >= analysis_cfg('min_baseline_nights')
         then analysis_noon_delta(n.bed_offset_min, b.baseline_bed_offset_min)
    end as bed_offset_delta_min
from nights n
join baseline b using (date)
order by n.date;

comment on view sleep_vs_baseline is
    'Each night against the median of the nights before it. One row per '
    'sleep_daily row; the night itself is never part of its own baseline.';
comment on column sleep_vs_baseline.date is
    'Wake date (Garmin calendarDate): the morning you got up.';
comment on column sleep_vs_baseline.total_s is
    'sleep_daily.total_s: total sleep seconds as Garmin reports it.';
comment on column sleep_vs_baseline.deep_rem_s is
    'deep_s + rem_s. NULL when either component is missing, rather than a partial sum.';
comment on column sleep_vs_baseline.nights_in_baseline is
    'How many previous nights the baseline window held (cap: '
    'analysis_config.sleep_baseline_nights). Each baseline column is gated on its '
    'own usable count, not on this one.';
comment on column sleep_vs_baseline.baseline_total_s is
    'median(total_s) over the previous sleep_baseline_nights *recorded* nights '
    '(not calendar days), excluding this night. NULL below min_baseline_nights.';
comment on column sleep_vs_baseline.total_ratio is
    'total_s / baseline_total_s. 1.0 = a usual night; 0.87 = 13% short. NULL when '
    'the baseline is missing or zero.';
comment on column sleep_vs_baseline.baseline_deep_rem_s is
    'median(deep_s + rem_s) over the same previous nights, counting only nights '
    'that have both stage values. NULL below min_baseline_nights.';
comment on column sleep_vs_baseline.deep_rem_ratio is
    'deep_rem_s / baseline_deep_rem_s. Deep+REM share relative to normal. NULL when '
    'either side is missing.';
comment on column sleep_vs_baseline.bed_offset_min is
    'Local bedtime in whole minutes after noon, [0,1440): 23:30 -> 690, 00:30 -> 750.';
comment on column sleep_vs_baseline.baseline_bed_offset_min is
    'median(bed_offset_min) over the previous nights. NULL below min_baseline_nights.';
comment on column sleep_vs_baseline.bed_offset_delta_min is
    'This bedtime minus the baseline, shortest way round the clock, in minutes: '
    '+105 = 105 minutes later than usual; -20 = 20 minutes earlier. NULL when the '
    'baseline is missing.';

create or replace view sleep_consistency as
with nights as (
    select
        s.date,
        analysis_noon_minutes(s.bedtime)   as bed_offset_min,
        analysis_noon_minutes(s.wake_time) as wake_offset_min
    from sleep_daily s
),
spread as (
    select
        n.date,
        c.nights,
        c.bed_nights,
        c.wake_nights,
        c.bed_mean_min,
        c.wake_mean_min,
        c.bed_sd_min,
        c.wake_sd_min
    from nights n
    left join lateral (
        select
            count(*)                        as nights,
            count(p.bed_offset_min)         as bed_nights,
            count(p.wake_offset_min)        as wake_nights,
            avg(p.bed_offset_min)           as bed_mean_min,
            avg(p.wake_offset_min)          as wake_mean_min,
            stddev_samp(p.bed_offset_min)   as bed_sd_min,
            stddev_samp(p.wake_offset_min)  as wake_sd_min
        from (
            select bed_offset_min, wake_offset_min
            from nights
            where date <= n.date
            order by date desc
            limit (analysis_cfg('sleep_consistency_nights')::int)
        ) p
    ) c on true
)
select
    n.date,
    s.nights,
    case when s.bed_nights >= analysis_cfg('min_baseline_nights') then s.bed_mean_min end
        as bed_mean_offset_min,
    case when s.bed_nights >= analysis_cfg('min_baseline_nights') then s.bed_sd_min end
        as bed_sd_min,
    case when s.wake_nights >= analysis_cfg('min_baseline_nights') then s.wake_mean_min end
        as wake_mean_offset_min,
    case when s.wake_nights >= analysis_cfg('min_baseline_nights') then s.wake_sd_min end
        as wake_sd_min
from nights n
join spread s using (date)
order by n.date;

comment on view sleep_consistency is
    'How regular sleep timing is: the standard deviation of bedtime and of wake '
    'time over the trailing sleep_consistency_nights recorded nights, this night '
    'included. Smaller is more regular.';
comment on column sleep_consistency.date is 'Wake date (Garmin calendarDate).';
comment on column sleep_consistency.nights is
    'How many nights the window held (cap: analysis_config.sleep_consistency_nights). '
    'Each spread column is gated on its own usable count.';
comment on column sleep_consistency.bed_mean_offset_min is
    'avg(bed_offset_min) over the window, in minutes after noon. NULL below '
    'min_baseline_nights.';
comment on column sleep_consistency.bed_sd_min is
    'stddev_samp(bed_offset_min) over the window, in minutes: "my bedtime varies by '
    'this much". NULL below min_baseline_nights or with fewer than two nights.';
comment on column sleep_consistency.wake_mean_offset_min is
    'avg(wake_offset_min) over the window, in minutes after noon. NULL below '
    'min_baseline_nights.';
comment on column sleep_consistency.wake_sd_min is
    'stddev_samp(wake_offset_min) over the window, in minutes. NULL below '
    'min_baseline_nights or with fewer than two nights.';

create or replace view hrv_vs_baseline as
with week as (
    select
        h.date,
        w.nights   as week_nights,
        w.mean_ms  as week_mean_ms
    from hrv_daily h
    left join lateral (
        select count(*) as nights, avg(p.last_night_avg_ms) as mean_ms
        from (
            select last_night_avg_ms
            from hrv_daily
            where date <= h.date and last_night_avg_ms is not null
            order by date desc
            limit (analysis_cfg('hrv_week_nights')::int)
        ) p
    ) w on true
),
baseline as (
    select
        h.date,
        b.nights  as nights_in_baseline,
        case when b.nights >= analysis_cfg('min_baseline_nights') then b.mean_ms end
            as base_mean_ms,
        case when b.nights >= analysis_cfg('min_baseline_nights') then b.sd_ms end
            as base_sd_ms
    from hrv_daily h
    left join lateral (
        select
            count(*)                            as nights,
            avg(p.last_night_avg_ms)            as mean_ms,
            stddev_samp(p.last_night_avg_ms)    as sd_ms
        from (
            select last_night_avg_ms
            from hrv_daily
            where date < h.date and last_night_avg_ms is not null
            order by date desc
            limit (analysis_cfg('hrv_baseline_nights')::int)
        ) p
    ) b on true
)
select
    h.date,
    h.last_night_avg_ms,
    w.week_mean_ms,
    w.week_nights,
    b.base_mean_ms,
    b.base_sd_ms,
    b.nights_in_baseline,
    case
        when h.last_night_avg_ms is null then null
        when b.base_sd_ms is null then null
        when h.last_night_avg_ms
             < b.base_mean_ms - analysis_cfg('readiness_hrv_red_sd') * b.base_sd_ms then 'red'
        when h.last_night_avg_ms
             < b.base_mean_ms - analysis_cfg('readiness_hrv_yellow_sd') * b.base_sd_ms then 'yellow'
        else 'green'
    end as band,
    h.weekly_avg_ms                 as garmin_weekly_avg_ms,
    h.baseline_balanced_low_ms      as garmin_baseline_low_ms,
    h.baseline_balanced_upper_ms    as garmin_baseline_high_ms,
    h.status                        as garmin_status
from hrv_daily h
join week w      using (date)
join baseline b  using (date)
order by h.date;

comment on view hrv_vs_baseline is
    'Overnight HRV against our own baseline, with Garmin''s numbers alongside as a '
    'cross-check. Garmin''s values are never used in a calculation.';
comment on column hrv_vs_baseline.date is 'Wake date (Garmin calendarDate) of the night.';
comment on column hrv_vs_baseline.last_night_avg_ms is
    'hrv_daily.last_night_avg_ms: Garmin''s overnight average HRV in milliseconds.';
comment on column hrv_vs_baseline.week_mean_ms is
    'avg(last_night_avg_ms) over the last hrv_week_nights recorded nights, this one '
    'included: our own version of Garmin''s weekly average.';
comment on column hrv_vs_baseline.week_nights is 'How many nights week_mean_ms used.';
comment on column hrv_vs_baseline.base_mean_ms is
    'avg(last_night_avg_ms) over the previous hrv_baseline_nights recorded nights, '
    'this one excluded. NULL below min_baseline_nights.';
comment on column hrv_vs_baseline.base_sd_ms is
    'stddev_samp over the same nights. NULL below min_baseline_nights or with fewer '
    'than two nights.';
comment on column hrv_vs_baseline.nights_in_baseline is
    'How many nights the baseline used (cap: analysis_config.hrv_baseline_nights).';
comment on column hrv_vs_baseline.band is
    'green / yellow / red, or NULL with no baseline. red: last night below mean - '
    'readiness_hrv_red_sd SD; yellow: below mean - readiness_hrv_yellow_sd SD; '
    'green: otherwise.';
comment on column hrv_vs_baseline.garmin_weekly_avg_ms is
    'Garmin''s own weeklyAvg, cross-check only. It should track week_mean_ms closely.';
comment on column hrv_vs_baseline.garmin_baseline_low_ms is
    'Garmin''s own baseline.balancedLow, cross-check only. Our band is built from '
    'mean - k SD; this is the range Garmin considers balanced.';
comment on column hrv_vs_baseline.garmin_baseline_high_ms is
    'Garmin''s own baseline.balancedUpper, cross-check only.';
comment on column hrv_vs_baseline.garmin_status is
    'Garmin''s own status text (BALANCED, UNBALANCED, LOW, ...), cross-check only.';

-- --------------------------------------------------------------------------
-- Training
-- --------------------------------------------------------------------------

create or replace view daily_load as
with dated as (
    -- Garmin's own local start date when we have it (the same date the run views
    -- and Garmin Connect bucket by, including activities recorded while
    -- travelling); the GMT timestamp converted through the configured zone
    -- otherwise. One definition, so every view agrees on which day a workout was.
    select coalesce(
               a.start_time_local::date,
               (a.start_time at time zone analysis_tz())::date
           ) as date,
           a.activity_training_load
    from activities a
    where a.start_time is not null or a.start_time_local is not null
),
span as (
    select
        min(d.date) as first_day,
        greatest(max(d.date), (now() at time zone analysis_tz())::date) as last_day
    from dated d
),
days as (
    select generate_series(
               first_day::timestamp, last_day::timestamp, interval '1 day'
           )::date as date
    from span
    where first_day is not null
),
per_day as (
    select
        d.date,
        count(*)                        as activity_count,
        count(d.activity_training_load)  as load_count,
        sum(d.activity_training_load)    as load_total
    from dated d
    group by 1
)
select
    d.date,
    coalesce(p.activity_count, 0)::int            as activity_count,
    coalesce(p.load_total, 0)::double precision   as load_total,
    (coalesce(p.activity_count, 0) - coalesce(p.load_count, 0))::int
        as load_missing_count
from days d
left join per_day p using (date)
order by d.date;

comment on view daily_load is
    'Training load per local calendar day, zero-filled from the first recorded '
    'activity through today, so a rest day is a row of zeros instead of a gap and '
    'the 7/28-day windows in training_load always have 7/28 rows to average.';
comment on column daily_load.date is
    'The activity''s local start date: Garmin''s startTimeLocal when present, '
    'otherwise the GMT timestamp through analysis_config_text.time_zone. The same '
    'bucket as weekly_volume and aerobic_efficiency, travel included.';
comment on column daily_load.activity_count is
    'Activities on that day, all types (runs, rides, elliptical, ...). 0 on a rest day.';
comment on column daily_load.load_total is
    'sum(activities.activity_training_load): Garmin''s own training load, all '
    'activities. 0 on a rest day; a day whose activities all lack a load value is '
    'also 0 -- check load_missing_count before reading 0 as "easy day".';
comment on column daily_load.load_missing_count is
    'Activities that day with no activity_training_load. Non-zero means load_total '
    'undercounts the real day.';

create or replace view training_load as
select
    d.date,
    d.load_total,
    avg(d.load_total) over w7                       as acute_load,
    avg(d.load_total) over w28                      as chronic_load,
    count(*)          over w28                      as days_in_window,
    case when count(*) over w28 >= 28
              and avg(d.load_total) over w28 > 0
         then avg(d.load_total) over w7 / avg(d.load_total) over w28
    end                                             as acwr
from daily_load d
window
    w7  as (order by d.date rows between 6 preceding and current row),
    w28 as (order by d.date rows between 27 preceding and current row)
order by d.date;

comment on view training_load is
    'Acute vs chronic training load (ACWR) per local calendar day, from daily_load.';
comment on column training_load.date is 'Local calendar date.';
comment on column training_load.load_total is 'daily_load.load_total for the day.';
comment on column training_load.acute_load is
    'avg(load_total) over the day and the 6 before it (7-day window).';
comment on column training_load.chronic_load is
    'avg(load_total) over the day and the 27 before it (28-day window).';
comment on column training_load.days_in_window is
    'Rows in the 28-day window: 28 only once the series is long enough.';
comment on column training_load.acwr is
    'acute_load / chronic_load. NULL with fewer than 28 days of history or when '
    'chronic_load is 0 (no training to compare against). Above ~1.3 is a fast '
    'ramp; above ~1.5 is the classic injury-risk zone.';

create or replace view weekly_volume as
with r as (
    select
        r.start_time_local::date as local_date,
        r.indoor,
        r.distance_m,
        r.moving_duration_s
    from runs r
    where r.start_time_local is not null
)
select
    date_trunc('week', r.local_date)::date                           as week_start,
    extract(isoyear from r.local_date)::int                          as iso_year,
    extract(week    from r.local_date)::int                          as iso_week,
    count(*)::int                                                    as runs,
    (sum(coalesce(r.distance_m, 0)) / 1000.0)                        as distance_km,
    sum(coalesce(r.moving_duration_s, 0))                            as moving_time_s,
    (sum(case when r.indoor then 0 else coalesce(r.distance_m, 0) end) / 1000.0)
        as outdoor_km,
    (sum(case when r.indoor then coalesce(r.distance_m, 0) else 0 end) / 1000.0)
        as treadmill_km
from r
group by 1, 2, 3
order by 1;

comment on view weekly_volume is
    'Running volume per ISO week (Monday start), bucketed by the activity''s own '
    'local start time -- the same bucketing Garmin Connect shows, including '
    'activities recorded while travelling. Weeks without a run have no row.';
comment on column weekly_volume.week_start is 'The Monday of the ISO week (local date).';
comment on column weekly_volume.iso_year is 'ISO week-numbering year (not the calendar year).';
comment on column weekly_volume.iso_week is 'ISO week number, 1-53.';
comment on column weekly_volume.runs is 'Runs in the week.';
comment on column weekly_volume.distance_km is 'sum(runs.distance_m)/1000, all runs.';
comment on column weekly_volume.moving_time_s is
    'sum(runs.moving_duration_s): moving time, pauses excluded.';
comment on column weekly_volume.outdoor_km is 'Kilometres from runs with indoor = false.';
comment on column weekly_volume.treadmill_km is 'Kilometres from runs with indoor = true.';

create or replace view aerobic_efficiency as
with easy as (
    select
        r.activity_id,
        r.start_time_local::date          as local_date,
        r.moving_duration_s,
        r.avg_hr_bpm,
        r.avg_speed_m_per_s,
        r.avg_speed_m_per_s * 60.0 / r.avg_hr_bpm as m_per_min_per_bpm
    from runs r
    where r.indoor = false
      and r.start_time_local is not null
      and r.avg_speed_m_per_s is not null
      and r.avg_hr_bpm is not null
      and r.avg_hr_bpm > 0
      and r.avg_hr_bpm <= analysis_cfg('easy_run_max_avg_hr')
      and coalesce(r.moving_duration_s, 0) >= analysis_cfg('easy_run_min_duration_s')
)
select
    e.activity_id,
    e.local_date,
    e.moving_duration_s,
    e.avg_hr_bpm,
    e.avg_speed_m_per_s,
    e.m_per_min_per_bpm,
    m.runs_in_window,
    case when m.runs_in_window >= analysis_cfg('ae_min_runs')
         then m.rolling_median end as rolling_median_m_per_min_per_bpm
from easy e
left join lateral (
    -- percentile_cont returns double precision; the column is double precision too,
    -- but the cast keeps the window arithmetic consistent with sleep_vs_baseline.
    select
        count(*) as runs_in_window,
        (percentile_cont(0.5) within group (order by p.m_per_min_per_bpm))::double precision
            as rolling_median
    from (
        select m_per_min_per_bpm
        from easy
        where local_date > e.local_date - analysis_cfg('ae_window_days')::int
          and local_date <= e.local_date
    ) p
) m on true
order by e.local_date, e.activity_id;

comment on view aerobic_efficiency is
    'Metres per minute per heartbeat on easy outdoor runs: speed at a given heart '
    'rate. Rising means fitter at the same effort. Treadmill runs are excluded on '
    'purpose -- their speed comes from the wrist, not from GPS.';
comment on column aerobic_efficiency.activity_id is
    'runs.activity_id. Only outdoor runs at or below easy_run_max_avg_hr lasting at '
    'least easy_run_min_duration_s appear.';
comment on column aerobic_efficiency.local_date is 'Local start date of the run.';
comment on column aerobic_efficiency.moving_duration_s is 'Moving time of the run, seconds.';
comment on column aerobic_efficiency.avg_hr_bpm is 'Average heart rate of the run.';
comment on column aerobic_efficiency.avg_speed_m_per_s is 'Average speed, metres per second.';
comment on column aerobic_efficiency.m_per_min_per_bpm is
    'avg_speed_m_per_s * 60 / avg_hr_bpm: metres covered per minute per beat.';
comment on column aerobic_efficiency.runs_in_window is
    'Easy runs in the rolling window ending on this run (cap: ae_window_days).';
comment on column aerobic_efficiency.rolling_median_m_per_min_per_bpm is
    'median(m_per_min_per_bpm) of the easy runs in the ae_window_days window ending '
    'here, this run included. NULL below ae_min_runs. Smooth enough to plot a trend.';

create materialized view run_hr_drift as
with halves as (
    select
        s.activity_id,
        case when s.t_s <= span.first_t + span.half_span then 1 else 2 end as half,
        s.hr_bpm,
        s.speed_m_per_s
    from run_samples s
    join (
        select
            activity_id,
            min(t_s)                           as first_t,
            (max(t_s) - min(t_s))::numeric / 2 as half_span
        from run_samples
        group by activity_id
    ) span using (activity_id)
    join runs r on r.activity_id = s.activity_id
    where r.indoor = false
      and coalesce(r.moving_duration_s, 0) >= analysis_cfg('hr_drift_min_duration_s')
      and s.hr_bpm is not null and s.hr_bpm > 0
      and s.speed_m_per_s is not null and s.speed_m_per_s > 0
),
agg as (
    select
        h.activity_id,
        count(*) filter (where h.half = 1)                          as first_samples,
        count(*) filter (where h.half = 2)                          as second_samples,
        avg(h.speed_m_per_s) filter (where h.half = 1)              as first_speed,
        (avg(h.hr_bpm) filter (where h.half = 1))::double precision as first_hr,
        avg(h.speed_m_per_s) filter (where h.half = 2)              as second_speed,
        (avg(h.hr_bpm) filter (where h.half = 2))::double precision as second_hr
    from halves h
    group by h.activity_id
),
ratios as (
    select
        a.*,
        case when a.first_hr > 0 then a.first_speed / a.first_hr end    as first_ratio,
        case when a.second_hr > 0 then a.second_speed / a.second_hr end as second_ratio
    from agg a
)
select
    r.activity_id,
    ru.start_time_local::date as local_date,
    ru.moving_duration_s,
    r.first_samples,
    r.second_samples,
    r.first_speed,
    r.first_hr,
    r.second_speed,
    r.second_hr,
    r.first_ratio,
    r.second_ratio,
    case when r.first_ratio > 0 and r.second_ratio is not null
         then (r.first_ratio - r.second_ratio) / r.first_ratio * 100
    end as drift_pct
from ratios r
join runs ru using (activity_id)
where r.first_samples >= 2 and r.second_samples >= 2;

create unique index run_hr_drift_activity_id_idx on run_hr_drift (activity_id);

comment on materialized view run_hr_drift is
    'Aerobic decoupling per outdoor run: the speed-per-heartbeat ratio of the first '
    'half against the second half. Near 0% is steady; a positive number means heart '
    'rate drifted up at the same pace (heat, fatigue, dehydration). Materialized '
    'because it reads every run_sample; refresh-views keeps it current.';
comment on column run_hr_drift.activity_id is
    'runs.activity_id. Unique, so REFRESH ... CONCURRENTLY is possible.';
comment on column run_hr_drift.local_date is 'Local start date of the run.';
comment on column run_hr_drift.moving_duration_s is 'Moving time of the run, seconds.';
comment on column run_hr_drift.first_samples is
    'run_samples in the first half with a usable heart rate and speed.';
comment on column run_hr_drift.second_samples is 'Same for the second half.';
comment on column run_hr_drift.first_speed is 'avg(speed_m_per_s) over the first half.';
comment on column run_hr_drift.first_hr is 'avg(hr_bpm) over the first half.';
comment on column run_hr_drift.second_speed is 'avg(speed_m_per_s) over the second half.';
comment on column run_hr_drift.second_hr is 'avg(hr_bpm) over the second half.';
comment on column run_hr_drift.first_ratio is
    'first_speed / first_hr: metres per second per beat, first half.';
comment on column run_hr_drift.second_ratio is
    'second_speed / second_hr: metres per second per beat, second half.';
comment on column run_hr_drift.drift_pct is
    '(first_ratio - second_ratio) / first_ratio * 100. 0% = perfectly steady; +5% = '
    'the second half moved 5% slower per heartbeat. NULL if a half has no usable data.';

-- --------------------------------------------------------------------------
-- Readiness
-- --------------------------------------------------------------------------

create or replace view readiness_daily as
with inputs as (
    select
        s.date,
        sv.total_ratio        as sleep_ratio,
        hv.date is not null   as hrv_row_present,
        hv.last_night_avg_ms  as hrv_last_night_ms,
        hv.band               as hrv_band,
        tl.date is not null   as load_row_present,
        tl.acwr               as acwr_previous_day
    from sleep_daily s
    left join sleep_vs_baseline sv on sv.date = s.date
    left join hrv_vs_baseline hv   on hv.date = s.date
    left join training_load tl     on tl.date = s.date - 1
),
lit as (
    select
        i.*,
        case
            when i.sleep_ratio is null then 'unknown'
            when i.sleep_ratio < analysis_cfg('readiness_sleep_red_ratio') then 'red'
            when i.sleep_ratio < analysis_cfg('readiness_sleep_ok_ratio')  then 'yellow'
            else 'green'
        end as sleep_light,
        coalesce(i.hrv_band, 'unknown') as hrv_light,
        case
            when i.acwr_previous_day is null then 'unknown'
            when i.acwr_previous_day > analysis_cfg('readiness_acwr_red')    then 'red'
            when i.acwr_previous_day > analysis_cfg('readiness_acwr_yellow') then 'yellow'
            else 'green'
        end as load_light
    from inputs i
)
select
    l.date,
    l.sleep_ratio,
    l.sleep_light,
    l.hrv_last_night_ms,
    l.hrv_light,
    l.acwr_previous_day,
    l.load_light,
    case
        when 'red'    in (l.sleep_light, l.hrv_light, l.load_light) then 'red'
        when 'yellow' in (l.sleep_light, l.hrv_light, l.load_light) then 'yellow'
        when 'green'  in (l.sleep_light, l.hrv_light, l.load_light) then 'green'
        else 'unknown'
    end as light,
    array_remove(array[
        case
            when l.sleep_light = 'unknown' then 'sleep no baseline yet'
            when l.sleep_light <> 'green'
                then 'sleep ' || round((l.sleep_ratio * 100)::numeric)::text || '% of usual'
        end,
        case
            when l.hrv_light = 'red'    then 'HRV well below normal range'
            when l.hrv_light = 'yellow' then 'HRV below normal range'
            when l.hrv_light = 'unknown' and l.hrv_row_present
                then 'HRV no baseline yet'
            when l.hrv_light = 'unknown'
                then 'HRV no data'
        end,
        case
            when l.load_light <> 'green' and l.acwr_previous_day is not null
                then 'load ratio ' || round(l.acwr_previous_day::numeric, 2)::text
            when l.load_light = 'unknown' and l.load_row_present
                then 'load no baseline yet'
            when l.load_light = 'unknown'
                then 'load no data'
        end
    ], null) as reasons
from lit l
order by l.date;

comment on view readiness_daily is
    'One readiness row per morning: sleep, HRV and training load, each as a light, '
    'the worst of the three as the overall light, and the inputs that are not green '
    'spelled out in plain words. Uses the night that ended this morning and the '
    'training load up to and including yesterday, because today has not happened yet.';
comment on column readiness_daily.date is
    'Wake date: the morning this readiness applies to. One row per sleep_daily row, '
    'so a day with no recorded night has no readiness row.';
comment on column readiness_daily.sleep_ratio is
    'sleep_vs_baseline.total_ratio for the night that ended this morning. NULL with '
    'no baseline yet.';
comment on column readiness_daily.sleep_light is
    'green at or above readiness_sleep_ok_ratio, red below readiness_sleep_red_ratio, '
    'yellow between, unknown with no sleep_ratio.';
comment on column readiness_daily.hrv_last_night_ms is
    'hrv_vs_baseline.last_night_avg_ms: overnight HRV, milliseconds.';
comment on column readiness_daily.hrv_light is
    'hrv_vs_baseline.band (green/yellow/red), or unknown when the baseline is too '
    'short or the night has no HRV row.';
comment on column readiness_daily.acwr_previous_day is
    'training_load.acwr for yesterday. NULL until 28 days of history exist.';
comment on column readiness_daily.load_light is
    'green at or below readiness_acwr_yellow, red above readiness_acwr_red, yellow '
    'between, unknown with no load ratio.';
comment on column readiness_daily.light is
    'The worst of sleep_light, hrv_light and load_light (red > yellow > green). An '
    'input with no baseline ("unknown") never makes the light worse on its own.';
comment on column readiness_daily.reasons is
    'Plain-word reasons for every input that is not green, in the fixed order sleep, '
    'HRV, load. Examples: ''sleep 78% of usual'', ''HRV below normal range'', '
    '''load ratio 1.42''. An input with no data says ''... no data''; an input with '
    'data but too short a baseline says ''... no baseline yet''. Empty only when all '
    'three inputs are green -- an unknown input is a reason, it just does not darken '
    'the light.';

-- --------------------------------------------------------------------------
-- Permissions: Grafana reads, nobody writes through these.
-- --------------------------------------------------------------------------

grant select on
    sleep_vs_baseline,
    sleep_consistency,
    hrv_vs_baseline,
    daily_load,
    training_load,
    weekly_volume,
    aerobic_efficiency,
    readiness_daily
to grafana_ro;

grant select on run_hr_drift to grafana_ro;

-- The thresholds themselves are readable, so a dashboard can show what "yellow" means.
grant select on analysis_config, analysis_config_text to grafana_ro;
