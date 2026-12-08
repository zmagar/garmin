# Phase 3 verification (`.227` + `.244`)

Phase 3 = **backfill**, an **hourly scheduler**, and **Prometheus metrics**. No SQL
views, no dashboards, no briefing (Phases 4–6). Delivery of alerts is Phase 5
(`.244` has no Alertmanager, so this phase writes rules only).

Everything below runs on `.227` unless a step says `.244`. **None of it was run by
the agent** — there is no network and no SSH from the dev machine — so treat it as
the acceptance test, not as a report of a passing run. The offline suite *was* run
locally; see §11.

Phase 2 leftovers folded in here: the database is published on **5433** (5432 is
the n8n stack) and `sync` no longer downloads per-day sleep.

## 0. Before you start

```bash
cd /opt/docker/garmin
git pull                      # or apply the Phase 3 diff
```

`.env` gains two optional lines (see `.env.example`):

| Variable | What it is |
|---|---|
| `GARMIN_API_KEY_EXPIRES` | `YYYY-MM-DD`. The API does not report when the key expires; Prometheus alerts 14 days before. Empty = the gauge does not exist and `GarminApiKeyExpiring` cannot fire |
| `METRICS_PORT` | default `9466`. `docker-compose.yml` publishes `192.168.0.227:9466` |

Nothing else changes: `PG_PASSWORD`, `GRAFANA_RO_PASSWORD`, `REQUEST_SPACING_S`,
`UID`/`GID`, `TZ` keep their values.

## 1. Build

```bash
docker compose build
```

The image now also carries `prometheus-client==0.26.0` and `migrations/003`.
A wrong pin fails here and nowhere later.

## 2. Migrate (the new `collector_state` table)

```bash
docker compose run --rm collector migrate 2>&1 | tee migrate3.log
```

```
migrate: applied=1 skipped=2
```

`skipped=2` are `001_init` and `002_grafana_ro` from Phase 2. `applied=1` is
`003_collector_state`.

```bash
docker compose exec -T db psql -U garmin -c '\d collector_state'
docker compose exec -T db psql -U garmin -c 'select * from collector_state;'
```

Expected: one row (`singleton = t`, `last_successful_sync_date` NULL,
`last_run_success_at` NULL, every counter `0`) — or no row at all, which
`read_state()` treats as "nothing known yet".

`last_run_success_at` exists because a label-less `prometheus_client` Gauge is
exported as **0**, not as "absent": without it, every restart would look like a
6-hour outage to `GarminCollectorStale` until the first cycle finished.

## 3. One cycle by hand

```bash
docker compose run --rm collector run 2>&1 | tee run1.log
```

Expect, on stderr, a `run: since=… until=… last_successful_sync=…` line, the normal
per-request sync lines, the normalize per-file lines, and on **stdout** exactly one
summary line:

```
run: since=2026-11-22 sync=ok normalize=ok result=ok duration_s=41.3 exit=0
```

`since=2026-11-22` is `min(today − 2 d, last success − 1 d)` = today − 2 d on a
fresh state. Check that the window was recorded:

```bash
docker compose exec -T db psql -U garmin -c 'select last_successful_sync_date, api_requests from collector_state;'
```

`last_successful_sync_date` is today and `api_requests` equals
`api_requests=` at the end of `sync` — the counter mirror starts working here.
`last_run_success_at` is now set too (this is what restores the success gauge
after a restart):

```bash
docker compose exec -T db psql -U garmin -c 'select last_run_success_at from collector_state;'
```

Run it again straight away:

```bash
docker compose run --rm collector run 2>&1 | tail -1
```

```
run: since=2026-11-22 sync=ok normalize=ok result=ok duration_s=6.1 exit=0
```

Same window (nothing is more than 2 days old and the last success was today), but
much shorter: no HTTP response is refetched, and `normalize` finds no new files.

**The gap-closing behaviour** (the point of the whole `--since` policy) — move the
state back 9 days and re-run:

```bash
docker compose exec -T db psql -U garmin -c "update collector_state set last_successful_sync_date = current_date - 9;"
docker compose run --rm collector run 2>&1 | grep '^run:'
```

```
run: since=2026-11-13 sync=ok normalize=ok result=ok duration_s=12.4 exit=0
```

