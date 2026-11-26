# Phase 5 — Grafana datasource, three dashboards, alerts on the phone

**Status:** approved 2026-11-25 (D1 = (a), D2–D6 as proposed, D7 approved) and
**built** — §11 records the eight changes the approval added, all of them applied.
Verification, batch by batch: `docs/PHASE5_VERIFY.md`.

Scope: **the datasource, three provisioned dashboards, and delivery of the
existing Prometheus rules to the phone.** No morning briefing, no n8n, no Home
Assistant sensors (Phase 6). The alert rules themselves do not change: they stay in
`monitoring/garmin-rules.yml`, which is the single source of truth, and nothing here
re-creates them as Grafana alerts.

Every panel reads Phase 4 **views only**, plus Phase 5's `runs_overview` (§11 D1)
— no dashboard reads a base table, except the run-detail panels (`runs`, `run_laps`,
`run_samples`) and resting HR, which comes straight from `wellness_daily` because no
view exposes it.

---

## 1. Files

| File | What |
|---|---|
| `grafana/provisioning/datasources/garmin.yml` | the Postgres datasource, `uid: garmin-pg`, not editable, password from the environment |
| `grafana/provisioning/dashboards/garmin.yml` | file provider: folder **Garmin**, `allowUiUpdates: false`, reads `/etc/grafana/dashboards` |
| `grafana/dashboards/garmin-morning.json` | dashboard 1, `uid: garmin-morning` |
| `grafana/dashboards/garmin-runs.json` | dashboard 2, `uid: garmin-runs` |
| `grafana/dashboards/garmin-run-detail.json` | dashboard 3, `uid: garmin-run-detail` |
| `monitoring/alertmanager.yml` | one route, one webhook receiver, `url_file` for the HA URL |
| `monitoring/prometheus.yml.example` | the reference shape of `.244`'s `prometheus.yml` with the `alerting:` block — so `promtool check config` can validate the snippet (§8) |
| `ha/garmin_alerts.yaml` | the HA automation, webhook id as a placeholder |
| `migrations/007_runs_overview.sql` | the view the recent-runs table reads: `runs` + `run_hr_drift`, granted to `grafana_ro` |
| `tests/yamlmini.py` | a ~280-line stdlib reader for the YAML subset these files use (no PyYAML, no new dependency) |
| `tests/test_dashboards.py` | offline: dashboard JSON shape, datasource uid everywhere, relation allowlist, no literal ACWR thresholds, no secrets |
| `tests/test_dashboard_sql_live.py` | live: **every panel's SQL runs**, as `grafana_ro`, and returns rows |
| `tests/test_ha_automation.py` | offline: the HA YAML parses, and its templates only read fields Alertmanager sends |
| `docs/PHASE5_VERIFY.md` | the numbered batches (§9) |
| `PLAN.md` | Phase 5 marked built, with a pointer here |

Nothing in this phase adds a Python dependency, and nothing committed contains a
password, token or webhook id.

---

## 2. The datasource, provisioned rather than clicked

```yaml
# grafana/provisioning/datasources/garmin.yml
apiVersion: 1

datasources:
  - name: Garmin
    uid: garmin-pg
    type: grafana-postgresql-datasource
    url: 192.168.0.227:5433
    user: grafana_ro
    isDefault: false
    editable: false
    jsonData:
      database: garmin
      sslmode: disable
      postgresVersion: 1600
      timescaledb: false
      maxOpenConns: 4
      maxIdleConns: 2
      connMaxLifetime: 14400
    secureJsonData:
      password: $GARMIN_GRAFANA_RO_PASSWORD
```

**Which form, and why.** The plain `$VAR` form: Grafana 13's provisioning docs list
`$VAR` and `${VAR}`, and the plain form cannot be expanded twice if the password
happens to contain a `$`. The database name sits in `jsonData.database`, because the
top-level key is deprecated in the Postgres plugin.

`editable: false`, a fixed `uid`, and every dashboard **and every panel target**
refers to `{"type": "grafana-postgresql-datasource", "uid": "garmin-pg"}` — never
the name, so renaming the datasource in the UI cannot break a dashboard.

```yaml
# grafana/provisioning/dashboards/garmin.yml
apiVersion: 1

providers:
  - name: garmin
    orgId: 1
    folder: Garmin
    folderUid: garmin
    type: file
    disableDeletion: false
    allowUiUpdates: false
    updateIntervalSeconds: 30
    options:
      path: /etc/grafana/dashboards
      foldersFromFilesStructure: false
```

`allowUiUpdates: false` means the JSON files are the truth: an edit in the browser
is discarded on the next 30-second scan. That is deliberate — the dashboards are
code, reviewed in this repo.

All three dashboards carry `"timezone": "America/Los_Angeles"`, `"refresh": "5m"`,
`"time": {"from": "now-30d", "to": "now"}`, `"schemaVersion": 39` and an explicit
`"uid"`.

