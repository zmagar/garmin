# Phase 2 plan — Postgres + normalize

**Status:** approved and implemented (2026-11-23); see §9 for the answers that
shaped it. `docs/PHASE2_VERIFY.md` is the acceptance test.
**Branch:** `phase-2-db` (no commits; Alex reviews the diff).
**Scope:** `db` service, migrations, normalized tables, `collector migrate`, `collector normalize`, backups, docs.
**Out of scope (Phases 3–5):** scheduling, backfill command, `/metrics`, derived metrics/views, Grafana dashboards.

Everything in §3 was checked against the files actually present in `samples/`. Where a column has
no evidence in a sample it is marked **UNCONFIRMED** — nothing is guessed.

Inputs read for this plan: `PLAN.md` (Phase 2), `docs/API_NOTES.md`, `docs/PHASE1_VERIFY.md`,
`collector/*.py`, `garmin/client.py`, `tests/test_sync.py`, `docker-compose.yml`, `Dockerfile`,
`.env.example`, and every file in `samples/` (the FIT binary was decoded by hand to confirm the
lap/record field numbers, scales and units).

---

## 1. Files created / changed

| File | Action | What it does |
|---|---|---|
| `migrations/001_init.sql` | create | The six Phase-2 tables + `normalize_state`, with a `comment on column` carrying the raw path/field for every column (§2). |
| `migrations/002_grafana_ro.sql` | create | Creates role `grafana_ro` **without** a password, grants `CONNECT` / `USAGE` / `SELECT` and default privileges. The password is applied from env by `migrate`, never written into SQL. |
| `collector/parse.py` | create | Pure functions only: raw JSON **and** FIT → row `dict`s (including the 5 s downsample). No DB access. `fitdecode` is imported lazily so the offline test suite needs nothing installed. |
| `collector/db.py` | create | Thin DB layer: `connect()` (PG* env), `migrate()` (bootstraps `schema_migrations`, one transaction per file, advisory lock, `grafana_ro` password), `upsert()` (`INSERT … ON CONFLICT … DO UPDATE … WHERE … IS DISTINCT FROM`, so a re-run touches nothing), `normalize_state` get/set. |
| `collector/normalize.py` | create | Walks `raw/`, calls `collector.parse.*`, one transaction per source file, counters, one summary line. |
| `collector/config.py` | change | Split `Settings` (sync: still requires `GARMIN_PERSONAL_API_KEY`, fields unchanged) from a new `DbSettings` (PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD). `sync` behaviour identical. |
| `collector/__main__.py` | change | Adds `migrate` and `normalize [--since\|--all]` subcommands; imports `db`/`normalize` **inside** the handlers so `python3 -m unittest` never needs `psycopg`. The `sync` path is untouched. |
| `docker-compose.yml` | change | §4. |
| `Dockerfile` | change | `COPY migrations ./migrations` (the image must carry the SQL for `migrate`). |
| `requirements.txt` | change | `psycopg[binary]==3.3.9`, `fitdecode==0.11.0` (exact pins). |
| `.env.example` | change | `PG_PASSWORD=` and `GRAFANA_RO_PASSWORD=`, both empty, commented. |
| `tests/test_parse.py` | create | Offline unit tests for every JSON parser. Fixtures copy the *shape* of the samples with made-up values — no real health data in `tests/`. |
| `tests/test_fit.py` | create | FIT adapter + downsample tests over a **synthetic** FIT built byte-by-byte inside the test (made-up values); `skipUnless(fitdecode)` so `python3 -m unittest` still runs anywhere, plus a container run where they must not skip. |
| `tests/test_normalize.py` | create | The orchestration, with an in-memory sink: full run, no-op re-run, `--all`, `--since`, per-file transactions, a broken file counted instead of fatal, stale rows pruned, and the two guarantees in §5. |
| `tests/test_db.py` | create | The SQL layer without a database: a stand-in for `psycopg.sql` plus a recording fake connection, pinning the upsert statement, parameter order, chunking, bounded deletes, migration bookkeeping, and the watermark rule of the `normalize` command. |
| `tests/support.py` | create | `QuietLogs`, the one shared helper that keeps a deliberately noisy path off the terminal. |
| `tests/fixtures.py` | create | Payload builders: the *shape* of the samples with invented values, shared by the three test modules. |
| `docs/PHASE2_VERIFY.md` | create | The verification command list with expected output, plus the sleep per-day↔summary comparison snippet (§6). |
| `backup-pre.sh` | create | mode `755`, §7. |
| `PLAN.md` | change | Phase 2 rewritten to what was built + a `## Decisions` entry. |
| `.gitignore` | **Alex edits** | Add `backups/` (line given in §7). |

