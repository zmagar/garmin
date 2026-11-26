# Phase 5 verification — dashboards on .244, alerts on the phone

**Nothing in this file has been run by the agent.** There is no network, no SSH, no
Grafana, no Alertmanager and no Postgres here: every `.227` and `.244` step below
is written for you to run, with the output it should produce. What *was* run is the
offline half — `python3 -m unittest` (**461 tests, OK, 101 skipped here**) and a
static check of every panel's SQL against the migrations — plus the live panel-SQL
test, which needs the database and therefore runs in batch 0.

Assumed paths, ports and accounts (tell me if any is wrong and I will fix the doc):

| | |
|---|---|
| collector stack on `.227` | `/opt/docker/garmin` (`docker compose`) |
| monitoring stack on `.244` | `/opt/docker/monitoring` |
| Grafana | `grafana/grafana:13.3.2`, host port **3000**, admin password in `.env` as `GF_ADMIN_PASSWORD` |
| Prometheus | `prom/prometheus:v3.5.0`, host port **9091** → container 9090, `--web.enable-lifecycle` |
| Alertmanager | `prom/alertmanager:v0.33.0`, **no host port**, on the `monitoring` network |
| Postgres | `192.168.0.227:5433`, role `grafana_ro`, database `garmin` |
| `.244` login | from your desktop only: `ssh -p 3142 alex@192.168.0.244` |

---

## Batch 0 — `.227`: migration 007 and the whole suite in the container

The panel SQL cannot be trusted until it has touched the real database, and one of
the panels reads a view that does not exist until `007` is applied.

```bash
cd /opt/docker/garmin
git fetch && git switch phase-5-grafana && git pull
docker compose build        # migrations/007_runs_overview.sql is COPYed into the image
docker compose run --rm collector migrate
```

Expected — the six earlier migrations are skipped, `007` is applied:

```
migrate: applied=1 skipped=6
```

Check the view exists and `grafana_ro` can read it:

```bash
docker compose exec -T db psql -U garmin -c "select count(*) from runs_overview;"
docker compose exec -T db psql -U garmin -c \
  "select has_table_privilege('grafana_ro', 'runs_overview', 'select');"
```

```
 count
-------
   335      <- one row per run: the same number as `select count(*) from runs`
 t
```

Then the full suite, still in the container, with the live tests enabled:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/monitoring:/app/monitoring:ro" \
  -v "$PWD/docs:/app/docs:ro" -v "$PWD/grafana:/app/grafana:ro" \
  -v "$PWD/ha:/app/ha:ro" \
  --entrypoint python collector -m unittest -v 2>&1 | tee tests-container.log
```

`grafana/` and `ha/` are mounted because the new offline tests read them; `tests/`
is mounted so the container runs the files you reviewed, not the ones baked in.

```
Ran 461 tests in 35s

OK (skipped=2)
```

The two skips are the ones that skip **by design when the library is installed**
(`test_fit.FitAvailabilityTests`, `test_metrics`) — the same rule as Phase 4. Check
it explicitly:

```bash
grep -E '^OK' tests-container.log                        # OK (skipped=2)
grep "skipped '" tests-container.log | grep -v "is installed here'" \
  && echo "UNEXPECTED SKIP" || echo "only the allowed skips"
```

The panel tests must **not** skip here. If they do, `GRAFANA_RO_PASSWORD` did not
reach the container (it comes from `env_file: .env`) and the run proves nothing:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/grafana:/app/grafana:ro" \
  -v "$PWD/ha:/app/ha:ro" \
  --entrypoint python collector -m unittest -v tests.test_dashboard_sql_live 2>&1 | tail -6
```

```
Ran 5 tests in 3.4s

OK
```

`skipped=5` instead of `OK` means the same thing: the password is missing.

---

## Batch 1 — from your desktop: copy the files to `.244`

`.227` cannot reach `.244`, so this goes from the machine you are sitting at.

