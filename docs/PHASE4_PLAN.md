# Phase 4 — Derived numbers as SQL, plus the readiness light

**Status:** approved 2026-11-24 and implemented. `docs/PHASE4_VERIFY.md` is the
acceptance test; §10 records the answers and the one blocking bug that came out
of running this plan against real Postgres before writing any of it.

Scope: **views and one materialized view, a config table, and the refresh step.**
No Grafana dashboards (Phase 5), no alert delivery, no briefing (Phase 6).
`vo2_estimate` is dropped: from summary data it is too noisy to show.

Everything here is SQL plus a thin Python wrapper for the refresh. No new Python
dependencies, no new tables except the two config tables.

---

## 1. Files

| File | Action | What it is |
|---|---|---|
| `migrations/004_analysis_config.sql` | create | `analysis_config` + `analysis_config_text`, their seed rows, and the four helper functions the views call. |
| `migrations/005_analysis_views.sql` | create | The eight views, the materialized view, a unique index on it, `COMMENT ON` for every column, and the `grafana_ro` grants. |
| `collector/db.py` | change | `REFRESH_TARGETS`, `refresh_views()`, `connect_autocommit()`. |
| `collector/normalize.py` | change | `RunStats.changed_by_table` (per-table changed counts, so the refresh knows whether run data actually moved). |
| `collector/runcycle.py` | change | After a successful normalize stage, refresh the views whose inputs changed; `StageOutcome.changed_tables`. |
| `collector/__main__.py` | change | New `refresh-views [--force]` command; `normalize` and `backfill` refresh at the end of a clean run. |
| `tests/livedb.py` | create | The live-database scaffolding extracted from `tests/test_db_live.py` (scratch DB, migrations, truncate, `grafana_ro` connect), so both live modules share one copy. |
| `tests/test_db_live.py` | change | Use `tests/livedb.py`; no behaviour change. |
| `tests/test_views_live.py` | create | **Every view against real Postgres**, each expected number hand-computed in the test (§7). |
| `tests/test_db.py` | change | The refresh SQL, the skip logic, the timing log — with the fake psycopg. |
| `tests/test_normalize.py` | change | `changed_by_table` accumulates per table. |
| `tests/test_runcycle.py` | change | Refresh happens after a clean normalize, not after a fatal one, and not when run tables did not change. |
| `docs/PHASE4_VERIFY.md` | create | `.227` command list with expected output: cross-checks against Garmin, `EXPLAIN ANALYZE`, `grafana_ro`, refresh timing. |
| `PLAN.md` | change | Done in this turn: the `5433` port, the status line, the key expiry `2027-11-09`, the Phase 4 pointer, `vo2_estimate` dropped. |

Two migrations, not one: config changes are likely (a threshold, a new window) and
should be readable on their own; the views file is the thing to review for formulas.

---

## 2. Configuration

```sql
analysis_config(key text primary key, value numeric, description text)
analysis_config_text(key text primary key, value text, description text)
```

**Why two tables.** `analysis_config.value` is `numeric`, which is right for every
threshold and keeps `value * 2` arithmetic typed (no casts at each use site, no
accidental text comparison). The one text setting — the IANA time zone — cannot
live there without turning the column into text and forcing a cast on every
numeric reader. So text gets its own one-row-per-key table with the same shape.
The alternative (a single text column with `::numeric` casts everywhere) trades a
tiny table for a type that lies; the alternative of a `CHECK`-constrained single
column is the same problem in disguise.

| key | default | used by | meaning |
|---|---|---|---|
| `easy_run_max_avg_hr` | 150 | `aerobic_efficiency` | a run is "easy" at or below this average HR |
| `easy_run_min_duration_s` | 1200 | `aerobic_efficiency` | …and only if it lasted 20 min |
| `ae_window_days` | 28 | `aerobic_efficiency` | rolling-median window |
| `ae_min_runs` | 3 | `aerobic_efficiency` | fewer easy runs than this in the window ⇒ median NULL |
| `sleep_baseline_nights` | 28 | `sleep_vs_baseline` | nights the median is taken over |
| `sleep_consistency_nights` | 14 | `sleep_consistency` | nights the spread is taken over |
| `min_baseline_nights` | 14 | both + `hrv_vs_baseline` | **never guess**: below this, baseline columns are NULL |
| `hrv_baseline_nights` | 60 | `hrv_vs_baseline` | nights the mean/SD is taken over |
| `hrv_week_nights` | 7 | `hrv_vs_baseline` | nights in our own weekly mean |
| `readiness_hrv_yellow_sd` | 1 | `hrv_vs_baseline` | below mean − 1 SD ⇒ yellow |
| `readiness_hrv_red_sd` | 2 | `hrv_vs_baseline` | below mean − 2 SD ⇒ red |
| `readiness_sleep_ok_ratio` | 0.90 | `readiness_daily` | at or above ⇒ green |
| `readiness_sleep_red_ratio` | 0.75 | `readiness_daily` | below ⇒ red |
| `readiness_acwr_yellow` | 1.3 | `readiness_daily` | above ⇒ yellow |
| `readiness_acwr_red` | 1.5 | `readiness_daily` | above ⇒ red |
| `readiness_acwr_min_chronic` | 15 | `readiness_daily` | yesterday's 28-day avg load below this ⇒ load unknown, "too little recent training to compare" (migration 006, added after the 2026-11 comeback run went red) |
| `hr_drift_min_duration_s` | 1200 | `run_hr_drift` | shorter runs are not drift-tested |

