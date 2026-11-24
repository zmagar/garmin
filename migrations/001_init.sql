-- 001_init.sql -- Phase 2: raw/ -> normalized tables.
--
-- Contract for every table:
--   * the natural key is the primary key, so `normalize` is a plain upsert;
--   * source_file is the raw file the row came from (path relative to raw/),
--     comma-separated when a row is assembled from more than one file;
--   * loaded_at is when the row was last *changed* (an unchanged row keeps it,
--     so a second `normalize --all` touches nothing).
--
-- Timestamps are timestamptz built from the API's *GMT fields (UTC). *_local
-- columns are naive wall clocks from the *TimestampLocal / startTimeLocal
-- fields: the payload carries no UTC offset (the zone is only in
-- timeZoneUnitDTO.timeZone, e.g. "America/Los_Angeles"), so they are
-- `timestamp without time zone`, not timestamptz.
--
-- Units live in the column names. Values are stored as Garmin sends them; the
-- only conversions are the ones the name announces: epoch ms -> timestamptz,
-- FIT scale/offset (total_distance/100, *_speed/1000, altitude/5-500),
-- 1000 / speed -> *_pace_s_per_km, and FIT per-leg cadence -> steps/min
-- (x2, with fractional_cadence added first). Every conversion is documented on
-- the column it affects.

-- ---------------------------------------------------------------- sleep ----
create table sleep_daily (
    date                     date primary key,
    bedtime                  timestamptz,
    wake_time                timestamptz,
    total_s                  integer,
    deep_s                   integer,
    light_s                  integer,
    rem_s                    integer,
    awake_s                  integer,
    awake_count              smallint,
    score                    smallint,
    score_qualifier          text,
    avg_sleep_hr_bpm         double precision,
    avg_sleep_stress         double precision,
    avg_respiration_per_min  double precision,
    avg_spo2_pct             double precision,
    source_file              text        not null,
    loaded_at                timestamptz not null default now()
);

comment on table sleep_daily is
    'One row per night. raw/sleep/<date>.json (flat dailySleep object) wins; '
    'when that file does not exist the entry for the same date in '
    'raw/sleep_summaries/<YYYY-MM>.json fills the row (identical payload shape). '
    'A date that has a per-day file is never taken from the summaries.';
comment on column sleep_daily.date                    is 'calendarDate, YYYY-MM-DD (no date -> no row)';
comment on column sleep_daily.bedtime                 is 'sleepStartTimestampGMT, epoch ms -> UTC';
comment on column sleep_daily.wake_time               is 'sleepEndTimestampGMT, epoch ms -> UTC';
comment on column sleep_daily.total_s                 is 'sleepTimeSeconds';
comment on column sleep_daily.deep_s                  is 'deepSleepSeconds';
comment on column sleep_daily.light_s                 is 'lightSleepSeconds';
comment on column sleep_daily.rem_s                   is 'remSleepSeconds';
comment on column sleep_daily.awake_s                 is 'awakeSleepSeconds';
comment on column sleep_daily.awake_count             is 'awakeCount';
comment on column sleep_daily.score                   is 'sleepScores.overall.value; NULL when Garmin did not score the night';
comment on column sleep_daily.score_qualifier         is 'sleepScores.overall.qualifierKey';
comment on column sleep_daily.avg_sleep_hr_bpm        is 'avgHeartRate; NULL on older nights';
comment on column sleep_daily.avg_sleep_stress        is 'avgSleepStress';
comment on column sleep_daily.avg_respiration_per_min is 'averageRespirationValue';
comment on column sleep_daily.avg_spo2_pct            is 'averageSpO2Value';

-- ------------------------------------------------------------------ hrv ----
create table hrv_daily (
    date                        date primary key,
    last_night_avg_ms           double precision,
    weekly_avg_ms               double precision,
    last_night_5min_high_ms     double precision,
    baseline_balanced_low_ms    double precision,
    baseline_balanced_upper_ms  double precision,
    baseline_low_upper_ms       double precision,
    status                      text,
    feedback_phrase             text,
    source_file                 text        not null,
    loaded_at                   timestamptz not null default now()
);

comment on table hrv_daily is
    'One row per night. raw/hrv_summaries/<YYYY-MM>.json is a wrapper object: '
    '{"hrvSummaries": [ ...one entry per day... ], "userProfilePk": N}. '
    'The single-day /hrv-service/hrv/{date} response nests the same fields under '
    'hrvSummary; normalize does not read it.';
