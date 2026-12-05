-- 015_zones_match_watch.sql -- heart-rate zones that match the watch; feel and RPE wording.
--
-- Checked on 2026-12-04 against Garmin Connect's "Time in Zones" for the threshold run
-- of 2026-05-22: zone 5 agreed (Garmin > 162 bpm, 6:32; ours from 163, 6.7 min), which
-- confirms HR_max (181) and the time weighting. The lower zones did not, because the
-- watch's zones are not Garmin's default percentages: they are
--     Z1 108-129, Z2 130-147, Z3 148-149, Z4 150-162, Z5 163+ bpm.
-- Those boundaries as fractions of HR_max 181, each a hair under the exact ratio so an
-- integer reading at the boundary lands where Garmin puts it (130 -> Z2):
--     108/181 = 0.59669 -> 0.5966    130/181 = 0.71823 -> 0.7182
--     148/181 = 0.81768 -> 0.8176    150/181 = 0.82873 -> 0.8287
--     163/181 = 0.90055 -> 0.9005
-- They are fractions, so if HR_max moves the bpm boundaries move with it; if Garmin
-- re-detects the threshold and moves the watch's zones, update these rows to match.
-- Only rows still at 014's defaults change, so a value tuned by hand since is kept.
--
-- Also: the watch calls feel 50 "Normal" (014 guessed "moderate"), and rpe is rounded to
-- one decimal (it is a tenth of a whole number, so nothing is lost).

update analysis_config set value = 0.5966 where key = 'hr_zone_1_pct' and value = 0.50;
update analysis_config set value = 0.7182 where key = 'hr_zone_2_pct' and value = 0.60;
update analysis_config set value = 0.8176 where key = 'hr_zone_3_pct' and value = 0.70;
update analysis_config set value = 0.8287 where key = 'hr_zone_4_pct' and value = 0.80;
update analysis_config set value = 0.9005 where key = 'hr_zone_5_pct' and value = 0.90;

update analysis_config
   set description = description || ' Matched to the watch''s zones on 2026-12-04 (015).'
 where key like 'hr\_zone\__\_pct' escape '\'
   and description not like '%(015)%';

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
    case when r.rpe_raw is not null and r.rpe_raw > 0
         then round(r.rpe_raw / 10.0, 1) end                 as rpe,
    case r.feel_raw when 0   then 'very weak'
                    when 25  then 'weak'
                    when 50  then 'normal'
                    when 75  then 'strong'
                    when 100 then 'very strong' end          as feel_label,
    case when r.rpe_raw is not null and r.rpe_raw > 0
         then (r.rpe_raw / 10.0) * (r.moving_duration_s / 60.0) end
                                                             as session_rpe_load
from runs r
left join run_hr_drift d on d.activity_id = r.activity_id;

comment on column runs_overview.rpe is
    'Perceived effort on the watch''s 1-10 scale: directWorkoutRpe / 10, one decimal (a '
    'stored 80 is 8.0). NULL when the run has no answer -- the watch only started asking '
    'in May 2025, so most older runs have none.';

comment on column runs_overview.feel_label is
    'How it felt, from directWorkoutFeel: 0 very weak, 25 weak, 50 normal (the watch''s '
    'word, checked 2026-12-04), 75 strong, 100 very strong. NULL when absent, and also '
    'when the stored value is not one of those five.';

grant select on runs_overview to grafana_ro;

-- The zone boundaries changed, so the stored minutes are stale until refreshed.
refresh materialized view run_hr_zones;