`since` jumped to `last_successful_sync_date − 1 day`. Set it 400 days back and the
62-day cap holds:

```bash
docker compose exec -T db psql -U garmin -c "update collector_state set last_successful_sync_date = current_date - 400;"
docker compose run --rm collector run 2>&1 | grep '^run:'
```

```
run: since=…(today − 62 days)…
```

Failure paths worth seeing once:

```bash
# a wrong key: the sync stage is fatal, normalize is skipped, exit is 1
GARMIN_PERSONAL_API_KEY=wrong docker compose run --rm -e GARMIN_PERSONAL_API_KEY=wrong collector run 2>&1 | tail -2
```

```
… ERROR   run: sync failed: … 401 …
run: since=… sync=fatal normalize=skipped result=failed duration_s=1.8 exit=1
```

```bash
# a database that is not there: its own stage, so it is not mistaken for a hang
PGHOST=nowhere docker compose run --rm -e PGHOST=nowhere collector run 2>&1 | tail -2
```

```
… ERROR   run: database unavailable: …

exit 1  (no summary line: nothing ran)
```

## 4. Backfill

```bash
docker compose run --rm collector backfill 2>&1 | tee backfill1.log
```

One line per month, newest first, each ending in `empty=yes|no (reason)`:

```
… INFO    backfill 2026-10: files=14 runs=9 empty=no (9 activities)
… INFO    backfill 2026-09: files=13 runs=11 empty=no (11 activities)
…
… INFO    backfill 2024-11: files=3 runs=0 empty=yes (no activity list, no sleep summaries)
… INFO    backfill 2024-10: files=3 runs=0 empty=yes (no activity list, no sleep summaries)
… INFO    backfill 2024-09: files=3 runs=0 empty=yes (no activity list, no sleep summaries)
… INFO    backfill: stopping after 3 consecutive empty months (2024-09)
… INFO    backfill: normalized files=… rows=… failed=0
```

and one stdout line:

```
backfill: months=27 runs=412 requests=1180 failed=0
```

Sanity against Phase 0: sleep and HRV reach back about **2 years** (≈ 24–27
months), activities total **400–800**, so `months` ≈ 27 and `runs` in the low
hundreds. At `REQUEST_SPACING_S=2` this takes roughly 40 minutes the first time.

Second run — past months are already on disk, so nothing is requested for them:

```bash
docker compose run --rm collector backfill 2>&1 | tee backfill2.log
grep -c 'GET ' backfill1.log backfill2.log
```

`backfill2.log` should show a handful of requests (the current month's grid, plus
the 2-day refresh window), not ~1200. `months=` is identical: the walk still visits
the same months, it just does not fetch them.

```bash
grep 'empty=yes' backfill1.log | tail -3     # the same three months each time
```

Interrupt and resume:

```bash
timeout 60 docker compose run --rm collector backfill 2>&1 | tail -3
docker compose run --rm collector backfill 2>&1 | grep -c 'empty='   # same month count
```

An interrupted walk leaves the months it finished on disk, so the next run skips
them: no checkpoint table, nothing to clean up.

`--to` stops the walk early:

```bash
docker compose run --rm collector backfill --to 2026-01 2>&1 | grep -E 'backfill 2026-0|^backfill:'
```

The oldest month processed is `2026-01`; nothing older is requested.

## 5. Data checks

```bash
docker compose exec -T db psql -U garmin -c "select min(date), max(date), count(*) from sleep_daily;"
docker compose exec -T db psql -U garmin -c "select count(*), min(start_time) from runs;"
docker compose exec -T db psql -U garmin -c "select count(*) from activities;"
docker compose exec -T db psql -U garmin -c "select count(*) from run_samples;"
```

Expected after a full backfill: `sleep_daily` covers ~2 years with no gaps for worn
nights, `runs` is in the hundreds and `min(start_time)` reaches the first recorded
activity, `activities` ≥ `runs` (it holds every type), and `run_samples` is roughly
260 rows per hour of running.

## 5b. One collector job at a time

`run`, `backfill` and `normalize` each take a session-level
`pg_try_advisory_lock` for their whole duration (`COLLECTOR_LOCK_KEY`); `migrate`
uses a different key so it can run while a cycle is fetching. The scheduler
**skips** a slot when the lock is taken; a hand-run command **refuses**.