comment on column hrv_daily.date                       is 'hrvSummaries[].calendarDate';
comment on column hrv_daily.last_night_avg_ms          is 'hrvSummaries[].lastNightAvg -- the payload carries no unit; Garmin reports HRV on the ms (rMSSD) scale, so _ms is an inference, not a field name';
comment on column hrv_daily.weekly_avg_ms              is 'hrvSummaries[].weeklyAvg';
comment on column hrv_daily.last_night_5min_high_ms    is 'hrvSummaries[].lastNight5MinHigh';
comment on column hrv_daily.baseline_balanced_low_ms   is 'hrvSummaries[].baseline.balancedLow (Garmin personal baseline; useful in Phase 4)';
comment on column hrv_daily.baseline_balanced_upper_ms is 'hrvSummaries[].baseline.balancedUpper';
comment on column hrv_daily.baseline_low_upper_ms      is 'hrvSummaries[].baseline.lowUpper';
comment on column hrv_daily.status                     is 'hrvSummaries[].status, e.g. BALANCED';
comment on column hrv_daily.feedback_phrase            is 'hrvSummaries[].feedbackPhrase, e.g. HRV_BALANCED_6';

-- ------------------------------------------------------------- wellness ----
create table wellness_daily (
    date               date primary key,
    resting_hr_bpm     smallint,
    body_battery_high  smallint,
    body_battery_low   smallint,
    avg_stress         smallint,
    source_file        text        not null,
    loaded_at          timestamptz not null default now()
);

comment on table wellness_daily is
    'One row per day, assembled from the three month files of the same month '
    '(daily_summaries, body_battery, stress); source_file lists every file that '
    'contributed, comma-separated. Normalize rebuilds a whole month at once: if '
    'any of the three files changed, all three of that month are re-read, so a '
    'column can never be NULLed by a file that was not re-read.';
comment on column wellness_daily.date              is 'daily_summaries[].calendarDate / body_battery[].date / stress[].calendarDate';
comment on column wellness_daily.resting_hr_bpm    is 'raw/daily_summaries/<YYYY-MM>.json -> data[].heartRate.restingValue';
comment on column wellness_daily.body_battery_high is 'raw/body_battery/<YYYY-MM>.json -> [].bodyBatteryValuesArray[*][1] max (Garmin''s own curve; agrees with daily_summaries[].bodyBattery.maxValue on every checked day)';
comment on column wellness_daily.body_battery_low  is 'raw/body_battery/<YYYY-MM>.json -> [].bodyBatteryValuesArray[*][1] min';
comment on column wellness_daily.avg_stress        is 'raw/stress/<YYYY-MM>.json -> [].values.overallStressLevel (Garmin''s daily average; we never average readings ourselves)';

-- ----------------------------------------------------------- activities ----
create table activities (
    activity_id            bigint primary key,
    type_key               text        not null,
    start_time             timestamptz,
    start_time_local       timestamp,
    duration_s             double precision,
    distance_m             double precision,
    avg_hr_bpm             double precision,
    elevation_gain_m       double precision,
    activity_training_load double precision,
    source_file            text        not null,
    loaded_at              timestamptz not null default now()
);

create index activities_start_time_idx on activities (start_time desc);

comment on table activities is
    'Every row of every raw/activities/<YYYY-MM>.json, all activity types. '
    'This is the cross-training load table (Phase 4 sums it per day) and the '
    'source of the elevation fallback used by runs.';
comment on column activities.activity_id            is 'activityId';
comment on column activities.type_key               is 'activityType.typeKey';
comment on column activities.start_time             is 'beginTimestamp, epoch ms -> UTC (startTimeGMT is the same instant, "YYYY-MM-DD HH:MM:SS")';
comment on column activities.start_time_local       is 'startTimeLocal, naive wall clock ("YYYY-MM-DD HH:MM:SS")';
comment on column activities.duration_s             is 'duration (Garmin timer seconds; elapsedDuration is not stored)';
comment on column activities.distance_m             is 'distance';
comment on column activities.avg_hr_bpm             is 'averageHR';
comment on column activities.elevation_gain_m       is 'elevationGain; absent (NULL) for treadmill/indoor activity types, which record no elevation';
comment on column activities.activity_training_load is 'activityTrainingLoad -- present in all 20 sample list rows';