```bash
cd ~/projects/garmin
ssh -p 3142 alex@192.168.0.244 'mkdir -p /tmp/phase5'
scp -P 3142 -r grafana alex@192.168.0.244:/tmp/phase5/
scp -P 3142 monitoring/alertmanager.yml monitoring/prometheus.yml.example \
             alex@192.168.0.244:/tmp/phase5/
scp -P 3142 ha/garmin_alerts.yaml alex@192.168.0.244:/tmp/phase5/
ssh -p 3142 alex@192.168.0.244 'find /tmp/phase5 -type f | sort'
```

```
/tmp/phase5/alertmanager.yml
/tmp/phase5/garmin_alerts.yaml
/tmp/phase5/grafana/dashboards/garmin-morning.json
/tmp/phase5/grafana/dashboards/garmin-run-detail.json
/tmp/phase5/grafana/dashboards/garmin-runs.json
/tmp/phase5/grafana/provisioning/dashboards/garmin.yml
/tmp/phase5/grafana/provisioning/datasources/garmin.yml
/tmp/phase5/prometheus.yml.example
```

`ha/garmin_alerts.yaml` is **not** for `.244`: paste it into Home Assistant
(batch 7 explains the webhook id).

---

## Batch 2 — `.244`: install the files, the password, the webhook secret

```bash
ssh -p 3142 alex@192.168.0.244
cd /opt/docker/monitoring
sudo cp -a .env .env.bak-$(date +%F)          # so rollback can restore it verbatim
sudo mkdir -p alertmanager
sudo cp -rT /tmp/phase5/grafana grafana        # -T: no grafana/grafana on a re-run
sudo cp /tmp/phase5/alertmanager.yml alertmanager/alertmanager.yml
sudo chmod -R a+rX grafana alertmanager
find grafana -type f | sort
```

`-T` matters: `cp -r src dst` would nest a second copy inside `grafana/` if you run
this batch twice, and Grafana would then see two providers with the same folder.

```
grafana/dashboards/garmin-morning.json
grafana/dashboards/garmin-run-detail.json
grafana/dashboards/garmin-runs.json
grafana/provisioning/dashboards/garmin.yml
grafana/provisioning/datasources/garmin.yml
```

The datasource password. It is typed once, never echoed, never in a command's
history and never in the repository:

```bash
read -rsp 'grafana_ro password: ' GR; echo
printf 'GARMIN_GRAFANA_RO_PASSWORD=%s\n' "$GR" | sudo tee -a .env >/dev/null
unset GR
sudo chmod 600 .env
sudo grep -c '^GARMIN_GRAFANA_RO_PASSWORD=' .env
```

```
1
```

The Home Assistant webhook URL contains the secret webhook id, so it lives in a
file that only the Alertmanager user can read (`65534` is the `nobody` the image
runs as; with a `600` file owned by root, Alertmanager cannot read its own
receiver):

```bash
sudo install -d -m 700 -o 65534 -g 65534 /opt/docker/monitoring/alertmanager/secrets
# create it empty, with the right owner and mode, BEFORE writing into it: a plain
# redirect would create it root:root 0600 and Alertmanager (uid 65534) could not
# read its own receiver.
sudo install -o 65534 -g 65534 -m 600 /dev/null \
  /opt/docker/monitoring/alertmanager/secrets/ha_webhook_url
WEBHOOK_ID="garmin-$(openssl rand -hex 16)"
printf 'http://192.168.0.244:8123/api/webhook/%s' "$WEBHOOK_ID" \
  | sudo tee /opt/docker/monitoring/alertmanager/secrets/ha_webhook_url >/dev/null
echo "webhook id for Home Assistant (batch 7): $WEBHOOK_ID"
unset WEBHOOK_ID
sudo ls -l /opt/docker/monitoring/alertmanager/secrets/
```

The id is generated here, once; copy the printed line into Home Assistant in batch 7
(that is the only other place it exists). `printf` without `\n` because `url_file`
is used as the URL verbatim: a trailing newline is a different URL. `tee` writes
into the file `install` created, so the owner stays 65534. Writing into the empty file
preserves its owner, so the result is `-rw------- 1 65534 65534`. Without the
`install` line it would be `root root`, and every notification would fail with
*could not read URL file*.

