Read `PLAN.md`, `docs/PHASE4_PLAN.md`, `migrations/` (001–006), `monitoring/` and `tests/` on `main`. We are doing **Phase 5 only**: a Grafana datasource and three dashboards, plus delivering the existing Prometheus alerts to my phone. No morning briefing, no n8n, no HA sensors (Phase 6).

**Write your plan to `docs/PHASE5_PLAN.md` instead of printing it**, then stop and wait for my approval. The plan must include:
1. Every file you will add, and for each dashboard panel: its title, panel type, the exact SQL, and which view and columns it reads.
2. How each file gets onto `.244`, and the exact edits to `.244`'s compose file and `prometheus.yml` (I apply them by hand).
3. Anything you could not confirm from the repo, marked UNCONFIRMED.

## Ground rules (unchanged)

- Branch `phase-5-grafana`. Don't commit; I review and push.
- No network, no SSH. Give me commands. `.244` is reached from my desktop only (`ssh -p 3142 alex@192.168.0.244`); `.227` cannot reach `.244`.
- No new Python dependencies. Tests: stdlib `unittest`, live DB tests behind `GARMIN_TEST_PG=1` as before.
- Never put a password, token or webhook id in a committed file.

## What exists on `.244` (confirmed 2026-11-25)

- Monitoring stack in `/opt/docker/monitoring/`: `docker-compose.yml`, `.env` (mode 600, holds `GF_ADMIN_PASSWORD`), `prometheus/` (bind-mounted, holds `prometheus.yml` and `garmin-rules.yml`).
- Grafana **13.3.2**, but the image tag is `grafana/grafana:latest`. Pin it to `grafana/grafana:13.3.2` in the compose edit.
- Grafana has only the `grafana_data` volume; `/etc/grafana/provisioning/{datasources,dashboards}` are empty and not mounted. No datasources or dashboards are provisioned today.
- Network `monitoring` (Prometheus, Grafana, node_exporter). Prometheus host port 9091 → 9090.
- From `.244`, `192.168.0.227:5433` is reachable. Role `grafana_ro` exists and can `SELECT` every table and view.
- Home Assistant runs in Docker on `.244` with host networking: `http://192.168.0.244:8123`. My phone's notify action is **`notify.mobile_app_alex_s_iphone`**.
- No Alertmanager yet.

## 1. Datasource (provisioned, not clicked)

