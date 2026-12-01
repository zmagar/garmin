# Phase 8 — verification

Branch `phase-8-weather`. Run from `/opt/docker/garmin` on **`.227`** unless a batch says
`.244`. Everything here is unverified by the assistant (no network, no SSH, no
Postgres, no Grafana, no phone).

> **Read this first.** Everything in the phase is written: the migration, the two
> modules, the two live test modules, the oracle, the dashboard panels and these
> batches. What is *not* true is that any of it has run against Postgres, the real
> API or Grafana -- the live tests are written but have never executed, because this
> machine has no database. Batch 2 is where they get their first real run.

## 1. Build and migrate

```bash
docker compose build
docker compose run --rm collector migrate          # expect applied=1 skipped=11
```

```bash
docker compose exec -T db psql -U garmin -c "\d weather_hourly"
docker compose exec -T db psql -U garmin -c "
  select key, value from analysis_config where key like 'weather%' or key like 'briefing_warm%'
   order by key;"                                   # 13 rows
docker compose exec -T db psql -U garmin -c "
  select has_table_privilege('grafana_ro','per_run_weather','select');"   # t
```

## 2. The coordinate source (the UNCONFIRMED item)

Positions are written by `normalize`, so populate them first:

```bash
docker compose run --rm collector normalize --all
docker compose exec -T db psql -U garmin -c "
  select count(*) filter (where start_lat is not null) as with_position,
         count(*) as runs from runs;"
docker compose exec -T db psql -U garmin -c "
  select count(*) from runs where start_lat <> round(start_lat, 1);"     -- 0
```

If `with_position` is 0, neither the FIT nor the detail carries a position and
`weather_home_lat`/`_lon` are the only source. To see what a FIT actually holds:

```bash
docker compose run --rm -T --entrypoint python collector - <<'PY'
from pathlib import Path
from collector import parse
for p in sorted(Path("raw/fit").glob("*.fit"))[-3:]:
    print(p.name, parse.fit_position(p.read_bytes()))
PY
```

## 3. Set your home coordinates (you supply them, rounded)

```bash
docker compose exec -T db psql -U garmin -c "
  update analysis_config set value = 37.8 where key = 'weather_home_lat';
  update analysis_config set value = -122.4 where key = 'weather_home_lon';"
```

`0` means **not set** (0,0 is a real place and is deliberately not used). Round to one
decimal yourself — the column is `numeric` and the view rounds again, so a longer
value here changes nothing, but it is your location and the point is that it is coarse.

## 4. One fetch

```bash
docker compose run --rm collector weather-backfill --limit 1 --dry-run   # prints the plan
docker compose run --rm collector weather-backfill --limit 1
docker compose exec -T db psql -U garmin -c "
  select lat, lon, month, attempts, outcome, detail from weather_request_log;"
docker compose exec -T db psql -U garmin -c "
  select lat, lon, ts, temperature_c, dew_point_c from weather_hourly order by ts limit 3;"
ls raw/weather/*/ | head
```

**4a.** A run from yesterday: the archive should say `pending` and the forecast tier
should serve it. Check `select outcome, detail from weather_request_log;` and
`select distinct source_file from weather_hourly;` after a second pass — the archive
value must eventually replace the forecast one for the same hour.

**4b.** Run again immediately: the backoff must stop a second request for the same
month (`attempts` stays 1 in `weather_request_log`).

## 5. The backfill

```bash
time docker compose run --rm collector weather-backfill
```

Expect ~one request per (position, month) — around 40 for three years — at 2 s spacing,
so about two minutes, not the ten the plan estimated for ~300 per-day requests. The
summary line prints `planned/fetched/cached/pending/failed/rejected`.

## 6. The fit, in numbers and in words

```bash
docker compose run --rm collector heat-fit --dry-run
```

It prints, per metric: `n`, the **detrended** slope and its CI, the spread, both `R²`
values, the **raw** slope, and the gate. Then the real one:

```bash
docker compose run --rm collector heat-fit
docker compose exec -T db psql -U garmin -c "
  select metric, n_runs, round(slope, 5) as slope, round(ci_low, 5), round(ci_high, 5),
         round(slope_pct_per_unit, 2) as pct_per_c, round(raw_slope, 5) as raw_slope,
         gate_on, gate_reason from heat_fit;"
```

