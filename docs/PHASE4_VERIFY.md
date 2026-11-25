# Phase 4 verification (`.227`)

Phase 4 = **derived numbers as SQL** (8 views + 1 materialized view + a config
table) and the **readiness light**. No Grafana dashboards (Phase 5), no alert
delivery, no briefing (Phase 6). `vo2_estimate` was dropped.

**None of the `.227` steps below were run by the agent** — there is no network, no
SSH and no Postgres on the dev machine. The offline suite *was* run locally (§9);
the SQL and the live tests were reviewed and executed by you against Postgres 16
before this phase was implemented (that is where the `percentile_cont` cast bug
came from).

## 0. Deploy

```bash
cd /opt/docker/garmin
git pull
docker compose build
```

Nothing in `.env` changes. No new Python dependencies.

## 1. Migrate

```bash
docker compose run --rm collector migrate 2>&1 | tee migrate4.log
```

```
migrate: applied=2 skipped=3
```

`004_analysis_config` and `005_analysis_views` apply; 001–003 are already recorded.

```bash
docker compose exec -T db psql -U garmin -c '\dv public.*'
```

Nine relations: the eight views plus `run_hr_drift` (a materialized view).

```bash
docker compose exec -T db psql -U garmin -c 'select key, value from analysis_config order by key;'
docker compose exec -T db psql -U garmin -c 'select * from analysis_config_text;'
```

16 thresholds and `time_zone = America/Los_Angeles`.

**Every column explains itself** — this is the Phase 4 promise, so check one:

```bash
docker compose exec -T db psql -U garmin -c "select col_description('readiness_daily'::regclass, 9);"
```

```
 Plain-word reasons for every input that is not green, in the fixed order sleep,
 HRV, load. Examples: 'sleep 78% of usual', 'HRV below normal range', ...
```

## 2. The views have data

```bash
docker compose exec -T db psql -U garmin -c "
select (select count(*) from sleep_vs_baseline)    as sleep,
       (select count(*) from sleep_consistency)    as consistency,
       (select count(*) from hrv_vs_baseline)      as hrv,
       (select count(*) from daily_load)           as load_days,
       (select count(*) from training_load)        as training_days,
       (select count(*) from weekly_volume)        as weeks,
       (select count(*) from aerobic_efficiency)   as easy_runs,
       (select count(*) from run_hr_drift)         as drift_runs,
       (select count(*) from readiness_daily)      as readiness;"
```

Expected against Phase 0/3 numbers: `sleep` ≈ 700 (`sleep_daily` row count), `hrv`
≈ the same, `load_days` from the first activity to today (zero-filled), `weeks` ≈
a tenth of the run span, `easy_runs` a few dozen, `drift_runs` ≤ outdoor runs ≥ 20
min, `readiness` = `sleep` (one row per recorded night).

`run_hr_drift` is materialized: if it is 0 while `easy_runs` is not, the refresh
did not run (see §6).

## 3. Cross-check against Garmin itself

### 3.1 HRV — ours vs Garmin's own weekly average, last 14 nights

```sql
select date,
       round(last_night_avg_ms)                              as last_night,
       round(week_mean_ms)                                   as ours_7d,
       garmin_weekly_avg_ms                                  as garmin_7d,
       round((week_mean_ms - garmin_weekly_avg_ms)::numeric, 1) as diff,
       band,
       garmin_baseline_low_ms || '..' || garmin_baseline_high_ms as garmin_range
from hrv_vs_baseline
where date > current_date - 14
order by date;
```

```bash
docker compose exec -T db psql -U garmin -c "<the query above>"
```

**Expected:** `diff` within a few milliseconds — Garmin and we average the same
nights over the same 7-night window, and `week_mean_ms` is built to mirror
`weeklyAvg`. A **systematic** gap (say a constant −4 ms) means one of us includes a
night the other does not; a **sporadic** one is a night with no `hrv_daily` row
(Garmin still counts it in its average). Note which it is.