`analysis_config_text` holds exactly one row: `time_zone = 'America/Los_Angeles'`.

Fixed in SQL, deliberately not configurable (a window size has to be a literal to
be a window frame, and these are the numbers the phase was specified with):
`week` (ISO, Monday start), 7-day acute load, 28-day chronic load, and the
`min_baseline_nights`-based rules below.

**How a threshold edit works.** `UPDATE analysis_config SET value = 0.85 WHERE
key = 'readiness_sleep_ok_ratio';` — the next query sees it. Views do not cache.

**One guard rail worth knowing:** `min_baseline_nights` must not exceed any of the
window sizes it gates (`sleep_baseline_nights`, `hrv_baseline_nights`,
`sleep_consistency_nights`), or that view is permanently NULL. The shipped defaults
(14 ≤ 28, 14 ≤ 60, 14 ≤ 14) satisfy it; a live test asserts the defaults, and the
comment on the key says so.

### Helper functions

| function | returns | why |
|---|---|---|
| `analysis_cfg(key)` | `numeric` | one lookup path for every threshold; `STABLE`, `search_path` pinned |
| `analysis_tz()` | `text` | the zone, read from `analysis_config_text` |
| `analysis_noon_minutes(ts)` | `numeric` | minutes after **local noon**, in `[0, 1440)` — 23:30→690, 00:30→750, so bedtimes either side of midnight are 60 minutes apart, not 23 hours |
| `analysis_noon_delta(a, b)` | `numeric` | shortest signed distance between two such offsets, in `[-720, 720)` |

Every "local" value in every view is either `AT TIME ZONE analysis_tz()` or a
stored local timestamp from Garmin — **never the session time zone**. The server
runs in UTC and stays that way. Where the two differ (activities) the split is
explained at that view and asked as D13.

---

## 3. The migration SQL

### `migrations/004_analysis_config.sql`

```sql
-- 004_analysis_config.sql -- thresholds and the helper functions the analysis
-- views read them through. Editing a row changes every view at once.
create table analysis_config (
    key         text    primary key,
    value       numeric not null,
    description text    not null
);
comment on table analysis_config is
    'Numeric thresholds for the analysis views. One UPDATE changes the behaviour '
    'of every view that reads the key; nothing is rebuilt or recompiled.';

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
    ('min_baseline_nights',          14, 'Below this many nights every baseline column is NULL'),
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
    'comparable (60 minutes apart, not 23 hours). Null in, null out.';

create function analysis_noon_delta(a numeric, b numeric) returns numeric
    language sql immutable strict
    set search_path = public, pg_catalog
    as $$ select ((((a - b) + 720) % 1440) + 1440) % 1440 - 720 $$;
comment on function analysis_noon_delta(numeric, numeric) is
    'Signed shortest distance between two analysis_noon_minutes values, in '
    '[-720, 720). +105 means "went to bed 105 minutes later than the baseline".';
```

### `migrations/005_analysis_views.sql`

```sql
-- 005_analysis_views.sql -- the derived numbers. Read-only; nothing here writes.
-- Every "local" computation goes through analysis_tz(); the server is UTC and the
-- session time zone is never used.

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
        select
            count(*)                        as nights,
            count(p.total_s)                as total_nights,
            count(p.deep_rem_s)             as deep_rem_nights,
            count(p.bed_offset_min)         as bed_nights,
            percentile_cont(0.5) within group (order by p.total_s)        as total_s,
            percentile_cont(0.5) within group (order by p.deep_rem_s)     as deep_rem_s,
            percentile_cont(0.5) within group (order by p.bed_offset_min) as bed_offset_min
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
    'How many previous nights the baseline actually used (the cap is '
    'analysis_config.sleep_baseline_nights). Always present, so a thin baseline is visible.';
comment on column sleep_vs_baseline.baseline_total_s is
    'median(total_s) over the previous sleep_baseline_nights *recorded* nights '
    '(not calendar days), excluding this night. NULL below min_baseline_nights.';
comment on column sleep_vs_baseline.total_ratio is
    'total_s / baseline_total_s. 1.0 = a usual night; 0.87 = 13% short. NULL when '
    'the baseline is missing or zero.';
comment on column sleep_vs_baseline.baseline_deep_rem_s is
    'median(deep_s + rem_s) over the same previous nights. NULL below min_baseline_nights.';
comment on column sleep_vs_baseline.deep_rem_ratio is
    'deep_rem_s / baseline_deep_rem_s. Deep+REM share relative to normal. NULL when '
    'either side is missing.';
comment on column sleep_vs_baseline.bed_offset_min is
    'Local bedtime in minutes after noon, [0,1440): 23:30 -> 690, 00:30 -> 750.';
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
            count(*)                                  as nights,
            count(p.bed_offset_min)                   as bed_nights,
            count(p.wake_offset_min)                  as wake_nights,
            avg(p.bed_offset_min)                     as bed_mean_min,
            avg(p.wake_offset_min)                    as wake_mean_min,
            stddev_samp(p.bed_offset_min)             as bed_sd_min,
            stddev_samp(p.wake_offset_min)            as wake_sd_min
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
    'How many nights the spread used (cap: analysis_config.sleep_consistency_nights).';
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
    h.weekly_avg_ms as garmin_weekly_avg_ms,
    h.status        as garmin_status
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
        count(*)                                  as activity_count,
        count(d.activity_training_load)            as load_count,
        sum(d.activity_training_load)              as load_total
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
    'otherwise the GMT timestamp converted through analysis_config_text.time_zone. '
    'Same bucket as weekly_volume and aerobic_efficiency, travel included.';
comment on column daily_load.activity_count is
    'Activities on that day, all types (runs, rides, elliptical, ...). 0 on a rest day.';
comment on column daily_load.load_total is
    'sum(activities.activity_training_load): Garmin''s own training load, all '
    'activities. 0 on a rest day; a day whose activities all lack a load value is '
    'also 0 -- compare with load_missing_count before reading 0 as "easy day".';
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
    date_trunc('week', r.local_date)::date                          as week_start,
    extract(isoyear from r.local_date)::int                        as iso_year,
    extract(week    from r.local_date)::int                        as iso_week,
    count(*)::int                                                   as runs,
    (sum(coalesce(r.distance_m, 0)) / 1000.0)                       as distance_km,
    sum(coalesce(r.moving_duration_s, 0))                           as moving_time_s,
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
comment on column weekly_volume.distance_km is
    'sum(runs.distance_m)/1000, all runs.';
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
    select
        count(*) as runs_in_window,
        percentile_cont(0.5) within group (order by p.m_per_min_per_bpm) as rolling_median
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
            min(t_s)                          as first_t,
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
        count(*) filter (where h.half = 1)                      as first_samples,
        count(*) filter (where h.half = 2)                      as second_samples,
        avg(h.speed_m_per_s) filter (where h.half = 1)          as first_speed,
        (avg(h.hr_bpm) filter (where h.half = 1))::double precision as first_hr,
        avg(h.speed_m_per_s) filter (where h.half = 2)          as second_speed,
        (avg(h.hr_bpm) filter (where h.half = 2))::double precision as second_hr
    from halves h
    group by h.activity_id
),
ratios as (
    select
        a.*,
        case when a.first_hr > 0 then a.first_speed / a.first_hr end   as first_ratio,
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
    'hrv_vs_baseline.band (green/yellow/red), or unknown when the baseline is too short.';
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
    'three inputs are green (an unknown input is a reason, it just does not darken '
    'the light).';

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
```