```
-rw------- 1 65534 65534 61 Nov 25 09:12 ha_webhook_url
```

---

## Batch 3 — `.244`: the compose edit, reviewed before anything restarts

```bash
cd /opt/docker/monitoring
sudo cp docker-compose.yml docker-compose.yml.bak-$(date +%F)
sudoedit docker-compose.yml
```

Three edits, and nothing else:

1. **Grafana's image tag** — `grafana/grafana:latest` becomes
   `grafana/grafana:13.3.2`.
2. **Grafana's `environment:` is a list** — add one item next to the existing
   `GF_USERS_ALLOW_SIGN_UP=false` and `GF_ADMIN_PASSWORD` lines:
   ```yaml
         - GARMIN_GRAFANA_RO_PASSWORD=${GARMIN_GRAFANA_RO_PASSWORD:?set it in .env}
   ```
   The `:?` makes compose refuse to start rather than provision a datasource with
   an empty password.
3. **Grafana's volumes** — two read-only mounts next to `grafana_data`:
   ```yaml
         - ./grafana/provisioning:/etc/grafana/provisioning:ro
         - ./grafana/dashboards:/etc/grafana/dashboards:ro
   ```
4. **A new `alertmanager` service** and its volume:

   ```yaml
     alertmanager:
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
         - --cluster.listen-address=      # single instance: no gossip cluster
       logging:
         driver: json-file
         options:
           max-size: "10m"
           max-file: "3"
   ```

   and under the existing `volumes:` block:

   ```yaml
     alertmanager_data:
   ```

   `--cluster.listen-address=` (empty) turns off Alertmanager's HA cluster. Without
   it the container crash-loops on `.244` with *unable to initialize gossip mesh …
   no private IP address found* (seen 2026-11-25), because it looks for a private
   address to advertise to peers it will never have.

   **No `ports:`** — only Prometheus needs to reach it, container to container. A
   published 9093 would put an unauthenticated UI and API on the LAN for nothing;
   `docker compose exec alertmanager` is how to look at it.

Review the diff before restarting anything:

```bash
diff -u docker-compose.yml.bak-$(date +%F) docker-compose.yml
docker compose config -q          # silence means the file is valid
```

The diff must show only those four changes. If `docker compose config -q` prints
anything, stop and read it: it is a YAML or interpolation problem, and the stack is
still running on the old file until batch 5.

---

## Batch 4 — `.244`: the `prometheus.yml` edit, validated with `promtool`

```bash
cd /opt/docker/monitoring/prometheus
sudo cp prometheus.yml prometheus.yml.bak-$(date +%F)
sudoedit prometheus.yml
```

One block, added at the top level (order does not matter):

```yaml
alerting:
  alertmanagers:
    - static_configs:
        - targets: ['alertmanager:9093']
```

```bash
diff -u prometheus.yml.bak-$(date +%F) prometheus.yml
```

```
+alerting:
+  alertmanagers:
+    - static_configs:
+        - targets: ['alertmanager:9093']
```

Validate all three configs before they load:

```bash
cd /opt/docker/monitoring
docker compose exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker compose exec prometheus promtool check rules /etc/prometheus/garmin-rules.yml
docker compose run --rm --entrypoint amtool alertmanager \
  check-config /etc/alertmanager/alertmanager.yml
```

```
SUCCESS: /etc/prometheus/prometheus.yml is valid prometheus config file syntax
SUCCESS: /etc/prometheus/garmin-rules.yml is valid prometheus rule file
SUCCESS: /etc/alertmanager/alertmanager.yml is valid
```

`amtool check-config` passing before the webhook secret has been read is expected:
`url_file` is read when a notification is sent, not when the config is loaded.

`monitoring/prometheus.yml.example` in the repository is the reference shape of the
whole file if you want to compare:

```bash
sudo cp /tmp/phase5/prometheus.yml.example /opt/docker/monitoring/prometheus/
docker compose exec prometheus promtool check config /etc/prometheus/prometheus.yml.example
```

---

## Batch 5 — `.244`: restart only what changed

```bash
cd /opt/docker/monitoring
docker compose pull grafana alertmanager      # confirms 13.3.2 and v0.33.0 exist
docker compose up -d --no-deps grafana alertmanager
curl -s -X POST http://localhost:9091/-/reload && echo reloaded
curl -s http://localhost:9091/api/v1/alertmanagers | grep -o '"url":"[^"]*"'
docker compose ps
```

Prometheus is **reloaded, not recreated**: its config directory is bind-mounted, so
compose sees no change to the service and `up -d` would leave the old config
running. The second `curl` must show `"url":"http://alertmanager:9093/api/v2/alerts"`
(the IP form is fine too) — that is the proof the `alerting:` block is live.

```
NAME                     IMAGE                          STATUS
monitoring-alertmanager-1  prom/alertmanager:v0.33.0    Up 12 seconds
monitoring-grafana-1       grafana/grafana:13.3.2       Up 10 seconds
monitoring-node-exporter-1 prom/node-exporter:...       Up 3 hours
monitoring-prometheus-1    prom/prometheus:v3.5.0       Up 11 seconds
```

`node_exporter` was not touched — no `--no-deps` for it, and it is not in the list.

```bash
docker compose logs --tail=30 alertmanager
docker compose logs --tail=60 grafana | grep -iE 'provision|error'
```

Expected: Alertmanager ends with `Listening on :9093` and no `level=error`; Grafana
logs a provisioning line for the datasource and for the dashboard provider. A
`failed to provision` or a permission error on `/etc/grafana/dashboards` means the
copy in batch 2 was not readable by the container user (`chmod -R a+rX`).

If Alertmanager cannot write its storage, add `user: "0:0"` to the service and
note it; the stock image runs as `nobody` and the named volume is normally fine.

---

## Batch 6 — `.244`: datasource health and the three dashboards, over the API

```bash
cd /opt/docker/monitoring
GF_ADMIN_PASSWORD="$(sudo sed -n 's/^GF_ADMIN_PASSWORD=//p' .env | head -1 | sed 's/^"//; s/"$//')"
curl -s -u "admin:$GF_ADMIN_PASSWORD" http://localhost:3000/api/health
echo
curl -s -u "admin:$GF_ADMIN_PASSWORD" http://localhost:3000/api/datasources/uid/garmin-pg/health
echo
```

```
{"commit":"...","database":"ok","version":"13.3.2"}

{"message":"Database Connection OK"}
```

A `400` with `failed to connect` or `password authentication failed` means the
password in `.env` is not the one `grafana_ro` has on `.227`; a `permission denied
for table` would mean the grants did not apply (batch 0, `migrate`).

```bash
curl -s -u "admin:$GF_ADMIN_PASSWORD" http://localhost:3000/api/folders
echo
curl -s -u "admin:$GF_ADMIN_PASSWORD" 'http://localhost:3000/api/search?query=Garmin' \
  | grep -o '"uid":"garmin-[a-z-]*"'
```

```
[{"id":1,"uid":"garmin","title":"Garmin", ...}]

"uid":"garmin-morning"
"uid":"garmin-runs"
"uid":"garmin-run-detail"
```

Only that one variable is read: `set -a; . ./.env` would export the Grafana admin
password *and* the `grafana_ro` password to every process this shell starts. The
password is still in `curl`'s argv while each call runs — on your own host that is
acceptable; `curl --config` is the way out if you would rather not have it there.
`unset GF_ADMIN_PASSWORD` when you are done.

Then open them in the browser: `http://192.168.0.244:3000/d/garmin-morning`.

---

## Batch 7 — the spot checks: does a panel say the same thing as the database?

Home Assistant first, because the alerts have nothing to deliver to until it exists:

> Settings → Automations → **Create automation** → ⋮ → **Edit in YAML**, and paste
> `ha/garmin_alerts.yaml`. Replace `REPLACE_WITH_WEBHOOK_ID` with the id batch 2
> printed (`garmin-…`), and save. If you lost it:
> `sudo cat /opt/docker/monitoring/alertmanager/secrets/ha_webhook_url` on `.244`.

On `.227`:

```bash
cd /opt/docker/garmin
docker compose exec -T db psql -U garmin -c \
  "select date, light, reasons from readiness_daily order by date desc limit 1;"
docker compose exec -T db psql -U garmin -c \
  "select date, last_night_avg_ms, week_mean_ms, base_mean_ms, base_sd_ms
     from hrv_vs_baseline order by date desc limit 1;"
docker compose exec -T db psql -U garmin -c \
  "select week_start, outdoor_km, treadmill_km from weekly_volume order by week_start desc limit 3;"
docker compose exec -T db psql -U garmin -c \
  "select activity_id, local_date, round(distance_km::numeric,2) km, round(avg_pace_s_per_km::numeric) pace, round(drift_pct::numeric,1) drift
     from runs_overview order by start_time_local desc limit 5;"
```

Compare with the browser, panel by panel:

| Panel | Must equal |
|---|---|
| **This morning → Readiness** | `readiness_daily.light`, latest row (grey `no data` if the latest `light` is `unknown`) |
| **This morning → Why** | `array_to_string(reasons, ' · ')` of the same row, and its `date` |
| **This morning → Sleep / vs usual / Deep+REM / Bedtime** | the latest row of `sleep_vs_baseline` (`total_s/3600`, `total_ratio`, `deep_rem_ratio`, `bed_offset_delta_min`) — a stat shows `No data` when the newest night had no baseline yet, which is correct |
| **This morning → HRV, 60 days** | the newest point is `last_night_avg_ms`; the dashed edges are `base_mean_ms ± base_sd_ms` |
| **Runs → Weekly km** | the last three bars are the three `weekly_volume` rows, split outdoor/treadmill |
| **Runs → Load ratio (ACWR)** | `training_load.acwr`; the "yellow" and "red" lines sit at the values in `analysis_config` (change them with `UPDATE analysis_config ...` and reload: the lines move, the JSON does not) |
| **Runs → Recent runs** | the five `runs_overview` rows; clicking one opens the detail dashboard with that run's own window |

Two things worth knowing when a chart looks "wrong":

* the daily panels convert the date with `(date::timestamp at time zone analysis_tz())`,
  so a point sits at local midnight, not at 16:00 the day before;
* the **60 days** panels get their window from the panel (`timeFrom: 60d`), not from
  a `current_date` in the SQL — the Postgres server's clock is UTC and the SQL is
  not allowed to ask it what day it is locally.

---

## Batch 8 — end to end: a real alert on your phone

A synthetic alert, fired by `amtool` into the real Alertmanager, which routes it
exactly like a Prometheus one:

```bash
cd /opt/docker/monitoring
docker compose exec alertmanager amtool \
  --alertmanager.url=http://localhost:9093 \
  alert add alertname=GarminTest severity=warning \
  --annotation=summary="phase 5 end to end test" \
  --end=$(date -u -d '+3 min' +%Y-%m-%dT%H:%M:%SZ)
```