`garmin_range` is Garmin's own "balanced" band (`baseline_balanced_low/upper`).
Our `band` is computed from `mean − k·SD`, so it will not agree on every day — that
is the point of showing both.

### 3.2 Weekly kilometres — ours vs the Garmin Connect app, last 4 weeks

```sql
select week_start, iso_week, runs,
       round(distance_km::numeric, 1)  as km,
       round(outdoor_km::numeric, 1)   as outdoor_km,
       round(treadmill_km::numeric, 1) as treadmill_km,
       round((moving_time_s / 3600.0)::numeric, 2) as moving_h
from weekly_volume
order by week_start desc
limit 4;
```

Compare with the app's weekly totals (More → Activities, or the week summary).
**Expected:** identical to 0.1 km. Two things can legitimately differ:

* the app counts a week from Monday too, but in *your* local zone — we bucket by
  the activity's own `startTimeLocal`, so a run recorded abroad lands in the week
  the app shows;
* a run without a distance (treadmill with no calibration) counts as 0 km for both.

If a week disagrees by roughly one run's distance, check
`select activity_id, start_time_local from runs where start_time_local::date between …`
for a run that crosses a week boundary.

### 3.3 Readiness — the last 7 days, with reasons

```sql
select date, light, sleep_light, hrv_light, load_light, reasons
from readiness_daily
order by date desc
limit 7;
```

Read it by eye: does the light match how you felt, and does the reason name the
right thing? `unknown` on a young install is expected (§4 explains when).

## 4. What "no baseline yet" looks like

```sql
select date, nights_in_baseline, baseline_total_s, total_ratio, bed_offset_delta_min
from sleep_vs_baseline order by date limit 20;
select date, nights_in_baseline, base_mean_ms, base_sd_ms, band
from hrv_vs_baseline order by date limit 70;
```

Expected: the first 13 nights have `baseline_*` NULL and `nights_in_baseline`
climbing 0…13 (`min_baseline_nights` = 14); `band` appears at night 15, not before.
Nothing is guessed — that was the design rule.

```sql
select date, days_in_window, acwr from training_load order by date limit 30;
```

`acwr` is NULL for the first 27 days (fewer than 28 days of history) and appears on
day 28.

## 5. Timing

```bash
docker compose exec -T db psql -U garmin -c 'explain analyze select * from readiness_daily;'
docker compose exec -T db psql -U garmin -c 'explain analyze select * from sleep_vs_baseline;'
docker compose exec -T db psql -U garmin -c 'explain analyze select * from aerobic_efficiency;'
```

**Expected:** `Execution Time:` in the tens of milliseconds on a two-year history
(a thousand sleep rows, a thousand activity days, a couple of hundred runs). The
requirement was "well under a second". The three queries above are the expensive
ones — each carries a per-row lateral window — so if any of them is slow, that is
where to look, not at Grafana.

## 6. The materialized view and its refresh

```bash
docker compose run --rm collector refresh-views --force
```

```
refresh-views: run_hr_drift 214 ms
```

**Record that number** — it is the cost of every cycle that touches run data.

The refresh happens on its own; check that it did:

```bash
docker compose run --rm collector normalize --all 2>&1 | tail -3
docker compose logs scheduler | grep refresh-views | tail -3
```

```
… INFO    refresh-views: run_hr_drift refreshed in 214 ms
```

(when nothing run-related changed, neither line appears — that is the skip working)

And that the view agrees with the runs it describes:

```sql
select (select count(*) from run_hr_drift) as drift_rows,
       (select count(*) from runs r
         where r.indoor = false
           and coalesce(r.moving_duration_s, 0) >= 1200
           and exists (select 1 from run_samples s where s.activity_id = r.activity_id))
       as eligible;
```

`drift_rows` ≤ `eligible` (runs with fewer than two usable samples in either half
are dropped), and normally close to it.

## 7. Grafana's role can read everything (Phase 5's prerequisite)