---

## 4. The views, one by one

Each subsection gives the columns, the formula, the window, what happens when there
is not enough data, and the worked example that becomes a test. Examples use
**shrunken windows** (`UPDATE analysis_config` inside the test) so the arithmetic
fits on a page; production uses the defaults.

### 4.1 `sleep_vs_baseline`

| column | formula |
|---|---|
| `date` | `sleep_daily.date` (the wake morning) |
| `total_s` | `sleep_daily.total_s` |
| `deep_rem_s` | `deep_s + rem_s`, NULL if either is missing |
| `nights_in_baseline` | count of previous recorded nights used, cap `sleep_baseline_nights` |
| `baseline_total_s` | `median(total_s)` over those nights |
| `total_ratio` | `total_s / baseline_total_s` |
| `baseline_deep_rem_s` | `median(deep_s + rem_s)` over the same nights |
| `deep_rem_ratio` | `deep_rem_s / baseline_deep_rem_s` |
| `bed_offset_min` | local bedtime in minutes after noon |
| `baseline_bed_offset_min` | `median(bed_offset_min)` over those nights |
| `bed_offset_delta_min` | signed shortest difference, `[-720, 720)` |

*Window:* the previous `sleep_baseline_nights` **recorded** nights (not calendar
days — a gap in wearing the watch must not put a hole in the baseline). The night
itself is excluded.
*Not enough data:* each measure is gated on **its own** usable count, never on the
row count: `median(total_s)` needs `min_baseline_nights` nights with a `total_s`,
`median(deep_s + rem_s)` needs that many with *both* stage values, the bedtime
median that many with a `bedtime`. A night with a total but no stage breakdown
therefore does not inflate the confidence of the deep+REM baseline. `nights_in_baseline`
is the plain row count, reported so a thin baseline is visible rather than invisible.

**Worked example** (test config: `sleep_baseline_nights=5`, `min_baseline_nights=3`):

| date | total_s | deep_s | rem_s | bedtime (local) | bed_offset |
|---|---|---|---|---|---|
| 2026-01-01 | 25200 | 3600 | 5400 | 23:00 | 660 |
| 2026-01-02 | 28800 | 4200 | 6000 | 23:30 | 690 |
| 2026-01-03 | 21600 | 3000 | 4800 | 00:15 | 735 |
| 2026-01-04 | 27000 | 3900 | 5700 | 22:45 | 645 |
| 2026-01-05 | 30600 | 4500 | 6300 | 23:15 | 675 |
| 2026-01-06 | 23400 | 3300 | 5100 | 01:00 | 780 |

`2026-01-06` — previous five nights `25200, 28800, 21600, 27000, 30600`:

```
median total          = 27000        -> total_ratio = 23400/27000 = 0.866667
deep+rem this night   = 3300+5100 = 8400
deep+rem previous     = 9000, 10200, 7800, 9600, 10800  -> median 9600
                                      -> deep_rem_ratio = 8400/9600 = 0.875
bed offsets previous  = 660, 690, 735, 645, 675          -> median 675
this night 780                       -> delta = (780-675) wrapped = +105
nights_in_baseline    = 5
```