Create the conflict deliberately — start a backfill, then try to run a cycle in a
second shell:

```bash
# shell 1
docker compose up -d scheduler
docker compose run --rm collector backfill            # holds the lock for minutes

# shell 2, while the backfill is still going
docker compose run --rm collector run; echo "exit=$?"
```

Expected in shell 2, immediately (no waiting):

```
… WARNING run: another collector job is running (scheduler or backfill); try again later
run: skipped (another collector job is running (scheduler or backfill); try again later) exit=1
```

`exit=1`, and nothing was fetched or loaded. The same happens for `normalize`:

```bash
docker compose run --rm collector normalize   # → exit 1, same message
```

And the scheduler does not fail, it skips — the log shows the slot and the counter
moves:

```bash
docker compose logs scheduler | tail -3
```

```
… WARNING serve: skipped 11:17 (another collector job holds the lock)
```

```bash
curl -s 192.168.0.227:9466/metrics | grep -E '^(garmin_slots_skipped_total|garmin_run_failures_total)'
```

```
garmin_run_failures_total{stage="sync"} 0.0        # unchanged: a skip is not a failure
garmin_slots_skipped_total 1.0
```

The lock is released when the job's connection closes, so a crashed `backfill`
cannot wedge the scheduler: kill one mid-walk (`docker compose kill backfill`) and
the next slot proceeds normally.

`migrate` is the exception on purpose:

```bash
docker compose run --rm collector migrate       # works even with a backfill running
```

## 6. The scheduler

```bash
docker compose up -d scheduler && docker compose ps
```

`db` is `running (healthy)`, `scheduler` is `running` (not restarting), and
`collector` is not started at all.

```bash
sleep 60 && docker compose logs scheduler | tail
```

Expected order:

```
… INFO    metrics: serving on 0.0.0.0:9466
… INFO    serve: target garmin@db:5432/garmin raw=/app/raw metrics=:9466
… INFO    serve: cycle due (startup)
… INFO    run: since=… until=… last_successful_sync=…
… INFO    run: since=… sync=ok normalize=ok result=ok duration_s=… exit=0
… INFO    serve: cycle due (HH:17)          <- the next slot, an hour later
```

Check the schedule and the metrics port:

```bash
ss -ltn | grep 9466
```

```
LISTEN 0  128  192.168.0.227:9466  0.0.0.0:*
```

**`0.0.0.0:9466` or `*:9466` is a failure**: metrics would be reachable from every
network the host is on.

```bash
curl -s 192.168.0.227:9466/metrics | grep ^garmin_
```

Expected (values from the startup cycle):

```
garmin_api_requests_total 213.0
garmin_files_failed_total 0.0
garmin_last_run_attempt_timestamp_seconds 1.796e+09
garmin_last_run_duration_seconds 41.3
garmin_last_run_success_timestamp_seconds 1.796e+09
garmin_latest_data_timestamp_seconds{kind="activity"} 1.796e+09
garmin_latest_data_timestamp_seconds{kind="sleep"} 1.793e+09
garmin_run_duration_seconds 41.3
garmin_run_failures_total{stage="sync"} 0.0
garmin_run_failures_total{stage="normalize"} 0.0
garmin_run_failures_total{stage="state"} 0.0
garmin_slots_skipped_total 0.0
```

Nine series in total, and nothing else: the collector registers them on a
**private** registry, so `python_info` / `process_*` (interpreter version, open
file descriptors, start time) are not published on a LAN endpoint.
`garmin_api_key_expiry_timestamp_seconds` appears **only** when
`GARMIN_API_KEY_EXPIRES` is set.

`kind="sleep"` is a `calendarDate` at UTC midnight, so its value looks ~7–8 hours
"early" compared to the local date. That is intended (`docs/PHASE3_VERIFY.md` §9
and `tests/test_alerts.py` explain the arithmetic).

**Counters and the success time survive a restart** — the whole point of
`collector_state`:

```bash
before=$(curl -s 192.168.0.227:9466/metrics | awk '/^garmin_api_requests_total/{print $2}')
before_success=$(curl -s 192.168.0.227:9466/metrics | awk '/^garmin_last_run_success_timestamp_seconds/{print $2}')
docker compose restart scheduler && sleep 45
after=$(curl -s 192.168.0.227:9466/metrics | awk '/^garmin_api_requests_total/{print $2}')
after_success=$(curl -s 192.168.0.227:9466/metrics | awk '/^garmin_last_run_success_timestamp_seconds/{print $2}')
echo "$before -> $after"                              # after >= before; never back to 0
echo "$before_success -> $after_success"              # identical, never 0
```

`after_success` must equal `before_success`: the gauge is restored from
`collector_state.last_run_success_at` before the first cycle. A **0** here means the
restore did not happen and `GarminCollectorStale` would fire ~10 minutes after every
restart. It reads 0 only on a fresh install, or when the state row could not be read
at startup (`serve` logs a warning and carries on) — in both cases the rule firing
is the honest signal, and the startup cycle sets it within a minute.

The gauge is only advanced when the state write succeeded, so the number a scrape
shows is always the number the database holds.

**Overlap is impossible, skips are logged.** Reproduce a cycle that outlives its
slot by pinning the process for a while (either command works):

```bash
docker compose exec scheduler sh -c 'python - <<PY
import time; time.sleep(3900)
PY'
```

or simply wait for a real slow cycle. Expect, in the log:

```
… WARNING serve: 1 slot(s) skipped (cycle at 14:17 ran until 15:31)
```

and `garmin_slots_skipped_total` incremented.

**Clean shutdown:**

```bash
docker compose stop scheduler   # docker sends SIGTERM, then waits stop_grace_period
docker compose ps scheduler     # gone, no "Exited (137)" (137 = SIGKILL)
```

If a cycle was mid-flight, the log shows `serve: signal 15, finishing the current
step` and no half-written file: `sync` writes atomically, and `normalize` commits
per source file.

## 7. `.244` — Prometheus scraping and alerting

From `.244`, first prove the endpoint is reachable across the LAN:

```bash
curl -s 192.168.0.227:9466/metrics | grep -c ^garmin_      # > 0
```

`.244` runs Prometheus from `/opt/docker/monitoring/`, and the **whole
`./prometheus` directory is bind-mounted** at `/etc/prometheus`. A file dropped in
`/opt/docker/monitoring/prometheus/` is therefore already visible inside the
container: **no compose change, no new volume line**. (Container name:
`prometheus`. Host port **9091** → container 9090; 9090 on the host is Cockpit.)

Copy the rules with `scp` — never `docker cp`, which is lost when the container is
recreated:

```bash
# on the DESKTOP (git pull first): only the desktop's key is authorised on .244,
# and .227 deliberately has none -- a compromised .227 must not reach .244.
scp -P 3142 monitoring/garmin-rules.yml alex@192.168.0.244:/opt/docker/monitoring/prometheus/garmin-rules.yml
```

`/opt/docker/monitoring/prometheus/prometheus.yml` needs two additions:

```yaml
rule_files:
  - /etc/prometheus/garmin-rules.yml

scrape_configs:
  - job_name: garmin
    scrape_interval: 60s
    static_configs:
      - targets: ["192.168.0.227:9466"]
```

Validate and reload (`--web.enable-lifecycle` is set, so no restart is needed):

```bash
docker exec prometheus promtool check config /etc/prometheus/prometheus.yml
```

```
SUCCESS: /etc/prometheus/prometheus.yml is valid prometheus config file syntax
```

```bash
curl -X POST http://localhost:9091/-/reload
```

The rules are also unit-tested, which is cheaper than waiting for a real outage.
Run this from the repo (or copy `monitoring/` over first):

```bash
docker run --rm -v "$PWD/monitoring:/m:ro" --entrypoint promtool \
  prom/prometheus:v3.16.0 test rules /m/garmin-rules.test.yml
```

```
SUCCESS
```

That file pins, with an exact synthetic clock: `GarminWatchNotSyncing` quiet at
39 h in flight and firing at 51 h stale (and quiet when the collector itself is
down), `GarminCollectorStale` firing 6 h after the last success and quiet while
successes keep arriving, and `GarminApiKeyExpiring` firing at 13 days, quiet at
15, silent when the series is absent. It runs offline — no `.227`, no `.244`.