**Daily rows are dates, so every time series turns the date into a local midnight**
— `(date::timestamp at time zone analysis_tz()) as time` — and filters it with
`$__timeFilter(...)` on that same expression. Without the `at time zone`, Grafana
would read a bare `date` as UTC midnight and every point would show at 16:00 or
17:00 the day before in Pacific time.

**No panel SQL asks the server what day it is.** The Postgres server runs UTC, so a
`current_date - 60` filter would silently mean 16:00 the previous day; the 60-day
panels take their window from the panel instead (`"timeFrom": "60d"`), and
`tests/test_dashboards.py` fails if `current_date` or `now()::date` reappears.

---

## 3. Dashboard 1 — **This morning** (`garmin-morning`)

Row 1 answers "how am I this morning"; row 2 is the context behind it.

### 3.1 `Readiness` — `stat`

```sql
select light
from readiness_daily
order by date desc
limit 1
```

Reads `readiness_daily.light`. Format `table` (the value is text). Value mappings
paint it: `green` → green, `yellow` → yellow, `red` → red, `unknown` → grey
(`#8e8e8e`), each with the text "ready / caution / rest / no data". It shows the most
recent recorded morning; if last night has not synced yet that is legitimately
yesterday, and the panel beside it (§3.2) carries the date so the difference is
visible.

### 3.2 `Why` — `table`

```sql
select array_to_string(reasons, ' · ') as "why",
       date
from readiness_daily
order by date desc
limit 1
```

Reads `readiness_daily.reasons`, `.date`. One row, no header, `date` hidden by an
override: the panel reads `sleep 87% of usual · HRV well below normal range ·
load ratio 1.33`, or `all green` when the array is empty (`array_to_string`
returns `''`; the override maps `''` → `all green`).

### 3.3 `Sleep hours` — `stat`

```sql
select round((total_s / 3600.0)::numeric, 1) as "hours"
from sleep_vs_baseline
order by date desc
limit 1
```

Reads `sleep_vs_baseline.total_s`. Unit `h`.

### 3.4 `Sleep vs usual` — `stat`

```sql
select round((total_ratio * 100)::numeric, 0) as "of usual %"
from sleep_vs_baseline
order by date desc
limit 1
```

Reads `sleep_vs_baseline.total_ratio`. Unit `percent` (the number already is one,
so `percent` and not `percentunit`). `No data` when last night had no baseline —
that is the honest answer, not a guess.

### 3.5 `Deep + REM vs usual` — `stat`

```sql
select round((deep_rem_ratio * 100)::numeric, 0) as "deep+REM % of usual"
from sleep_vs_baseline
order by date desc
limit 1
```

Reads `sleep_vs_baseline.deep_rem_ratio`. Unit `percent`.

### 3.6 `Bedtime vs usual` — `stat`

```sql
select round(bed_offset_delta_min::numeric, 0) as "minutes vs usual"
from sleep_vs_baseline
order by date desc
limit 1
```

Reads `sleep_vs_baseline.bed_offset_delta_min` (positive = later than usual). Unit
`m` (minutes), colour thresholds at ±30.

### 3.7 `HRV, 60 days` — `timeseries`

```sql
select (date::timestamp at time zone analysis_tz()) as time,
       last_night_avg_ms                         as "last night",
       week_mean_ms                              as "7-day mean",
       base_mean_ms                              as "baseline mean",
       base_mean_ms + base_sd_ms                 as "mean + 1 SD",
       base_mean_ms - base_sd_ms                 as "mean - 1 SD"
from hrv_vs_baseline
where $__timeFilter((date::timestamp at time zone analysis_tz()))
order by date
```

Reads `hrv_vs_baseline.{date,last_night_avg_ms,week_mean_ms,base_mean_ms,base_sd_ms}`.
Unit `ms`. `last night` is points+line; the other four are lines, `mean ± 1 SD`
dashed and thin — together they *are* the band, drawn as its two edges so the
middle stays readable. Garmin's own numbers (`garmin_weekly_avg_ms`,
`garmin_baseline_*`) are deliberately not on this panel: it answers "how is my HRV",
not "do we agree with Garmin" (that is `docs/PHASE4_VERIFY.md` §3.1).

### 3.8 `Resting HR, 60 days` — `timeseries`

```sql
select (date::timestamp at time zone analysis_tz()) as time,
       resting_hr_bpm                             as "resting HR"
from wellness_daily
where $__timeFilter((date::timestamp at time zone analysis_tz()))
order by date
```

Reads `wellness_daily.{date,resting_hr_bpm}`. Unit `bpm`.

### 3.9 `Sleep timing regularity, 60 days` — `timeseries`

```sql
select (date::timestamp at time zone analysis_tz()) as time,
       bed_sd_min                                 as "bedtime SD",
       wake_sd_min                                as "wake time SD"
from sleep_consistency
where $__timeFilter((date::timestamp at time zone analysis_tz()))
order by date
```

Reads `sleep_consistency.{date,bed_sd_min,wake_sd_min}`. Unit `m` (minutes).

---

## 4. Dashboard 2 — **Runs** (`garmin-runs`)

### 4.1 `Weekly km` — `timeseries`, stacked

