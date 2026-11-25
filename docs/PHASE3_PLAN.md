# Phase 3 plan — backfill, hourly scheduler, Prometheus metrics

**Status:** approved 2026-11-24 and implemented (§11 records the answers and the
three corrections that came with the approval). `docs/PHASE3_VERIFY.md` is the
acceptance test.
**Branch:** `phase-3-schedule` (base `62d3e29`, tree clean; no commits — Alex reviews the diff).
**Scope:** `collector run` (one cycle), `collector backfill`, `collector serve` (the scheduler), metrics on `:9466`, alert rules, plus two Phase 2 leftovers.
**Out of scope (Phases 4–6):** SQL views / derived metrics, Grafana dashboards, the morning briefing, alert *delivery* (no Alertmanager on `.244`).

Baseline before any edit: `python3 -m unittest` → **160 tests, OK (skipped=7)**.
`prometheus_client`, `psycopg` and `fitdecode` are all absent from the dev machine, so
the real-library tests in §9 skip here and run in the container — which is exactly what
the new ground rule asks for.

Inputs read for this plan: `PLAN.md` (Phase 3 + Decisions), `docs/API_NOTES.md`,
`docs/PHASE2_VERIFY.md`, `collector/{sync,normalize,db,config,__main__}.py`,
`garmin/client.py`, `docker-compose.yml`, `requirements.txt`, `tests/test_sync.py`,
`tests/test_db.py`.

---

## 1. Files created / changed

| File | Action | What it does |
|---|---|---|
| `migrations/003_collector_state.sql` | create | `collector_state`: one enforced row — `last_successful_sync_date date`, the counter mirrors (`sync_failures`, `normalize_failures`, `files_failed`, `api_requests`, `slots_skipped`, all `bigint not null default 0`), `updated_at timestamptz`. |
| `collector/metrics.py` | create | `Metrics`: owns the registry-injectable prometheus objects **and** an `int` mirror of every counter, so one object can `restore(state)`, be asserted in tests, and be `snapshot()`ed back to the DB. Also `latest_data_epochs(conn)` (the two DB queries) and `start_server(port)`. |
| `collector/runcycle.py` | create | One cycle: `choose_since()`, sync → normalize, stage bookkeeping, metric updates, state write, exit code. Client factory, clock, metrics and state access are injectable, so the whole failure matrix is unit-tested without Garmin or Postgres. |
| `collector/backfill.py` | create | Month walk newest → oldest, the empty-month rule, one progress line per month, summary, a single `normalize` at the end. |
| `collector/serve.py` | create | The scheduler: `next_slot()`, the single-threaded loop, `SIGTERM`, the metrics HTTP server. |
| `monitoring/garmin-rules.yml` | create | The alert rules of §7. |
| `docs/PHASE3_VERIFY.md` | create | The command list with expected output (`.227` + `.244`). |
| `tests/test_runcycle.py` | create | `--since` maths, the failure matrix, exit codes, metric/state effects — with fakes. |
| `tests/test_serve.py` | create | Slot arithmetic (`:17`), skip-when-late, the no-overlap invariant, clean `SIGTERM`. |
| `tests/test_backfill.py` | create | Walk order, 3-empty stop, `--to`, resumability, summary — with a fake sync and a temp `raw/`. |
| `tests/test_metrics.py` | create | **Real `prometheus-client`** (`skipUnless`): exposition names/types/labels, `Counter`-vs-`Gauge` misuse, restore-by-`inc`, expiry gauge absent when unset. |
| `tests/test_db_live.py` | create | **Real `psycopg` + real Postgres** (`skipUnless` + opt-in `GARMIN_TEST_PG=1`): throwaway database, the real `migrate()`, upsert/prune/state/latest-data, `date`/`timestamptz` round-trips under a non-UTC session. |
| `tests/test_alerts.py` | create | The rules file as text (names, thresholds, the `garmin` job) plus the **48 h arithmetic**: normal morning, summer time, late evening, a whole missing day — the cases that decide whether `GarminWatchNotSyncing` is quiet or noise. |
| `collector/__main__.py` | change | `run`, `backfill`, `serve` subcommands. All three import `db`/`metrics` **inside** the handler, so `python3 -m unittest` still needs nothing installed. |
| `collector/sync.py` | change | §8: drop the per-day sleep block (`sync.py:567-585`) and `_decide_day` (`sync.py:279`); add an optional `should_stop` hook checked between files. |
| `collector/normalize.py` | change | Same optional `should_stop` hook, checked between source files. |
| `collector/db.py` | change | `read_state()` / `write_state()`, `latest_data_epochs()`. |
| `collector/config.py` | change | `api_key_expires: date \| None` from `GARMIN_API_KEY_EXPIRES`; `metrics_port` from `METRICS_PORT` (default 9466). |
| `docker-compose.yml` | change | §6. |
| `requirements.txt` | change | `prometheus-client==0.26.0` (exact pin; a wrong pin fails at `docker compose build`, step 1 of the verify doc). |
| `.env.example` | change | `GARMIN_API_KEY_EXPIRES=` (empty) and `METRICS_PORT=9466`. |
| `tests/test_sync.py` | change | Drop the per-day-sleep expectations: `FakeClient.sleep_day` (249-251), `test_per_day_sleep_and_runs_still_follow_the_window` (451-465), the `sleep/` entry in the tree helper (146), and `sleep_day` in the stub-wiring list (1083). |
| `docs/PHASE2_VERIFY.md` | change | §8: 5432 → 5433 on the host side (4 places). |
| `docs/API_NOTES.md` | change | §8: the single-day sleep endpoint, the 54-night result, `raw/sleep/` marked read-only legacy. |
| `docs/PHASE1_VERIFY.md` | change | §8 (small, optional — question D6): the two lines that `ls raw/sleep`. |
| `PLAN.md` | change | Phase 3 rewritten to what is built, plus `## Decisions` entries. |