Then confirm, through the host port:

```bash
curl -s localhost:9091/api/v1/targets | grep -o '"job":"garmin"[^}]*"health":"[a-z]*"'
curl -s localhost:9091/api/v1/rules | grep -o '"name":"Garmin[A-Za-z]*"'
```

```
"health":"up"
"name":"GarminCollectorStale"
"name":"GarminFilesFailing"
"name":"GarminApiKeyExpiring"
"name":"GarminWatchNotSyncing"
"name":"GarminScrapeDown"
```

Also check the target's own view in the UI: `http://192.168.0.244:9091/targets`.

## 8. Alert rules: what should be quiet

Right after a healthy cycle, **nothing** should be firing:

```bash
curl -s localhost:9091/api/v1/alerts | grep -c '"state":"firing"'    # 0
```

Then check each rule can actually see its data (an expression that matches nothing
is silently useless):

```bash
for q in up garmin_last_run_success_timestamp_seconds garmin_files_failed_total garmin_latest_data_timestamp_seconds; do
  printf '%-45s ' "$q"; curl -s --get --data-urlencode "query=$q" localhost:9091/api/v1/query | grep -o '"value":\[[^]]*\]' | head -1
done
```

`garmin_api_key_expiry_timestamp_seconds` returns nothing when
`GARMIN_API_KEY_EXPIRES` is unset — expected, and the reason `GarminApiKeyExpiring`
stays silent then.

## 9. Watch-not-syncing: why 48 h and not 36 h

`garmin_latest_data_timestamp_seconds{kind="sleep"}` maps a **`calendarDate`** to
**UTC midnight**, which in Pacific time is 16:00 the *previous* day. On a normal
morning at 07:00 the newest night is yesterday's, so the age is
`07:00 − 16:00 (two days back) = 39 h` — a 36 h threshold would fire every single
morning. 48 h stays quiet at 39 h and still fires on the second missed night
(63 h). `tests/test_alerts.py` pins all four cases (normal morning, summer time,
late evening, one whole missing day).

## 10. Secret-leak check

```bash
# tests-container.log is excluded: its test *names* (ApiKeyExpiryTests) match 'apikey'.
grep -iE 'apikey|bearer|authorization|eyJ|password=' $(ls *.log | grep -v tests-container) && echo LEAK || echo ok
```

`run`/`serve` print the database target as `user@host:port/db`, never the password;
the bearer token is written by the client library to `/data/token.json` (mode 600)
and never logged.

## 11. Tests

Offline (standard library only) on `.227` or anywhere:

```bash
python3 -m unittest
```

```
Ran 298 tests in 0.05s

OK (skipped=40)
```

40 skips there, and all of them are the three modules that need a library the dev
machine does not have: `test_metrics` (18, needs `prometheus_client`),
`test_db_live` (15, needs `psycopg` **and** the opt-in below) and `test_fit` (7,
needs `fitdecode`).

**Inside the container they must run.** `docker compose run` brings `db` up first
(`depends_on: service_healthy`), and `GARMIN_TEST_PG=1` is what lets the
live-database tests create their own throwaway database:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD/tests:/app/tests:ro" \
  -v "$PWD/monitoring:/app/monitoring:ro" -v "$PWD/docs:/app/docs:ro" \
  --entrypoint python collector -m unittest -v 2>&1 | tee tests-container.log
```

Expect:

```
Ran 298 tests in 3.1s

OK (skipped=2)
```

**Exactly two skips are allowed in the container**, both "the library is
missing" tests that skip *by design* when the library **is** installed:
`FitAvailabilityTests` ("fitdecode is installed here") and the
`prometheus_client` one in `tests/test_metrics.py` ("prometheus_client is
installed here"). Any other skip means a dependency is missing from the image —
fix the image, not the test. Check it explicitly:

```bash
grep -E '^OK|^FAILED' tests-container.log          # "OK (skipped=2)"
grep -c "skipped '" tests-container.log            # 2
grep "skipped '" tests-container.log | grep -v "is installed here'" \
  && echo "UNEXPECTED SKIP" || echo "only the allowed skips"