```sql
select (week_start::timestamp at time zone analysis_tz()) as time,
       outdoor_km                                 as "outdoor",
       treadmill_km                               as "treadmill"
from weekly_volume
where $__timeFilter((week_start::timestamp at time zone analysis_tz()))
order by week_start
```

Reads `weekly_volume.{week_start,outdoor_km,treadmill_km}`. Unit `km`, stacking
`normal`, bars.

### 4.2 `Load, acute vs chronic` — `timeseries`

```sql
select (date::timestamp at time zone analysis_tz()) as time,
       acute_load                                 as "acute, 7 d",
       chronic_load                               as "chronic, 28 d",
       (select value from analysis_config
         where key = 'readiness_acwr_min_chronic')::double precision
                                                  as "too little training below"
from training_load
where $__timeFilter((date::timestamp at time zone analysis_tz()))
order by date
```

Reads `training_load.{date,acute_load,chronic_load}` and `analysis_config.value`.
The third series is a flat line at `readiness_acwr_min_chronic` (15): where chronic
load sits under it, the ratio on the next panel is meaningless — the guard from
migration 006, drawn instead of typed.

### 4.3 `Load ratio (ACWR)` — `timeseries`

```sql
select (date::timestamp at time zone analysis_tz()) as time,
       acwr                                       as "ACWR",
       (select value from analysis_config
         where key = 'readiness_acwr_yellow')::double precision as "yellow",
       (select value from analysis_config
         where key = 'readiness_acwr_red')::double precision    as "red"
from training_load
where $__timeFilter((date::timestamp at time zone analysis_tz()))
order by date
```

Reads `training_load.{date,acwr}` and `analysis_config.value`. **Neither 1.3 nor
1.5 appears anywhere in the JSON**: both lines come from the config table, so
changing a threshold is one `UPDATE` and no file edit — and the offline test can
assert the absence, which is a much stronger check than "it looks right" (question
D2). Unit `none` (a ratio); the ACWR series is a plain line, the two thresholds are
dashed lines labelled "yellow" and "red". Changing a threshold recolours nothing, so
nothing needs to know the number twice.

### 4.4 `Easy-run efficiency` — `timeseries`

```sql
select (local_date::timestamp at time zone analysis_tz()) as time,
       m_per_min_per_bpm                          as "this run",
       rolling_median_m_per_min_per_bpm           as "28-day median"
from aerobic_efficiency
where $__timeFilter((local_date::timestamp at time zone analysis_tz()))
order by local_date
```

Reads `aerobic_efficiency.{local_date,m_per_min_per_bpm,rolling_median_m_per_min_per_bpm}`.
Unit `none` (metres per minute per beat). Points for the runs, a line for the median.

### 4.5 `Recent runs` — `table`

```sql
select r.activity_id,
       r.local_date                                   as "date",
       round(r.distance_km::numeric, 2)               as "km",
       round(r.avg_pace_s_per_km::numeric, 0)         as "pace",
       round(r.avg_hr_bpm::numeric, 0)                as "avg HR",
       round(r.activity_training_load::numeric, 0)    as "load",
       round(r.drift_pct::numeric, 1)                 as "drift %",
       r.indoor                                       as "treadmill",
       (extract(epoch from (r.start_time_local at time zone analysis_tz())) * 1000)::bigint - 60000
                                                      as "from_ms",
       (extract(epoch from (r.start_time_local at time zone analysis_tz())) * 1000
        + coalesce(r.moving_duration_s, 0) * 1000)::bigint + 60000
                                                      as "to_ms"
from runs_overview r
where r.start_time_local is not null
order by r.start_time_local desc
limit 20
```

Reads `runs_overview` only — the view from `migrations/007_runs_overview.sql`
(D1 = (a)), which is `runs` joined to `run_hr_drift`. So dashboards 1 and 2 read no
base table at all.

`activity_id`, `from_ms` and `to_ms` are selected and hidden; the row carries the
data link
`/d/garmin-run-detail/?var-activity_id=${__data.fields.activity_id}&from=${__data.fields.from_ms}&to=${__data.fields.to_ms}`
— **the link carries the run's own time window**, because the detail dashboard
cannot know when the run was, and a 30-minute run inside a 90-day range would be a
sliver. Units: `km`, `clocks` (mm:ss), `bpm`, `none`, `percent`.

---

## 5. Dashboard 3 — **Run detail** (`garmin-run-detail`)

A template variable, then four panels. This dashboard may read `runs`, `run_laps`
and `run_samples` directly.

### 5.1 Template variable `activity_id`

```sql
select coalesce(r.local_date::text || ' · '
                || round(r.distance_km::numeric, 2)::text || ' km',
                r.activity_id::text) as __text,
       r.activity_id::text             as __value
from runs_overview
where start_time_local is not null
order by start_time_local desc
limit 50
```

Type `query`, `refresh: 1` (on dashboard load), multi `false`, `includeAll: false`.
`__text`/`__value` are the column names Grafana's SQL variables read, so the picker
lists "2026-11-22 · 8.40 km" and passes the id. The value is numeric, so the queries
below use a bare `$activity_id` (no `:sqlstring`), which interpolates as an unquoted
number and compares against `bigint` without a cast.