Untouched: `garmin/`, `backup-pre.sh`, `migrations/001_init.sql`, `migrations/002_grafana_ro.sql`,
`samples/`, `.gitignore`, `docs/PHASE2_PLAN.md`.

---

## 2. `collector run` — one cycle

`python -m collector run` = one `sync` followed by one incremental `normalize`. It is what
the scheduler calls and what Alex runs by hand. `serve` calls the same `runcycle.run_cycle()`.

### 2.1 `--since` is chosen, not given

```python
def choose_since(today, last_successful_sync_date, *, floor_days=2, cap_days=62):
    """min(today - 2 d, last success - 1 d), never older than today - 62 d."""
    candidates = [today - timedelta(days=floor_days)]
    if last_successful_sync_date:
        candidates.append(last_successful_sync_date - timedelta(days=1))
    return max(today - timedelta(days=cap_days), min(candidates))
```

* `today − 2 d` is the Phase 1 `REFRESH_DAYS = 2` window: the watch still writes those nights.
* `last success − 1 d` closes the Phase 1 gap "an outage longer than `REFRESH_DAYS` leaves a
  hole": after 5 days down, the next cycle re-reads from just before the last good day.
* The 62-day cap keeps a long outage from turning into an accidental backfill, and bounds the
  work of one cycle.
* No state row (fresh database) → `today − 2 d`. A state date in the future (clock moved
  back) is clamped to today.
* `--until` is always `today`. `--since`/`--until` are **not** command-line options here: the
  point of `run` is that nobody has to think about the window. (Use `sync`/`normalize`
  directly when a specific range is wanted.)

### 2.2 The steps

**0 — before the first cycle (`serve` only).** Start the metrics HTTP server on
`METRICS_PORT` *first*, so a slow or wedged cycle never hides the endpoint. Then
`collector_state` is read once: counter mirrors → `Metrics.restore()`, and
`GARMIN_API_KEY_EXPIRES` → the expiry gauge.

**1 — state.** One query for `collector_state`; compute `since = choose_since(...)`.
If the database cannot be read, nothing runs (see **D1**): log it, leave both timestamps
untouched so `GarminCollectorStale` fires, exit 1, retry at the next slot.

**2 — sync stage.** `sync(since=since, until=today, refresh_days=…, page_limit=…, today=today,
should_stop=…)`, then close the client and read `client.requests_made`.

**3 — normalize stage** — skipped only after a **fatal** sync (step 2 raised). Incremental, so
it picks up exactly the files `sync` just wrote (their mtime is newer than the watermark).

**4 — bookkeeping**, then exit.

| Outcome | `failures{stage}` | `files_failed +=` | `api_requests +=` | `last_success` | `last_successful_sync_date` | normalize? |
|---|---|---|---|---|---|---|
| sync clean, normalize clean | – | – | `requests_made` | **set** | `= today` | yes |
| sync clean, normalize `failed>0` or raised | `normalize` +1 | `stats.failed` | `requests_made` | – | `= today` (the *range* was fine) | yes |
| sync `failed>0` (contained: 4xx, unusable payload) | `sync` +1 | `stats.failed` | `requests_made` | – | unchanged | **yes** — the files that did arrive load |
| sync fatal (`ClientConfigError`, `AuthError`, `ConfigError`, `TransportError`, `GarminPersonalApiError`, `SyncError`, `OSError`) | `sync` +1 | – | `requests_made` | – | unchanged | **no** — the cycle ends here |
| DB down at step 1 | see **D1** | – | – | – | unchanged | no |
| `SIGTERM` mid-cycle | – (not us) | – | `requests_made` | – | unchanged | aborted via `should_stop` |

