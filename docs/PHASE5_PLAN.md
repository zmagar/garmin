# Phase 5 — Grafana datasource, three dashboards, alerts on the phone

**Status:** proposed, awaiting approval. Nothing below is implemented yet.

Scope: **the datasource, three provisioned dashboards, and delivery of the
existing Prometheus rules to the phone.** No morning briefing, no n8n, no Home
Assistant sensors (Phase 6). The alert rules themselves do not change: they stay in
`monitoring/garmin-rules.yml`, which is the single source of truth, and nothing here
re-creates them as Grafana alerts.

Every panel reads Phase 4 **views only** — with one gap I need a decision on (§11
D1): no view exposes per-run kilometres/pace/HR/load for the "recent runs" table on
the Runs dashboard.

---

## 1. Files

| File | What |
|---|---|
| `grafana/provisioning/datasources/garmin.yml` | the Postgres datasource, `uid: garmin-pg`, not editable, password from the environment |
| `grafana/provisioning/dashboards/garmin.yml` | file provider: folder **Garmin**, `allowUiUpdates: false`, reads `/var/lib/grafana/dashboards` |
| `grafana/dashboards/garmin-morning.json` | dashboard 1, `uid: garmin-morning` |
| `grafana/dashboards/garmin-runs.json` | dashboard 2, `uid: garmin-runs` |
| `grafana/dashboards/garmin-run-detail.json` | dashboard 3, `uid: garmin-run-detail` |
| `monitoring/alertmanager.yml` | one route, one webhook receiver, `url_file` for the HA URL |
| `monitoring/prometheus.yml.example` | the reference shape of `.244`'s `prometheus.yml` with the `alerting:` block — so `promtool check config` can validate the snippet (§8) |
| `ha/garmin_alerts.yaml` | the HA automation, webhook id as a placeholder |
| `migrations/007_runs_overview.sql` | **only if D1 says yes**: one view over `runs` + `run_hr_drift` for the recent-runs table |
| `tests/yamlmini.py` | a ~90-line stdlib reader for the YAML subset these files use (no PyYAML, no new dependency) |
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
    database: garmin
    user: grafana_ro
    isDefault: false
    editable: false
    jsonData:
      sslmode: disable
      postgresVersion: 1600
      timescaledb: false
      maxOpenConns: 4
      maxIdleConns: 2
      connMaxLifetime: 14400
    secureJsonData:
      password: $__env{GARMIN_GRAFANA_RO_PASSWORD}