### 5.2 `Summary` — `table`

```sql
select start_time_local::date                       as "date",
       round((distance_m / 1000.0)::numeric, 2)     as "km",
       round((moving_duration_s / 60.0)::numeric, 1) as "moving min",
       round(avg_pace_s_per_km::numeric, 0)         as "pace",
       round(avg_hr_bpm::numeric, 0)                as "avg HR",
       round(max_hr_bpm::numeric, 0)                as "max HR",
       round(elev_gain_m::numeric, 0)               as "elev gain m",
       round(avg_cadence_spm::numeric, 0)           as "cadence spm",
       round(aerobic_te::numeric, 1)                as "aerobic TE",
       round(activity_training_load::numeric, 0)    as "load",
       type_key
from runs
where activity_id = $activity_id
```

Reads `runs` — one row.

### 5.3 `Pace and heart rate` — `timeseries`, dual axis

```sql
select (r.start_time + make_interval(secs => s.t_s)) as time,
       case when s.speed_m_per_s > 0
            then 1000.0 / s.speed_m_per_s end       as "pace",
       s.hr_bpm                                     as "HR"
from run_samples s
join runs r using (activity_id)
where s.activity_id = $activity_id
order by s.t_s
```

Reads `run_samples.{t_s,speed_m_per_s,hr_bpm}` and `runs.start_time`. `time` is the
true instant (`start_time` is `timestamptz`, plus the sample offset), so Grafana
renders it in the dashboard's zone without guessing. Pace on the **right** axis
(`clocks`, so 300 s/km reads as 5:00 and lower is faster), HR on the left (`bpm`).
Speed `0` (standing) is a gap, not a 1000 s/km spike.

### 5.4 `Elevation` — `timeseries`

```sql
select (r.start_time + make_interval(secs => s.t_s)) as time,
       s.altitude_m                                 as "elevation m"
from run_samples s
join runs r using (activity_id)
where s.activity_id = $activity_id
order by s.t_s
```

Reads `run_samples.altitude_m`. Unit `lengthm`, filled.

### 5.5 `Laps` — `table`

```sql
select lap_no                                       as "lap",
       round((distance_m / 1000.0)::numeric, 2)     as "km",
       round((elapsed_s / 60.0)::numeric, 1)        as "elapsed min",
       round(avg_pace_s_per_km::numeric, 0)         as "pace",
       round(avg_hr_bpm::numeric, 0)                as "avg HR",
       round(max_hr_bpm::numeric, 0)                as "max HR",
       round(avg_cadence_spm::numeric, 0)           as "cadence spm",
       total_ascent_m                               as "ascent m",
       total_descent_m                              as "descent m"
from run_laps
where activity_id = $activity_id
order by lap_no
```

Reads `run_laps`.

---

## 6. Alerts: Prometheus → Alertmanager → Home Assistant → phone

```
monitoring/garmin-rules.yml   (unchanged, the single source of truth)
        │  Prometheus evaluates every 1m
        ▼
alertmanager:9093             (new container, monitoring network only)
        │  webhook, JSON, send_resolved
        ▼
http://192.168.0.244:8123/api/webhook/<id>   (HA automation, local_only)
        ▼
notify.mobile_app_alex_s_iphone_16
```

```yaml
# monitoring/alertmanager.yml
global:
  resolve_timeout: 5m

route:
  receiver: garmin-phone
  group_by: ['alertname']
  group_wait: 30s
  group_interval: 2m
  repeat_interval: 12h

receivers:
  - name: garmin-phone
    webhook_configs:
      - url_file: /etc/alertmanager/secrets/ha_webhook_url
        send_resolved: true
        max_alerts: 0
```

* **`url_file`, not `url`** — the HA webhook URL contains the secret id, so it lives
  only on `.244` (`/opt/docker/monitoring/alertmanager/secrets/ha_webhook_url`,
  mode 600, owned by the container user). This file is committed with no secret in
  it at all.
* **`group_by: ['alertname']`** — one notification per rule, so a firing
  `GarminFilesFailing` and a firing `GarminCollectorStale` arrive as two messages
  that name their own cause. Grouping by nothing would bundle unrelated problems;
  grouping by `severity` would collapse two criticals into one.
* **`repeat_interval: 12h`** — a stale collector reminds you twice a day. One hour
  would be 24 notifications a day for a problem you already saw; 24 h risks a whole
  day of silent failure. `group_interval: 2m` is short on purpose: alerts here are
  rare, and the verify doc waits for a resolved message.
* **No inhibition rules.** `GarminWatchNotSyncing` already carries
  `and on() (time() - garmin_last_run_success < 6*3600)` in the rule, so it is silent
  while the collector is stale — the inhibition is in the rule, where it is tested.

`prometheus.yml` gains exactly one block:

```yaml
alerting:
  alertmanagers:
    - static_configs:
        - targets: ['alertmanager:9093']
```