`garmin_last_run_attempt_timestamp_seconds` and `garmin_run_duration_seconds` are set at the
end of **every** path (a `finally`-style block), so a wedged or aborted cycle still shows as
"an attempt happened at T" while `success` stays old.

**5 — exit code.** `0` only when both stages reported `failed == 0` and nothing raised;
`1` for a fatal error or any `failed > 0`; `2` for a usage error (argparse). Nothing is retried
inside a cycle — the next slot *is* the retry.

Why `last_successful_sync_date` advances even when normalize failed: it records the **range**
that was successfully requested from Garmin. A normalize bug must never cause re-downloads.
Contained sync failures do not advance it, so the next cycle re-reads the same window (bounded
by the 62-day cap, and free for files already on disk).

---

## 3. `collector backfill [--to YYYY-MM]`

Walks **months, newest → oldest**, starting with the month before the current one.

For each month:

1. `sync(since=month_start, until=min(month_end, today))` — the existing month grid does the
   rest; a month already on disk is skipped without a request, which is what makes the command
   resumable with **no checkpoint table**.
2. Decide emptiness from what is now **on disk** (not from `SyncStats`, because a skipped month
   reports nothing):
   * empty ⟺ `raw/activities/<YYYY-MM>.json` is an empty list **and** no entry of
     `raw/sleep_summaries/<YYYY-MM>.json` has a non-null `sleepTimeSeconds`.
   * a missing or unreadable file counts as empty *and* as a failed file in the summary — it is
     logged, never silently treated as "we reached history".