`2026-01-03` — only two previous nights ⇒ `nights_in_baseline = 2`, every baseline
column NULL ("no baseline yet", not a guess). `2026-01-01` ⇒ `nights_in_baseline = 0`.

*Test:* `test_sleep_vs_baseline_worked_example`.

### 4.2 `sleep_consistency`

| column | formula |
|---|---|
| `date` | wake date |
| `nights` | nights used, cap `sleep_consistency_nights` |
| `bed_mean_offset_min`, `wake_mean_offset_min` | `avg()` of the noon offsets over the window |
| `bed_sd_min`, `wake_sd_min` | `stddev_samp()` of those offsets, in minutes |

*Window:* the trailing `sleep_consistency_nights` recorded nights **including** this
night (consistency is about the pattern you are in, not about what came before).
*Not enough data:* each of the four columns is gated on the nights that actually
have that timestamp (`count(bed_offset_min)` / `count(wake_offset_min)`), so one
missing bedtime does not weaken the wake-time spread. `stddev_samp` also needs two
values.

**Worked example** (`sleep_consistency_nights=5`, `min_baseline_nights=3`), `2026-01-06`:

```
bed  offsets 2026-01-02..06 = 690, 735, 645, 675, 780
  mean = 705            sd (sample) = 53.033
wake offsets 2026-01-02..06 = 1170, 1125, 1200, 1155, 1110
  mean = 1152           sd (sample) = 35.812
nights = 5
```

`2026-01-01` ⇒ `nights = 1`, both SDs NULL.

*Test:* `test_sleep_consistency_worked_example`.

### 4.3 `hrv_vs_baseline`

| column | formula |
|---|---|
| `date`, `last_night_avg_ms` | from `hrv_daily` |
| `week_mean_ms`, `week_nights` | `avg(last_night_avg_ms)` over the last `hrv_week_nights` recorded nights, this one included |
| `base_mean_ms`, `base_sd_ms`, `nights_in_baseline` | `avg` / `stddev_samp` over the previous `hrv_baseline_nights` recorded nights |
| `band` | `red` below `base_mean − readiness_hrv_red_sd·base_sd`; `yellow` below `− readiness_hrv_yellow_sd·base_sd`; else `green`; NULL with no baseline |
| `garmin_weekly_avg_ms`, `garmin_status` | Garmin's own numbers, cross-check only |

*Window:* 7 nights for our weekly mean (comparable to Garmin's `weeklyAvg`), 60 for
the baseline, excluding the night itself.
*Not enough data:* `nights_in_baseline < min_baseline_nights` ⇒ base columns and
`band` NULL; `base_sd_ms` is also NULL with a single night (`stddev_samp`).

**Worked example** (`hrv_baseline_nights=5`, `hrv_week_nights=3`, `min_baseline_nights=3`),
values `62, 58, 71, 65, 60` on 01-01…01-05 and `48` on 01-06:

```
week_mean (last 3, incl 01-06) = (65+60+48)/3 = 57.6667
base_mean                      = 63.2
base_sd (sample)               = 5.0695
mean - 1 SD = 58.1305   mean - 2 SD = 53.0610
48 < 53.0610                   -> band = 'red'
```

`2026-01-03` ⇒ two baseline nights < 3 ⇒ `base_mean_ms`, `base_sd_ms`, `band` NULL;
`week_mean = (62+58+71)/3 = 63.6667`.

*Test:* `test_hrv_vs_baseline_worked_example`.

### 4.4 `daily_load`

| column | formula |
|---|---|
| `date` | the activity's local start date (`start_time_local`, else the GMT time through `analysis_tz()`), dense from the first activity through today |
| `activity_count` | `count(*)` of activities starting that day, all types |
| `load_total` | `sum(activity_training_load)`, 0 on a rest day |
| `load_missing_count` | activities that day with no load value |

*Window:* one row per day between the first activity and **today** (local), zero
filled. Ending at today, not at the last activity, is what keeps the 7/28-day frames
in `training_load` honest after a few days off.
*Not enough data:* no activities at all ⇒ no rows. A day with activities but no
loads ⇒ `load_total = 0` **and** `load_missing_count > 0`.

**Share of activities with a training load.** From the captured sample
(`samples/activities_recent.json`, the 20 most recent activities, 27 Oct – 9 Nov
2026): **20 of 20 have `activityTrainingLoad`** (100%); `docs/API_NOTES.md` records
the same. That is one page of recent activities, not the 2-year history — the real
share is UNCONFIRMED until this runs on `.227`:

```sql
select count(*) as activities,
       count(activity_training_load) as with_load,
       round(100.0 * count(activity_training_load) / nullif(count(*), 0), 1) as pct
from activities;
```

(`load_missing_count` in the view exposes the same gap per day, so Grafana can show
it once we know the size.)

**Worked example:** loads on 2026-03-02 (55.98) and 2026-03-04 (30.0), nothing
before or after, "today" = 2026-03-05:

| date | activity_count | load_total | load_missing_count |
|---|---|---|---|
| 2026-03-01 | 0 | 0 | 0 |
| 2026-03-02 | 1 | 55.98 | 0 |
| 2026-03-03 | 0 | 0 | 0 |
| 2026-03-04 | 1 | 30.0 | 0 |
| 2026-03-05 | 0 | 0 | 0 |

*Test:* `test_daily_load_is_zero_filled`.

### 4.5 `training_load`

| column | formula |
|---|---|
| `date`, `load_total` | from `daily_load` |
| `acute_load` | `avg(load_total)` over `date-6 … date` |
| `chronic_load` | `avg(load_total)` over `date-27 … date` |
| `days_in_window` | rows in the 28-day frame |
| `acwr` | `acute_load / chronic_load` |

*Not enough data:* `acwr` NULL while `days_in_window < 28` or `chronic_load = 0`.
The means themselves are always present (they are just means of fewer days).

**Worked example:** 28 days, 2026-02-01…2026-02-28; load 100 on 02-01…02-21 and 150
on 02-22…02-28.

```
2026-02-28: acute   = 150
            chronic = (21*100 + 7*150)/28 = 3150/28 = 112.5
            acwr    = 150/112.5 = 1.333333   -> readiness load_light = yellow
2026-02-27: days_in_window = 27 -> acwr NULL
```

*Test:* `test_training_load_worked_example`.

### 4.6 `weekly_volume`

| column | formula |
|---|---|
| `week_start` | `date_trunc('week', local_date)`: the Monday |
| `iso_year`, `iso_week` | `extract(isoyear|week …)`, so a January week is labelled with its real ISO week |
| `runs` | count |
| `distance_km` | `sum(distance_m)/1000`, all runs |
| `moving_time_s` | `sum(moving_duration_s)` |
| `outdoor_km`, `treadmill_km` | split on `runs.indoor` |

*Window:* the activity's own `start_time_local` (what Garmin Connect buckets by,
including runs recorded while travelling) — not a UTC-derived date, and never the
session time zone. This is question **D13**: it is the one place where I do not go
through `AT TIME ZONE analysis_tz()`, because the cross-check in §8 compares these
numbers with the Garmin app.
*Not enough data:* weeks without a run have no row (not zero-filled; a gap is
honest here, and Phase 5 can fill it in Grafana if it looks better).