```yaml
# ha/garmin_alerts.yaml
alias: Garmin alerts to phone
description: >-
  Receives Alertmanager webhook payloads for the Prometheus Garmin rules and
  forwards them to the phone. The webhook id below is a placeholder: the real
  value exists only in Home Assistant and in
  /opt/docker/monitoring/alertmanager/secrets/ha_webhook_url on .244.
trigger:
  - platform: webhook
    webhook_id: REPLACE_WITH_WEBHOOK_ID
    allowed_methods:
      - POST
    local_only: true
variables:
  alerts: "{{ trigger.json.alerts | default([], true) }}"
  names: >-
    {{ trigger.json.alerts | default([], true)
       | map(attribute='labels.alertname') | unique | join(', ') }}
action:
  - service: notify.mobile_app_alex_s_iphone_16
    data:
      title: "Garmin: {{ names if names else 'alert' }}"
      message: >-
        {%- for alert in alerts -%}
        {%- set resolved = (trigger.json.status | default('firing')) == 'resolved'
                            or (alert.status | default('firing')) == 'resolved' -%}
        {{ 'resolved: ' if resolved else '' }}{{ alert.annotations.summary | default(alert.labels.alertname) }}
        {%- if not loop.last %} · {% endif -%}
        {%- endfor -%}
mode: queued
max: 10
```

The template reads **only** what Alertmanager's webhook payload contains:
`status`, `alerts[].status`, `alerts[].labels.alertname`,
`alerts[].annotations.summary`. A group of several alerts becomes one notification
with one line per alert, each prefixed `resolved: ` when it is resolved — the case
`send_resolved: true` exists for.

---

## 7. Tests

### Offline (`python3 -m unittest`, no database)

`tests/test_dashboards.py`
* every `grafana/dashboards/*.json` parses, has a `uid` from the fixed set, a
  `title`, `"timezone": "America/Los_Angeles"`, an integer `schemaVersion`;
* every panel has a non-empty `title` and a unique `id` **within its dashboard**;
* every target has a non-empty `rawSql`, a `refId`, `format` in
  `{time_series, table}`, and `datasource == {"type":
  "grafana-postgresql-datasource", "uid": "garmin-pg"}` — and so does the panel
  itself, so nothing falls back to the default datasource;
* the ACWR panel's SQL reads `analysis_config` for both thresholds and **no**
  dashboard contains the numbers `1.3` or `1.5` anywhere at all;
* **no panel SQL asks the server for the date**: `current_date` and `now()::date`
  are banned, and every panel using `$__timeFilter` converts its date with
  `at time zone analysis_tz()`; the panels titled "… 60 days" must carry
  `timeFrom: "60d"`, because their window is the panel's, not the SQL's;
* **relation allowlist**: every `from`/`join` target in every SQL is a Phase-4 view
  (`sleep_vs_baseline`, `sleep_consistency`, `hrv_vs_baseline`, `daily_load`,
  `training_load`, `weekly_volume`, `aerobic_efficiency`, `run_hr_drift`,
  `readiness_daily`, `runs_overview`, `analysis_config`, `analysis_config_text`),
  with `runs`, `run_laps`, `run_samples` allowed **only** in `garmin-run-detail`
  and exactly one table (`wellness_daily`, for resting HR, which no view exposes)
  allowed anywhere;
* `provisioning/datasources/garmin.yml` (via `tests/yamlmini.py`): `uid`,
  `type`, `url`, `user`, `jsonData.database`, `jsonData.sslmode: disable`,
  `editable: false`, no deprecated top-level `database`, and a password that is the
  `$GARMIN_GRAFANA_RO_PASSWORD` placeholder, never a value;
* `provisioning/dashboards/garmin.yml`: folder `Garmin`, `allowUiUpdates: false`,
  `path: /etc/grafana/dashboards`;
* `monitoring/alertmanager.yml`: exactly one receiver, `url_file` and **no** `url`,
  `send_resolved: true`, `group_by == ['alertname']`, `repeat_interval` ≥ 6 h, and
  the route names a receiver that exists;
* `monitoring/prometheus.yml.example`: `alerting.alertmanagers[0].static_configs[0].targets
  == ['alertmanager:9093']`, and `rule_files` includes the Garmin rules;
* **no secrets**: no committed Phase-5 file contains a literal `password:`, a
  `GF_ADMIN_PASSWORD` value, or a webhook id that looks real
  (`/api/webhook/[0-9a-f]{20,}`).

`tests/test_ha_automation.py`
* `ha/garmin_alerts.yaml` parses with `tests/yamlmini.py` (which raises on anything
  outside the YAML subset it supports, so a stray tab or a flow collection is an
  error, not a silent mis-read);
* it has exactly one `webhook` trigger, `allowed_methods` contains `POST`,
  `local_only: true`, and `webhook_id` is the placeholder;
* the action calls `notify.mobile_app_alex_s_iphone_16`;
* the title starts with `Garmin:` and the message template mentions `resolved`;
* **every field the templates read is one Alertmanager sends**: the test extracts
  every `trigger.json.<path>` and every `alert.<path>` reference and asserts each is
  in `{trigger.json.alerts, trigger.json.status, alert.status,
  alert.labels.alertname, alert.annotations.summary}`.

