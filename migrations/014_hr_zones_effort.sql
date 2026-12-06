-- 014_hr_zones_effort.sql -- time in heart-rate zones, and the watch's own effort rating.
--
-- Two Garmin Connect features this database did not have:
--
--   A. Time in HR zones, per run (materialized run_hr_zones) and per ISO week
--      (weekly_hr_zones), computed from run_samples -- the FIT records already stored.
--   B. Perceived effort: directWorkoutRpe / directWorkoutFeel, kept raw on runs and
--      rescaled only in runs_overview.
--
-- The zone boundaries are percentages of the SAME HR_max the fitness estimate uses,
-- which is why analysis_hr_max() exists. 009_fitness.sql keeps its own derivation: a
-- drop-and-recreate of a materialized view the Phase 7 oracle measures is not a risk
-- worth taking in this migration. The two copies are kept honest by
-- tests/test_zones_live.py, which asserts the functions and fitness_estimate return the
-- same value and the same verdict on five fixture histories. Moving the matview onto
-- the shared function is a later cleanup, in its own migration.
--
-- Conventions, so nothing here has to be guessed later:
--   * zone boundaries are lower-bound INCLUSIVE, upper-bound EXCLUSIVE;
--   * zone 5 has no upper bound;
--   * a sample stands for the time until the next one, capped at hr_zone_gap_cap_s, so
--     a pause is not counted as training time; the last sample stands for 5 s;
--   * a sample with no pulse belongs to no zone (excluded in a WHERE, never a CASE);
--   * every zoned run has six rows, zeros included, so a stacked panel keeps its bands;
--   * a run with an unusable HR_max, or with no non-NULL HR at all, has NO rows: "we
--     cannot say" is not "you spent zero minutes in every zone".

-- ---------------------------------------------------------------------------
-- The thresholds
-- ---------------------------------------------------------------------------

insert into analysis_config (key, value, description) values
    ('hr_zone_1_pct', 0.50,
     'Lower bound of heart-rate zone 1 as a fraction of HR_max (analysis_hr_max()). '
     'Inclusive: a sample at exactly this value is in zone 1. Garmin''s default model'),
    ('hr_zone_2_pct', 0.60,
     'Lower bound of zone 2 as a fraction of HR_max. Inclusive'),
    ('hr_zone_3_pct', 0.70,
     'Lower bound of zone 3 as a fraction of HR_max. Inclusive'),
    ('hr_zone_4_pct', 0.80,
     'Lower bound of zone 4 as a fraction of HR_max. Inclusive'),
    ('hr_zone_5_pct', 0.90,
     'Lower bound of zone 5 as a fraction of HR_max. Inclusive; zone 5 has no upper '
     'bound, so a max-effort sample counts'),
    ('hr_zone_gap_cap_s', 10,
     'The most seconds one heart-rate sample may stand for. A longer gap between '
     'samples (a pause, a lost strap, a traffic light) counts as this many seconds, '
     'not as the length of the gap')
on conflict (key) do nothing;

-- ---------------------------------------------------------------------------
-- One HR_max for the zone model
-- ---------------------------------------------------------------------------

-- The value every model here uses as HR_max: the config override when it is set,
-- otherwise the SECOND-highest runs.max_hr_bpm over the whole history (one cadence-lock
-- spike must not set it), and NULL when fewer than fitness_hr_max_min_runs runs carry a
-- max_hr_bpm at all.
create or replace function analysis_hr_max() returns numeric
language sql stable as $$
    select coalesce(
               nullif(analysis_cfg('fitness_hr_max_bpm'), 0),
               case when h.runs_with_max_hr >= analysis_cfg('fitness_hr_max_min_runs')
                    then h.hr_max_bpm end
           )
      from (
          select (array_agg(max_hr_bpm order by max_hr_bpm desc))[2] as hr_max_bpm,
                 count(*)                                            as runs_with_max_hr
            from runs
           where max_hr_bpm is not null
      ) h
$$;

comment on function analysis_hr_max() is
    'The HR_max used by the heart-rate zones: analysis_config.fitness_hr_max_bpm when '
    'it is not 0, otherwise the second-highest runs.max_hr_bpm over the whole history '
    '(one cadence-lock spike must not set it), NULL when fewer than '
    'fitness_hr_max_min_runs runs carry a max_hr_bpm. Same derivation as '
    '009_fitness.sql, which keeps its own copy; tests/test_zones_live.py asserts the '
    'two agree. Plausibility is a separate question: see analysis_hr_max_ok().';

-- The plausibility gate, on its own so no caller has to remember both thresholds.
-- coalesce(..., false) makes it a strict boolean: a missing HR_max reads as false, not
-- NULL, so a WHERE clause and an assertion both behave.
create or replace function analysis_hr_max_ok() returns boolean
language sql stable as $$
    select coalesce(
               analysis_hr_max() between analysis_cfg('fitness_hr_max_min_bpm')
                                     and analysis_cfg('fitness_hr_max_max_bpm'),
               false)
$$;

