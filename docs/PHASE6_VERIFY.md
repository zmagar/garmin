# Phase 6 verification — the morning briefing

**Nothing in this file has been run by the agent.** No network, no SSH, no Ollama, no
Home Assistant and no phone here: every step below is yours to run, with the output
it should produce. What *was* run is the offline half — `python3 -m unittest`
(**646 tests, OK, 122 skipped here**) — and the live suite is written but has never
touched a database from this side.

Paths: collector stack `/opt/docker/garmin` on `.227`, monitoring stack
`/opt/docker/monitoring` on `.244`, `.244` reachable only from your desktop
(`ssh -p 3142`).

---

## Batch 0 — build, migrate, and the whole suite in the container

```bash
cd /opt/docker/garmin
git status --short          # the Phase 6 files, uncommitted, as reviewed
docker compose build        # migrations/008_briefing.sql is COPYed into the image
docker compose run --rm collector migrate
```

Expected:

```
migrate: applied=1 skipped=7
```

The briefing log exists, and Grafana specifically cannot read it:

```bash
docker compose exec -T db psql -U garmin -c '\d briefing_log'
docker compose exec -T db psql -U garmin -c \
  "select has_table_privilege('grafana_ro', 'briefing_log', 'select');"
```

```
                                     Table "public.briefing_log"
   Column   |           Type           | Collation | Nullable | Default
------------+--------------------------+-----------+----------+---------
 date       | date                     |           | not null |
 status     | text                     |           | not null |
 source     | text                     |           |          |
 sent_at    | timestamp with time zone |           |          |
 ...
 f
```

`f` is the point of `migrations/008_briefing.sql`: `002` grants `grafana_ro` SELECT on
*future* tables, so the new table would have been readable by default. It holds the
briefing text, which is health data; the numbers Grafana needs are on `/metrics`.

The suite, with the live tests enabled:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/monitoring:/app/monitoring:ro" \
  -v "$PWD/docs:/app/docs:ro" -v "$PWD/grafana:/app/grafana:ro" \
  -v "$PWD/ha:/app/ha:ro" \
  --entrypoint python collector -m unittest -v 2>&1 | tee tests-container.log
```

```
Ran 646 tests in 45s

OK (skipped=2)
```

The skip count does **not** change from Phase 5: the two skips are the ones that skip
by design when the library is present (`test_fit`, `test_metrics`). The new live
module (`tests.test_briefing_live`, 10 tests) runs in the container because
`GARMIN_TEST_PG=1` is set and `GRAFANA_RO_PASSWORD` comes from `.env`. Check that it
did:

```bash
grep -E '^OK' tests-container.log
grep "skipped '" tests-container.log | grep -v "is installed here'" \
  && echo "UNEXPECTED SKIP" || echo "only the allowed skips"
docker compose run --rm -e GARMIN_TEST_PG=1 \
  -v "$PWD/tests:/app/tests:ro" --entrypoint python collector \
  -m unittest -v tests.test_briefing_live 2>&1 | tail -4
```

```
OK (skipped=2)
only the allowed skips

Ran 10 tests in 2.1s

OK
```

`skipped=10` instead would mean `GARMIN_TEST_PG` or `GRAFANA_RO_PASSWORD` did not
reach the container.

---

## Batch 1 — the template, without a model

```bash
docker compose run --rm collector briefing --dry-run --no-llm
```

```
briefing 2026-11-26: light=yellow source=template llm=no
facts: sleep_hours=7.5 h, sleep_pct=106% of usual, deep_rem=deep+REM 91%, bedtime=None, hrv_ms=27 ms, hrv_range=31–40, hrv_band=yellow, load_state=rated, acwr=1.42
title: Caution · HRV low
body:
  Sleep 7.5 h (106% of usual), deep+REM 91%.
  HRV 27 ms, below your 31–40 range.
  Load 1.42 — above your 1.3 line.
  Yesterday: 5.5 km easy, 6:42/km, avg HR 148.