`tests/yamlmini.py` — ~280 lines with its docstrings: block mappings, block sequences (including
`- key: value` items), plain/quoted scalars, block scalars (`|`, `>-`), comments and
blank lines. It raises `YamlError` for flow collections, anchors, tabs and multiple
documents. It exists because PyYAML is not available and a new dependency is not
allowed; the real validation of the HA file is pasting it into Home Assistant (§9).

### Live (`GARMIN_TEST_PG=1`, `GRAFANA_RO_PASSWORD` set)

`tests/test_dashboard_sql_live.py`
* `LiveDatabaseCase` (scratch database, migrations, truncate), fixtures dated
  **relative to today** so the panels' 60/90-day windows always contain them: ~45
  days of `sleep_daily`, `hrv_daily`, `wellness_daily`; ~30 days of activities with
  loads; 6 runs (one indoor, one short, one with laps and 5-second samples), then
  `refresh()` so `run_hr_drift` has rows;
* it loads each dashboard JSON, walks **every** panel target, substitutes the macros:
  * `$__timeFilter(<expr>)` → `(<expr>) between '2020-01-01T00:00:00Z' and
    '2030-01-01T00:00:00Z'` — a balanced-parenthesis scan, not a regex, because the
    expression contains nested calls (`analysis_tz()`);
  * `$activity_id` → the fixture's outdoor run id;
* it runs the SQL **as `grafana_ro`** on the scratch database — the same role Grafana
  uses, so a missing grant fails here rather than on the dashboard;
* it fails on any error, on an empty result (the fixture guarantees data), and it
  reports the panel title in the assertion message so a failure names the panel;
* a separate case asserts `grafana_ro` can also run the *variable* query, and that a
  panel whose SQL is mutated to select from a table it has no grant on does fail —
  so the test cannot pass by accident against a superuser connection.

---

## 8. Getting the files onto `.244`, and the exact edits

From the desktop (`ssh -p 3142` reaches `.244`; `.227` cannot):

```bash
cd ~/projects/garmin
scp -P 3142 -r grafana alex@192.168.0.244:/tmp/phase5/
scp -P 3142 monitoring/alertmanager.yml monitoring/prometheus.yml.example \
             alex@192.168.0.244:/tmp/phase5/
scp -P 3142 ha/garmin_alerts.yaml alex@192.168.0.244:/tmp/phase5/
```

On `.244`, the files land under `/opt/docker/monitoring/` (before/after `diff` in
§9):

| from | to |
|---|---|
| `grafana/` | `/opt/docker/monitoring/grafana/` (provisioning + dashboards) |
| `alertmanager.yml` | `/opt/docker/monitoring/alertmanager/alertmanager.yml` |
| `prometheus.yml.example` | nothing — it is the reference for the hand edit |

### 8.1 `docker-compose.yml` — four edits

The existing `grafana` service already lists its environment as a **list**
(`- GF_USERS_ALLOW_SIGN_UP=false`, `- GF_ADMIN_PASSWORD=…`), so this is one more
list item, not a map:

```yaml
services:
  grafana:
    image: grafana/grafana:13.3.2          # 1. was: grafana/grafana:latest
    environment:                            # 2. one new list item
      - GF_USERS_ALLOW_SIGN_UP=false        #    (already there)
      - GARMIN_GRAFANA_RO_PASSWORD=${GARMIN_GRAFANA_RO_PASSWORD:?set it in .env}
    volumes:                                # 3. two new mounts, next to grafana_data
      - grafana_data:/var/lib/grafana
      - ./grafana/provisioning:/etc/grafana/provisioning:ro
      - ./grafana/dashboards:/etc/grafana/dashboards:ro

  alertmanager:                             # 4. new service
    image: prom/alertmanager:v0.33.0
    restart: unless-stopped
    networks:
      - monitoring
    volumes:
      - ./alertmanager:/etc/alertmanager:ro
      - alertmanager_data:/alertmanager
    command:
      - --config.file=/etc/alertmanager/alertmanager.yml
      - --storage.path=/alertmanager
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

and at the bottom, next to the existing volumes:

```yaml
volumes:
  alertmanager_data:
```

**No host port for Alertmanager**, deliberately: only Prometheus has to reach it, and
that is a container-to-container hop on the `monitoring` network. Publishing 9093
would put an unauthenticated UI and API on the LAN for no operational gain; when I
need to look at it I use `docker compose exec alertmanager` (§9). If it ever needs a
port, it belongs behind the same reverse proxy as Grafana, not on a bare port.

`.env` (mode 600, on `.244`) gains one line — the value is typed, never committed:

```
GARMIN_GRAFANA_RO_PASSWORD=<the grafana_ro password>
```

The dashboards are mounted at `/etc/grafana/dashboards` — outside the `grafana_data`
volume on purpose, so restoring the volume cannot resurrect an old dashboard.

The secret file for the webhook, owned by the container's user so a mode-600 file is
still readable by Alertmanager (the image runs as `nobody`, uid 65534):

```bash
sudo install -d -m 700 -o 65534 -g 65534 /opt/docker/monitoring/alertmanager/secrets
sudo sh -c 'umask 077; cat > /opt/docker/monitoring/alertmanager/secrets/ha_webhook_url' <<'EOF'
http://192.168.0.244:8123/api/webhook/<the real id>
EOF
```

### 8.2 `prometheus/prometheus.yml` — one block

```yaml
alerting:
  alertmanagers:
    - static_configs:
        - targets: ['alertmanager:9093']