comment on function analysis_hr_max_ok() is
    'True when analysis_hr_max() is inside the plausible band '
    '(fitness_hr_max_min_bpm..fitness_hr_max_max_bpm), false when it is outside it OR '
    'absent -- a strict boolean, never NULL. A model that fails this must produce no '
    'number rather than a wrong one.';

-- ---------------------------------------------------------------------------
-- B. The watch's own answers, raw
-- ---------------------------------------------------------------------------

alter table runs add column rpe_raw  smallint;
alter table runs add column feel_raw smallint;

comment on column runs.rpe_raw is
    'summaryDTO.directWorkoutRpe as Garmin records it: 10-100 in steps of 10, i.e. the '
    'watch''s 1-10 answer times ten (60 = 6/10). NULL when the run has no answer -- '
    'never 0. Rescaled only in runs_overview.rpe. Source: raw/activity/<id>.json';

comment on column runs.feel_raw is
    'summaryDTO.directWorkoutFeel as Garmin records it: 0-100 in steps of 25, the '
    'watch''s five "how did it feel" words (25 = weak). NULL when absent -- never 0. '
    'Wording lives in runs_overview.feel_label, so a value that is not a multiple of '
    '25 becomes an empty label rather than a guessed one';

-- ---------------------------------------------------------------------------
-- A. Zone seconds per run
-- ---------------------------------------------------------------------------