-- ----------------------------------------------------------------- runs ----
create table runs (
    activity_id             bigint primary key,
    type_key                text        not null,
    indoor                  boolean     not null,
    start_time              timestamptz,
    start_time_local        timestamp,
    duration_s              double precision,
    moving_duration_s       double precision,
    distance_m              double precision,
    avg_hr_bpm              double precision,
    max_hr_bpm              double precision,
    avg_speed_m_per_s       double precision,
    max_speed_m_per_s       double precision,
    avg_pace_s_per_km       double precision,
    elev_gain_m             double precision,
    avg_cadence_spm         double precision,
    max_cadence_spm         double precision,
    stride_length_cm        double precision,
    ground_contact_time_ms  double precision,
    vertical_oscillation_cm double precision,
    vertical_ratio_pct      double precision,
    avg_power_w             double precision,
    aerobic_te              double precision,
    anaerobic_te            double precision,
    training_effect_label   text,
    activity_training_load  double precision,
    source_file             text        not null,
    loaded_at               timestamptz not null default now()
);

create index runs_start_time_idx on runs (start_time desc);

comment on table runs is
    'Running activities only (activityTypeDTO.typeKey contains "running"), from '
    'raw/activity/<id>.json -> summaryDTO. indoor = (type_key = treadmill_running): '
    'its pace and (absent) elevation come from the wrist sensor.';
comment on column runs.activity_id             is 'activityId (= the file name)';
comment on column runs.type_key                is 'activityTypeDTO.typeKey, e.g. running / treadmill_running';
comment on column runs.start_time              is 'summaryDTO.startTimeGMT ("YYYY-MM-DDTHH:MM:SS.f") -> UTC';
comment on column runs.start_time_local        is 'summaryDTO.startTimeLocal, naive wall clock';
comment on column runs.duration_s              is 'summaryDTO.duration';
comment on column runs.moving_duration_s       is 'summaryDTO.movingDuration';
comment on column runs.distance_m              is 'summaryDTO.distance';
comment on column runs.avg_hr_bpm              is 'summaryDTO.averageHR';
comment on column runs.max_hr_bpm              is 'summaryDTO.maxHR';
comment on column runs.avg_speed_m_per_s       is 'summaryDTO.averageSpeed';
comment on column runs.max_speed_m_per_s       is 'summaryDTO.maxSpeed';
comment on column runs.avg_pace_s_per_km       is 'derived: 1000 / summaryDTO.averageSpeed; NULL when averageSpeed is 0 or absent';
comment on column runs.elev_gain_m             is 'summaryDTO.elevationGain when present; otherwise elevationGain of the same activity_id in raw/activities/<YYYY-MM>.json (both are Garmin''s number; summaryDTO''s field name is UNCONFIRMED because the only detail sample is a treadmill run)';
comment on column runs.avg_cadence_spm         is 'summaryDTO.averageRunCadence, steps/min (already spm in the API)';
comment on column runs.max_cadence_spm         is 'summaryDTO.maxRunCadence, steps/min';
comment on column runs.stride_length_cm        is 'summaryDTO.strideLength, cm (79.87 cm == 0.7987 m in splitSummaries[].avgStepLength)';
comment on column runs.ground_contact_time_ms  is 'summaryDTO.groundContactTime, ms';
comment on column runs.vertical_oscillation_cm is 'summaryDTO.verticalOscillation, cm';
comment on column runs.vertical_ratio_pct      is 'summaryDTO.verticalRatio, percent';
comment on column runs.avg_power_w             is 'summaryDTO.averagePower, W';
comment on column runs.aerobic_te              is 'summaryDTO.trainingEffect -- Garmin''s aerobic Training Effect (trainingEffectLabel AEROBIC_BASE/TEMPO/...; the activity list calls the same number aerobicTrainingEffect)';
comment on column runs.anaerobic_te            is 'summaryDTO.anaerobicTrainingEffect';
comment on column runs.training_effect_label   is 'summaryDTO.trainingEffectLabel';
comment on column runs.activity_training_load  is 'summaryDTO.activityTrainingLoad';