```

Nothing else in that file changes: `rule_files` and the `garmin` scrape job stay as
they are. `promtool check config` validates it before the reload (§9).

---

## 9. `docs/PHASE5_VERIFY.md`

Numbered batches, each with the expected output, written in the implementation
phase. The shape:

1. **Copy** (§8) — `scp -P 3142`, then `ls -R /opt/docker/monitoring/grafana`.
2. **Secret + env** — the two `install`/`cat` commands above; `ls -l` shows mode 600
   and owner 65534; `.env` gains the one line, mode 600 unchanged.
3. **Compose edit** — `sudo cp docker-compose.yml docker-compose.yml.bak-$(date +%F)`,
   the three edits, then `docker compose config -q` (silence = valid) and
   `docker compose config | diff - docker-compose.yml.bak-…` for review *before* any
   restart.
4. **Prometheus + Alertmanager config** — same `.bak` pattern for `prometheus.yml`;
   then
   `docker compose exec prometheus promtool check config /etc/prometheus/prometheus.yml`
   ⇒ `SUCCESS`, `docker compose exec prometheus promtool check rules
   /etc/prometheus/garmin-rules.yml` ⇒ `SUCCESS: 5 rules found` (unchanged), and
   `docker compose exec alertmanager amtool check-config
   /etc/alertmanager/alertmanager.yml` ⇒ `SUCCESS`. (`url_file` is read when a
   notification is sent, not at load time, so `check-config` passes even before the
   secret exists — which is exactly why batch 2 comes first.)
5. **Restart only what changed** —
   `docker compose up -d --no-deps grafana prometheus alertmanager` then
   `docker compose ps` (three services up, node_exporter untouched).
6. **Datasource health** — first `set -a; . ./.env; set +a` (the admin password
   lives in `.env`, mode 600, and is never typed on the command line), then, from
   the host, `curl -s -u "admin:$GF_ADMIN_PASSWORD"
   http://localhost:3000/api/datasources/uid/garmin-pg/health` ⇒
   `{"message":"Database Connection OK"}`. Grafana publishes 3000, so no container
   gymnastics are needed.
7. **Dashboards provisioned** — `/api/folders` shows `Garmin`,
   `/api/search?folderIds=<id>` lists the three uids.
8. **Spot check** — the readiness light and reasons on the dashboard equal
   `select light, reasons from readiness_daily order by date desc limit 1` on `.227`;
   same for the newest HRV point vs `select date, last_night_avg_ms from hrv_vs_baseline
   order by date desc limit 1`.
9. **End to end** — `docker compose exec alertmanager amtool --alertmanager.url=http://localhost:9093
   alert add alertname=GarminTest severity=warning
   --annotation=summary="phase 5 end to end test"
   --end=$(date -u -d '+3 min' +%Y-%m-%dT%H:%M:%SZ)` (the `--annotation=` prefix
   matters: a bare `summary=` would be read as a label and the message would fall
   back to the alertname) ⇒ the phone buzzes within ~30 s;
   after the end time and one `group_interval` the resolved message arrives.
   Then `… amtool alert query` ⇒ no alerts, and `docker compose logs alertmanager |
   tail` shows the two notifications.
10. **Nothing left firing** — `amtool alert query` empty, `curl -s localhost:9091/api/v1/alerts`
    (from `.244`) empty, and the HA automation's last-run is successful.
11. **Rollback** — per change: restore the two `.bak` files, `docker compose up -d
    --no-deps grafana prometheus`, `docker compose rm -sf alertmanager`,
    `docker volume rm monitoring_alertmanager_data`, delete
    `/opt/docker/monitoring/{grafana,alertmanager}`, remove the `.env` line. The
    dashboards and the datasource vanish with the directory; Grafana's own data
    volume is untouched.

---

## 10. UNCONFIRMED