```bash
PGPASSWORD="$(grep GRAFANA_RO_PASSWORD .env | cut -d= -f2)" \
psql -h 192.168.0.227 -p 5433 -U grafana_ro garmin -c '
select (select count(*) from readiness_daily) as readiness,
       (select count(*) from run_hr_drift)    as drift,
       (select count(*) from analysis_config) as config;'
```

Numbers, not `permission denied`. From `.244`, the same over the LAN:

```bash
psql "postgresql://grafana_ro:$(...)@192.168.0.227:5433/garmin" -c 'select * from readiness_daily limit 1;'
```

## 8. A threshold is one UPDATE away

```sql
update analysis_config set value = 1.4 where key = 'readiness_acwr_yellow';
select date, load_light, light, reasons from readiness_daily order by date desc limit 3;
update analysis_config set value = 1.3 where key = 'readiness_acwr_yellow';
```

The lights change without a restart, and `reasons` names whichever input moved.

## 9. Tests

Offline (no database, standard library only):

```bash
python3 -m unittest
```

```
Ran 377 tests in 0.07s

OK (skipped=90)
```

The 90 skips are the live modules: `test_views_live` (39), `test_views_oracle`
(11), `test_db_live` (15), `test_metrics` (18), `test_fit` (7) — everything that
needs `psycopg`, `prometheus_client` or `fitdecode`.

**Inside the container they must run**, against a scratch database that the tests
create, migrate and drop themselves:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/monitoring:/app/monitoring:ro" -v "$PWD/docs:/app/docs:ro" \
  --entrypoint python collector -m unittest -v 2>&1 | tee tests-container.log
```

```
Ran 377 tests in 28.4s

OK (skipped=2)
```

Two things to check explicitly:

```bash
grep -E '^OK' tests-container.log                     # OK (skipped=2)
grep "skipped '" tests-container.log | grep -v "is installed here'" \
  && echo "UNEXPECTED SKIP" || echo "only the allowed skips"
```

Exactly two skips are allowed, both "the library is missing" tests that skip *by
design* when the library **is** installed: `fitdecode` and `prometheus_client`
("… is installed here"). Anything else skipping means a dependency is missing from
the image — or, for the two `grafana_ro` login tests, that `GRAFANA_RO_PASSWORD`
did not reach the container (add `-e GRAFANA_RO_PASSWORD` to the command).
`monitoring/` and `docs/` are mounted because `tests/test_alerts.py` reads them.

The two view modules:

```bash
# hand-computed fixtures, one view at a time
docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD/tests:/app/tests:ro" \
  --entrypoint python collector -m unittest -v tests.test_views_live 2>&1 | tail -5

# ~940 days of generated data, every view recomputed in Python and diffed row by row
docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD/tests:/app/tests:ro" \
  --entrypoint python collector -m unittest -v tests.test_views_oracle 2>&1 | tail -5
```

The oracle prints nothing on success. On failure it names the view, the row key, the
column and both values — that is the test to look at if a formula is wrong, and
`test_views_live` is the one to look at for *why*.

If the oracle takes much longer than ~30 s, the fix is `LAST_DAY` in
`tests/test_views_oracle.py` (fewer days, same seed), not removing the edge cases.

## 10. What is still unproven after this

- Every `.227` step above was **not run by the agent**.
- The dashboard side: these views exist to be read from Grafana, and nothing in this
  phase proves a panel renders (that is Phase 5).
- `activityTrainingLoad` coverage over the full history. The 20-activity sample is
  100%, and `daily_load.load_missing_count` exposes the gaps per day, but nobody has
  counted the real share yet:
  `select count(*), count(activity_training_load) from activities;`
- Garmin's exact definition of `weeklyAvg` (7 nights including the current one?) is
  inferred, not documented; §3.1 is the check.
- `run_hr_drift`'s zero-speed rule and sample-span split are judgement calls
  (`docs/PHASE4_PLAN.md` D8). If a run's drift number looks wrong, that rule is the
  first thing to question.
