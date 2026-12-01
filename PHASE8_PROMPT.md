Read `PLAN.md`, `docs/API_NOTES.md`, `docs/PHASE4_PLAN.md`, `docs/PHASE7_PLAN.md`, `migrations/` (001–011), `collector/` and `tests/` on `main`. We are doing **Phase 8 only: weather context for runs**. Heat and humidity raise heart rate at the same pace, so summer runs look like lost fitness. We fetch historical weather per run, store it, and add heat-adjusted versions of the efficiency and fitness trends, so a real fitness change can be told apart from a hot month.

**Write your plan to `docs/PHASE8_PLAN.md` instead of printing it**, then stop and wait for my approval. Include every formula with inputs and units, the exact SQL of new tables/views, the exact HTTP requests, a worked example on numbers, every new config key/metric/panel, and anything you could not confirm, marked UNCONFIRMED.

## Ground rules (unchanged, plus lessons from Phases 5–7)

- Branch `phase-8-weather`. Don't commit; I review and push. **You** have no network and no SSH; give me commands. No new Python dependencies (`urllib.request`, like the Phase 6 HTTP code).
- **Every new function runs, un-mocked, in at least one test**; HTTP is tested against a local stub server (`http.server` on 127.0.0.1), not by mocking `urllib`.
- **Live fixtures cover today and full windows.** Phase 7's first real-database run found a migration that referenced a column that does not exist (`runs.local_date`): run every SQL statement in your head against the real column lists in 001–011, and list in the plan each column you use with the migration that creates it.
- **Every condition in a filter or flag has a test that fails when that condition is removed** (the strain view, migration 011, taught this: a "one signal at a time" fixture passed with a whole condition deleted).
- Grafana: no function call inside a macro argument; `(expr) between $__timeFrom() and $__timeTo()`; dates in tables as `to_char` text; two series in one panel = long format `(time, metric, value)`. Today = `(now() at time zone analysis_tz())::date`.
- Thresholds/constants in `analysis_config` with descriptions.

## 1. Where each run was

- `run_samples` stores no GPS. Check what the raw files already on disk carry: the activity list rows (`raw/activities/<YYYY-MM>.json`, e.g. `startLatitude`/`startLongitude`) and the detail JSON. Use the run's start position when present; else a configured home location (`weather_home_lat`, `weather_home_lon` in `analysis_config`, set by me in the verify doc — do not guess it).
- **Privacy**: positions are rounded to **0.1°** (about 10 km) before they leave the house or touch the database. Store only the rounded value. Test it.
- Indoor/treadmill runs get no weather (indoor conditions are unknown) — say so in the data, don't fake it.

## 2. Fetching weather

- **Open-Meteo historical API** (`https://archive-api.open-meteo.com/v1/archive`), free, no key: hourly `temperature_2m`, `dew_point_2m`, `relative_humidity_2m`, `wind_speed_10m` for the run's date at the rounded position, `timezone=America/Los_Angeles`. Confirm the parameters against Open-Meteo's documentation and mark anything you cannot confirm. Note its data lag (recent days may only exist in the forecast API) and handle it: a run whose weather is not available yet is retried on later cycles, never stored as NULL-forever.
- One request per (rounded position, date), cached on disk under `raw/weather/<lat>_<lon>/<date>.json` like every other raw file (so `normalize --all` can rebuild without the network), then normalized into `weather_hourly(lat, lon, ts, temperature_c, dew_point_c, humidity_pct, wind_kmh, source_file, loaded_at)`.
- Runs in the hourly `run` cycle for new runs (budget: at most N requests per cycle, config) and a `collector weather-backfill` for history (~300 outdoor runs; space requests like the Garmin client does). Failures are contained per run, counted in a metric, never fatal.
- `per_run_weather` view: run start/end mapped to hourly rows, time-weighted mean temperature and dew point over the run.

## 3. Heat adjustment (the analysis)

- Fit the heat effect **on my own data**, in SQL or in the oracle-checked Python: easy-run efficiency (and the per-run VO₂ estimate) against dew point (or temperature — show which explains more on my data, and pick one with a reason). A simple robust linear fit (e.g. Theil–Sen, or least squares with the coefficient shown with its confidence) is enough; no new dependencies.
- Adjusted values = observed value corrected to a reference condition (config `weather_reference_dew_point_c`, e.g. 10 °C) using that slope. New columns or views: `aerobic_efficiency_adj`, `fitness_estimate_adj`, and trend views over them.
- **Honesty gates**: if the fitted slope is not meaningfully different from zero on my data (state the test), the adjustment is switched off (adjusted = observed) and the verify doc says so plainly. The slope and its uncertainty are stored in a small table refreshed after normalize, never typed into code.
- An independent oracle recomputes the fit and the adjusted values in tests, and a deliberately broken formula fails it.

## 4. Where it shows up

- Runs dashboard: efficiency and fitness panels get the adjusted series next to the observed (long format); the recent-runs table gets temperature and dew point columns.
- Morning briefing run line: when yesterday's run was hot (config dew point/temperature threshold), append "warm: 24 °C" so high HR/drift has context. Respect the line length; the guard must still pass (the number must be in the template).
- Weekly summary fitness line uses the adjusted trend when the adjustment is on, and says "(heat-adjusted)".

## 5. Tests and verify doc

- Rounding/privacy, coordinate source precedence, the archive request URL (stub server records it), lag/retry, the hourly→run averaging (hand-computed), the fit (hand-computed small dataset), the gate on/off, the adjusted views vs the oracle, every new panel's SQL run as `grafana_ro` with macros expanded Grafana's way, the briefing/weekly wording.
- `docs/PHASE8_VERIFY.md`, numbered batches for `.227` / `.244`: build, migrate (`applied=1 skipped=11` or as many as you add — say), set my home coordinates (I supply them, rounded), a single-run weather fetch, the backfill (with timing and request count), the fitted slope with its uncertainty **and what it means in words** ("+1 °C dew point = −0.5 % efficiency"), the adjusted vs observed trend for summer 2025, dashboards copied to `.244`, and rollback.

Don't report the phase as done until the live tests pass against real Postgres, and say clearly what you could not verify (the real API responses, the real fit).