llm: disabled (BRIEFING_LLM_MODEL is empty)
would send: source=template, ha=notify/mobile_app_alex_s_iphone_16, url=http://192.168.0.244:3000/d/garmin-morning (dry run, nothing sent)
```

Your numbers will differ. What to check: the title starts with `Ready`, `Caution`,
`Rest` or `Unknown`; the body is four lines; every figure matches the dashboard for
the same morning. A missing night says `No sleep recorded yet.`, a guarded load says
`Load not rated: too little recent training.`

If the facts look right but a line reads oddly, that line's rule is in
`docs/PHASE6_PLAN.md` §3.3.

---

## Batch 2 — the model, still sending nothing

```bash
time docker compose run --rm collector briefing --dry-run
```

```
briefing 2026-11-26: light=yellow source=llm llm=yes
...
llm: 18402 ms, 187 chars, verdict=ok
would send: source=llm, ha=notify/mobile_app_alex_s_iphone_16, url=... (dry run, nothing sent)
```

* A **cold** model load is the slow case: 10–40 s on the P40 is normal. If it exceeds
  90 s, the number to change is `BRIEFING_LLM_TIMEOUT_S`.
* `verdict=ok` means the reply kept every number and the verdict word. Anything else
  prints the reason, e.g. `rejected (number extra:8)`, and the text that would be sent
  is the template's — which is the correct outcome, not a failure.
* `llm: not called` with `source=template` means the call failed (timeout, HTTP,
  cloud refusal) and the fallback reason is in the log:
  `docker compose logs --tail=20 scheduler | grep briefing`.

## Batch 3 — one real push

```bash
docker compose run --rm collector briefing --force
docker compose exec -T db psql -U garmin -c \
  "select date, status, source, attempts, llm_ms, error from briefing_log order by date desc limit 3;"
```

```
briefing 2026-11-26: light=yellow source=template llm=no
...
briefing: sent for 2026-11-26 source=template chars=188 attempts=1

    date    | status |  source  | attempts | llm_ms | error
------------+--------+----------+----------+--------+-------
 2026-11-26 | sent   | template |        1 |        |
```

The phone gets a notification titled `Garmin: Caution · HRV low`, four lines, and
tapping it opens `garmin-morning`. **Two things are UNCONFIRMED here** (the plan's §13):
whether iOS honours `data.url` for the tap, and whether `data.group` or
`data.push["thread-id"]` is what groups it — both are sent, and each platform ignores
the other's key. If the tap does nothing, the first thing to change is `data.url` to a
relative path (`/d/garmin-morning`).

A second `--force` run adds `attempts=2` and sends again — the claim statement lets a
`--force` caller take a row that is already `sent`, which is the only way the flag can
mean anything. A run **without** `--force` prints `already_sent` and sends nothing, and
a row left in `sending` by a killed process goes stale after ten minutes so the day is
not blocked forever.

---

## Batch 4 — a whole morning, from the scheduler

Leave the scheduler running through one window and read what it did:

```bash
docker compose logs --since 5h scheduler | grep -E "briefing|morning" | head -40
```

Expected shape:

```
serve: morning check due (06:00)
briefing: no sleep yet for 2026-11-26, waiting
serve: morning check due (06:15)
sleep refresh: sleep_summaries/2026-11.json (2026-11-01..2026-11-26)
briefing: sent for 2026-11-26 source=llm chars=187 attempts=1
serve: morning check due (06:30)
... (already_sent, silently, at DEBUG)
```

* exactly **one** send;
* `sleep refresh` once per tick (one Garmin request each — that is the whole cost of
  the waiting);
* `skipped HH:MM (another collector job holds the lock)` if a `backfill` was running,
  which is correct: the next tick tries again;
* the `:17` cycles still run, unchanged.

If the watch has not synced by 10:00, the 10:00 tick sends anyway and the first line
reads `No sleep recorded yet.`

---

## Batch 5 — the metrics, and a restart that changes nothing

```bash
curl -s 192.168.0.227:9466/metrics | grep -E '^garmin_(last_briefing|briefings|briefing_)'
```

```
garmin_last_briefing_timestamp_seconds 1.7957055e+09
garmin_briefing_window_start_timestamp_seconds 1.7957e+09
garmin_briefing_deadline_timestamp_seconds 1.79572e+09
garmin_briefing_llm_duration_seconds 18.402
garmin_briefings_sent_total{source="template"} 1.0
garmin_briefings_sent_total{source="llm"} 2.0
garmin_briefing_llm_fallbacks_total{reason="number"} 1.0
garmin_briefing_checks_total{result="waiting"} 8.0
garmin_briefing_checks_total{result="sent"} 1.0
garmin_briefing_checks_total{result="already_sent"} 11.0
```

Then restart the scheduler and read it again:

```bash
docker compose restart scheduler
sleep 20
curl -s 192.168.0.227:9466/metrics | grep -E '^garmin_(last_briefing|briefings)'
```

The values are **the same**, because they are restored from `briefing_log` at startup.
`garmin_last_briefing_timestamp_seconds` reading `0` after a restart is the bug this
restore exists to prevent: the alert rule compares it against today's window start, so
a 0 would fire `GarminBriefingMissed` every time the container restarted.

---

## Batch 6 — the new rule on `.244`

From your **desktop** (`.227` cannot reach `.244`):

```bash
cd ~/projects/garmin
scp -P 3142 monitoring/garmin-rules.yml monitoring/garmin-rules.test.yml \
  alex@192.168.0.244:/opt/docker/monitoring/prometheus/