```

(Without `-e GARMIN_TEST_PG=1` the 14 `test_db_live` tests skip as well, which is
the right behaviour on a machine with no database — but in the container the flag
is what proves the real `psycopg` path.)

The live-database tests create `garmin_test_<id>`, run the real
`migrations/*.sql` through the real `migrate()`, and drop it again; `garmin` itself
is never touched. They deliberately do **not** set the `grafana_ro` password — that
role is cluster-wide and shared with the real database.

The FIT-only subset, if you want to watch just that:

```bash
docker compose run --rm -v "$PWD/tests:/app/tests:ro" --entrypoint python collector -m unittest -v tests.test_fit
```

What the Phase 3 suite covers (and what each protects against):

| Area | Where | Protects against |
|---|---|---|
| `--since` policy: 2-day floor, gap closing, 62-day cap, future date | `tests/test_runcycle.py` | a hole after an outage; an accidental backfill |
| the failure matrix: fatal vs contained vs stopped, exit codes, which counter moves, counters persisted on every path; the lock conflict in both policies | `tests/test_runcycle.py` | a normalize bug causing re-downloads; a lost `stage="state"`; a counter that resets after a restart |
| slot maths, skip-when-late, no overlap, prompt `SIGTERM` | `tests/test_serve.py` | double-running cycles; a scheduler that ignores SIGTERM |
| backfill order, 3-empty stop, `--to`, resume, one normalize at the end, a bad key aborting instead of walking months | `tests/test_backfill.py` | walking into 2015 forever; re-fetching past months |
| **real `prometheus_client`**: exposition names/types/labels, `_total`, restore-by-`inc`, the success gauge reading **0** before the first success and the restored value after a restart, absent expiry gauge, duplicate registration, no `python_info`/`process_*` | `tests/test_metrics.py` | the Phase 2 class of bug (a fake hiding an API difference); a restart that looks like a 6-hour outage |
| **real `psycopg`**: migrations, upsert/prune round-trips, `date`/`timestamptz`, `GREATEST()` counters/date/success time (each test truncates first, so order does not matter), timezone-independent epochs, **two connections fighting for the advisory lock** | `tests/test_db_live.py` | a psycopg2-style call; a timezone-dependent metric; an order-dependent test that passes alone and fails in the suite |
| **real `fitdecode`**: laps, samples, scales | `tests/test_fit.py` | double-scaled FIT values |
| rule thresholds, the 48 h arithmetic (morning, summer time, late evening, a whole missing day), and that `garmin-rules.test.yml` expects exactly the annotations the rules emit | `tests/test_alerts.py` | a rule that fires every morning; a promtool suite that fails on .227 over a reworded description |
| the rules themselves under `promtool test rules` (§7) | `monitoring/garmin-rules.test.yml` | a threshold silently changing behaviour |

## 12. What is still unproven after this

- Every step above was **not executed by the agent** (no network, no SSH).
- The `.244` steps were written from the facts you supplied (whole `./prometheus`
  directory bind-mounted, host port 9091, `--web.enable-lifecycle`), not from a
  session on that host.
- On a **fresh install** `garmin_last_run_success_timestamp_seconds` reads 0 until
  the first cycle finishes, which is why `GarminCollectorStale` fires about 10
  minutes after a first-ever start that cannot complete a cycle. That is intended.
- Alert *delivery* is Phase 5; these rules only appear under
  `http://192.168.0.244:9091/alerts`.
- `GARMIN_API_KEY_EXPIRES` is a human-maintained value: nothing verifies that the
  date matches the key Garmin actually issued.
- The advisory lock (§5b) serialises `run`/`backfill`/`normalize` across
  processes, but **plain `collector sync` does not take it** (it is the Phase 1
  manual downloader). Running `sync` by hand while the scheduler works is the one
  combination still allowed to overlap; both write `raw/` atomically, so the worst
  case is a duplicated fetch, and the bearer-token cache is last-writer-wins.
- **Legacy `raw/sleep/<date>.json` is now frozen.** Nothing refreshes those files
  any more (Phase 3 dropped the per-day download) and `normalize` still prefers
  them over the summaries for their dates. On `.227` the 54 files that exist are
  outside the 2-day refresh window, so they are final; if you ever want the
  summaries to own those dates, `rm -rf raw/sleep` once and re-run
  `docker compose run --rm collector normalize --all`.