**Worked example:**

| run | local date | indoor | distance_m | moving_s |
|---|---|---|---|---|
| 1 | 2026-11-15 (Sun, W46) | false | 6000 | 2000 |
| 2 | 2026-11-16 (Mon, W47) | false | 10000 | 3000 |
| 3 | 2026-11-18 (Wed, W47) | true | 5000 | 1800 |
| 4 | 2026-11-22 (Sun, W47) | false | 8000 | 2700 |

```
week_start 2026-11-16, iso 2026-W47: runs=3, distance_km=23.0, moving_time_s=7500,
                                     outdoor_km=18.0, treadmill_km=5.0
week_start 2026-11-09, iso 2026-W46: runs=1, distance_km=6.0,  moving_time_s=2000,
                                     outdoor_km=6.0,  treadmill_km=0.0
```

*Test:* `test_weekly_volume_worked_example`.

### 4.7 `aerobic_efficiency`

| column | formula |
|---|---|
| `activity_id`, `local_date`, `moving_duration_s`, `avg_hr_bpm`, `avg_speed_m_per_s` | from `runs` |
| `m_per_min_per_bpm` | `avg_speed_m_per_s * 60 / avg_hr_bpm` |
| `runs_in_window` | easy runs with `local_date` in `(date − ae_window_days, date]` |
| `rolling_median_m_per_min_per_bpm` | `median()` of those, this run included |

*Includes* only `indoor = false`, `avg_hr_bpm ≤ easy_run_max_avg_hr`,
`moving_duration_s ≥ easy_run_min_duration_s` (treadmill speed comes from the
wrist, so it is not comparable).
*Not enough data:* `runs_in_window < ae_min_runs` ⇒ rolling median NULL. The
per-run value is always present.

**Worked example** (`ae_min_runs=3`, `ae_window_days=28`):

| run | date | m/s | bpm | m/min/bpm | in view? |
|---|---|---|---|---|---|
| A | 2026-04-01 | 3.0 | 140 | 1.285714 | yes, window 1 → median NULL |
| B | 2026-04-05 | 3.1 | 145 | 1.282759 | yes, window 2 → median NULL |
| C | 2026-04-09 | 2.9 | 138 | 1.260870 | yes, window 3 → median 1.282759 |
| D | 2026-04-10 | 3.4 | 160 | — | no: HR above 150 |
| E | 2026-04-11 | 2.6 | 130 | — | no: treadmill |
| F | 2026-04-12 | 3.0 | 140 | — | no: 900 s, under 20 min |

`median(1.260870, 1.282759, 1.285714) = 1.282759`.

*Test:* `test_aerobic_efficiency_worked_example`.

### 4.8 `run_hr_drift` (materialized)

| column | formula |
|---|---|
| `activity_id` | unique, so `REFRESH … CONCURRENTLY` works |
| `local_date`, `moving_duration_s` | from `runs` |
| `first_samples`, `second_samples` | usable samples per half |
| `first_speed`, `first_hr`, `second_speed`, `second_hr` | `avg()` per half |
| `first_ratio`, `second_ratio` | `speed / hr` per half |
| `drift_pct` | `(first_ratio − second_ratio) / first_ratio × 100` |

*Split:* half of the **sample span** (`min(t_s) … max(t_s)` from `run_samples`), not
of `moving_duration_s` — the samples are the thing being split, so they define the
halves.
*Samples used:* `hr_bpm` and `speed_m_per_s` both non-NULL **and speed > 0**. Zero
speed means standing (a light, a stile) and would drag the second half down for a
reason that is not cardiac drift — see question D8.
*Includes:* only `indoor = false` runs with `moving_duration_s ≥
hr_drift_min_duration_s`, and only runs with at least two usable samples in each half.