(The `--annotation=` prefix is required: a bare `summary="…"` would be read as a
*label*, and the automation's message would fall back to the alertname.)

```
Alert GarminTest added
```

Within about 30 seconds (`group_wait`) the phone should show:

> **Garmin: GarminTest**
> phase 5 end to end test

When the alert's end time passes (3 minutes) Alertmanager sends the resolution
(`send_resolved: true`, within `group_interval` 2 minutes):

> **Garmin: GarminTest**
> resolved: phase 5 end to end test

Then prove nothing is left firing, and that the notification really was a webhook
to Home Assistant and not something else:

```bash
docker compose exec alertmanager amtool \
  --alertmanager.url=http://localhost:9093 alert query
curl -s http://localhost:9091/api/v1/alerts | head -c 120; echo
docker compose logs --tail=20 alertmanager
docker compose logs --tail=20 alertmanager | grep -c 'notify' 
```

```
(no rows)

{"status":"success","data":{"alerts":[]}}

... level=info msg="Notify success" receiver=garmin-phone
```

Home Assistant shows the run under **Settings → Automations → Garmin alerts to
phone → Last triggered**.

If the phone stays silent: `docker compose logs alertmanager | grep -i error` shows
whether the webhook was refused (a `401`/`403` from HA means `local_only` rejected
the source address — Alertmanager's request arrives from the docker bridge
gateway, which HA on host networking should accept as local).

---

## Batch 9 — rollback

Each change separately, so a half-rollback is still a working stack:

```bash
cd /opt/docker/monitoring

# 0. keep what Phase 5 added, in case a directory was not empty before
sudo tar czf /root/phase5-files-$(date +%F).tgz grafana alertmanager

# 1. FIRST, while the compose file still defines the service: stop the container
docker compose rm -sf alertmanager
docker volume rm monitoring_alertmanager_data

# 2. only now, the two config files back to their backups
sudo cp docker-compose.yml.bak-<date> docker-compose.yml
sudo cp prometheus/prometheus.yml.bak-<date> prometheus/prometheus.yml

# 3. the services back to their old shape (alertmanager no longer exists)
docker compose pull grafana          # back to :latest, as the restored file says
docker compose up -d --no-deps --remove-orphans grafana prometheus

# 4. the provisioning files and the secret
sudo rm -rf /opt/docker/monitoring/grafana /opt/docker/monitoring/alertmanager

# 5. .env back to its copy from batch 2 (falls back to deleting the one line)
sudo cp .env.bak-<date> .env && sudo chmod 600 .env \
  || sudo sed -i '/^GARMIN_GRAFANA_RO_PASSWORD=/d' .env

# 6. Grafana forgets the provisioned datasource and dashboards
docker compose restart grafana
```

Order matters at step 1: once `docker-compose.yml` no longer mentions
`alertmanager`, `docker compose rm -sf alertmanager` fails with *no such service*,
the container keeps running and keeps posting to Home Assistant, and the volume
refuses to be removed because it is still in use.

Step 0 first: `grafana/` and `alertmanager/` did not exist before Phase 5, but if
anything else had been put in them, `rm -rf` would take it with them — the tarball
in `/root` is the undo. Step 3 assumes nothing else lives in those two directories;
`ls /opt/docker/monitoring/grafana` before deleting is the check.

Home Assistant: delete the **Garmin alerts to phone** automation.

On `.227` nothing needs undoing except, optionally, the view:

```bash
docker compose exec -T db psql -U garmin -c 'drop view if exists runs_overview;'
```

`migrations/007_runs_overview.sql` stays applied in `schema_migrations`; dropping
the view by hand is fine because `create or replace view` is idempotent and
`migrate` will not re-run it. Phase 4's views and everything the scheduler does are
untouched either way.

---

## What is still unproven after all of this

* Every step above is **unverified by the agent** — no SSH, no network, no Grafana
  here. Batches 1–9 are yours to run.
* Batch 0's `OK (skipped=2)` is an expectation, not an observation: the panel tests
  have never run against a real database from here.
* Nothing has been rendered in a browser. Panel *positions*, the ACWR line's
  colours and the readiness stat's value mappings are the three things a single
  look settles; the numbers behind them are what batch 7 checks.
* `promtool`/`amtool` were never executed here; batch 4 is where they run.
* The Home Assistant file was validated by `tests/yamlmini.py` (our own subset
  parser) and by a scan of the template fields — HA's own validator is the real
  test, and pasting it in is batch 7.
* `prom/alertmanager:v0.33.0` — the tag is as you approved; `docker compose pull`
  in batch 5 is where its existence is confirmed.