Read it like this:

* **`slope_pct_per_unit`** is the sentence: `-0.42` means *"+1 °C dew point costs
  0.42 % of efficiency"*.
* **`gate_on = false`** means the adjusted views equal the observed ones. The verify
  answer is then `gate_reason`: `too few runs`, `not enough spread`,
  `slope not significant`, or `slope not negative`.
* **`raw_slope` next to `slope`** is the point of Phase 8: if the raw slope is near
  zero or positive while the detrended one is negative, the season/fitness confound
  was hiding a real heat effect — which is exactly what the detrending exists for.

## 7. The adjusted series

```bash
docker compose exec -T db psql -U garmin -c "
  select date, trend_vo2max_est_adj, heat_adjusted
    from fitness_trend_adj order by date desc limit 5;"
docker compose exec -T db psql -U garmin -c "
  select local_date, round(m_per_min_per_bpm, 4) as observed,
         round(m_per_min_per_bpm_adj, 4) as adjusted, round(dew_point_c, 1) as dew
    from aerobic_efficiency_adj where dew_point_c is not null
   order by local_date desc limit 10;"
```

Summer 2025: `observed` should sit below `adjusted` on hot days and the two should
converge on cool ones. `EXPLAIN ANALYZE` both views over the full history; each should
be well under a second.

## 8. The dashboard (`.244`, from your desktop)

Copy the file and open the Runs dashboard:

```bash
scp ~/projects/garmin/grafana/dashboards/garmin-runs.json \
    <you>@192.168.0.244:/opt/docker/monitoring/grafana/dashboards/
```

Wait for the provider's 30 s `updateIntervalSeconds` (or restart Grafana), then check:

* **Easy-run efficiency** now plots two series, `observed` and `heat-adjusted`, in long
  format. If `heat_fit.gate_on` is false the `heat-adjusted` series is absent — that is
  correct, not a bug, and the panel description says so.
* **Fitness estimate (VO₂, est.)** plots the per-run estimate, its heat-adjusted twin
  and the 28-day median.
* **Recent runs** has two new columns, `°C` and `dew °C`, rounded to whole degrees and
  rendered as text so a run without weather shows an empty cell. Compare one row with
  `select * from per_run_weather where activity_id = <id>;`.

## 9. The live tests, in the container

```bash
# The image ships without tests/ (Dockerfile copies collector, garmin, migrations):
# mount it read-only for this run.
docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD/tests:/app/tests:ro" \
  --entrypoint python collector \
  -m unittest tests.test_weather_live tests.test_heat_oracle -v 2>&1 | tail -40
```

Expect **all of them to run** (no skips): 13 in `test_heat_oracle`, 20 in
`test_weather_live`, plus the migration-order test in `test_db_live` which now expects
`012_weather` as the twelfth applied version. What each one is for:

* `test_weather_live` — the hand-computed three-hour weighting (a run 08:20→10:10
  across 10/20/30 °C hours is `1900/110 ≈ 17.27 °C`), the half-open hour boundary, the
  coverage gate at exactly 0.5 and at 0.33, indoor/no-position/no-data notes, home as
  the fallback, the archive beating a recent row and the recent row being used when the
  archive has none, and `runs` really having no `local_date`.
* `test_heat_oracle` — an independent Python Theil–Sen/Sen-CI/detrend compared with
  `heat_fit` to six decimals, the raw slope shown to be season-dominated, the broken
  no-detrend formula disagreeing, one fixture per gate condition, and `refit` being
  idempotent.

If a live test fails, the fixture is the first thing to suspect: these build their own
runs, hours and wellness rows in a scratch database and truncate before every test.

## 10. Rollback

```bash
docker compose exec -T db psql -U garmin -c "
  drop view if exists fitness_trend_adj, fitness_estimate_adj, aerobic_efficiency_adj,
                  per_run_weather;
  drop table if exists heat_fit, weather_request_log, weather_hourly;
  alter table runs drop column if exists start_lat, drop column if exists start_lon;
  delete from analysis_config where key like 'weather_%' or key like 'briefing_warm_%';
  delete from schema_migrations where version = '012_weather';"
rm -rf raw/weather raw/weather_recent
```
