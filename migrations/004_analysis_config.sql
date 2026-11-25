-- 004_analysis_config.sql -- thresholds and the helper functions the analysis
-- views read them through. Editing a row changes every view at once.
create table analysis_config (
    key         text    primary key,
    value       numeric not null,
    description text    not null
);
comment on table analysis_config is
    'Numeric thresholds for the analysis views. One UPDATE changes the behaviour of '
    'every view that reads the key immediately -- except run_hr_drift, which is '
    'materialized and reads hr_drift_min_duration_s: run `collector refresh-views '
    '--force` after changing that one.';

create table analysis_config_text (
    key         text primary key,
    value       text not null,
    description text not null
);
comment on table analysis_config_text is
    'Text settings for the analysis views. Separate from analysis_config because '
    'that value column is numeric on purpose: one text column would force a cast '
    'on every numeric reader and lose the type for the thresholds.';

insert into analysis_config_text (key, value, description) values
    ('time_zone', 'America/Los_Angeles',
     'IANA zone used for every local date and time-of-day in the analysis views')
on conflict (key) do nothing;

insert into analysis_config (key, value, description) values
    ('easy_run_max_avg_hr',        150,  'A run is easy when avg_hr_bpm is at or below this'),
    ('easy_run_min_duration_s',    1200, 'An easy run must last at least this long (20 min)'),
    ('ae_window_days',               28, 'Rolling-median window for aerobic efficiency'),
    ('ae_min_runs',                   3, 'Below this many easy runs the rolling median is NULL'),
    ('sleep_baseline_nights',        28, 'Nights of history a sleep baseline is taken over'),
    ('sleep_consistency_nights',     14, 'Nights of history the bedtime/wake spread is taken over'),
    ('min_baseline_nights',          14, 'Below this many nights every baseline column is NULL. '
                                         'Must not exceed sleep_baseline_nights, hrv_baseline_nights '
                                         'or sleep_consistency_nights, or that view stays empty'),
    ('hrv_baseline_nights',          60, 'Nights of history the HRV mean and SD are taken over'),
    ('hrv_week_nights',               7, 'Nights in our own weekly HRV mean'),
    ('readiness_hrv_yellow_sd',       1, 'HRV below mean minus this many SD is yellow'),
    ('readiness_hrv_red_sd',          2, 'HRV below mean minus this many SD is red'),
    ('readiness_sleep_ok_ratio',   0.90, 'Sleep at or above this share of baseline is green'),
    ('readiness_sleep_red_ratio',  0.75, 'Sleep below this share of baseline is red'),
    ('readiness_acwr_yellow',       1.3, 'A load ratio above this is yellow'),
    ('readiness_acwr_red',          1.5, 'A load ratio above this is red'),
    ('hr_drift_min_duration_s',    1200, 'Outdoor runs shorter than this are not drift-tested')
on conflict (key) do nothing;

create function analysis_cfg(p_key text) returns numeric
    language sql stable
    set search_path = public, pg_catalog
    as $$ select value from analysis_config where key = p_key $$;
comment on function analysis_cfg(text) is
    'Read one numeric threshold. STABLE, so the planner may cache it within a '
    'statement; views never hard-code a threshold.';

create function analysis_tz() returns text
    language sql stable
    set search_path = public, pg_catalog
    as $$ select value from analysis_config_text where key = 'time_zone' $$;
comment on function analysis_tz() is
    'The IANA zone every local date and time-of-day is computed in. The server '
    'runs in UTC; nothing in the views relies on the session time zone.';

create function analysis_noon_minutes(ts timestamptz) returns numeric
    language sql stable
    set search_path = public, pg_catalog
    as $$
        select case
            when ts is null then null
            else (
                extract(hour   from (ts at time zone analysis_tz()))::int * 60
              + extract(minute from (ts at time zone analysis_tz()))::int
              + 720
            ) % 1440
        end
    $$;
comment on function analysis_noon_minutes(timestamptz) is
    'Minutes after local noon, in [0, 1440): 23:30 -> 690, 00:30 -> 750. Anchoring '
    'at noon instead of midnight is what makes bedtimes either side of midnight '
    'comparable (60 minutes apart, not 23 hours). Whole minutes: the seconds of the '
    'timestamp are dropped, not rounded. Null in, null out.';

create function analysis_noon_delta(a numeric, b numeric) returns numeric
    language sql immutable strict
    set search_path = public, pg_catalog
    as $$ select ((((a - b) + 720) % 1440) + 1440) % 1440 - 720 $$;
comment on function analysis_noon_delta(numeric, numeric) is
    'Signed shortest distance between two analysis_noon_minutes values, in '
    '[-720, 720). +105 means "went to bed 105 minutes later than the baseline". '
    'Both arguments are numeric -- callers cast a double precision median to numeric '
    'first, because there is no numeric/double overload.';