create materialized view run_hr_zones as
with cfg as (
    select analysis_hr_max()                                        as hr_max_bpm,
           analysis_hr_max() * analysis_cfg('hr_zone_1_pct')         as z1,
           analysis_hr_max() * analysis_cfg('hr_zone_2_pct')         as z2,
           analysis_hr_max() * analysis_cfg('hr_zone_3_pct')         as z3,
           analysis_hr_max() * analysis_cfg('hr_zone_4_pct')         as z4,
           analysis_hr_max() * analysis_cfg('hr_zone_5_pct')         as z5,
           analysis_cfg('hr_zone_gap_cap_s')                         as gap_cap_s
),
-- Only runs the model can be applied to: a run needs a usable HR_max. A run that
-- fails this gets no rows at all (see the header).
zoned as (
    select r.activity_id,
           r.indoor,
           coalesce((r.start_time at time zone analysis_tz())::date,
                    r.start_time_local::date)                        as local_date,
           c.hr_max_bpm
      from runs r
      cross join cfg c
     where analysis_hr_max_ok()
),
-- The weight of each sample: the time until the next one, capped, and 5 s for the
-- last one (the sample grid, not a threshold). The gap is measured over EVERY sample,
-- pulse or not: a sample whose HR dropped out still occupies its time, so the sample
-- before it must not stretch over it (that would file the dropout's seconds in the
-- previous sample's zone).
weighted as (
    select s.activity_id,
           s.t_s,
           s.hr_bpm,
           least(coalesce(lead(s.t_s) over (partition by s.activity_id order by s.t_s)
                          - s.t_s,
                          5),
                 (select gap_cap_s from cfg))                        as weight_s
      from run_samples s
      join zoned using (activity_id)
),
banded as (
    select w.activity_id,
           w.weight_s,
           case when w.hr_bpm < c.z1 then 0
                when w.hr_bpm < c.z2 then 1
                when w.hr_bpm < c.z3 then 2
                when w.hr_bpm < c.z4 then 3
                when w.hr_bpm < c.z5 then 4
                else 5 end                                           as zone
      from weighted w
      cross join cfg c
     -- A sample without a pulse belongs to no zone, and this has to be a WHERE, after
     -- the weights: in the CASE above a NULL falls through to ELSE and would be filed
     -- as zone 5; before the weights it would hand its seconds to its neighbour.
     where w.hr_bpm is not null
)
select b.activity_id,
       z.zone,
       z2.indoor,
       z2.local_date,
       z2.hr_max_bpm,
       sum(case when b.zone = z.zone then b.weight_s else 0 end)::numeric as seconds
  from banded b
  join zoned z2 using (activity_id)
  -- Every zone for every zoned run, so a band with no samples is a 0 and not a hole.
  cross join generate_series(0, 5) as z(zone)
 group by b.activity_id, z.zone, z2.indoor, z2.local_date, z2.hr_max_bpm;

comment on materialized view run_hr_zones is
    'Time in each heart-rate zone per run, from run_samples. Six rows per zoned run '
    '(zones 0-5, zeros included); zones are fractions of analysis_hr_max() with an '
    'inclusive lower bound; each sample stands for the time until the next one capped '
    'at analysis_config.hr_zone_gap_cap_s (5 s for the last). No rows for a run whose '
    'HR_max is unusable or which has no sample with a pulse. Refreshed with the other '
    'materialized views; depends on run_samples and runs.';

comment on column run_hr_zones.activity_id is
    'runs.activity_id. A run has either six rows (zones 0-5) or none.';
comment on column run_hr_zones.zone is
    '0 = below hr_zone_1_pct of HR_max (warm-up, walking), 1-4 = between consecutive '
    'fractions, 5 = at or above hr_zone_5_pct (no upper bound).';
comment on column run_hr_zones.seconds is
    'Seconds spent in this zone: sum of each sample''s weight, where a weight is the '
    'time to the next sample capped at hr_zone_gap_cap_s (5 s for the last sample). A '
    'sample with no pulse counts in no zone. The six rows of a run sum to its zoned '
    'time, which is at most runs.moving_duration_s.';
comment on column run_hr_zones.hr_max_bpm is
    'The analysis_hr_max() value this run was zoned against, so an old row can always '
    'be read in the terms it was computed with.';
comment on column run_hr_zones.local_date is
    '(start_time at time zone analysis_tz())::date, falling back to '
    'start_time_local::date -- the date the run happened on locally.';
comment on column run_hr_zones.indoor is
    'runs.indoor. Treadmill runs are zoned like any other: the wrist records a pulse '
    '(it is only speed that a treadmill makes unreliable).';

create unique index run_hr_zones_activity_zone_idx
    on run_hr_zones (activity_id, zone);

-- ---------------------------------------------------------------------------
-- A. Zone minutes per ISO week
-- ---------------------------------------------------------------------------

create or replace view weekly_hr_zones as
select date_trunc('week', z.local_date)::date  as week_start,
       extract(isoyear from z.local_date)::int as iso_year,
       extract(week    from z.local_date)::int as iso_week,
       z.zone,
       sum(z.seconds)                          as seconds,
       round(sum(z.seconds) / 60.0, 1)         as minutes,
       count(distinct z.activity_id)           as runs
  from run_hr_zones z
 group by 1, 2, 3, 4;

comment on view weekly_hr_zones is
    'Time in each heart-rate zone per ISO week (Monday start, the same week boundary '
    'as weekly_volume, so the two panels line up), outdoor and treadmill runs '
    'together. A week with no zoned run has no row here, not a week of zeros.';

comment on column weekly_hr_zones.week_start is
    'date_trunc(''week'', local_date)::date -- the Monday of the week, as a date.';
comment on column weekly_hr_zones.zone is
    'The heart-rate zone, 0-5, as in run_hr_zones.';
comment on column weekly_hr_zones.seconds is
    'Sum of run_hr_zones.seconds for this week and zone.';
comment on column weekly_hr_zones.minutes is
    'seconds / 60, rounded to 0.1 min for a panel axis.';
comment on column weekly_hr_zones.runs is
    'How many distinct runs contributed to this week and zone -- a week-zone with 0 '
    'seconds but 3 runs is three runs that never reached it.';

-- ---------------------------------------------------------------------------
-- B. The three columns on runs_overview (appended, never reordered)
-- ---------------------------------------------------------------------------

create or replace view runs_overview as
select
    r.activity_id,
    r.start_time_local,
    r.start_time_local::date            as local_date,
    r.indoor,
    r.type_key,
    r.distance_m / 1000.0               as distance_km,
    r.moving_duration_s,
    r.avg_pace_s_per_km,
    r.avg_hr_bpm,
    r.max_hr_bpm,
    r.elev_gain_m,
    r.activity_training_load,
    d.drift_pct,
    -- Phase 9, appended: every column above keeps its position, so each panel and test
    -- that names one still gets the same thing.
    case when r.rpe_raw is not null and r.rpe_raw > 0
         then r.rpe_raw / 10.0 end                           as rpe,
    case r.feel_raw when 0   then 'very weak'
                    when 25  then 'weak'
                    when 50  then 'moderate'
                    when 75  then 'strong'
                    when 100 then 'very strong' end          as feel_label,
    case when r.rpe_raw is not null and r.rpe_raw > 0
         then (r.rpe_raw / 10.0) * (r.moving_duration_s / 60.0) end
                                                             as session_rpe_load
from runs r
left join run_hr_drift d on d.activity_id = r.activity_id;

comment on column runs_overview.rpe is
    'Perceived effort on the watch''s 1-10 scale: directWorkoutRpe / 10 (a stored 80 '
    'is 8.0). NULL when the run has no answer -- the watch only started asking in May '
    '2025, so most older runs have none.';

comment on column runs_overview.feel_label is
    'How it felt, from directWorkoutFeel: 0 very weak, 25 weak, 50 moderate, 75 '
    'strong, 100 very strong. NULL when absent, and also when the stored value is not '
    'one of those five -- an unwordable number is left wordless rather than rounded '
    'into someone else''s word.';

comment on column runs_overview.session_rpe_load is
    'Foster''s session-RPE: rpe x moving_duration_s / 60, i.e. effort times moving '
    'MINUTES (a 60-minute run with 10 minutes of traffic lights was 50 minutes of '
    'work). Arbitrary units, deliberately not rescaled to activity_training_load: the '
    'point is to show the two side by side. NULL when there is no rpe.';

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

grant select on run_hr_zones    to grafana_ro;
grant select on weekly_hr_zones to grafana_ro;
grant select on runs_overview   to grafana_ro;