**Worked example:** one outdoor run, 1200 s of samples every 5 s (241 rows,
t = 0…1200). First half `t ≤ 600`: speed 3.0, HR 140. Second half: speed 2.9, HR 148.

```
first_ratio  = 3.0/140  = 0.02142857
second_ratio = 2.9/148  = 0.01959459
drift_pct    = (0.02142857 - 0.01959459) / 0.02142857 * 100 = 8.5586 %
first_samples = 121 (t = 0..600), second_samples = 120 (t = 605..1200)
```

*Test:* `test_run_hr_drift_worked_example` (asserts to 4 decimal places).

### 4.9 `readiness_daily`

| column | formula |
|---|---|
| `date` | wake date, one row per `sleep_daily` row |
| `sleep_ratio` | `sleep_vs_baseline.total_ratio` for that date |
| `sleep_light` | `green` if `≥ readiness_sleep_ok_ratio`; `red` if `< readiness_sleep_red_ratio`; else `yellow`; `unknown` if no ratio |
| `hrv_last_night_ms` | `hrv_vs_baseline.last_night_avg_ms` |
| `hrv_light` | `hrv_vs_baseline.band`, else `unknown` |
| `acwr_previous_day` | `training_load.acwr` for `date − 1` |
| `load_light` | `green` if `≤ readiness_acwr_yellow`; `red` if `> readiness_acwr_red`; else `yellow`; `unknown` if no ratio |
| `light` | `red` if any input is red, else `yellow` if any is yellow, else `green` if any is green, else `unknown` |
| `reasons` | one string per input that is not green, in the order sleep, HRV, load |