Untouched on purpose: `garmin/`, `collector/sync.py`, `collector/storage.py`, `tests/test_sync.py`
(its 65 tests must stay green), `.gitignore`, `reasonix.toml`, `docs/API_NOTES.md` (see D4).

---

## 2. Migration SQL

`schema_migrations(version text primary key, applied_at timestamptz not null default now())` is
**not** in a migration file: `migrate` bootstraps it with `CREATE TABLE IF NOT EXISTS` before
applying anything (otherwise it cannot know what to apply). Each `.sql` file plus its
`schema_migrations` insert runs in **one transaction**; files are applied in filename order;
already-recorded versions are skipped, so a second `migrate` is a no-op.

### `migrations/001_init.sql`

```sql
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
```

### `migrations/002_grafana_ro.sql`

No secret in this file. `migrate` applies the password from `GRAFANA_RO_PASSWORD` with
`ALTER ROLE grafana_ro PASSWORD <client-side literal>` and never logs it.

```sql
-- 002_grafana_ro.sql -- read-only role for Grafana on .244.
--
-- No password here on purpose: `python -m collector migrate` sets it from
-- GRAFANA_RO_PASSWORD after this file has been applied, so the secret never
-- lives in a SQL file, in this repository, or in a log line.

do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'grafana_ro') then
        create role grafana_ro login;              -- password applied by `collector migrate`
    end if;
end
$$;

do $$
begin
    execute format('grant connect on database %I to grafana_ro', current_database());
end
$$;

grant usage on schema public to grafana_ro;
grant select on all tables in schema public to grafana_ro;

-- Tables and views created later (Phase 4's views included: ON TABLES covers
-- views) are readable by grafana_ro without another migration.
-- No `for role` clause: this applies to the role running migrate, which is the
-- owner (garmin) that will also create the tables.
alter default privileges in schema public grant select on tables to grafana_ro;
```

---

## 3. Column → source, checked against `samples/`

Sample → raw mapping used below:

| Sample | Stands for |
|---|---|
| `sleep_today.json`, `sleep_yesterday.json`, `sleep_2y_ago.json`, `sleep_5y_ago.json` | `raw/sleep/<date>.json` |
| `sleep_summaries_7d.json` | `raw/sleep_summaries/2026-11.json` |
| `hrv_summaries_7d.json` | `raw/hrv_summaries/2026-11.json` |
| `daily_summaries_7d.json` | `raw/daily_summaries/2026-11.json` |
| `body_battery_7d.json` | `raw/body_battery/2026-11.json` |
| `stress_7d.json` | `raw/stress/2026-11.json` |
| `activities_recent.json` | `raw/activities/2026-11.json` |
| `run_detail.json` | `raw/activity/25014881498.json` |
| `25014881498_ACTIVITY.fit` | `raw/fit/25014881498.fit` |

### 3.1 `sleep_daily`

Source order (settled): `raw/sleep/<date>.json` (flat object) wins; if that file is absent the
entry for the same date in `raw/sleep_summaries/<YYYY-MM>.json` fills the row. Both shapes carry
the same 45 keys (see §6).

| Column | Raw file → JSON path | Value seen in the sample |
|---|---|---|
| `date` | `sleep/<date>.json` → `calendarDate` | `"2026-11-08"`; **null** in `sleep_5y_ago.json` → no row at all (every other field is null there too) |
| `bedtime` | `sleepStartTimestampGMT` | `1794120638000` (epoch ms) |
| `wake_time` | `sleepEndTimestampGMT` | `1794148418000` |
| `total_s` | `sleepTimeSeconds` | `27780` |
| `deep_s` | `deepSleepSeconds` | `4860` |
| `light_s` | `lightSleepSeconds` | `14340` |
| `rem_s` | `remSleepSeconds` | `8580` |
| `awake_s` | `awakeSleepSeconds` | `0` |
| `awake_count` | `awakeCount` | `0` |
| `score` | `sleepScores.overall.value` | `87` (2024-11-09 → `82`, so it exists on old nights too) |
| `score_qualifier` | `sleepScores.overall.qualifierKey` | `"GOOD"` |
| `avg_sleep_hr_bpm` | `avgHeartRate` | `58.0`; **null** in `sleep_2y_ago.json` → column nullable |
| `avg_sleep_stress` | `avgSleepStress` | `19.0` |
| `avg_respiration_per_min` | `averageRespirationValue` | `13.0` |
| `avg_spo2_pct` | `averageSpO2Value` | `97.0` |