```

**Which expansion, and why.** `$__env{VAR}` is the form Grafana documents for
*provisioning* files: it is expanded by the provisioning reader before the YAML is
parsed, so it works for `secureJsonData.password`, which is not a query and never
sees Grafana's `${…}` dashboard-variable interpolation. `${VAR}` would work in some
Grafana contexts but collides conceptually with query-time interpolation — the one
place where a literal `${` appears in this phase is the SQL, where `${…}` *means a
dashboard variable*, and I would rather not have two different `${` semantics in the
same directory. If 13.3.2 turns out not to expand `$__env{}` here, the fallback is
`${GARMIN_GRAFANA_RO_PASSWORD}` and it is a one-line change; the verify doc checks
the datasource's health, which fails loudly either way (UNCONFIRMED §10).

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
      path: /var/lib/grafana/dashboards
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
  and date >= (current_date - 60)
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
  and date >= (current_date - 60)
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
  and date >= (current_date - 60)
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
       r.start_time_local::date                                  as "date",
       round((r.distance_m / 1000.0)::numeric, 2)                as "km",
       round(r.avg_pace_s_per_km::numeric, 0)                    as "pace s/km",
       round(r.avg_hr_bpm::numeric, 0)                           as "avg HR",
       round(r.activity_training_load::numeric, 0)                as "load",
       round(d.drift_pct::numeric, 1)                            as "drift %",
       r.indoor                                                  as "treadmill"
from runs r
left join run_hr_drift d using (activity_id)
order by r.start_time_local desc
limit 20
```

Reads `runs.{activity_id,start_time_local,distance_m,avg_pace_s_per_km,avg_hr_bpm,activity_training_load,indoor}`
and `run_hr_drift.drift_pct` (a materialized view, so still a view).

**This is the panel that breaks the "views only" rule** — `runs` is a table. See
D1 (§11): either a five-column view (`007_runs_overview.sql`) is added and this SQL
reads it, or this one panel is allowed to read `runs` and the rule is scoped to
"dashboards 1 and 2 read views, except this table".

`activity_id` is selected, hidden, and carries the data link
`/d/garmin-run-detail/?var-activity_id=${__data.fields.activity_id}` — the row opens
the detail dashboard on that run. Units: `km`, `s/km`, `bpm`, `none`, `percent`.

---

## 5. Dashboard 3 — **Run detail** (`garmin-run-detail`)

A template variable, then four panels. This dashboard may read `runs`, `run_laps`
and `run_samples` directly.

### 5.1 Template variable `activity_id`

```sql
select coalesce(start_time_local::date::text || ' · '
                || round((distance_m / 1000.0)::numeric, 2)::text || ' km',
                activity_id::text)          as __text,
       activity_id::text                    as __value
from runs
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
       round(avg_pace_s_per_km::numeric, 0)         as "pace s/km",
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
            then 1000.0 / s.speed_m_per_s end       as "pace s/km",
       s.hr_bpm                                     as "HR"
from run_samples s
join runs r using (activity_id)
where s.activity_id = $activity_id
order by s.t_s
```

Reads `run_samples.{t_s,speed_m_per_s,hr_bpm}` and `runs.start_time`. `time` is the
true instant (`start_time` is `timestamptz`, plus the sample offset), so Grafana
renders it in the dashboard's zone without guessing. Pace on the **right** axis
(`s/km`, lower is faster), HR on the left (`bpm`). Speed `0` (standing) is a gap, not
a 1000 s/km spike.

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
       round(avg_pace_s_per_km::numeric, 0)         as "pace s/km",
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
notify.mobile_app_alex_s_iphone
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
  - service: notify.mobile_app_alex_s_iphone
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
  dashboard contains the literals `1.3` or `1.5` in a threshold step, an SQL string
  or an axis bound;
* **relation allowlist**: every `from`/`join` target in every SQL is a Phase-4 view
  (`sleep_vs_baseline`, `sleep_consistency`, `hrv_vs_baseline`, `daily_load`,
  `training_load`, `weekly_volume`, `aerobic_efficiency`, `run_hr_drift`,
  `readiness_daily`, `analysis_config`, `analysis_config_text`), with `runs`,
  `run_laps`, `run_samples` allowed **only** in `garmin-run-detail` (plus the D1
  decision for the recent-runs table);
* `provisioning/datasources/garmin.yml` (via `tests/yamlmini.py`): `uid`,
  `type`, `url`, `database`, `user`, `sslmode: disable`, `editable: false`, and a
  password that is an environment placeholder, never a value;
* `provisioning/dashboards/garmin.yml`: folder `Garmin`, `allowUiUpdates: false`,
  `path: /var/lib/grafana/dashboards`;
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
* the action calls `notify.mobile_app_alex_s_iphone`;
* the title starts with `Garmin:` and the message template mentions `resolved`;
* **every field the templates read is one Alertmanager sends**: the test extracts
  every `trigger.json.<path>` and every `alert.<path>` reference and asserts each is
  in `{trigger.json.alerts, trigger.json.status, alert.status,
  alert.labels.alertname, alert.annotations.summary}`.

`tests/yamlmini.py` — ~90 lines: block mappings, block sequences (including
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

### 8.1 `docker-compose.yml` — three edits

```yaml
services:
  grafana:
    image: grafana/grafana:13.3.2          # 1. was: grafana/grafana:latest
    environment:                            # 2. new block
      GARMIN_GRAFANA_RO_PASSWORD: ${GARMIN_GRAFANA_RO_PASSWORD:?set it in .env}
    volumes:                                # 3. two new mounts, next to grafana_data
      - grafana_data:/var/lib/grafana
      - ./grafana/provisioning:/etc/grafana/provisioning:ro
      - ./grafana/dashboards:/var/lib/grafana/dashboards:ro

  alertmanager:                             # new service
    image: prom/alertmanager:v0.28.1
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

The secret file for the webhook, owned by the container's user so a mode-600 file is
still readable by Alertmanager:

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
   lives in `.env`, mode 600, and is never typed on the command line), then
   `docker compose exec grafana wget -qO- --user=admin
   --password="$GF_ADMIN_PASSWORD"
   http://localhost:3000/api/datasources/uid/garmin-pg/health` ⇒
   `{"message":"Database Connection OK"}`. If the image has no `wget`, the host port
   works equally — `docker compose port grafana 3000` says whether there is one.
7. **Dashboards provisioned** — `/api/folders` shows `Garmin`,
   `/api/search?folderIds=<id>` lists the three uids.
8. **Spot check** — the readiness light and reasons on the dashboard equal
   `select light, reasons from readiness_daily order by date desc limit 1` on `.227`;
   same for the newest HRV point vs `select date, last_night_avg_ms from hrv_vs_baseline
   order by date desc limit 1`.
9. **End to end** — `docker compose exec alertmanager amtool --alertmanager.url=http://localhost:9093
   alert add alertname=GarminTest severity=warning summary="phase 5 end to end test"
   --end=$(date -u -d '+3 min' +%Y-%m-%dT%H:%M:%SZ)` ⇒ the phone buzzes within ~30 s;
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
| `$__env{VAR}` expansion in Grafana 13.3.2's datasource provisioning | the mechanism is documented for provisioning, but I cannot run 13.3.2 here | §9 batch 6 fails loudly; fallback is `${GARMIN_GRAFANA_RO_PASSWORD}` |
| Grafana's published host port | you did not mention one; `docker compose port grafana 3000` answers it | §9 batch 6 |
| `prom/alertmanager:v0.28.1` exists, and supports `url_file` | no registry access from here; `url_file` needs Alertmanager ≥ 0.26 | `docker compose pull alertmanager` in batch 5 |
| Alertmanager's container user (65534) and its write access to the named volume | image default, not checked here | `docker compose logs alertmanager` in batch 5 |
| HA accepting the webhook with `local_only: true` from a bridge-network container | the request arrives from the docker gateway (private, so it should pass) | §9 batch 9 |
| Grafana 13's exact JSON for `grafana-postgresql-datasource`: the datasource `jsonData` keys and the target shape (`rawSql`/`format`) | the plugin is newer than most documentation, which still shows `postgres`; I also dropped `access: proxy`, removed in Grafana 10 | provisioning logs in batch 5, datasource health in batch 6, the live panel-SQL test |
| `wellness_daily.resting_hr_bpm` coverage | Garmin does not always report it (~how often is unknown) | the panel simply has gaps |
| The dashboards' visual layout | not verifiable without a browser | your first look |

---

## 11. Questions for you

1. **D1 — the one rule I cannot satisfy as written.** The Runs dashboard's "recent
   runs" table needs per-run km/pace/HR/load, and no Phase 4 view exposes them
   (`aerobic_efficiency` is easy outdoor runs only, `run_hr_drift` is outdoor ≥ 20
   min with no distance or HR, `weekly_volume` is aggregated). Two ways out:
   **(a, recommended)** a five-column view in `migrations/007_runs_overview.sql`
   (`activity_id`, local date, km, pace, avg HR, load, indoor, drift %), granted to
   `grafana_ro`, so "dashboards read views only" stays literally true and Phase 6
   gets the same table; **(b)** let exactly that one panel read `runs`, and the rule
   becomes "views only, except the recent-runs table and the run-detail dashboard".
2. **D2 — ACWR colours.** I removed the red/yellow *colouring* of the ACWR line so
   that no `1.3`/`1.5` exists in the JSON at all; the two config-driven lines carry
   the meaning. If you would rather have the line change colour, Grafana requires
   literal threshold numbers in the panel, which contradicts "read from
   `analysis_config`". Preference?
3. **D3 — "today's readiness" when today has no night yet.** The panel shows the
   most recent recorded morning and its date, rather than an empty panel. OK?
4. **D4 — `repeat_interval: 12h`, `group_interval: 2m`, `group_wait: 30s`.**
   Confirm the reminder cadence; 2m on `group_interval` is what makes the resolved
   message arrive promptly in the verify run.
5. **D5 — no host port for Alertmanager** (§8.1). Confirm, or say which port you want.
6. **D6 — the extra "too little training below" line** on the acute/chronic chart
   (the `readiness_acwr_min_chronic` guard from migration 006). Keep it or drop it?
7. **D7 — `tests/yamlmini.py`.** A hand-rolled YAML subset reader, because PyYAML is
   not available and no new dependency is allowed. The alternative is text-pattern
   assertions, which cannot really claim the file "parses". OK to add it?

---

## 12. What I cannot verify

No network, no SSH, no Postgres, no Grafana, no Alertmanager from here. So:

* none of the SQL has run against the real database (the live panel test will, on
  `.227`, in the container);
* no dashboard has ever been rendered — §10's layout row and Grafana's target JSON
  are the two things a browser would settle in a minute;
* `promtool`/`amtool` checks are verify-doc steps for you to run, not something I
  can execute;
* the HA automation has not been through HA's YAML validator; pasting it in is the
  real test, and the offline test only proves the subset I can parse and the
  template's field usage.