| What | Why | How it gets settled |
|---|---|---|
| `$GARMIN_GRAFANA_RO_PASSWORD` (plain form) is expanded by 13.3.2's provisioning reader | the documented forms are `$VAR` and `${VAR}`; I cannot run 13.3.2 here | §9 batch 6 fails loudly (`password authentication failed`) |
| `prom/alertmanager:v0.33.0` exists, and supports `url_file` | no registry access from here; `url_file` needs Alertmanager ≥ 0.26 | `docker compose pull alertmanager` in batch 5 |
| Alertmanager's container user (65534) and its write access to the named volume | image default, not checked here | `docker compose logs alertmanager` in batch 5 |
| HA accepting the webhook with `local_only: true` from a bridge-network container | the request arrives from the docker gateway (private, so it should pass) | §9 batch 9 |
| Grafana 13's exact JSON for `grafana-postgresql-datasource`: the remaining `jsonData` keys and the target shape (`rawSql`/`format`) | the plugin is newer than most documentation, which still shows `postgres`; `access: proxy` is dropped (removed in Grafana 10) and `database` moved into `jsonData` | provisioning logs in batch 5, datasource health in batch 6, the live panel-SQL test |
| The panel type/options keys (`stat` value mappings, `table` data links, per-panel `timeFrom`) | rendered, not parsed, and nothing here can render | your first look, §9 batch 7 |
| `wellness_daily.resting_hr_bpm` coverage | Garmin does not always report it (~how often is unknown) | the panel simply has gaps |
| The dashboards' visual layout | not verifiable without a browser | your first look |

---

## 11. Answers (approved 2026-11-25)

D1 **(a)** — `migrations/007_runs_overview.sql` exists, is granted to `grafana_ro`,
and the recent-runs table reads it. The allowlist is tight: `runs`, `run_laps`,
`run_samples` only in `garmin-run-detail`; `wellness_daily` only for resting HR.

D2–D6 **as proposed**: no ACWR colouring in the JSON (the two config-driven lines
carry the meaning); the readiness stat shows the latest recorded morning beside its
date; `repeat_interval: 12h` with `group_interval: 2m`; no Alertmanager host port;
the `readiness_acwr_min_chronic` guard line stays on the load chart.

D7 **approved**, and `tests/yamlmini.py` got its own test module
(`tests/test_yamlmini.py`, 37 tests): one per supported construct — mappings,
sequences of scalars and of mappings, nested sequences, quoted/plain/typed scalars,
literal and folded block scalars — plus one per refusal: tabs, flow sequences, flow
mappings, anchors, aliases, a second document, a duplicate key, a quoted key, a bare
line, bad indentation, an unterminated quote.

Eight changes on top of the proposal, all applied:

1. **Datasource password** is the plain `$GARMIN_GRAFANA_RO_PASSWORD`, and the
   database name moved into `jsonData.database` (the top-level key is deprecated).
   The `$__env{}` reasoning is gone: Grafana 13 documents `$VAR`/`${VAR}` for
   provisioning, the plain form cannot be tree-expanded twice if the password
   contains a `$`, and dashboard JSON is never environment-expanded anyway.
2. **`.244`'s Grafana environment is a list**, so the new variable is a list item
   (`- GARMIN_GRAFANA_RO_PASSWORD=${…:?…}`), not a map — §8.1.
3. **No `current_date` in panel SQL.** The three 60-day panels carry
   `"timeFrom": "60d"` and the SQL has no date arithmetic of its own; the server's
   clock is UTC and is never asked what day it is locally. `tests/test_dashboards.py`
   enforces it.
4. **Batch 9 uses `--annotation=summary=…`** — a bare `summary=` would set a label.
5. **Alertmanager pinned to `v0.33.0`**, not the 0.28 series.
6. **Dashboards mount at `/etc/grafana/dashboards`**, outside `grafana_data`, and
   the provider's `path` says the same.
7. **Pace is shown in `clocks`** (mm:ss), not as a raw seconds-per-kilometre number
   — in the run table, the run-detail summary, the laps table and the right-hand
   pace axis.
8. **Grafana's 3000 is published on `.244`**, so batch 6 uses
   `curl -u "admin:$GF_ADMIN_PASSWORD" http://localhost:3000/...` from the host
   after sourcing `.env`; the container-`wget` variant and its UNCONFIRMED row are
   gone.

## 12. What was and was not verified

Run here, offline: `python3 -m unittest` — **461 tests, OK (101 skipped)**, the
skips being everything that needs `psycopg`, `prometheus_client` or `fitdecode`. The
new modules:

| Module | Tests | Offline? |
|---|---|---|
| `tests/test_dashboards.py` | 25 | yes — JSON, SQL boundaries, provisioning, alert config, secrets |
| `tests/test_yamlmini.py` | 39 | yes — every supported construct and every refusal |
| `tests/test_ha_automation.py` | 9 | yes — the automation parses and reads only real payload fields |
| `tests/test_dashboard_sql_live.py` | 5 | **no** — needs Postgres; runs in the container, batch 0 |

Also checked by hand: every identifier in all 18 panel queries resolves to a real
column or view in `migrations/001–007`, and every relation is created by a
migration.

Not verified from here, and stated as such in `docs/PHASE5_VERIFY.md`:

* the panel SQL has **never run against a real database** from this side — batch 0
  is where it does;
* no dashboard has ever been rendered: layout, the readiness stat's mappings and the
  pace axis are one look away;
* `promtool`/`amtool` were not executed;
* nothing on `.244` was touched — the compose edit, the `prometheus.yml` edit, the
  Alertmanager container, the datasource and the phone notification are all yours;
* Home Assistant's own validator has not seen the automation; `tests/yamlmini.py` is
  our parser, not HA's.