Not stored (present in the payload, not in `PLAN.md`): `unmeasurableSleepSeconds`,
`napTimeSeconds`, `sleepNeed`, the lowest/highest values, `sleepScoreFeedback`/`Insight`.

### 3.2 `hrv_daily`

Source: `raw/hrv_summaries/<YYYY-MM>.json` — **wrapper object**
`{"hrvSummaries": [ … ], "userProfilePk": 114107110}`, not a bare list (checked).

| Column | JSON path | Value seen |
|---|---|---|
| `date` | `hrvSummaries[].calendarDate` | `"2026-11-02"` |
| `last_night_avg_ms` | `hrvSummaries[].lastNightAvg` | `37` |
| `weekly_avg_ms` | `hrvSummaries[].weeklyAvg` | `36` |
| `last_night_5min_high_ms` | `hrvSummaries[].lastNight5MinHigh` | `57` |
| `baseline_balanced_low_ms` | `hrvSummaries[].baseline.balancedLow` | `33` |
| `baseline_balanced_upper_ms` | `hrvSummaries[].baseline.balancedUpper` | `43` |
| `baseline_low_upper_ms` | `hrvSummaries[].baseline.lowUpper` | `30` |
| `status` | `hrvSummaries[].status` | `"BALANCED"` |
| `feedback_phrase` | `hrvSummaries[].feedbackPhrase` | `"HRV_BALANCED_8"` |

The `_ms` suffix is an **inference** (flagged in the column comment): the payload carries no unit;
the magnitudes match Garmin's ms/rMSSD scale. Drop the suffix if you disagree.

The four `baseline_*` / `last_night_5min_high_ms` / `feedback_phrase` columns are additions beyond
`PLAN.md` (`last_night_avg`, `weekly_avg`, `status`) — all confirmed present, and Garmin's own
baseline is exactly what the Phase 4 `hrv_vs_baseline` view wants.

### 3.3 `wellness_daily`

Assembled from three month files; cross-checked day by day, 7/7 agree.

| Column | File → JSON path | Values seen (2026-11-02 … 11-08) |
|---|---|---|
| `date` | any of the three: `calendarDate` / `date` / `calendarDate` | `2026-11-02` … |
| `resting_hr_bpm` | `raw/daily_summaries/<YYYY-MM>.json` → `data[].heartRate.restingValue` | `51,56,53,55,53,54,53` — matches `heart_rate_yesterday.json` `restingHeartRate: 53` for 11-08 |
| `body_battery_high` | `raw/body_battery/<YYYY-MM>.json` → `[].bodyBatteryValuesArray[*][1]` **max** | `92,65,78,61,82,74,79` — equals `daily_summaries[].bodyBattery.maxValue` on all 7 days |
| `body_battery_low` | same array, **min** | `19,13,13,13,13,14,13` — equals `bodyBattery.minValue` |
| `avg_stress` | `raw/stress/<YYYY-MM>.json` → `[].values.overallStressLevel` | `30,34,31,31,24,32,32` — equals `daily_summaries[].stress.avgLevel` |

Two shapes that differ from what `docs/API_NOTES.md` implies (both checked):

* `daily_summaries` is a **wrapper object** `{"data": [ … ]}`, not a bare list.
* `stress` day entries are `{calendarDate, values}` where `values` is an **object**
  `{highStressDuration, lowStressDuration, mediumStressDuration, overallStressLevel,
  restStressDuration}` (durations in seconds), *not* an array of timestamp/value pairs. So
  `avg_stress` is Garmin's own `overallStressLevel`; we never average anything ourselves.
* `bodyBatteryValuesArray` holds only **2 points per day** in the sample (`[[ts,level],[ts,level]]`),
  so "high/low" is max/min of Garmin's (already downsampled) curve — cross-checked against
  `daily_summaries[].bodyBattery.{maxValue,minValue}`, which agreed on all 7 days.

`source_file` for these rows is the comma-separated list of the month files that contributed.

### 3.4 `activities`

Source: every row of `raw/activities/<YYYY-MM>.json` (list of 20 rows in the sample), all types.