-- ------------------------------------------------------------- run laps ----
create table run_laps (
    activity_id       bigint   not null,
    lap_no            smallint not null,
    start_time        timestamptz,
    elapsed_s         double precision,
    duration_s        double precision,
    distance_m        double precision,
    avg_hr_bpm        smallint,
    max_hr_bpm        smallint,
    avg_speed_m_per_s double precision,
    max_speed_m_per_s double precision,
    avg_pace_s_per_km double precision,
    avg_cadence_spm   smallint,
    max_cadence_spm   smallint,
    avg_power_w       double precision,
    max_power_w       double precision,
    total_ascent_m    smallint,
    total_descent_m   smallint,
    source_file       text        not null,
    loaded_at         timestamptz not null default now(),
    primary key (activity_id, lap_no)
);

comment on table run_laps is
    'One FIT lap message per row, from raw/fit/<activity_id>.fit. No foreign key '
    'to runs on purpose: a FIT can be stored while its detail JSON failed (a '
    'contained 4xx in sync), and a lap row is still valid data.';
comment on column run_laps.lap_no            is 'lap order in the file, 1..n (FIT message_index + 1 where present)';
comment on column run_laps.start_time        is 'lap start_time (FIT epoch seconds) -> UTC';
comment on column run_laps.elapsed_s         is 'FIT total_elapsed_time (scale 1000)';
comment on column run_laps.duration_s        is 'FIT total_timer_time (scale 1000); excludes stopped time';
comment on column run_laps.distance_m        is 'FIT total_distance (scale 100)';
comment on column run_laps.avg_hr_bpm        is 'FIT avg_heart_rate';
comment on column run_laps.max_hr_bpm        is 'FIT max_heart_rate';
comment on column run_laps.avg_speed_m_per_s is 'FIT enhanced_avg_speed else avg_speed (scale 1000)';
comment on column run_laps.max_speed_m_per_s is 'FIT enhanced_max_speed else max_speed (scale 1000)';
comment on column run_laps.avg_pace_s_per_km is 'derived: 1000 / avg_speed_m_per_s';
comment on column run_laps.avg_cadence_spm   is 'FIT avg_cadence is per-leg rpm; converted x2 to steps/min, which is what the API and every other cadence column use';
comment on column run_laps.max_cadence_spm   is 'FIT max_cadence, converted x2 (per-leg rpm -> steps/min)';
comment on column run_laps.avg_power_w       is 'FIT avg_power, W';
comment on column run_laps.max_power_w       is 'FIT max_power, W';
comment on column run_laps.total_ascent_m    is 'FIT total_ascent, m; NULL when the FIT marks it invalid (treadmill)';
comment on column run_laps.total_descent_m   is 'FIT total_descent, m; NULL when invalid';

-- ---------------------------------------------------------- run samples ----
create table run_samples (
    activity_id   bigint   not null,
    t_s           integer  not null,
    hr_bpm        smallint,
    speed_m_per_s double precision,
    cadence_spm   smallint,
    distance_m    double precision,
    power_w       smallint,
    altitude_m    double precision,
    source_file   text        not null,
    loaded_at     timestamptz not null default now(),
    primary key (activity_id, t_s)
);

comment on table run_samples is
    'FIT record messages, downsampled to one row per 5 s: for each mark '
    't_s = 0, 5, 10, ... (relative to the session start_time) the record whose '
    'timestamp is nearest that mark is kept as-is -- no averaging, nothing '
    'interpolated. Marks past the last record are not emitted.';
comment on column run_samples.t_s           is 'record timestamp - session start_time, seconds; always a multiple of 5';
comment on column run_samples.hr_bpm        is 'FIT heart_rate';
comment on column run_samples.speed_m_per_s is 'FIT enhanced_speed else speed (scale 1000)';
comment on column run_samples.cadence_spm   is 'FIT cadence is per-leg rpm; stored as 2 x (cadence + fractional_cadence) = steps/min, consistent with runs.avg_cadence_spm';
comment on column run_samples.distance_m    is 'FIT distance (scale 100)';
comment on column run_samples.power_w       is 'FIT power (running power estimate), W';
comment on column run_samples.altitude_m    is 'FIT enhanced_altitude else altitude (scale 5, offset -500); UNCONFIRMED: the only FIT sample is a treadmill run, which records no altitude';

-- ------------------------------------------------------ normalize state ----
create table normalize_state (
    singleton       boolean     primary key default true,
    last_success_at timestamptz not null,
    constraint normalize_state_singleton check (singleton)
);

comment on table normalize_state is
    'Exactly one row. last_success_at is the wall clock at which the last '
    'successful `normalize` STARTED (read from the DB), so a plain run only '
    're-reads raw files modified after it. `--all` / `--since` ignore it.';
