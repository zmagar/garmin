# Garmin Runs & Sleep — Build Plan for Coding Agents

**Owner:** Alex · **Host:** `.227` (Debian VM, Docker) · **Status:** v12, 2026-12-08 — Phases 0–10 built and verified live; CI runs the full suite against Postgres 16 on every push

## Goal

Pull my own Garmin data with the official **Garmin Connect Personal API**, keep a permanent local copy, and answer two questions every day:

1. **Sleep:** How did I sleep, and how does it compare with my normal?
2. **Runs:** How did the run go, and is my fitness trending up or down?

Everything runs on my own hardware. There's no cloud dependency besides Garmin itself.

## Non-goals (for now)

- No phone app and no custom web UI. Grafana is the UI.
- No writing back to Garmin (the Personal API is pull-only).
- No unofficial login libraries (`garminconnect`, `garth`, password + MFA flows).
- No training plan or coaching engine. That's a later phase, maybe.

## Architecture

```
Garmin Personal API ──(hourly pull)──> collector (Python container)
                                          │
                                          ├─> raw/   (JSON + .FIT files, on disk)
                                          └─> Postgres (normalized tables + views)
                                                   │
                                      Grafana on .244 (existing) → Postgres on .227 over LAN
                                      Prometheus on .244 scrapes .227:9466/metrics
                                      Alertmanager on .244 → Home Assistant push (alerts)
                                      collector → Ollama on .227 → HA push (briefing, weekly)
                                      Open-Meteo ← rounded position (0.1°), per month
```