- `grafana/provisioning/datasources/garmin.yml`: type `grafana-postgresql-datasource`, a fixed `uid: garmin-pg`, host `192.168.0.227:5433`, database `garmin`, user `grafana_ro`, `sslmode: disable`, password from an environment variable (`$__env{GARMIN_GRAFANA_RO_PASSWORD}` or Grafana's `${VAR}` expansion — say which and why). That variable goes in `.244`'s monitoring `.env`; the compose edit passes it to the grafana service.
- `editable: false`. Every dashboard refers to the datasource by `uid`, never by name.

## 2. Dashboards (JSON, provisioned from files)

- `grafana/provisioning/dashboards/garmin.yml` (provider, folder "Garmin", `allowUiUpdates: false`) and `grafana/dashboards/*.json`. Classic dashboard JSON with fixed `uid`s (`garmin-morning`, `garmin-runs`, `garmin-run-detail`), time zone `America/Los_Angeles`.
- Daily rows: views return a `date`. Turn it into a time with local midnight via `analysis_tz()`, e.g. `(date::timestamp at time zone analysis_tz()) as time`, so daily points don't shift a day. Use `$__timeFilter(...)` on that expression.
- Every panel's SQL reads **views only** (Phase 4), never raw tables, except the run-detail panels, which may read `runs`, `run_laps` and `run_samples`. Units come from the column comments (km, min/km pace, bpm, ms); set Grafana units to match.

Dashboards:
1. **This morning** (`garmin-morning`): today's readiness light (stat, coloured red/yellow/green/grey for unknown) and the reasons list; last night's sleep vs baseline (hours, ratio, deep+REM, bedtime offset); HRV last 60 days with our 7-day mean and the green band (baseline mean ± SD); resting HR 60 days from `wellness_daily`; sleep consistency.
2. **Runs** (`garmin-runs`): weekly km (outdoor/treadmill stacked); acute vs chronic load with the ACWR line and the 1.3/1.5 thresholds read from `analysis_config`, not typed into the JSON; aerobic efficiency per easy run plus the rolling median; a table of the last 20 runs (date, km, pace, avg HR, load, HR drift %) where each row links to run detail.
3. **Run detail** (`garmin-run-detail`): a variable `activity_id` (query: recent runs, label = date + km); pace, HR and elevation over time from `run_samples`; laps table from `run_laps`; summary stats from `runs`.

## 3. Alert delivery: Prometheus → Alertmanager → Home Assistant → phone

- Add an Alertmanager container to `.244`'s monitoring stack (pinned version, on the `monitoring` network, config bind-mounted from `/opt/docker/monitoring/alertmanager/`, data in a named volume, **no host port** unless you justify one).
- `monitoring/alertmanager.yml` in the repo: one route to a `webhook_configs` receiver with `send_resolved: true`. The HA webhook URL contains a secret id, so use **`url_file`** pointing at a file that exists only on `.244` (mode 600). Grouping: by `alertname`; `repeat_interval` long enough that a stale collector doesn't push me every hour (propose a value).
- `prometheus.yml` edit: an `alerting:` block pointing at `alertmanager:9093`.
- `ha/garmin_alerts.yaml`: an HA automation with a `webhook` trigger (`local_only: true`, POST) that calls `notify.mobile_app_alex_s_iphone`. Title "Garmin: <alertname>"; message = the alert's `summary` annotation; for resolved alerts, "resolved: …". Handle a group of several alerts in one payload. I paste it into HA myself; the webhook id is a placeholder.
- The rules in `monitoring/garmin-rules.yml` stay the single source of truth. Don't re-create them as Grafana alerts.

## 4. Tests

- **Every panel's SQL runs.** A live test loads each dashboard JSON, extracts every `rawSql`, substitutes Grafana macros (`$__timeFilter(x)` → a fixed 90-day range, `$activity_id` → a real id), and runs it **as `grafana_ro`** against the scratch database with fixture data. It must fail on any SQL error and on a panel that returns no rows when the fixture has data.
- JSON checks (offline): every dashboard has its fixed `uid`, every panel's datasource is `{"type": "grafana-postgresql-datasource", "uid": "garmin-pg"}`, no `id` collisions, no hard-coded 1.3/1.5 thresholds.
- `amtool check-config` on `monitoring/alertmanager.yml` and `promtool check config` on the `prometheus.yml` snippet run inside the official images, as the Phase 3 verify doc does for rules. These are verify-doc steps, not Python tests.
- A test that the HA automation YAML parses and its message template only reads fields Alertmanager's webhook payload actually sends (`status`, `alerts[].labels.alertname`, `alerts[].annotations.summary`, `alerts[].status`).

## 5. Verify doc (`docs/PHASE5_VERIFY.md`)

Written as numbered batches I paste into a terminal, each with the expected output:
- Copy files to `.244` from my desktop (`scp -P 3142`), add the env var, apply the compose and `prometheus.yml` edits (show a `diff` before restarting), restart only `grafana`, `prometheus` and the new `alertmanager`.
- Datasource health via Grafana's API (`/api/datasources/uid/garmin-pg/health`), all three dashboards listed by `/api/search?folderIds=...`.
- Spot checks: today's readiness on the dashboard equals `select light, reasons from readiness_daily order by date desc limit 1` on `.227`.
- End to end: fire a test alert with `amtool alert add` (or a temporary always-firing rule), see it on my phone, then see the resolved message. Then make sure nothing is left firing.
- Rollback: how to undo each `.244` change.

Don't report the phase as done until the live SQL tests pass against real Postgres, and say clearly that the `.244` steps are unverified by you.