| Column | JSON path | Value seen |
|---|---|---|
| `activity_id` | `activityId` | `25014881498` (int) |
| `type_key` | `activityType.typeKey` | `treadmill_running`, `running`, `road_biking`, `elliptical`, `indoor_cycling` |
| `start_time` | `beginTimestamp` (epoch ms) | `1793129132000`; present in **20/20** rows |
| `start_time_local` | `startTimeLocal` | `"2026-10-27 12:25:32"` (space-separated, no `T`) |
| `duration_s` | `duration` | `1298.0179443359375` |
| `distance_m` | `distance` | `2510.580078125` |
| `avg_hr_bpm` | `averageHR` | `134.0` |
| `elevation_gain_m` | `elevationGain` | `27.1`, `35.57`, … — key **absent** on treadmill/elliptical/indoor rows (13/20 rows have it) |
| `activity_training_load` | `activityTrainingLoad` | `55.98`, `114.07`, … — **yes, it is present in the list rows, 20/20** |

`start_time` uses `beginTimestamp` rather than parsing `startTimeGMT` because it is an unambiguous
epoch in every row; both denote the same instant.

### 3.5 `runs`

Source: `raw/activity/<id>.json` → `summaryDTO` (plus `activityTypeDTO`).

| Column | JSON path | Value seen |
|---|---|---|
| `activity_id` | `activityId` (= file name) | `25014881498` |
| `type_key` | `activityTypeDTO.typeKey` | `treadmill_running` |
| `indoor` | derived: `type_key == 'treadmill_running'` | `true` |
| `start_time` | `summaryDTO.startTimeGMT` | `"2026-11-09T00:37:30.0"` (here with `T`, unlike the list's space) |
| `start_time_local` | `summaryDTO.startTimeLocal` | `"2026-11-08T16:37:30.0"` |
| `duration_s` | `summaryDTO.duration` | `1298.018` |
| `moving_duration_s` | `summaryDTO.movingDuration` | `1225.0` |
| `distance_m` | `summaryDTO.distance` | `2510.58` |
| `avg_hr_bpm` | `summaryDTO.averageHR` | `134.0` |
| `max_hr_bpm` | `summaryDTO.maxHR` | `155.0` |
| `avg_speed_m_per_s` | `summaryDTO.averageSpeed` | `1.934` |
| `max_speed_m_per_s` | `summaryDTO.maxSpeed` | `2.277` |
| `avg_pace_s_per_km` | derived `1000 / averageSpeed` | `517.06` |
| `elev_gain_m` | `summaryDTO.elevationGain` — **UNCONFIRMED** — else `activities`' `elevationGain` | key absent in the detail sample (a treadmill run). Outdoor list rows do carry `elevationGain`, which is the fallback (§9 D1); `source_file` lists both files |
| `avg_cadence_spm` | `summaryDTO.averageRunCadence` | `142.578125` |
| `max_cadence_spm` | `summaryDTO.maxRunCadence` | `161.0` |
| `stride_length_cm` | `summaryDTO.strideLength` | `79.87`; `splitSummaries[].avgStepLength` `0.7987` m confirms the unit is cm |
| `ground_contact_time_ms` | `summaryDTO.groundContactTime` | `324.3` |
| `vertical_oscillation_cm` | `summaryDTO.verticalOscillation` | `7.7` |
| `vertical_ratio_pct` | `summaryDTO.verticalRatio` | `9.69` |
| `avg_power_w` | `summaryDTO.averagePower` | `247.0` |
| `aerobic_te` | `summaryDTO.trainingEffect` | `3.0` with `trainingEffectLabel: "AEROBIC_BASE"` — see **D3** |
| `anaerobic_te` | `summaryDTO.anaerobicTrainingEffect` | `0.3` |
| `training_effect_label` | `summaryDTO.trainingEffectLabel` | `"AEROBIC_BASE"` |
| `activity_training_load` | `summaryDTO.activityTrainingLoad` | `55.979705810546875` |

`summaryDTO` has **no** `aerobicTrainingEffect` key (0 hits in the sample); the activity *list* row
calls the same number `aerobicTrainingEffect`. Hence one `aerobic_te` column, not two (D3).

### 3.6 `run_laps`

Source: `raw/fit/<activity_id>.fit` → FIT `lap` messages (2 in the sample). Field numbers, scales
and units were verified by decoding the binary.

| Column | FIT field (#number, scale) | Value seen (lap 1 / lap 2) |
|---|---|---|
| `lap_no` | order of `lap` messages | `1` / `2` (`message_index` 0 / 1) |
| `start_time` | `start_time` (#2, FIT epoch seconds) | `1163119050` → 2026-11-09T00:37:30Z |
| `elapsed_s` | `total_elapsed_time` (#7, /1000) | `856.631` |
| `duration_s` | `total_timer_time` (#8, /1000) | `856.631` |
| `distance_m` | `total_distance` (#9, /100) | `1609.34` / `802.94` |
| `avg_hr_bpm` | `avg_heart_rate` (#15) | `129` / `144` |
| `max_hr_bpm` | `max_heart_rate` (#16) | `155` / `149` |
| `avg_speed_m_per_s` | `enhanced_avg_speed` (#110, /1000), else `avg_speed` (#13, /1000) | `1.879` (1609.34 m ÷ 856.631 s = 1.879 ✔) |
| `max_speed_m_per_s` | `enhanced_max_speed` (#111, /1000), else `max_speed` (#14) | `2.277` (= `summaryDTO.maxSpeed` ✔) |
| `avg_pace_s_per_km` | derived `1000 / avg_speed` | `532.2` |
| `avg_cadence_spm` | `avg_cadence` (#17) | `71` per leg -> stored as **142** spm (x2) |
| `max_cadence_spm` | `max_cadence` (#18) | `80` per leg -> stored as **160** spm |
| `avg_power_w` | `avg_power` (#19) | `250` / `240` |
| `max_power_w` | `max_power` (#20) | `310` / `308` |
| `total_ascent_m` | `total_ascent` (#21) | invalid (`0xFFFF`) → NULL (treadmill) |
| `total_descent_m` | `total_descent` (#22) | invalid → NULL |

FIT "invalid" sentinels (`0xFF`, `0xFFFF`, `0x7FFFFFFF`, …) become SQL `NULL`; `fitdecode` already
reports them as `None`.

### 3.7 `run_samples`

Source: FIT `record` messages, downsampled to one row per 5 s. In the sample: 1299 records over
1298 s → **260 rows**, `t_s` = 0, 5, … 1295.

| Column | FIT field (#number, scale) | Value seen |
|---|---|---|
| `t_s` | `timestamp` (#253) − session `start_time` | `0`, `5`, … `1295` |
| `hr_bpm` | `heart_rate` (#3) | `123` at t=0, `153` at t=600 |
| `speed_m_per_s` | `enhanced_speed` (#73, /1000), else `speed` (#6, /1000) | `2.053` at t=300, `2.230` at t=600 |
| `cadence_spm` | `cadence` (#4) + `fractional_cadence` (#53) | `76`/`79` per leg -> **152**/**158** spm; the half-step in `fractional_cadence` is added before doubling |
| `distance_m` | `distance` (#5, /100) | `462.88` at t=300; last record `241228` → `2412.28` m, matching `splitSummaries[].distance` ✔ |
| `power_w` | `power` (#7) | `278` at t=300 |
| `altitude_m` | `enhanced_altitude` (#78, /5 − 500), else `altitude` (#2) | **UNCONFIRMED** — neither field is present anywhere in the sample (a treadmill records no altitude); the column is kept and stays NULL indoors |

Deliberately not stored: GPS `position_lat`/`position_long` (#0/#1 — absent in this sample, and the
brief calls lat/lon optional), `temperature` (#13 — absent), `stance_time`/`stance_time_percent`
(#40/#41 — invalid in every record of this file).

---

## 4. `docker-compose.yml`

```yaml
# Phase 2: collector + Postgres. Grafana lives on .244 and reads the DB over the LAN.
services:
  db:
    # Major tag on purpose: 16.x minor releases are bugfix/security only, and a
    # pinned patch would silently miss them. Every major version is deliberate.
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_DB: garmin
      POSTGRES_USER: garmin
      POSTGRES_PASSWORD: ${PG_PASSWORD:?PG_PASSWORD is not set in .env}
    # LAN interface only -- never 0.0.0.0. Grafana on .244 connects to this, and
    # 5432 must not be reachable from anywhere else. `docker compose up` fails on
    # a host that does not own 192.168.0.227, which is the point.
    ports:
      - "192.168.0.227:5432:5432"
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U garmin -d garmin"]
      interval: 5s
      timeout: 5s
      retries: 12
      start_period: 10s

  collector:
    build: .
    image: garmin-collector:phase2
    working_dir: /app
    # Write raw/ and data/ as the host user so nothing ends up root-owned.
    user: "${UID:-1000}:${GID:-1000}"
    env_file:
      - .env
    environment:
      # Tuning knobs; defaults match the code, override them in .env.
      REQUEST_SPACING_S: ${REQUEST_SPACING_S:-2}
      MAX_ATTEMPTS: ${MAX_ATTEMPTS:-5}
      REQUEST_TIMEOUT_S: ${REQUEST_TIMEOUT_S:-30}
      ACTIVITY_PAGE_LIMIT: ${ACTIVITY_PAGE_LIMIT:-20}
      REFRESH_DAYS: ${REFRESH_DAYS:-2}
      # Bearer-token cache lives in the /data volume (the client library writes
      # it with mode 600).
      TOKEN_CACHE_FILE: /data/token.json
      # Decides what "today" means for --until and the REFRESH_DAYS window.
      TZ: ${TZ:-America/Los_Angeles}
      # Postgres. psycopg reads these PG* names itself; they are spelled out so
      # `migrate` can report its target and a typo fails with a clear message.
      PGHOST: db
      PGPORT: "5432"
      PGDATABASE: garmin
      PGUSER: garmin
      PGPASSWORD: ${PG_PASSWORD:?PG_PASSWORD is not set in .env}
    volumes:
      - ./data:/data
      - ./raw:/app/raw
    depends_on:
      db:
        condition: service_healthy
    restart: "no"

volumes:
  pgdata:
```

`GRAFANA_RO_PASSWORD` is deliberately **not** added to this file: the collector service already
receives all of `.env` through `env_file`, so `migrate` sees it; only `migrate` uses it, and it is
never logged. If you prefer it explicit, it is one line under `environment:`.

---

## 5. `migrate` / `normalize` behaviour

### `python -m collector migrate`

1. `CREATE TABLE IF NOT EXISTS schema_migrations (version text primary key, applied_at timestamptz not null default now())`.
2. `pg_advisory_lock` so two concurrent runs cannot race.
3. Apply `migrations/*.sql` in filename order. Each file, plus its
   `INSERT INTO schema_migrations (version)`, runs in **one transaction** — a failure leaves neither
   the tables nor the version row behind. Already-recorded versions are skipped, so a second run is
   a no-op.
4. If `GRAFANA_RO_PASSWORD` is non-empty: `ALTER ROLE grafana_ro PASSWORD <literal>` (client-side
   quoting via `psycopg.sql`, so the value never appears in a SQL file and is never logged).
   Empty → one warning line, no failure.
5. Prints the target (`user@host:port/db`, never the password) and `migrate: applied=N skipped=M`.

### `python -m collector normalize [--since YYYY-MM-DD | --all]`

Order of work (one transaction per source file; a file that cannot be parsed is logged, counted in
`failed=`, and skipped — never fatal, exactly like `sync`):

1. `raw/activities/<YYYY-MM>.json` → `activities` (all types). This pass also builds an in-memory
   `activity_id → elevationGain` index (cheap: rebuild it from **every** month file each run, so an
   incremental run cannot NULL out a value it did not re-read).
2. `raw/activity/<id>.json` → `runs` (only when `activityTypeDTO.typeKey` contains `running`;
   `indoor = typeKey == 'treadmill_running'`).
3. `raw/fit/<id>.fit` → `run_laps` + `run_samples` (5 s downsample; `t_s` relative to the session
   `start_time`).
4. `raw/sleep/<date>.json` + `raw/sleep_summaries/<YYYY-MM>.json` → `sleep_daily` (per-day file
   first, summaries entry for dates without one).
5. `raw/hrv_summaries/<YYYY-MM>.json` → `hrv_daily`.
6. `raw/body_battery/<YYYY-MM>.json` + `raw/daily_summaries/<YYYY-MM>.json` + `raw/stress/<YYYY-MM>.json`
   → `wellness_daily` (one row per date, merged from the three files of the same month, in one
   transaction).

Two rules keep a month consistent (both covered by `tests/test_normalize.py`):

* **wellness is a month-at-a-time rebuild.** The three month files of a month
  form one unit: if any of them changed, all three are re-read, so a single
  changed file can never NULL the columns another, unchanged file supplied. If
  one of them cannot be read, the month is skipped and counted as failed
  instead of being written half-empty.
* **a per-day sleep file owns its date.** When a `sleep_summaries/` month is
  re-read, entries for dates that have `raw/sleep/<date>.json` are dropped, so
  the summaries can never overwrite the per-day record.
* **a re-read source is authoritative for the rows it owns.** A re-read FIT
  prunes the tail of its previous `run_laps`/`run_samples` (`lap_no > n`,
  `t_s > last mark`) in the same transaction, and a detail that is no longer a
  run removes its `runs` row — never under `--since`, where the row may have
  been filtered out on purpose, and only when the document says it is not a run
  (an unidentifiable payload raises `ParseError` and counts as failed instead of
  deleting anything). A wellness month file that is *absent* leaves its columns
  NULL and logs a warning naming it.

Upsert shape (thin, generated from the column list):

```sql
insert into runs (activity_id, …, source_file, loaded_at)
values (…)
on conflict (activity_id) do update
   set …, source_file = excluded.source_file, loaded_at = now()
 where (runs.distinct_from_columns…) is distinct from (excluded.…)
```

The `WHERE … IS DISTINCT FROM` guard is what makes "running it twice changes nothing" literally
true: an unchanged row keeps its `loaded_at`.

* **Default (no flags):** only files with `mtime > normalize_state.last_success_at`. The watermark
  is advanced to the **start** time of this run (read from the DB), so a file touched while the run
  was in progress is picked up next time.
* **`--all`:** every file, watermark ignored (still updated).
* **`--since DATE`:** every file, but only rows dated `>= DATE` (per-day files by file name, month
  files by `calendarDate`, runs by their detail's start date); `--since` + `--all` is a usage error
  (exit 2).
* **stdout:** exactly one line, `normalized: files=N rows=M failed=K`, where `rows` counts rows
  parsed and upserted (deterministic across runs). Each file's INFO line carries `changed=N` (rows
  actually inserted/updated), so "nothing new" is visible in the log. Exit 1 if `failed>0`, else 0.
* **a failed run does not advance the watermark**, so the next run retries the files that failed;
  re-reading the rest costs nothing (the upserts are idempotent).
* A DB-level error (connection refused, SQL error) is fatal: one logged line, exit 1.

Design constraint honoured: all parsing lives in `collector/parse.py` as pure functions
(`dict`/`bytes` in, row `dict`s out), so it is unit-tested offline; `collector/db.py` stays thin.

---

## 6. Sleep source: per-day vs summaries

Decision (Alex, this session): **per-day file wins, summaries entry as fallback**, and the Phase 2
report must compare the two per date, field by field, with exact values, and report any difference.
If they are identical everywhere, Phase 3 drops the per-day sleep download.

Preliminary check (the only date present in both samples — `sleep_yesterday.json` 2026-11-08 and the
2026-11-08 entry of `sleep_summaries_7d.json`):

* 48 keys compared → **45 shared keys byte-identical, 0 differing**;
* 3 keys exist only in the summaries entry: `breathingDisruptionSeverity` (`"NONE"`),
  `dailyNapDTOS` (`null`), `kidSleepNote` (`null`) — none of them used by `sleep_daily`.

That is one night. The exhaustive comparison over the real `raw/` is a report deliverable, via this
snippet (documented in `docs/PHASE2_VERIFY.md`):

```bash
cd /opt/docker/garmin
docker compose run --rm --entrypoint python collector - <<'PY'
import json, pathlib
raw = pathlib.Path("raw")
summary = {}
for f in sorted((raw / "sleep_summaries").glob("*.json")):
    for e in json.loads(f.read_text()):
        if e.get("calendarDate"):
            summary[e["calendarDate"]] = e
diff = 0
for f in sorted((raw / "sleep").glob("*.json")):
    day = json.loads(f.read_text())
    other = summary.get(day.get("calendarDate"))
    if other is None:
        print(f"{f.name}: no summary entry")
        continue
    keys = sorted(k for k in set(day) | set(other) if k in day and k in other)
    bad = [k for k in keys if day[k] != other[k]]
    only_day = sorted(set(day) - set(other))
    only_sum = sorted(set(other) - set(day))
    diff += len(bad)
    print(f"{day['calendarDate']}: {len(keys)} shared, {len(bad)} differ"
          f"{' -> ' + ', '.join(bad) if bad else ''}"
          f"{'; per-day only ' + ', '.join(only_day) if only_day else ''}"
          f"{'; summary only ' + ', '.join(only_sum) if only_sum else ''}")
print(f"differing fields overall: {diff}")
PY
```

---

## 7. Backups

`backup-pre.sh` (repo root, mode `755`) — run by the nightly `.227` job before the stack is tarred:

```bash
#!/usr/bin/env bash
# Pre-backup Postgres dump for the nightly /opt/docker tar. Keeps the 3 newest.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p backups
docker compose exec -T db pg_dump -U garmin -Fc garmin \
    > "backups/garmin-$(date +%F).dump"
ls -1t backups/garmin-*.dump | tail -n +4 | while read -r old; do rm -f -- "$old"; done
```

`pg_dump` connects over the container's local socket (trust), so no password is needed there.

**`.gitignore` line for Alex to add** (I will not edit that file): `backups/`

---

## 8. Docs

`docs/PHASE2_VERIFY.md` — the command list (db up, port check, `migrate` twice, `normalize --all`
twice, the three `psql` spot checks, `grafana_ro` read/must-fail-delete from `.244`, the backup
script) each with its expected output, §6's comparison snippet, and the test suite run **twice**:
offline (`python3 -m unittest` — the FIT tests skip) and inside the image
(`docker compose run --rm -v "$PWD/tests:/app/tests:ro" --entrypoint python collector -m unittest`),
where `fitdecode` exists and **no test may skip**.

`PLAN.md` — Phase 2 rewritten to what was built, and a `## Decisions` entry recording: migrations
recorded in `schema_migrations`; `runs` has no foreign key to `activities`; `aerobic_te` is
`summaryDTO.trainingEffect`; per-day sleep wins over summaries; port published on `192.168.0.227`
only; backup retention 3.

`docs/API_NOTES.md` — see **D4**.

---

## 9. Answers (approved 2026-11-23)

| # | Question | Answer |
|---|---|---|
| D1 | `runs.elev_gain_m` source | **summaryDTO, else the activity-list row.** `summaryDTO.elevationGain` when present, otherwise the same activity's `elevationGain` from `raw/activities/<YYYY-MM>.json`; `source_file` lists both files. The activity-list index is rebuilt from **every** month file on each run, so an incremental run cannot NULL a value it did not re-read. |
| D2 | cadence units | **Steps/min everywhere.** FIT per-leg rpm is stored as `2 x (cadence + fractional_cadence)`; columns are `avg_cadence_spm`, `max_cadence_spm`, `cadence_spm`. `runs.*_cadence_spm` comes from the API, which is already spm. |
| D3 | `training_effect` vs `aerobic_te` | One `aerobic_te` column (= `summaryDTO.trainingEffect`) plus `training_effect_label`; the same number is not stored twice. |
| D4 | `docs/API_NOTES.md` | Corrected in this phase: the stress `values` object with `overallStressLevel`, `data[].heartRate.restingValue`, the HRV wrapper object, the sleep-summary field parity, and a new "Confirmed in Phase 2" section with the FIT field numbers. |
| D5 | pins | `psycopg[binary]==3.3.9`, `fitdecode==0.11.0`, image `postgres:16` (major only — minors are bugfix/security). |

Two correctness fixes requested at approval, both implemented and tested:

1. **wellness is rebuilt per month** — any change among `daily_summaries` /
   `body_battery` / `stress` for a month re-reads all three files of that month.
   Test: `test_only_stress_changed_keeps_resting_hr_and_body_battery`.
2. **per-day sleep wins** — re-reading a `sleep_summaries/` month never overwrites
   a date that has `raw/sleep/<date>.json`.
   Test: `test_re_reading_the_summaries_does_not_overwrite_a_per_day_file`.

Verification addition: the suite is also run **inside the image**, where
`fitdecode` exists and the FIT tests must run rather than skip
(`docs/PHASE2_VERIFY.md` §11).

## 10. What I cannot verify

* Every step on `.227`: the `192.168.0.227:5432` binding, `psql` from `.244` as `grafana_ro`, the
  healthcheck behaviour, and `backup-pre.sh` against the real `pgdata` volume.
* Anything requiring `psycopg` or `fitdecode` at run time: neither can be installed on the dev
  machine (no network), so the DB layer and the FIT adapter get no live run here. That is why
  parsing is pure functions, the DB code is thin, the FIT test builds its own synthetic FIT, and
  the verify doc carries the sanity checks (e.g. `select count(*) from run_samples where
  activity_id = 25014881498;` → 260, lap distance sum ≈ `runs.distance_m`).

Phase 2 will not be reported done until `python3 -m unittest` passes from the repo root.