- **Stack location:** `/opt/docker/garmin/` on `.227`.
- **Backups (prerequisite, added 2026-11-09):** `.227` had no scheduled backups. A `.227` copy of `backup_docker_to_nas.sh` plus a systemd timer (03:30 nightly, 7-day retention) runs first, before Phase 1. Postgres is captured by `/opt/docker/garmin/backup-pre.sh` (`pg_dump -Fc`), not by copying live data files. `raw/` is the real source of truth: the DB can be rebuilt from it with `normalize`.
- **Why `.227`:** same host as Ollama for the briefing, and keeps load and change risk off `.244` (VRRP master, 39+ containers). The collector doesn't need the GPU, so GPU passthrough problems don't affect it.
- **Language:** Python 3.12. Libraries: `garmin-connect-personal-api-python` (Garmin's official client, Apache-2.0: token caching + endpoint wrappers), `psycopg[binary]`, `fitdecode`, `prometheus-client`, `pydantic`. **No other dependencies without asking.**
- **DB:** Postgres 16 in its own container, data in a named volume under the stack. Its own instance (never shared with another stack). Published on the LAN interface only, as **`192.168.0.227:5433`** — host port 5432 belonged to the n8n stack (removed 2026-11-27; the port was kept so nothing downstream changes), so only the host port differs; inside the container it is still 5432. Grafana connects with a read-only `grafana_ro` role.
- **Secrets:** `.env` (git-ignored) holds `GARMIN_PERSONAL_API_KEY`, `PG_PASSWORD`. Never log the key or tokens.

## Ground rules for the agent

1. **Plan mode first.** Propose changes for the current phase, wait for approval, then edit.
2. **Never commit to `main`.** One branch per phase (`phase-1-client`, …); I merge with `--no-ff` after reviewing the diff.
3. **"Done" means a verification command I can run myself** and its expected output. Don't report a phase as complete until those commands pass live.
4. **Real API over fixtures.** Response shapes come from what Phase 0 captured, not guesses. If an endpoint or field isn't in the captured samples, stop and ask.
5. **No invented metrics.** Each derived number gets a docstring with the formula and its inputs.
6. **Idempotent everything.** Re-running a sync or a backfill must not create duplicates (upsert on natural keys).
7. **RunnerSidekick (`github.com/bennybar/RunnerSidekick`) is reference only.** Its ideas are fine to use, but don't copy its code. It's AGPL-3.0 and this repo isn't.

---

## Phase 0 — Discovery (me, by hand, ~1 hour)

The goal is to find out what the Personal API actually returns before any code gets written.

Known from Garmin's docs and official client:
- Base URL `https://personal.connectapi.garmin.com`. The key is exchanged for a bearer token that lasts 24 h, with no refresh tokens (request a new one). Garmin emails about a week before the key expires.
- Endpoints exist for sleep (`/sleep-service/...`), HRV (`/hrv-service/...`), Body Battery, daily summaries, heart rate, stress, activity search/detail, and FIT download (ZIP).

- [x] Generate a Personal API key (done 2026-11-09). Expires **2027-11-09**; `GARMIN_API_KEY_EXPIRES` in `.env` carries it so Prometheus warns 14 days ahead.
- [x] Run `phase0.sh` on `.227` (2026-11-09). All endpoints returned data.
- [x] Findings written to `docs/API_NOTES.md` (2026-11-10).

**Decision gate: passed.** Sleep and HRV are available with ~2 years of history. VO₂ max is stripped from API data. Garmin's own `activityTrainingLoad` is available per run.

## Phase 1 — Client + raw store

- `garmin/client.py`: thin wrapper around the official `GarminPersonalApiClient` + `PersonalApiAuthenticator`. On 401, force a token refresh once and retry. Adds retries with backoff on 429/5xx and spaces out requests (configurable, default 2 s). Token cache file lives in the container's data volume, mode 600.
- `collector/sync.py`: for a date range, fetch each endpoint and write raw JSON to `raw/<endpoint>/<date>.json` and FIT files to `raw/fit/<activity_id>.fit`. Skips files that already exist unless `--force`.
- CLI: `python -m collector sync --since 2026-11-01`.

**Verify:**
```bash
docker compose run --rm collector sync --since $(date -d '-3 days' +%F)
ls raw/sleep | tail -3            # three recent dates
ls raw/fit | wc -l                # ≥ number of runs in those days
docker compose logs collector | grep -iE 'apikey|bearer' && echo LEAK || echo ok
```

## Phase 2 — Schema + normalize (built)

Postgres 16 in its own container plus `collector migrate` / `collector normalize`.
`raw/` stays the source of truth: the whole database can be rebuilt with
`normalize --all`.

- **Migrations:** `migrations/NNN_name.sql`, applied in order by
  `python -m collector migrate`, recorded in `schema_migrations(version,
  applied_at)`. One transaction per file (file + version row commit together), so
  re-running is a no-op and a failure leaves nothing behind.
- **Ownership:** DB and owner role are both `garmin`; the port is published on
  `192.168.0.227:5433` only (5432 on the host was n8n's, removed 2026-11-27). Grafana on `.244`
  connects with the read-only
  `grafana_ro` role (`CONNECT` + `USAGE` + `SELECT`, plus default privileges for
  tables created later). Its password comes from `GRAFANA_RO_PASSWORD` at migrate
  time and never appears in a SQL file.
- **Tables** (natural keys in brackets), all with `source_file` (path relative to
  `raw/`) and `loaded_at`:

| Table | Key | Source |
|---|---|---|
| `sleep_daily` | `[date]` | `raw/sleep/<date>.json`, falling back to the `raw/sleep_summaries/<YYYY-MM>.json` entry when the per-day file is absent |
| `hrv_daily` | `[date]` | `raw/hrv_summaries/<YYYY-MM>.json` (`hrvSummaries[]`) |
| `wellness_daily` | `[date]` | resting HR from `daily_summaries/`, Body Battery high/low from `body_battery/`, average stress from `stress/` |
| `activities` | `[activity_id]` | every row of `raw/activities/<YYYY-MM>.json`, all types |
| `runs` | `[activity_id]` | `raw/activity/<id>.json` → `summaryDTO` |
| `run_laps` | `[activity_id, lap_no]` | FIT `lap` messages |
| `run_samples` | `[activity_id, t_s]` | FIT `record` messages, one row per 5 s |

- **`runs` columns:** start (UTC + naive local), duration, moving duration,
  distance, avg/max HR, avg/max speed, avg pace (`1000 / speed`), elevation gain,
  avg/max cadence (spm), stride length (cm), ground contact (ms), vertical
  oscillation (cm), vertical ratio (%), average power, `aerobic_te`,
  `anaerobic_te`, `training_effect_label`, `activity_training_load`, `indoor`.
  `aerobic_te` is Garmin's `summaryDTO.trainingEffect`, not a second number.
- **Cadence:** everything is steps/min. The API already gives spm; FIT records
  per-leg rpm and is converted as `2 × (cadence + fractional_cadence)`.
- **No invented numbers:** a value Garmin marks missing is NULL. A night or a FIT
  field with no value never becomes 0, and a day entry without a date is skipped
  rather than stored as a row of NULLs.
- **`collector/normalize.py`** reads `raw/` and upserts
  (`INSERT ... ON CONFLICT ... DO UPDATE ... WHERE ... IS DISTINCT FROM`, so an
  unchanged row keeps its `loaded_at` and is not counted). One transaction per
  source file; a FIT file writes its laps and samples together. Default mode
  reads only files newer than `normalize_state.last_success_at`; `--all` rebuilds
  from every file, `--since` re-reads everything but loads rows from a date on.
  A re-read file is authoritative for the rows it owns: a shorter FIT prunes the
  tail of its previous laps/samples, so the database stays a function of `raw/`.
  One stdout line: `normalized: files=… rows=… failed=…`; a file that cannot be
  parsed is logged and counted, never fatal. Two rules keep a month consistent:
  the three wellness month files are read together (one changed file cannot NULL
  another's columns), and a per-day sleep file owns its date (the summaries never
  overwrite it).
- **Parsing** lives in `collector/parse.py` as pure functions (no DB), so it is
  unit-tested offline; `collector/db.py` is the thin SQL layer.
- **Backups:** `backup-pre.sh` (`pg_dump -Fc` into `backups/`, 3 newest kept) runs
  from the nightly `.227` job before the stack is tarred.

**Verify:** `docs/PHASE2_VERIFY.md` — port binding, `migrate` twice, `normalize
--all` twice (identical output, `0 changed` the second time), row spot checks,
`grafana_ro` read/must-fail-delete from `.244`, `./backup-pre.sh`, and the test
suite run both offline and inside the image.

## Phase 3 — Backfill + schedule + metrics (built)

Three commands on top of Phase 2, plus the state they need:

- **`collector run`** — one cycle: a `sync` of an automatically chosen window, then
  an incremental `normalize`. The window is
  `min(today − 2 d, last successful sync − 1 d)`, clamped at `today − 62 d`
  (`collector/runcycle.py::choose_since`). The 2-day floor is the Phase 1 refresh
  window; `last success − 1 d` closes the "the collector was down for a week" gap;
  the cap stops a long outage turning into a backfill. `last_successful_sync_date`
  lives in `collector_state` (migration `003`), not in a file.
- **`collector backfill [--to YYYY-MM]`** — walks months newest → oldest, starting
  with the month before the current one, one month-scoped `sync` each and a single
  incremental `normalize` at the end. A month is empty when its activity list is
  empty *and* no `sleep_summaries` entry has a non-null `sleepTimeSeconds`; the walk
  stops after 3 consecutive empty months. Resumable for free: month files already
  on disk are skipped by `sync`'s own rules, so there is no checkpoint table.
- **`collector serve`** — the scheduler: one cycle at startup, then hourly at
  **minute :17** local. Single-threaded, so cycles cannot overlap; a cycle that
  outlives its slot makes the loop log and count the skipped slot. `SIGTERM` sets
  an event that `sync`/`normalize` see between files, so it exits within one request
  timeout. Metrics are served on `:9466`, published on `192.168.0.227` only.

Cycle semantics: `normalize` runs even when `sync` reported `failed>0` (the files
that did arrive should load) but not after a fatal sync error. Exit `0` only when
both stages were completely clean. `garmin_last_run_success_timestamp_seconds` is
stricter about *fatality* than the exit code is about *completeness* — contained
per-file failures still count as a successful cycle, and `garmin_files_failed_total`
carries the per-file detail.

Metrics (`collector/metrics.py`): `garmin_last_run_success_timestamp_seconds`,
`garmin_last_run_attempt_timestamp_seconds`, `garmin_run_duration_seconds`,
`garmin_run_failures_total{stage="sync"|"normalize"|"state"}`,
`garmin_files_failed_total`, `garmin_api_requests_total`,
`garmin_slots_skipped_total`,
`garmin_latest_data_timestamp_seconds{kind="sleep"|"activity"}` and, only when
`GARMIN_API_KEY_EXPIRES` is set, `garmin_api_key_expiry_timestamp_seconds`.
Counters are mirrored in `collector_state` and re-applied at startup, so a restart
never resets them.

Alert rules: `monitoring/garmin-rules.yml` (`GarminCollectorStale`,
`GarminFilesFailing`, `GarminApiKeyExpiring`, `GarminWatchNotSyncing`,
`GarminScrapeDown`). Rules only — `.244` has no Alertmanager; delivery is Phase 5.

**Verify:** `docs/PHASE3_VERIFY.md` — build, migrate, one cycle by hand (including
the gap-closing and 62-day-cap demonstrations), a full backfill twice, the
scheduler's metrics/restart/skip/shutdown behaviour, and the `.244` scrape job,
`promtool` validation, reload and target health.

## Phase 4 — Derived metrics (SQL views) — built

> Design, formulas, windows, NULL rules and worked examples: `docs/PHASE4_PLAN.md`.
> Verification: `docs/PHASE4_VERIFY.md`. `vo2_estimate` is dropped — from summary
> data it is too noisy to be worth showing.

Shipped as two migrations plus a refresh step:

- `migrations/004_analysis_config.sql` — `analysis_config` (numeric thresholds, 16
  keys) and `analysis_config_text` (the IANA time zone), and four helper functions
  the views read them through: `analysis_cfg`, `analysis_tz`, `analysis_noon_minutes`
  (minutes after local noon, so bedtimes either side of midnight are 60 minutes
  apart) and `analysis_noon_delta`.
- `migrations/005_analysis_views.sql` — `sleep_vs_baseline`, `sleep_consistency`,
  `hrv_vs_baseline`, `daily_load`, `training_load`, `weekly_volume`,
  `aerobic_efficiency`, `readiness_daily`, and the materialized `run_hr_drift` with
  a unique index. Every column carries a `COMMENT ON` with its formula. `grafana_ro`
  gets `SELECT` on all of them.
- `python -m collector refresh-views [--force]` refreshes what changed; `normalize`,
  `run`, `serve` and `backfill` do it on their own when a normalize run changed
  `runs`/`run_samples` (the refresh needs its own autocommit connection, because
  `REFRESH ... CONCURRENTLY` refuses to run inside a transaction).

Nothing is guessed: a baseline below `min_baseline_nights` is NULL, not an estimate,
and the readiness light has a fourth value (`unknown`) so a missing input never
darkens it on its own.

Sleep:
- `sleep_vs_baseline`: last night vs the 28-day median for total sleep, deep+REM share, bedtime.
- `sleep_consistency`: standard deviation of bedtime/wake time over 14 days.
- `hrv_vs_baseline`: overnight HRV vs the 7-day mean and the 60-day mean ± 1 SD (green/yellow/red band).

Runs:
- `weekly_volume`: km, time, number of runs per ISO week, outdoor and treadmill km split.
- `training_load`: Garmin's `activityTrainingLoad` summed per day across all activities (runs + cross-training); acute (7 d) vs chronic (28 d) ratio.
- `aerobic_efficiency`: speed ÷ avg HR on easy runs (avg HR ≤ 150 bpm, configurable). Trending up means getting fitter.
- `run_hr_drift` (materialized): first-half vs second-half pace:HR ratio per outdoor run from `run_samples` (aerobic decoupling %), refreshed by `collector refresh-views`.
**Readiness (simple, explainable):** one row per day with a light per input and an
overall light = the worst of the three, plus `reasons text[]` in plain words
(`'sleep 78% of usual'`). Green when HRV is in band, sleep is ≥ 90% of baseline and
the load ratio (as of the previous day) is under 1.3. Every threshold is a row in
`analysis_config`.

## Phase 5 — Grafana dashboards + alert delivery — built, verified 2026-11-26

> Every panel and its SQL: `docs/PHASE5_PLAN.md` (approved 2026-11-25).
> Verification, batch by batch: `docs/PHASE5_VERIFY.md`. The alert rules stay in
> `monitoring/garmin-rules.yml`, the single source of truth — nothing here
> re-creates them as Grafana alerts.

Grafana on `.244` gets the Postgres datasource (`192.168.0.227:5433`, `grafana_ro`)
and three dashboards, provisioned from files so an edit in the browser is discarded
on the next scan:

1. **This morning** (`garmin-morning`): readiness light with its reasons, last
   night's sleep against the baseline, HRV 60 days with the baseline band as its two
   edges, resting HR, sleep timing regularity.
2. **Runs** (`garmin-runs`): weekly km outdoor/treadmill stacked, acute vs chronic
   load with the "too little training" guard line, ACWR with both thresholds read
   from `analysis_config` (never typed into the JSON), easy-run efficiency with its
   rolling median, and a recent-runs table whose rows open the run detail over that
   run's own clock.
3. **Run detail** (`garmin-run-detail`): a run picker, summary, pace and HR over
   time from `run_samples`, elevation, laps.

`migrations/007_runs_overview.sql` adds the one view the runs table needed (`runs`
joined to `run_hr_drift`, granted to `grafana_ro`), so no dashboard reads a base
table except the run-detail panels and resting HR (`wellness_daily`, which no view
exposes). No panel asks PostgreSQL what day it is: the server runs UTC, so the daily
points are converted with `at time zone analysis_tz()` and the 60-day windows come
from the panels.

Alerts reach the phone: Alertmanager (`prom/alertmanager:v0.33.0`, `monitoring`
network, no host port) groups by `alertname`, repeats every 12 h, sends resolutions,
and posts to a Home Assistant webhook whose URL lives in a `url_file` on `.244`
only; `ha/garmin_alerts.yaml` is the automation that calls
`notify.mobile_app_alex_s_iphone_16`.

Later: put Grafana behind Authentik OIDC (already on the rollout list).

## Phase 8 — Weather context for runs — built, verified 2026-12-01

> Design, every formula and the exact SQL: `docs/PHASE8_PLAN.md` (approved
> 2026-12-01). Verification, batch by batch: `docs/PHASE8_VERIFY.md`.

Heat and humidity raise heart rate at the same pace, so a hot month looks exactly like
lost fitness. `migrations/012_weather.sql` stores the weather each outdoor run happened
in and publishes **heat-adjusted** versions of the efficiency and fitness series.

**Where.** The position comes from the **FIT file** first (`position_lat`/`position_long`,
semicircles × 180/2³¹), then the detail's `summaryDTO`, then `weather_home_lat`/`_lon`
(0 means not set). It is rounded to **one decimal degree** — about 11 km — in the
parser, before it reaches a filename, a URL or the database, and stored as `numeric` so
the join on rounded coordinates is exact. Treadmill runs get no weather and say
`indoor`; a run with no position says `no position`.

**The weather.** Open-Meteo, one request per (rounded position, **month**), cached at
`raw/weather/<lat>_<lon>/<YYYY-MM>.json`. The archive lags by days, so a month it does
not have yet is recorded `pending`, retried after `weather_retry_after_hours`, and — while
it is recent — served from the forecast endpoint into `raw/weather_recent/`, which
`normalize` reads **first** so the archive overwrites it once it catches up.
`per_run_weather` maps each run onto the hours it covered, time-weighted, with a
coverage gate.

**The analysis.** Theil–Sen on **detrended** residuals: fitness and the season are
confounded in this house (fitness peaked in summer 2025), so each run's residual is its
value minus the median of the same metric's runs within ±30 days, excluding itself. The
slope is corrected to 10 °C dew point, Sen's 95 % CI is published, the raw slope is
stored beside it for comparison, and a four-condition gate (enough runs, enough spread,
CI excludes zero, **slope negative**) decides whether the adjustment is used at all.
When the gate is off, every `*_adj` equals the observed value.

**Where it shows up.** The Runs dashboard plots observed and adjusted series in long
format and its recent-runs table gains `°C` and `dew °C`; the briefing appends
`warm: 24 °C` when yesterday's run was hot; the weekly says `(heat-adjusted)`.

**Result on real data (2026-12-01).** 47 months fetched for 4 positions; all 305
outdoor runs have weather, the 29 treadmill runs say `indoor`. The raw slopes are
**positive** (efficiency +0.0040, VO₂ +0.089 per °C dew point): summer looks *better*,
because that is when fitness peaked. Detrended, both turn negative — the real heat
cost — but small: **−0.13 %** of efficiency and **−0.08 %** of the VO₂ estimate per °C,
R² about 0.01, and both 95 % CIs cross zero. So the gate is **off** (`slope not
significant`) and every adjusted series equals the observed one. In this climate heat
is not what moves the numbers; the fit re-runs as data arrives and will switch itself
on if a hot summer or a trip makes the effect measurable.

## Phase 7 — Fitness estimate and the Sunday weekly summary — built, verified 2026-11-29

> Design, every formula and the exact SQL: `docs/PHASE7_PLAN.md` (approved
> 2026-11-26). Verification, batch by batch: `docs/PHASE7_VERIFY.md`.

**A — the estimate.** Garmin's VO₂ max is not in the API, so `migrations/009_fitness.sql`
derives one per run from three published pieces: the ACSM running equation
(`VO₂ = 0.2·v + 0.9·v·grade + 3.5`, v in m/min, signed grade = least-squares slope of altitude on distance),
Karvonen's `%HRR`, and Swain's `%HRR ≈ %VO₂R` inverted as `VO₂max = (VO₂ − 3.5)/%HRR +
3.5`. Only steady 60-second windows of **outdoor** runs count (warm-up skipped, ≥10
samples spanning ≥50 s, 2.2–6.0 m/s, |grade| ≤ 0.15 and ≥ −0.02, speed CV ≤ 0.05, HR
range ≤ 8 bpm, %HRR 0.55–0.85); a run needs five of them and its value is their median.
HR_max is `fitness_hr_max_bpm` or the **second-highest** `runs.max_hr_bpm` over the whole
history (one spike cannot move it), with a 150–210 plausibility gate. It is an
**estimate** in every column comment, in the panel title and in the message.
`fitness_estimate` is materialized (refreshed by the normalize hook, keyed on `runs`,
`run_samples`, `wellness_daily`); `fitness_trend` is the per-day 28-day median, and it
publishes nothing below `fitness_trend_min_runs = 3` estimates. 22 thresholds live in
`analysis_config`. A Python oracle in `tests/test_fitness_views.py` recomputes the whole
thing from raw samples and must agree row by row — and must *disagree* when the ACSM
coefficient is deliberately wrong.

**B — the summary.** Sunday **18:00–21:15 local**: first attempt, retries every 15
minutes, `gave_up` after 21:00, one row per ISO week in `weekly_log` (claimed, so two
callers cannot both send). Five lines: runs/km vs the 4-week average, the outdoor and
treadmill split with the longest run, load (with the Phase 4.1 "not rated" guard read
from `readiness_daily`), sleep hours/ratio/bedtime spread, and HRV plus the fitness
estimate — the estimate only when three runs are in the window. **The template is the
source of truth**, and it reuses the Phase 6 guard (numbers both ways, verdict word,
line limits), model refusal rules and HA push; the verdict word is `Week` and the
readiness words are forbidden. `GarminWeeklyMissed` is the seventh rule, comparing the
collector's published window-start and deadline epochs so PromQL never needs a zone.

## Phase 6 — The morning briefing — built

> Design, every line of the template and the full prompt: `docs/PHASE6_PLAN.md`
> (approved 2026-11-26). Verification, batch by batch: `docs/PHASE6_VERIFY.md`.
> **No n8n**: it lives in the collector, under the same tests and review as
> Phases 1–5.

Between **06:00 and 10:45 local** the scheduler checks every **15 minutes**, in the
same single-threaded loop as the `:17` cycle and under the same advisory lock:

1. two Garmin requests, this month's `sleep_summaries` and `hrv_summaries`, written
   over the same files (`sync.refresh_sleep_summaries`), then the incremental
   `normalize` (HRV added 2026-11-30: with sleep only, every briefing said "No HRV");
2. if today's `sleep_daily` row has a `total_s`, or it is past 10:00, build and send;
   otherwise wait for the next tick — 19 of the 20 ticks do nothing;
3. a failed push is retried at the next tick until 10:30; at 10:45 the day is
   `gave_up` and `GarminBriefingMissed` takes over.

**The template is the source of truth.** `collector/briefing/facts.py` reads the
views (`readiness_daily`, `sleep_vs_baseline`, `hrv_vs_baseline`, `training_load`,
`runs_overview`), `message.py` renders a title of at most 40 characters and four
lines, and every missing input says so in words. The optional Ollama reword
(`BRIEFING_LLM_MODEL`, default the local gemma) may only restate it: `guard.py`
extracts every number, normalises it (`7.50` = `7.5`, `106%` = `106 %`, `6:42` stays
`6:42`), and throws the reply away — sending the template instead — if a number was
added, dropped or changed, if the verdict word is wrong, or if it is too long. A
model whose name contains `cloud`, or a host that is not on the LAN, is refused
before a byte is sent.

The push is `POST /api/services/notify/mobile_app_alex_s_iphone_16` on Home
Assistant, with `data.url` opening the morning dashboard and both `data.group` and
`data.push["thread-id"]` naming the thread. `briefing_log` (one row per local date)
is the audit trail *and* the once-a-day lock; its `grafana_ro` grant is revoked
explicitly, because `002`'s default privileges would have handed it over.

`python -m collector briefing [--date D] [--dry-run] [--no-llm] [--force]` runs it by
hand. Metrics: last briefing timestamp, window start, deadline, sends by source,
LLM fallbacks by reason, last LLM duration, checks by outcome — the first four
restored from `briefing_log` at startup, because a label-less gauge reads 0 and 0
would fire the alert after every restart.

Out of scope, still: Home Assistant sensors and the Runner Sidekick connector.

## Repo layout

```
garmin/                  # repo root → deployed to /opt/docker/garmin
  docker-compose.yml
  .env.example
  collector/  garmin/  migrations/  grafana/
  docs/API_NOTES.md  docs/DECISIONS.md
  CONTRIBUTING.md        # same rules as labwatch
  raw/  samples/         # git-ignored
```

## Phase 9 — Time in heart-rate zones, and perceived effort — built, verified 2026-12-06

> Design, every formula and the exact SQL: `docs/PHASE9_PLAN.md` (approved
> 2026-12-04). Verification, batch by batch: `docs/PHASE9_VERIFY.md`.

Two numbers Garmin Connect shows that this database did not: how long each run spent in
each heart-rate zone, and what the watch's own perceived-effort prompt answered.

**Zones.** `migrations/014_hr_zones_effort.sql` computes seconds per zone from
`run_samples` — the FIT records already stored — as a materialized `run_hr_zones`
(six rows per zoned run, zeros included, unique index on `(activity_id, zone)`) and an
ISO-week `weekly_hr_zones`. Boundaries are fractions of the **same HR_max the fitness
estimate uses**, published as `analysis_hr_max()`; `009_fitness.sql` keeps its own copy
of that derivation, and `tests/test_zones_live.py` asserts the two agree on five fixture
histories (override set, too few runs, implausibly low, implausibly high, normal) so the
duplication cannot drift. Lower bounds are inclusive, zone 5 has no ceiling, each sample
stands for the time to the next one **capped at `hr_zone_gap_cap_s`** (10 s, so a pause
is not training time) and 5 s for the last, and a sample with no pulse belongs to no zone
— enforced in a `WHERE` *after* the weights are computed: before them, the sample
ahead of a dropout would stretch over it, and inside the `CASE` a NULL would fall into
zone 5. A run with an unusable HR_max or no pulse at all gets **no rows**: "we cannot
say" is not "zero minutes everywhere".

**Effort.** `directWorkoutRpe` (10–100, the 1–10 answer ×10) and `directWorkoutFeel`
(0–100 in steps of 25, the five words) are stored raw on `runs` and rescaled only in
`runs_overview`, which gains `rpe`, `feel_label` and `session_rpe_load` (**Foster's
session-RPE**, RPE × moving minutes — deliberately not rescaled to Garmin's load, so the
two can be compared as they are). Your real data settled the units: 20 runs between
2025-05-21 and 2026-10-19, RPE only ever 30/40/50/60/80, feel only 25/50/75.

**Where it shows up.** The Runs dashboard gains a stacked "Time in zones" panel (long
format, fixed calm-to-hot colours) and the recent-runs table gains `RPE`, `Feel`,
`sRPE (RPE×min)`, `Z2 min` and `Z4+ min` (the run's own minutes); Run detail gains a
horizontal bar per zone.

**Matched to the watch (`015`).** Garmin Connect's Time in Zones for the 2026-05-22
threshold run confirmed HR_max 181 (zone 5, 163+ bpm, agreed to the second), but the
watch's lower zones are not the default percentages: Z1 108–129, Z2 130–147, Z3 148–149,
Z4 150–162, Z5 163+. `015` sets the five fractions to those bounds over 181, so the
dashboard and the watch now agree within seconds per zone (16.1 vs 15:56 in Z2, 9.7 vs
9:41 in Z4 on that run). Feel 50 is "normal", the watch's word. If Garmin re-detects the
threshold and moves its zones, the five `hr_zone_N_pct` rows are updated to match.

## Phase 10 — CI on every push, then the deferred cleanups — verified 2026-12-08

> Design: `docs/PHASE10_PLAN.md`. Batches to run: `docs/PHASE10_VERIFY.md`.

The whole suite used to run against a real Postgres only when someone ran it by hand;
231 of 963 tests skipped offline, and several real bugs in Phases 8–9 were caught only by
that manual run. `.github/workflows/ci.yml` now runs every push and pull request against a
`postgres:16` service, on the same Python version the container ships (3.12), with the
pinned requirements, and enforces that **exactly two** tests skip — the two "the library IS
installed, so the missing-library path cannot run" complements. The skipped ids come from
`unittest`'s result object (`.github/run_tests.py`), not from parsing the verbose log, and
`.github/check_skips.py` fails in both directions: an unexpected skip, and an allowed one
that did **not** skip, which would mean a dependency failed to install. `promtool` runs the
rules and the promtool test file at the same version `.244` loads (3.16.0), even when the
suite fails, and the tarball is checked against the release's `sha256sums.txt`.

Part B retires the duplication Phase 9 left behind: `016_fitness_shared_hr_max.sql` recreates
`fitness_estimate` on `analysis_hr_max()` / `analysis_hr_max_ok()`, so one HR_max derivation
exists instead of two. The migration must leave every published number identical, and that is
checked two ways — the Phase 7 oracle unchanged, and a live test that snapshots every column
of `fitness_estimate` and `fitness_trend` before and after `016` is applied to a database
seeded with the oracle's own fixture.

**Result (2026-12-08).** CI: 986 tests against Postgres 16, exactly the two by-design skips,
promtool 3.16.0 checksum-verified; a deliberately broken zone assertion on a throwaway branch
turned the run red on that test, so green means the database tests really ran. The snapshot
test earned its keep on its first real run: its fixture first published no estimate at all
(no altitude on the samples, then one steady window where five are required), and once it did,
the type comparison showed `016` had turned `fitness_estimate.hr_max_bpm` from
`double precision` into `numeric`; one cast restored it. On `.227`, before and after `016`:
232 estimates, mean 46.46; trend 1,268 days, 881 published, mean 46.33; HR_max 181 with 0
disagreeing rows; every column name and type identical. Prometheus on `.244` is now pinned to
`prom/prometheus:v3.16.0` (it was `latest`), the version CI tests the rules with.

## Decisions

- 2026-11-09 — Use Garmin's official Python client instead of a hand-written one.
- 2026-11-09 — Easy run = avg HR ≤ 150 bpm.
- 2026-11-09 — Run the stack on `.227`, not `.244`. `.227` gets its own nightly `/opt/docker` backup first.
- 2026-11-09 — Raw JSON + FIT files stay on `.227` local disk under `/opt/docker/garmin/raw` (no NFS mount). Backed up nightly to the Synology. No cloud copy needed; Garmin keeps the originals too.
- 2026-11-09 — Morning briefing: yes, delivered as a short Home Assistant push notification to my phone (n8n calls HA's `notify.mobile_app_<phone>` service with a long-lived token). Keep it short enough to read on the lock screen; tapping it opens the Grafana "This morning" dashboard.
- 2026-11-23 — **Phase 2 schema.** `sleep_daily`, `hrv_daily`, `wellness_daily`,
  `activities`, `runs`, `run_laps`, `run_samples` (+ `normalize_state`), keyed on
  the natural keys `PLAN.md` listed; `loaded_at` is the last time the row
  *changed*, which is what makes a re-run a no-op.
- 2026-12-05 — **CI is the mergeability gate.** A branch is mergeable only when CI is green
  on its last commit — that is `CONTRIBUTING.md`'s first rule, and the branch-protection
  setting stands in for it where the repository plan allows. The skip contract is a set, not
  a count: a new phase adds tests freely, but a third skip fails the run.
- 2026-12-05 — **`fitness_estimate` moves onto `analysis_hr_max()`.** The two-copies-for-now
  decision from 2026-12-04 is closed: the derivation lives in the functions, the matview
  reads them, and `hr_max_derived_bpm` — never published, and only nameable by duplicating
  the derivation — is gone with them.
- 2026-12-04 — **One HR_max, two copies of its SQL, for now.** Phase 9's zone model needs
  the same HR_max the fitness estimate derives, so it is published as
  `analysis_hr_max()` / `analysis_hr_max_ok()`. `009_fitness.sql` was *not* moved onto
  them: dropping and recreating a materialized view the Phase 7 oracle measures is risk
  without benefit. Drift is caught by tests instead (five fixture histories), and moving
  the matview onto the shared function is a later cleanup in its own migration.
- 2026-12-06 — **Zones follow the watch, not a textbook.** The dashboard is read beside
  the watch and Garmin Connect, so the same run must land in the same zone everywhere.
  The textbook 50–90 % model put a 150-bpm threshold run's warm-up minutes in Z4 where
  the watch says Z2. The arithmetic tests still pin 50–90 %: they test how a zone minute
  is counted, not where the edges sit.
- 2026-12-04 — **Zone seconds are capped, not interpolated.** A sample stands for the
  time until the next one, at most `hr_zone_gap_cap_s` (10 s); the closing sample stands
  for 5 s. A pause, a lost strap or a traffic light is not training time.
- 2026-12-04 — **No zone rows when the model does not apply**: an unusable HR_max, or a
  run with no sample that has a pulse. A row of zeros would be a measurement, and there
  was none.
- 2026-12-04 — **Effort is stored raw and rescaled in the view.** `runs.rpe_raw` /
  `runs.feel_raw` hold exactly what Garmin sent, so a number can always be checked
  against `raw/activity/<id>.json`; `rpe`, `feel_label` and `session_rpe_load` are view
  columns. `session_rpe_load` is unconverted Foster session-RPE (RPE × moving minutes),
  shown beside Garmin's training load rather than rescaled to it.
- 2026-11-23 — **No foreign keys on `run_laps`/`run_samples`.** A FIT can be
  stored while its detail JSON failed (a contained 4xx in `sync`); the data that
  did arrive is still valid, and a constraint would throw it away.
- 2026-11-23 — **One aerobic Training Effect column.** `summaryDTO` has
  `trainingEffect` (labelled `AEROBIC_BASE`/`TEMPO`/…), which the activity list
  calls `aerobicTrainingEffect`; storing it twice would invite drift.
- 2026-11-23 — **Cadence is steps/min everywhere.** The API gives spm; FIT
  records per-leg rpm, stored as `2 × (cadence + fractional_cadence)`.
- 2026-11-23 — **`runs.elev_gain_m` falls back to the activity list row.**
  `summaryDTO.elevationGain` is unconfirmed (the only detail sample is a treadmill
  run); the list row carries `elevationGain` for outdoor runs, so the column is
  filled from there and `source_file` names both files.
- 2026-11-23 — **Per-day sleep wins over the summaries**, which are used for dates
  without a per-day file. Confirmed on the one overlapping night in the samples
  (45/45 shared fields identical); `docs/PHASE2_VERIFY.md` §9 has the check that
  decides whether Phase 3 can drop the per-day download.
- 2026-11-23 — **A wellness month is the unit of work.** If any of the three month
  files changes, all three are re-read, so a partial read can never NULL columns
  from a file that was not read.
- 2026-11-23 — **`failed=` does not advance the watermark**, so the next run
  retries the files that failed (upserts are idempotent, so re-reading is free).
- 2026-11-23 — **Postgres tag is `postgres:16`** (major only): 16.x minors are
  bugfix/security releases, and pinning a patch would quietly miss them.
- 2026-11-24 — **`run` chooses its own window** (`min(today − 2 d, last success
  − 1 d)`, capped at 62 days). One command for the scheduler and for hand runs; a
  long outage recovers by itself instead of leaving a hole.
- 2026-11-24 — **One collector job at a time**, enforced by a session-level
  `pg_try_advisory_lock` (`COLLECTOR_LOCK_KEY`) held for the whole of
  `run`/`backfill`/`normalize`. The scheduler skips the slot (logged as
  `skipped HH:17 (another collector job holds the lock)` and counted in
  `garmin_slots_skipped_total`); a hand-run command exits 1 with "another
  collector job is running". `migrate` deliberately uses a different key.
- 2026-11-24 — **Rules on `.244` need no compose change**: the whole
  `/opt/docker/monitoring/prometheus` directory is bind-mounted, so the file is
  `scp`-ed in place, validated with `docker exec prometheus promtool check config`
  and reloaded with `curl -X POST http://localhost:9091/-/reload` (host 9091 →
  container 9090). Never `docker cp`.
- 2026-11-24 — **The success time is persisted too**
  (`collector_state.last_run_success_at`). A label-less `prometheus_client` Gauge is
  exported as **0**, not as "absent", so without it every scheduler restart would
  look like a 6-hour outage to `GarminCollectorStale`. Written on every successful
  cycle and on a clean backfill, restored into the gauge at startup with
  `GREATEST()` on update. Only a fresh install reads 0.
- 2026-11-24 — **The alert rules have their own unit tests**
  (`monitoring/garmin-rules.test.yml`, `promtool test rules`): a synthetic clock
  pins the 48 h/6 h/14 day boundaries and both quiet and firing cases, so a
  threshold change cannot be a silent behaviour change.
- 2026-11-24 — **`last_successful_sync_date` lives in the database**, in
  `collector_state`, together with the counter mirrors: one state row, no file to
  lose, no second source of truth.
- 2026-11-24 — **Contained failures are not fatal.** `sync`/`normalize` file
  failures still run the next stage and still fail the exit code, but they do not
  move `garmin_last_run_success_timestamp_seconds`; `garmin_files_failed_total` and
  `GarminFilesFailing` are the signal for a single stuck file.
- 2026-11-24 — **A database that cannot be read gets its own label**
  (`stage="state"`), so a dead DB is distinguishable from a wedged cycle.
- 2026-11-24 — **The scheduler is deliberately single-threaded.** Overlap is
  impossible by construction; a cycle that overruns logs and counts every skipped
  slot (`garmin_slots_skipped_total`) instead of starting a second one.
- 2026-11-24 — **:17 past the hour**, not :00: everything else on the box fires on
  the hour, and the Garmin request has no reason to queue behind it.
- 2026-11-24 — **Sleep cadence stays at `calendarDate` pinned to UTC midnight.**
  Hence the watch-not-syncing rule uses 48 h, not 36 h: one night in flight reads
  as 39 h in Pacific time.
- 2026-11-24 — **Per-day sleep download removed.** 54 nights on `.227` were
  identical to the summaries field for field; `raw/sleep/` is read-only legacy and
  `normalize` still prefers it.
- 2026-11-24 — **Dependency pins:** `prometheus-client==0.26.0`,
  `psycopg[binary]==3.3.9`, `fitdecode==0.11.0`, `postgres:16`.
- 2026-11-25 — **Phase 4.1 readiness load guard** (`006`): below
  `readiness_acwr_min_chronic` = 15 (yesterday's 28-day average daily load; real
  history p10 16.6, median 49.7) the load input is `unknown` with "load too little
  recent training to compare". One easy 5 km run after two weeks off had read ACWR
  2.64 and turned the morning red.
- 2026-11-26 — **No function call inside a Grafana macro.** Grafana ends a macro
  argument at the first `)`, so `$__timeFilter((d::timestamp at time zone
  analysis_tz()))` was a syntax error in every chart. Panels use
  `(expr) between $__timeFrom() and $__timeTo()`; the live test expands macros with
  Grafana's own pattern and an offline test forbids `(` in a macro argument.
- 2026-11-26 — **Dates shown in tables are text** (`to_char`), never a bare `date`:
  Grafana renders a date as UTC midnight, which in Pacific time is the evening
  before. Pace in tables is `m:ss` text.
- 2026-11-26 — **Alertmanager runs with `--cluster.listen-address=`** (single
  instance). Without it, it crash-looped on `.244`: no private IP for the gossip
  mesh.
- 2026-11-26 — **Phone is `notify.mobile_app_alex_s_iphone_16`.** The old
  `…_iphone` action still exists in HA and accepts calls, but has no push ID, so
  notifications vanished without an error.
- 2026-11-26 — **Grafana is pinned** (`grafana/grafana:13.3.2`) and its datasource
  password comes from `GARMIN_GRAFANA_RO_PASSWORD` in `.244`'s monitoring `.env`;
  the HA webhook URL is only in `/opt/docker/monitoring/alertmanager/secrets/`
  (owner 65534, mode 600).
- 2026-11-27 — **The fitness estimate is an estimate, and says so.** No API field
  carries Garmin's VO₂ max, so we derive one from the ACSM running equation and
  Swain's %HRR ≈ %VO₂R over steady outdoor windows with the second-highest max HR of
  the whole history. Every surface says "estimate" (column comment, panel title,
  weekly line), the trend is a 28-day median, and nothing is published below three
  runs. Tuning means editing an `analysis_config` row and running
  `refresh-views --force`, never a view.
- 2026-11-27 — **The weekly summary reuses the briefing's machinery, it does not
  copy it.** One guard (with a pluggable verdict word), one model call (with a
  pluggable system prompt), one push (with a pluggable thread), one log-claim
  implementation over two tables, one scheduler loop serving three deadlines. A
  Phase 6 test that changes would have been a Phase 6 regression.
- 2026-11-26 — **Phase 6 briefing lives in the collector, not n8n.** One process
  already holds the lock, the clock and the database connection; a second scheduler
  on the same host would need its own mutual exclusion and its own idea of "today".
- 2026-11-26 — **The morning check is one Garmin request** (`sleep_summaries`, this
  month), not a `sync` call: five endpoints every 15 minutes would be 100 requests a
  morning, and `REFRESH_DAYS=0` would make `sync` skip the file it must refresh.
- 2026-11-26 — **The template is the source of truth; the model only rewords.** Any
  reply that adds, drops or changes a number, or changes the verdict word, is
  discarded in favour of the template and counted by reason. Health data never
  leaves the LAN: `cloud` models and non-private hosts are refused twice.
- 2026-11-26 — **The verdict word is its own first line** in the model's reply: that
  is what makes "the light must match" checkable, and it is stripped before sending.
  "Rest" is not scanned anywhere in the reply ("the rest of the night" is not a
  verdict); the scan uses ready/caution/red/yellow/green/unknown as whole words.
- 2026-11-26 — **The briefing-missed rule compares two epochs the collector
  publishes** (today's 06:00 window start and today's 10:45 deadline), so PromQL
  needs no time zone and DST is solved once, in Python. `last < deadline` would have
  fired every morning after a normal 07:00 send.
- 2026-11-26 — **`briefing_log` is readable by nobody but the collector.** `002`'s
  `alter default privileges` grants `grafana_ro` SELECT on new tables; `008` revokes
  it, because the body column is health data and the numbers Grafana wants are on
  `/metrics`.

---

- 2026-11-28 — **Fitness estimate on real data**: 231 of 334 runs estimated,
  median 45.9 ml/kg/min, SD 2.9; derived HR max 181 (the single 183 on
  2024-01-31, avg 149, is the spike the second-highest rule skips). 2023 runs
  were mostly above 85 % HRR (avg HR 167–168) and are correctly not estimated.
  The trend tracks easy-run efficiency (both peak mid-2025).
- 2026-11-28 — **Grade is a least-squares slope** (`regr_slope(altitude_m,
  distance_m)`): signed and exact on a straight ramp. A smoothed
  first-minus-last read 1.67 % as 1.53 %.
- 2026-11-28 — **Weekly point facts are read at `least(week_end, today)`**, the
  guard requires each number at least once (not as often as the template
  repeats it), and the HRV word is computed from the printed 7-day mean, not
  last night's band ("30 ms … below 28–37" was the first real send).

- 2026-11-30 — **Strain signs, not an illness warning** (`011`). On real data
  resting HR, HRV and breathing move together on illness *and* on travel,
  holidays and hard efforts, and on the one confirmed illness, they arrived with the symptoms, not before.
  So `strain_daily` flags mornings with resting HR ≥ +5 over its 28-day median,
  HRV ≤ −1.3 SD and breathing ≥ +1 over its median (about four clusters a year),
  and the briefing leads with "Strain signs: … Go easy today." Thresholds are
  `analysis_config` rows. The HRV threshold shipped at −1.4 and missed the
  illness morning (−1.37 SD); it is −1.3 since 2026-11-30 (`013`), which took the
  strained days from 18 to 20.

- 2026-12-01 — **Phase 8 verified; the heat adjustment stays off.** See the result
  under Phase 8. Four bugs only real data showed, each now with a test that fails
  without its fix: normalize never read a weather file (it globbed
  `raw/weather/*.json`, the files are one directory down); `weather-backfill`
  cached but never loaded; a month fetched while still running was never fetched
  again, so its later runs would have stayed `no data yet`; and a hand-run
  backfill stopped at the scheduler's 5-request cap. Sen's CI was also corrected to
  Kendall's variance with the tie term (`2n+5`, not `2n+1`; ranks over the pairs
  that exist).
- 2026-12-08 — **A migration that must change nothing is tested on values *and* types.**
  `016` kept every number but changed a column's type; only the per-column type comparison
  (`pg_attribute` + `format_type`) made that one clear failure instead of a puzzling row diff.
  Such tests also assert they compared something (a non-zero estimate count), because the
  first fixture compared nothing and would have passed any migration.

## Open questions for me

- None right now.
