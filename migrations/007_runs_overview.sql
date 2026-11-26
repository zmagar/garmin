-- 007_runs_overview.sql -- one row per run, for the "recent runs" table.
--
-- The Phase 5 Runs dashboard needs the date, the distance, the pace, the heart
-- rate, the load and the drift of a run in one place. No Phase 4 view has them
-- together: aerobic_efficiency is easy outdoor runs only, run_hr_drift has no
-- distance or heart rate, weekly_volume is aggregated by week. The dashboards
-- read views and nothing else, so this is the missing view rather than a table
-- read from a dashboard.
--
-- This is a plain join, not a new number: runs carries the summary Garmin sent,
-- run_hr_drift carries the drift we computed from the samples. A run whose
-- samples have not been refreshed yet shows a NULL drift_pct, which is the truth
-- about that moment -- never a zero.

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
    d.drift_pct
from runs r
left join run_hr_drift d on d.activity_id = r.activity_id;

comment on view runs_overview is
    'One row per run: runs (the summary Garmin sent) left joined to run_hr_drift '
    '(the drift we computed from the samples). Backs the Runs dashboard and its '
    'recent-runs table, which then opens garmin-run-detail for one activity.';

comment on column runs_overview.activity_id is
    'runs.activity_id, Garmin''s activityId. The key the detail dashboard filters on.';
comment on column runs_overview.start_time_local is
    'runs.start_time_local, the naive local wall clock Garmin reported.';
comment on column runs_overview.local_date is
    'runs.start_time_local::date -- the local date the run belongs to.';
comment on column runs_overview.indoor is
    'runs.indoor, true for a treadmill run.';
comment on column runs_overview.type_key is
    'runs.type_key, Garmin''s activity type key (running, treadmill_running, ...).';
comment on column runs_overview.distance_km is
    'runs.distance_m / 1000.';
comment on column runs_overview.moving_duration_s is
    'runs.moving_duration_s, Garmin''s moving time in seconds.';
comment on column runs_overview.avg_pace_s_per_km is
    'runs.avg_pace_s_per_km, derived as 1000 / averageSpeed. Seconds per km: lower '
    'is faster, so a pace axis is drawn reversed.';
comment on column runs_overview.avg_hr_bpm is
    'runs.avg_hr_bpm, Garmin''s averageHR.';
comment on column runs_overview.max_hr_bpm is
    'runs.max_hr_bpm, Garmin''s maxHR.';
comment on column runs_overview.elev_gain_m is
    'runs.elev_gain_m, Garmin''s elevationGain.';
comment on column runs_overview.activity_training_load is
    'runs.activity_training_load, Garmin''s activityTrainingLoad; the load feeding '
    'daily_load and training_load.';
comment on column runs_overview.drift_pct is
    'run_hr_drift.drift_pct: the percentage the speed-per-heartbeat ratio fell '
    'between the first and second half of the run. NULL when the run is too short '
    'for a drift verdict or its samples are not refreshed yet.';

grant select on runs_overview to grafana_ro;