ssh -p 3142 alex@192.168.0.244
cd /opt/docker/monitoring
docker exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker exec prometheus promtool check rules /etc/prometheus/garmin-rules.yml
curl -X POST http://localhost:9091/-/reload
```

```
SUCCESS: /etc/prometheus/prometheus.yml is valid prometheus config file syntax
SUCCESS: 6 rules found
```

Then the rule's own tests, in the official image (no network needed if the image is
already pulled):

```bash
docker run --rm -v "$PWD/prometheus:/m:ro" --entrypoint promtool \
  prom/prometheus:v3.5.0 test rules /m/garmin-rules.test.yml
```

```
SUCCESS
```

That run covers the case the first draft of this rule got wrong: **a normal 07:00
briefing must leave it quiet**, in both seasons, and only a briefing older than
today's 06:00 fires it.

In the Prometheus UI (`http://192.168.0.244:9091`), `GarminBriefingMissed` is listed
under Alerts and is **inactive** after a morning that worked.

---

## Batch 7 — rollback

```bash
cd /opt/docker/garmin
docker compose stop scheduler           # stops the 15-minute checks too

# the rule and its tests, back to the Phase 5 versions
scp -P 3142 <previous> monitoring/garmin-rules.yml ...   # or `git checkout` + re-scp
curl -X POST http://localhost:9091/-/reload             # on .244

# the code
git checkout -- collector/ docker-compose.yml .env.example
docker compose build && docker compose up -d scheduler

# the data (optional: the table is inert without the scheduler)
docker compose exec -T db psql -U garmin -c 'drop table if exists briefing_log;'
```

Leaving `briefing_log` in place is harmless: nothing but the briefing writes it, and
`migrate` will not re-run `008`. Leaving the `.env` keys in place is harmless too —
with `HA_TOKEN` empty the scheduler logs one warning and skips the morning track.

---

## What is still unproven after all of this

* Every step above is **unverified by the agent**.
* Batch 0's `OK (skipped=2)` is an expectation, not an observation: the live briefing
  tests have never run against a real database from here.
* The model's *quality* — whether a real reword reads better than the template — is
  something only you can judge (batch 2). The guard only promises it will not lie.
* The phone: the tap target, the thread grouping, and how the text looks on a lock
  screen (batch 3).
* One real morning: the tick at which the watch's sleep arrives, and therefore whether
  the 10:00 fallback ever fires (batch 4).
* `promtool test rules` was not run here; the epochs it compares are pinned in
  `tests/test_briefing_schedule.py`, which does run.