*Windows:* sleep and HRV from the night that ended this morning; load **up to and
including yesterday** (today's training has not happened when you read this).
*Not enough data:* an input with no data at all says `'… no data'`; an input with
data but too short a baseline says `'… no baseline yet'`. Either way the input is
`unknown`, carries its reason, and **never** darkens the light on its own. A day
with no sleep row has no readiness row at all.

**Worked example** (`sleep_baseline_nights=5`, `hrv_baseline_nights=5`,
`hrv_week_nights=3`, `min_baseline_nights=3`; sleep and HRV from §4.1/§4.3 on
2026-01-01…01-06; one activity a day from 2025-12-10 to 2026-01-06, load 100
through 12-30 and 150 from 12-31):

`2026-01-06` — sleep ratio 0.866667 (yellow), HRV band red, `training_load` for
`2026-01-05` = 1.333333 (yellow):

```
sleep_light = yellow    (0.75 <= 0.8667 < 0.90)
hrv_light   = red
load_light  = yellow    (1.3 < 1.3333 <= 1.5)
light       = red
reasons     = {'sleep 87% of usual',
               'HRV well below normal range',
               'load ratio 1.33'}
```

`2026-01-03` — two nights of history for sleep and HRV, and only 24 days of load
(2025-12-10…2026-01-02) so `acwr` NULL:

```
sleep_light = unknown  hrv_light = unknown  load_light = unknown
light       = unknown
reasons     = {'sleep no baseline yet', 'HRV no baseline yet', 'load no baseline yet'}
```

*Tests:* `test_readiness_daily_worked_example`,
`test_readiness_unknown_never_darkens_the_light` (a green light can still carry a
reason), `test_readiness_reasons_are_empty_only_when_all_three_are_green`,
`test_readiness_says_no_data_when_the_row_is_missing` (`'HRV no data'`, not
`'HRV no baseline yet'`).

---

## 5. Refreshing the materialized view

* `migrations/005` creates `run_hr_drift` **with data**, so `REFRESH … CONCURRENTLY`
  works immediately (it refuses to run on an unpopulated view).
* `collector/db.py`:
  * `REFRESH_TARGETS = {"run_hr_drift": ("runs", "run_samples")}` — the view and the
    tables it actually reads (`run_laps` is not one of them).
  * `refresh_views(settings: DbSettings, changed_tables, *, force=False) ->
    dict[str, float]` — a module function, because it opens its own connection:
    for each target whose tables intersect `changed_tables` (or all of them with
    `force`), run `REFRESH MATERIALIZED VIEW CONCURRENTLY <name>`, time it with
    `perf_counter`, and log one line per view:
    `refresh-views: run_hr_drift refreshed in 412 ms`. Returns the durations.
  * It opens **its own autocommit connection** (`connect_autocommit`), because
    `REFRESH MATERIALIZED VIEW CONCURRENTLY` must not run inside a transaction
    block, and every other call site here hands it a connection that is in one.
    Errors are wrapped in `DbError` like the rest of `db.py`. That connection is
    outside `try_lock` on purpose: a concurrent refresh from a second job simply
    waits on PostgreSQL's own lock for the view, then redoes the work — slow, not
    wrong, and the collector lock is held around the cycle anyway.
* `collector/normalize.py`: `RunStats.changed_by_table: dict[str, int]`, filled in
  `_write` (it already knows the table and the rowcount), reported per file in the
  existing log line unchanged.
* `DbStateStore` gains the settings it was built with (`DbStateStore(conn,
  settings=db_settings)`) and one method, `refresh_views(changed_tables, *,
  force=False)`, which delegates to the module function. `_default_store()` in
  `runcycle.py` and the three CLI handlers already have `DbSettings`, so nothing
  reads the environment inside a cycle.
* `collector/runcycle.py`: `StageOutcome.changed_tables`; after a **non-fatal**
  normalize stage, `store.refresh_views(outcome.changed_tables)`.
* `collector/__main__.py`: new `refresh-views [--force]`; the `normalize` and
  `backfill` handlers do the same after their normalize, fatal or not.

**The rule, stated once:** a view is refreshed when its input tables changed in a
normalize run that did not fail fatally. Per-file `failed>0` does not block it —
the rows that did load are real, and the view over them is too.

**Refresh timing** is recorded in two places: the log line above, and the
`docs/PHASE4_VERIFY.md` step that runs `refresh-views --force` on the full history
and pastes the measured time. On the captured sample (one FIT, 241 samples) it is
milliseconds; the real number comes from `.227`.

---

## 6. Permissions and checks

`grafana_ro` gets `SELECT` on the eight views, the materialized view and both config
tables (explicit grants in `005`, not only the default privileges from `002`).
The config grants are **for Grafana to display thresholds**, not because the views
need them: a view runs with its owner's privileges (`garmin`), so `grafana_ro`
reading `readiness_daily` never touches the config tables directly. (PG 16 could be
told otherwise with `security_invoker`, which we are not using.)

Live test (`test_grafana_ro_can_select_every_view`): connect **as `grafana_ro`** to
the scratch database and `select count(*)` from every view and from
`run_hr_drift`. Skips when `GRAFANA_RO_PASSWORD` is not set (the role has no
password then, and the test must not set one: it is cluster-wide).

---

## 7. Tests

Offline (`python3 -m unittest`, no database): the refresh decision (which views
refresh, which do not), `changed_by_table`, the CLI wiring, and that `refresh-views`
is a no-op when nothing changed — all with the existing fake sink/psycopg.

Live (`GARMIN_TEST_PG=1`, real Postgres, scratch database, `tests/livedb.py` base
class that truncates every table in `setUp` so any order passes):

| test | pins |
|---|---|
| `test_sleep_vs_baseline_worked_example` | §4.1 numbers, and `nights_in_baseline=2 ⇒ NULL` |
| `test_sleep_consistency_worked_example` | §4.2 means and sample SDs |
| `test_hrv_vs_baseline_worked_example` | §4.3 mean/SD/band, plus Garmin columns passed through |
| `test_daily_load_is_zero_filled` | §4.4 rows and zeros |
| `test_training_load_worked_example` | §4.5 acute/chronic/acwr and the NULL at 27 days |
| `test_weekly_volume_worked_example` | §4.6 ISO weeks, outdoor/treadmill split |
| `test_aerobic_efficiency_worked_example` | §4.7 the three filters and the rolling median |
| `test_run_hr_drift_worked_example` | §4.8 halves, ratios, `drift_pct = 8.5586` (4 dp) |
| `test_run_hr_drift_refresh_is_concurrent` | `REFRESH … CONCURRENTLY` succeeds and picks up a new run |
| `test_readiness_*` | §4.9 lights, reasons, ordering, unknown handling, no-data vs no-baseline |
| `test_config_thresholds_change_the_light` | an `UPDATE analysis_config` flips a light |
| `test_analysis_noon_minutes_and_delta` | the wrap: 23:30/00:30 = 60 min apart; `analysis_noon_delta(780, 675) = 105`, `(675, 780) = -105` |
| `test_local_time_zone_comes_from_config` | set `time_zone` to `UTC`, re-query, the local date shifts |
| `test_grafana_ro_can_select_every_view` | §6 |
| `test_the_views_survive_an_empty_database` | every view returns 0 rows on a fresh DB instead of erroring |

Every expected number is written by hand in the test (from the tables above); none
is produced by running the view and pasting the output.

---

## 8. `docs/PHASE4_VERIFY.md` (written in this phase, run by you)

`.227` steps, each with expected output:

1. **Migrate** — `docker compose run --rm collector migrate` ⇒
   `migrate: applied=2 skipped=3`.
2. **The views exist and are readable** — `\dv public.*`, and
   `select * from readiness_daily order by date desc limit 7;`.
3. **Cross-check HRV against Garmin** — per day for the last 14 days,
   `week_mean_ms` vs `garmin_weekly_avg_ms`, with the difference; expected within a
   few ms, and *any* gap explained (Garmin averages whole nights including a night
   we have no row for; we average recorded nights only).
4. **Cross-check weekly km against Garmin Connect** — `weekly_volume` for the last 4
   weeks shown next to the numbers from the app; expected identical to 0.1 km, and a
   treadmill week is the interesting one (`treadmill_km` + `outdoor_km`).
5. **Readiness for the last 7 days** — date, light, reasons, printed as a table; and
   a sanity read by eye.
6. **Timing** — `EXPLAIN ANALYZE select * from readiness_daily;` and
   `EXPLAIN ANALYZE select * from sleep_vs_baseline order by date desc limit 1;` on
   the full history: each well under a second (expected tens of milliseconds;
   ~730 sleep rows, ~200 HRV rows, ~1000 activity days).
7. **Refresh** — `docker compose run --rm collector refresh-views --force` ⇒ the
   timing line; then `select count(*) from run_hr_drift;` against
   `select count(*) from runs where indoor = false;`.
8. **Grafana datasource smoke test** — as `grafana_ro` over `192.168.0.227:5433`,
   `select count(*) from readiness_daily;` (this is Phase 5's prerequisite, proved
   here).

---

## 9. UNCONFIRMED

| What | Why it is unconfirmed | How it gets settled |
|---|---|---|
| Share of activities with `activityTrainingLoad` over the full history | the 20-activity sample page is 20/20; the 2-year history is on `.227` | the query in §4.4 |
| `hrv_daily.last_night_avg_ms` coverage night by night | sample covers 7 nights, all present | `select count(*), count(last_night_avg_ms) from hrv_daily;` |
| `sleep_daily.deep_s`/`rem_s` completeness | Garmin sometimes returns partial stages; the sample has all four | `select count(*) filter (where deep_s is null or rem_s is null) from sleep_daily;` |
| How many `run_samples` rows carry both `hr_bpm` and `speed_m_per_s` | needs a real FIT decode on the 2-year set | `select count(*), count(hr_bpm), count(speed_m_per_s) from run_samples;` |
| Whether `indoor` catches every treadmill run | it is Phase 2's `runs.indoor` (from the type key); a treadmill run recorded as plain `running` would slip into the outdoor views | compare `select count(*) from runs where indoor` with the Garmin app's treadmill count |
| Garmin's `weeklyAvg` definition (7 nights incl. today? whole-week window?) | not documented | the §8 cross-check; a systematic gap would show it |
| Whether `REFRESH … CONCURRENTLY` is fine at this size | cannot run Postgres here | §8 step 7 |

---

## 10. Answers (approved 2026-11-24)

Approved with **D1–D4 and D6–D13 as recommended**, and **D5: yes** —
`hrv_vs_baseline` now carries `garmin_baseline_low_ms` / `garmin_baseline_high_ms`
next to our band, as a second cross-check.

The review of this plan ran 004 + 005 on real Postgres 16 on top of 001–003, loaded
~940 days of generated rows (the scripts are kept in `docs/reference/`), and
recomputed every view independently in Python from the rules written here. All nine
matched on every row — with one **blocking** defect:

> `function analysis_noon_delta(numeric, double precision) does not exist`

`percentile_cont` returns `double precision` and `analysis_noon_delta` takes
`numeric`. Fixed by casting the medians where they meet numeric arithmetic:
`(percentile_cont(0.5) within group (...))::numeric` in `sleep_vs_baseline` (three
places) and `::double precision` in `aerobic_efficiency`. With that, 005 applies
cleanly.

Three other things came out of the same review and are in the implementation:

* **`analysis_noon_minutes` works in whole minutes** — the seconds of the timestamp
  are dropped, not rounded. Said so in its `COMMENT`, in §4.1's column description,
  and a live test asserts `23:30:59 → 690`.
* **The oracle became a test.** `tests/test_views_oracle.py` is the two reference
  scripts turned into a live test: fixed seed, ~940 days, the same edge cases
  (bedtimes either side of midnight, 23:xx local workouts that fall on the next UTC
  day, missing nights and stage breakdowns, missing loads, treadmill runs, NULL and
  zero-speed samples), with the Python recomputation compared against every view row
  by row — including `readiness_daily.reasons`, which the reference script did not
  check. It also asserts the fixture really exercises those cases, so it cannot
  silently become a test of nothing.
* **`sleep_consistency` needed its window pinned in the worked example.** The numbers
  in §4.2 are for a 5-night window; with the production default of 14 the first six
  nights are all inside it and the mean is 697.5, not 705. The live test sets
  `sleep_consistency_nights = 5` explicitly.

### The questions, as answered

| # | Question | Answer |
|---|---|---|
| D1 | two config tables | as recommended: `analysis_config` numeric + `analysis_config_text` for the zone |
| D2 | previous N **recorded** nights, not calendar days | yes |
| D3 | `min_baseline_nights` guards every baseline | yes |
| D4 | `sleep_consistency` includes the current night | yes |
| D5 | Garmin's own baseline band | **added**: `garmin_baseline_low_ms` / `garmin_baseline_high_ms` |
| D6 | `daily_load` ends at today | yes |
| D7 | a loadless day is 0 with `load_missing_count > 0` | yes |
| D8 | drop `speed = 0`, split at the sample-span midpoint | yes |
| D9 | no sleep row ⇒ no readiness row | yes |
| D10 | `unknown` as a fourth light, reasons in a fixed order | yes |
| D11 | refresh on its own autocommit connection | yes |
| D12 | `weekly_volume` not zero-filled | yes |
| D13 | activities bucket by Garmin's `startTimeLocal` | yes |

## 11. What I cannot verify

There is no network, no SSH and no Postgres on the dev machine. The SQL in §3 was
executed on real Postgres 16 *by you* before implementation (that is what found the
`percentile_cont` cast bug), and `tests/test_views_oracle.py` is the independent
recomputation of the same rules. What is still unproven here:

* the **timing** on the real two-year history — `docs/PHASE4_VERIFY.md` §5 is where
  that number comes from, and six views each carry a per-row lateral window;
* whether `activityTrainingLoad` is as complete over two years as it is in the
  20-activity sample (§4.4 has the query);
* the `.227` steps in `docs/PHASE4_VERIFY.md`, none of which I ran.