3. Log one progress line: `backfill 2025-03: files=12 runs=3 empty=no`
   (`files`/`runs` from that month's `SyncStats`, `requests` from the client).
4. Stop when the month is **3 consecutive empties** older, or after processing `--to` (that
   month is the oldest one processed, i.e. `--to` is inclusive).

After the loop: one incremental `normalize` (the new month files are newer than the watermark,
so nothing is re-read that was already loaded — no `--all`), then one summary line:

```
backfill: months=27 runs=412 requests=1180 failed=0
```

Exit `0` only if every month's sync and the final normalize were clean; `1` otherwise
(a failed month is logged and the walk continues, like `sync`'s contained failures).

Sanity anchors from Phase 0 for the estimate in `docs/PHASE3_VERIFY.md`: sleep and HRV go back
about 2 years (≈ 24–27 months), activities total 400–800, at 2 s request spacing.

---

## 4. `collector serve` — the scheduler

A long-running process: compose service `scheduler`, same image, `command: ["serve"]`.

### 4.1 The cycle

```
metrics server up on :9466 · counters restored · cycle()          # once, at startup
due ← next_slot(strictly after the cycle's end)                   # next HH:17 local
while not stop:
    if wait_until(due) → stopped: break                           # ≤1 s wait granularity
    if due < now:                                                 # the slot passed while busy
        slots_skipped += 1
        log "skipped 14:17 (previous cycle still running until 14:31)"
        due ← next_slot(after=now)
        continue
    cycle()
    due ← next_slot(after=max(cycle_end, due))
```

* **`:17`, not `:00`** — every naive scraper and every cron on the box fires at `:00`; `:17`
  keeps the Garmin API call and the Prometheus scrape away from that spike. The minute is a
  module constant (`SCHEDULE_MINUTE = 17`), not a per-host setting.
* **Never overlaps itself.** There is one thread and one cycle; the next slot is only computed
  after the current cycle has returned. A cycle longer than an hour therefore produces an
  explicit `skipped HH:17` line per missed slot instead of a second concurrent run — and
  `garmin_slots_skipped_total` counts it (§5).
* **`SIGTERM`.** The handler only sets a `threading.Event`. An idle scheduler exits immediately
  (`wait_until` returns at once); a running cycle sees the same event through the `should_stop`
  hook that `sync` and `normalize` now accept, and aborts before the next file. Atomic writes
  (`collector/storage.py`) already guarantee no half-written file. The only unbounded step is
  one in-flight HTTP request, bounded by `REQUEST_TIMEOUT_S` (30 s) — hence
  `stop_grace_period: 40s` in compose. An aborted cycle updates attempt + duration, sets
  neither `success` nor a failure counter, and the process exits `0`.
* A failed cycle never exits the process: it is logged and counted, and the next slot retries.
  A `db` that is down at startup is retried the same way.

### 4.2 The metrics endpoint

`prometheus_client.start_http_server(METRICS_PORT)`, bound inside the container and published
on the LAN interface only (`"192.168.0.227:9466:9466"`). It starts **before** the first cycle so
Prometheus can scrape during a long run. If the port cannot be bound, the process exits
non-zero and Docker restarts it — a scheduler with no metrics is a blind scheduler.

---

## 5. Metrics — names, types, labels, and exactly when each changes

| Metric | Type | Labels | Changes exactly when |
|---|---|---|---|
| `garmin_last_run_success_timestamp_seconds` | Gauge | – | end of a cycle in which **both** stages reported `failed == 0` and nothing raised |
| `garmin_last_run_attempt_timestamp_seconds` | Gauge | – | end of **every** cycle: success, contained failure, fatal error, `SIGTERM` abort |
| `garmin_run_failures_total` | Counter | `stage="sync"`, `stage="normalize"`, (`stage="state"` — see **D1**) | `+1` per cycle in which that stage failed: sync = fatal **or** `failed>0`; normalize = raised **or** `failed>0`. A normalize stage skipped after a fatal sync is **not** counted (nothing failed there) |
| `garmin_files_failed_total` | Counter | – | `+= stats.failed` after each stage that ran (sync and/or normalize); in `backfill`, after every month's sync and after the final normalize |
| `garmin_api_requests_total` | Counter | – | `+= client.requests_made` after each `sync`; in `backfill`, after each month's sync |
| `garmin_run_duration_seconds` | Gauge | – | end of every cycle: wall-clock length of steps 1–4 |
| `garmin_latest_data_timestamp_seconds` | Gauge | `kind="sleep"`, `kind="activity"` | after any normalize that ran (partial included): `max(sleep_daily.date)` as **UTC midnight**, `max(activities.start_time)`. A series whose query returns `NULL` is left untouched (absent), never `0` |
| `garmin_api_key_expiry_timestamp_seconds` | Gauge | – | **registered only when `GARMIN_API_KEY_EXPIRES` is set**; set once at startup to that date's UTC midnight. Unset → the series does not exist, so `… - time() < 14 d` cannot fire on a `0` |
| `garmin_slots_skipped_total` (proposed addition) | Counter | – | `+1` per `:17` slot missed because the previous cycle was still running — the only signal that cycles are over-running |

Details that the alert rules depend on:

* Both timestamp gauges are **epoch seconds**, so `time() - <gauge>` is in seconds.
* `kind="sleep"` is a *date* (`calendarDate`), mapped to UTC midnight:
  `extract(epoch from (max(date)::timestamp at time zone 'UTC'))`. Spelling it this way makes
  it independent of the session `TimeZone` — the class of bug that bit us in Phase 2. The
  live-DB test (§9) runs it with a non-UTC session to prove it.
* `kind="activity"` uses `activities`, all types, not `runs`.
* **Counters survive a restart.** The `int` mirrors live in `collector_state`; at startup
  `Metrics.restore()` does `counter.inc(stored)` so the absolute value continues, and after each
  cycle the absolute mirror is written back (`update … set api_requests = <mirror>`). `rate()`
  and `increase()` therefore never see a spurious reset. Belt and braces: the rules use
  `increase(...[6h])`, which is reset-safe anyway, so a lost state table can neither fire nor
  hide an alert.
* `METRICS_PORT` (default `9466`) is the only knob; the schedule minute is code.

---

## 6. `docker-compose.yml`

```yaml
# Phase 3: collector + Postgres + the hourly scheduler. Grafana lives on .244.
x-logging: &default-logging
  driver: json-file
  options:
    max-size: "10m"
    max-file: "3"

services:
  db:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_DB: garmin
      POSTGRES_USER: garmin
      POSTGRES_PASSWORD: ${PG_PASSWORD:?PG_PASSWORD is not set in .env}
    # LAN interface only -- never 0.0.0.0. 5432 on the host belongs to the n8n
    # stack, so the collector database is published on 5433 (container side
    # stays 5432, which is what PGPORT and pg_isready use).
    ports:
      - "192.168.0.227:5433:5432"
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U garmin -d garmin"]
      interval: 5s
      timeout: 5s
      retries: 12
      start_period: 10s
    logging: *default-logging

  # One-shot jobs:
  #   docker compose run --rm collector {sync,run,backfill,migrate,normalize}
  collector:
    build: .
    image: garmin-collector:phase3
    working_dir: /app
    # Write raw/ and data/ as the host user so nothing ends up root-owned.
    user: "${UID:-1000}:${GID:-1000}"
    env_file:
      - .env
    environment: &collector-env
      REQUEST_SPACING_S: ${REQUEST_SPACING_S:-2}
      MAX_ATTEMPTS: ${MAX_ATTEMPTS:-5}
      REQUEST_TIMEOUT_S: ${REQUEST_TIMEOUT_S:-30}
      ACTIVITY_PAGE_LIMIT: ${ACTIVITY_PAGE_LIMIT:-20}
      REFRESH_DAYS: ${REFRESH_DAYS:-2}
      TOKEN_CACHE_FILE: /data/token.json
      TZ: ${TZ:-America/Los_Angeles}
      PGHOST: db
      PGPORT: "5432"
      PGDATABASE: garmin
      PGUSER: garmin
      PGPASSWORD: ${PG_PASSWORD:?PG_PASSWORD is not set in .env}
      # The API never reports the key's expiry; .env does. Empty = no gauge.
      GARMIN_API_KEY_EXPIRES: ${GARMIN_API_KEY_EXPIRES:-}
    volumes:
      - ./data:/data
      - ./raw:/app/raw
    depends_on:
      db:
        condition: service_healthy
    restart: "no"
    logging: *default-logging

  # Long-running: one `run` cycle an hour at :17 local, plus /metrics on :9466.
  scheduler:
    build: .
    image: garmin-collector:phase3
    working_dir: /app
    user: "${UID:-1000}:${GID:-1000}"
    command: ["serve"]
    init: true                # tini: SIGTERM reaches python, no zombies
    stop_grace_period: 40s    # REQUEST_TIMEOUT_S + slack, so a cycle can finish
    env_file:
      - .env
    environment:
      <<: *collector-env
      METRICS_PORT: ${METRICS_PORT:-9466}
    # LAN interface only -- Prometheus on .244 scrapes this.
    ports:
      - "192.168.0.227:9466:9466"
    volumes:
      - ./data:/data          # shared token cache with the one-shot collector
      - ./raw:/app/raw
    depends_on:
      db:
        condition: service_healthy
    restart: unless-stopped
    logging: *default-logging

volumes:
  pgdata:
```

`collector` and `scheduler` share one image tag, so `docker compose build` builds once.
`./data` is shared: the bearer-token cache is written by whichever process runs; a stale or
racing write only costs one token exchange, never correctness.

---

## 7. Alert rules

`monitoring/garmin-rules.yml` (no Alertmanager on `.244` — rules only; delivery is Phase 5):

```yaml
groups:
  - name: garmin
    rules:
      - alert: GarminCollectorStale
        expr: time() - garmin_last_run_success_timestamp_seconds > 6 * 3600
        for: 10m
        labels: {severity: critical}
        annotations:
          summary: "No fully successful Garmin cycle for 6 h"
          description: "scheduler logs on .227, then /metrics on 192.168.0.227:9466."

      - alert: GarminFilesFailing
        expr: increase(garmin_files_failed_total[6h]) > 0
        for: 30m
        labels: {severity: warning}
        annotations:
          summary: "Garmin files failing ({{ $value | printf \"%.0f\" }} in 6 h)"
          description: "Contained per-file failures; grep the scheduler log for `failed`."

      - alert: GarminApiKeyExpiring
        expr: garmin_api_key_expiry_timestamp_seconds - time() < 14 * 86400
        for: 1h
        labels: {severity: warning}
        annotations:
          summary: "Garmin Personal API key expires within 14 days"
          description: "Rotate it, then update GARMIN_API_KEY_EXPIRES in .env on .227."

      - alert: GarminWatchNotSyncing
        expr: |
          (time() - garmin_latest_data_timestamp_seconds{kind="sleep"} > 36 * 3600)
            and on()
          (time() - garmin_last_run_success_timestamp_seconds < 6 * 3600)
        for: 1h
        labels: {severity: warning}
        annotations:
          summary: "Collector healthy, but no new sleep data for 36 h"
          description: "The watch has not synced to Garmin Connect."

      - alert: GarminScrapeDown
        expr: up{job="garmin"} == 0
        for: 15m
        labels: {severity: critical}
        annotations:
          summary: "Garmin metrics endpoint unreachable for 15 min"
```

Deliberate properties:

* `GarminCollectorStale` cannot fire on a fresh install (no series yet) — `GarminScrapeDown`
  covers "never came up".
* `GarminApiKeyExpiring` is silent when `GARMIN_API_KEY_EXPIRES` is unset, because the series
  does not exist. Documented, not accidental (**D5**).
* `GarminWatchNotSyncing` requires the collector to be *succeeding* — that is the whole point of
  separating "collector broken" from "watch not synced".
* `GarminFilesFailing` is my addition (**D2/D4**): with the spec-literal definition of
  "fully successful", one permanently-4xx file would keep `GarminCollectorStale` firing; this
  rule names the actual cause before the 6 h critical.

`.244` additions (Alex applies them):

```yaml
# /opt/docker/monitoring/prometheus/prometheus.yml
rule_files:
  - /etc/prometheus/garmin-rules.yml

scrape_configs:
  - job_name: garmin
    scrape_interval: 60s
    static_configs:
      - targets: ["192.168.0.227:9466"]
```

```bash
# copy the rules onto .244 first, then validate and reload
# (container name is Alex's to confirm; `docker ps | grep prometheus`)
docker cp garmin-rules.yml prometheus:/etc/prometheus/garmin-rules.yml
docker exec prometheus promtool check rules /etc/prometheus/garmin-rules.yml
docker exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker exec prometheus kill -HUP 1        # or: curl -X POST http://localhost:9090/-/reload
curl -s http://localhost:9090/api/v1/targets | grep -o '"job":"garmin"[^}]*"health":"[a-z]*"'
curl -s 'http://localhost:9090/api/v1/rules' | grep -o '"name":"Garmin[A-Za-z]*"'
```

---

## 8. Phase 2 leftovers

### 8.1 The published port is 5433, not 5432

`docker-compose.yml` already publishes `192.168.0.227:5433:5432` (commit `42f0efd`); the verify
doc still says 5432 for the **host** side. Four spots in `docs/PHASE2_VERIFY.md`, with the
container-internal port left alone:

| Line | Now | Becomes |
|---|---|---|
| 54 | `ss -ltn \| grep 5432` | `ss -ltn \| grep 5433` |
| 60 | `LISTEN 0 200 192.168.0.227:5432 …` | `… 192.168.0.227:5433 …` |
| 63 | "`0.0.0.0:5432` or `*:5432` is a failure" | "`0.0.0.0:5433` or `*:5433` is a failure" |
| 260, 270, 284 | `psql -h 192.168.0.227 -U grafana_ro garmin …` | `… -p 5433 …` |

Line 83 (`migrate: target garmin@db:5432/garmin`) is the container network and **stays 5432**,
as does `PGPORT: "5432"` in compose.

### 8.2 Stop downloading per-day sleep

Verified on `.227` over 54 nights: `raw/sleep/<date>.json` and the `sleep_summaries` month
entries are identical (0 differing fields; Phase 2's single-night check said the same).

* `collector/sync.py`: delete block 2 (`sync.py:567-585`) and `_decide_day` (`sync.py:279`);
  update the module docstring (lines 13 and 34) to say `raw/sleep/` is read-only legacy. The
  month grid, `RANGE_ENDPOINTS` and everything else is untouched, so `sync` makes strictly
  fewer requests and no other behaviour changes.
* `collector/normalize.py`: **unchanged** — it keeps reading any `raw/sleep/<date>.json` that
  exists and those files still win over the summaries, so nothing already loaded changes and the
  two Phase 2 precedence tests keep passing.
* `garmin/client.py`: `sleep_day` stays (**D3**): a three-line endpoint wrapper, unused by
  Phase 3.
* `tests/test_sync.py`: remove `FakeClient.sleep_day` (249-251),
  `test_per_day_sleep_and_runs_still_follow_the_window` (451-465), `"sleep/"` from the tree
  helper's filter (146), and `sleep_day` from the stub-wiring list (1083). The window rule for
  **runs** keeps its own test.
* `docs/API_NOTES.md`: the `sleep (one day)` row becomes "not fetched since Phase 3", with the
  54-night result and a note that the endpoint still works if a single night is ever wanted.
* `docs/PHASE1_VERIFY.md`: its `ls raw/sleep | tail -3` check becomes a lie — two lines to
  update (**D6**).

---

## 9. Tests

Offline, stdlib only, from the repository root — plus the new ground rule: **every behaviour
that depends on a third-party library is also tested against the real library**, with
`skipUnless`, and the verify doc runs those in the container where "skipped" counts as a failure.

| Behaviour | Test | Offline (here) | In the container |
|---|---|---|---|
| `choose_since` maths (floor, gap-closing, 62-day cap, future date, no state) | `tests/test_runcycle.py` | runs | runs |
| the failure matrix of §2.2, exit codes, which metric and which state write each path performs | `tests/test_runcycle.py` | runs | runs |
| slot arithmetic: next `HH:17`, DST-free local clock through an injected `now`, skip-when-late, the no-overlap invariant, `SIGTERM` before/during a cycle | `tests/test_serve.py` | runs | runs |
| backfill order, 3-consecutive-empty stop, `--to`, resumability (existing files ⇒ no requests), summary line, a failed month not aborting the walk | `tests/test_backfill.py` | runs | runs |
| **`prometheus-client` real API**: exact exposition names/types/labels via `generate_latest`, a private `CollectorRegistry` per test (so no duplicate-registration), `Counter` vs `Gauge` misuse would fail here and not with a fake, restore-by-`inc` continuity, `GARMIN_API_KEY_EXPIRES` unset ⇒ name absent, `NULL` ⇒ series untouched | `tests/test_metrics.py` | **skips** | **must run** |
| **`psycopg` + Postgres real**: `migrate()` over `migrations/*.sql` on a throwaway `garmin_test_<id>` database, upsert/prune/state round-trip, `latest_data_epochs` under a non-UTC session (`SET TIME ZONE 'Asia/Kolkata'`), `date`/`timestamptz` types coming back as Python objects | `tests/test_db_live.py`, gated on `GARMIN_TEST_PG=1` | **skips** | **must run** |
| **`fitdecode` real**: laps, samples, scales | `tests/test_fit.py` (Phase 2) | skips | runs |
| the rules file: names, thresholds, the `garmin` job, and the 48 h arithmetic | `tests/test_alerts.py` | runs | runs |

```bash
# offline
python3 -m unittest

# inside the image, where all three libraries exist — zero skips allowed
docker compose run --rm -v "$PWD/tests:/app/tests:ro" --entrypoint python collector -m unittest

# the live-database tests create and drop their own database; `garmin` stays untouched
docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD/tests:/app/tests:ro" \
  --entrypoint python collector -m unittest -v
```

`tests/test_db_live.py` skips unless **both** `psycopg` is importable **and**
`GARMIN_TEST_PG=1`, so it can never run by accident against a real database.

---

## 10. Docs

`docs/PHASE3_VERIFY.md` — Alex's command list, each with expected output:

```bash
docker compose build
docker compose run --rm collector migrate
docker compose run --rm collector run 2>&1 | tee run1.log
docker compose run --rm collector backfill 2>&1 | tee backfill1.log
docker compose run --rm collector backfill 2>&1 | tee backfill2.log
docker compose exec -T db psql -U garmin -c "select min(date), max(date), count(*) from sleep_daily;"
docker compose exec -T db psql -U garmin -c "select count(*), min(start_time) from runs;"
docker compose up -d scheduler && sleep 60 && docker compose logs scheduler | tail
ss -ltn | grep 9466
curl -s 192.168.0.227:9466/metrics | grep ^garmin_
docker compose run --rm -v "$PWD/tests:/app/tests:ro" --entrypoint python collector -m unittest
grep -iE 'apikey|bearer|authorization|eyJ|password=' *.log && echo LEAK || echo ok
```

plus the two in-container test runs of §9, the `.244` steps (curl the metrics, add the scrape
job and `rule_files`, `promtool check config`, reload, confirm the target is UP and the five
rules loaded), and a section on what to expect from the first `backfill` (≈ 27 months, ≈ 400–800
activities, under an hour at 2 s spacing) and from `backfill1.log` vs `backfill2.log` (the second
run makes no requests for past months).

`PLAN.md` — Phase 3 rewritten to what was built, plus `## Decisions` entries: `--since` policy
and the 62-day cap, state in the database (not a file), counters persisted in
`collector_state`, `:17` scheduling, single-threaded overlap-by-construction, `stage="state"`
if D1 says yes, the backfill empty-month rule, and the per-day-sleep removal.

`docs/API_NOTES.md` and `docs/PHASE2_VERIFY.md` — §8.

---

## 11. Answers (approved 2026-11-24)

| # | Question | Answer |
|---|---|---|
| D1 | Label for a DB-down cycle | **`stage="state"`** — `garmin_run_failures_total` carries three label values, so a dead database is not mistaken for a wedged cycle. |
| D2 | Contained failures vs "fully successful" | **The alternative.** `garmin_last_run_success_timestamp_seconds` marks the end of a cycle with **no fatal error in any stage**; contained `failed>0` still counts as success for that gauge. The **exit code stays 1** when `failed>0`. `GarminFilesFailing` (D4) is the signal for per-file problems. |
| D3 | `GarminClient.sleep_day` | Kept: the endpoint wrapper stays, only the call from `sync` is gone. |
| D5 | `GARMIN_API_KEY_EXPIRES` unset | Silent: the gauge is not registered at all, so `GarminApiKeyExpiring` cannot fire. |
| D6 | `docs/PHASE1_VERIFY.md` | Updated in this phase (the `ls raw/sleep` example and the per-day rule paragraph). |
| D7 | Dependency pin | `prometheus-client==0.26.0`. |

### The advisory lock (approved 2026-11-24, after the plan)

`run`, `backfill` and `normalize` take a **session-level `pg_try_advisory_lock`**
(`db.COLLECTOR_LOCK_KEY`, a fixed int64, distinct from `migrate`'s key) and hold it
for their whole duration. Never `pg_advisory_lock`: both callers want an immediate
answer, not a queue.

| Caller | Lock held by someone else |
|---|---|
| `serve` | skip the slot, log `serve: skipped HH:17 (another collector job holds the lock)`, count it in `garmin_slots_skipped_total` — **not** in `garmin_run_failures_total` (a skip is not a failure), and no attempt/duration/success gauge is touched |
| `run` / `backfill` / `normalize` | exit 1 at once: `another collector job is running (scheduler or backfill); try again later` |
| `migrate` | not taken at all: it has `ADVISORY_LOCK_KEY`, so a migration can run while a cycle is fetching |

Session-level means the lock dies with the connection: a `docker compose kill`ed
backfill cannot wedge the scheduler. Covered by `tests/test_db_live.py` (two real
connections competing, plus "closing the first releases it"), by `test_runcycle` /
`test_backfill` for the skip-or-refuse split, and by `docs/PHASE3_VERIFY.md` §5b
(two shells, one running backfill).

### Found by running the real libraries (fixed 2026-11-24)

Three defects that only appear with `prometheus-client 0.26.0`, `psycopg` and a
real Postgres 16 — the exact class of bug the "test against the real library"
rule exists for:

1. **A label-less Gauge is exported as 0, not absent.** The plan's rule
   `GarminCollectorStale` therefore fired after every scheduler restart (the gauge
   read 1970 until the first cycle finished), and would fire falsely when the
   startup cycle was skipped by the lock. Fixed by persisting the success time:
   `collector_state.last_run_success_at` (migration 003, edited in place because it
   was never deployed), written on every successful cycle and on a clean backfill,
   restored into the gauge at startup with `Metrics.restore_success()`. The test
   now asserts the real behaviour — 0 on a fresh install, the stored value after a
   restart — instead of the absence the fake implied.
2. **`tests/test_db_live.py` shared one scratch database without resetting it**, so
   two tests passed alone and failed in the suite (a 2024-03-05 sleep row left
   behind by another test; a `read_state()` that does not create the row). Fixed
   by truncating every table in `setUp` and by writing the state row explicitly.
3. **The rules were untested beyond text assertions.** Added
   `monitoring/garmin-rules.test.yml` for `promtool test rules`: watch-not-syncing
   quiet at 39 h and firing at 51 h, collector-stale firing 6 h after the last
   success and quiet while successes continue, api-key firing at 13 days, quiet at
   15, silent with no series.

### The `.244` facts (corrected 2026-11-24)

The `./prometheus` directory is bind-mounted as a whole, so **no compose change**
and no new volume line: the rules file is `scp`-ed to
`/opt/docker/monitoring/prometheus/garmin-rules.yml`, seen as
`/etc/prometheus/garmin-rules.yml`. Container name `prometheus`; host **9091** →
container 9090. Validate with `docker exec prometheus promtool check config
/etc/prometheus/prometheus.yml`, reload with
`curl -X POST http://localhost:9091/-/reload` (`--web.enable-lifecycle` is set).
Never `docker cp`. `tests/test_alerts.py` pins these strings so the doc cannot
drift back to `kill -HUP 1`.

### The approval's three corrections

Three corrections from the approval, all implemented:

1. **`GarminWatchNotSyncing` uses 48 h, not 36 h.** `kind="sleep"` is a
   `calendarDate` pinned to UTC midnight — 16:00 the previous day in Pacific time —
   so on a normal 07:00 the newest night reads as 39 h old and a 36 h threshold
   would fire every morning. 48 h is quiet at 39 h and still fires on the second
   missed night (63 h). `tests/test_alerts.py` pins the arithmetic: normal morning,
   the old 36 h behaviour, two missed nights, summer time, and a whole missing day.
2. **`.244` specifics.** Prometheus is published on host port **9091** (9090 is
   Cockpit); the rules file is **bind-mounted** from
   `/opt/docker/monitoring/prometheus/garmin-rules.yml` (never `docker cp`, which
   loses the file when the container is recreated); the reload is
   `docker compose exec prometheus kill -HUP 1`. `docs/PHASE3_VERIFY.md` §7 says so,
   and the volume line there is marked as needing the real
   `docker-compose.yml` service block.
3. **Skips in the container.** "Zero skips" is impossible:
   `tests.test_fit.FitAvailabilityTests` skips *by design* when `fitdecode` is
   installed. The rule is: exactly **one** skip is allowed, and
   `docs/PHASE3_VERIFY.md` §11 checks it explicitly (`grep -c "skipped '"` must be
   1, and it must be that test).

## 12. What I cannot verify

* Every `.227` step: the `:5433` and `:9466` bindings, `docker compose up -d scheduler`, the
  real `pg_dump`/`backfill` timings, `SIGTERM` behaviour under Docker's `stop_grace_period`,
  and the token cache being shared by two containers.
* Every `.244` step: `promtool`, the reload, the target coming UP, the rules appearing in the
  Prometheus API.
* Anything needing `prometheus_client`, `psycopg` or `fitdecode` at run time — none of the three
  can be installed on the dev machine (no network), which is why §9 has a real-library test for
  each and a container command that must report zero skips.
* Real Garmin API behaviour after an outage: the gap-closing `--since` is exercised only against
  a fake client here.

Phase 3 will not be reported done until `python3 -m unittest` passes from the repository root
**and** the in-container run reports zero skips.
