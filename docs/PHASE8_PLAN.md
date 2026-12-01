# Phase 8 — weather context for runs

**Status:** proposed, awaiting approval. Nothing below is implemented yet.

Heat and humidity raise heart rate at the same pace. A hot month therefore looks
exactly like lost fitness in `aerobic_efficiency` and in the Phase 7 estimate. This
phase fetches the weather each outdoor run happened in, stores it, and adds
**heat-adjusted** versions of the efficiency and fitness series, so a real fitness
change can be told apart from a hot month.

Four parts: **where** the run was (§2), **the weather** for that place and hour (§3),
**the heat fit and the adjusted views** (§4), and **where it shows up** (§5).

---

## 1. Files

| File | New/changed | What |
|---|---|---|
| `migrations/012_weather.sql` | new | `runs.start_lat/start_lon`; `weather_hourly`; `weather_request_log`; `heat_fit`; 13 `analysis_config` keys; views `per_run_weather`, `aerobic_efficiency_adj`, `fitness_estimate_adj`, `fitness_trend_adj`; comments on everything; `grafana_ro` grants |
| `collector/weather.py` | new | the Open-Meteo request, the raw-file cache, the fetch planner (which `(lat, lon, day)` are wanted), the retry backoff, the hourly reader |
| `collector/heat.py` | new | the fit (`refit`), one `insert … on conflict` statement, and the gate decision |
| `collector/parse.py` | changed | `weather_hours(payload, source_file)` (pure), and `run_row` learns `startLatitude`/`startLongitude` → rounded `start_lat`/`start_lon` |
| `collector/normalize.py` | changed | `TABLES["weather_hourly"]`; a `raw/weather/<lat>_<lon>/<date>.json` source; `only=` filter so the weather stage can re-read just that directory |
| `collector/runcycle.py` | changed | two new stages in the cycle: `weather` (fetch) and `heat` (refit), between normalize and the view refresh |
| `collector/config.py` | changed | `WeatherSettings` (URL, budget, spacing, timeout, retry delay) |
| `collector/metrics.py` | changed | four weather metrics, two heat gauges, restore from `heat_fit` |
| `collector/__main__.py` | changed | `weather-backfill [--since D] [--limit N] [--dry-run]`, `heat-fit [--dry-run]` |
| `collector/briefing/facts.py`, `message.py` | changed | the run line gains `warm: 24 °C` |
| `collector/weekly/facts.py`, `message.py` | changed | the fitness line uses the adjusted trend and says `(heat-adjusted)` |
| `grafana/dashboards/garmin-runs.json` | changed | two panels gain an adjusted series (long format); the recent-runs table gains `°C` and `dew °C` |
| `docker-compose.yml`, `.env.example` | changed | `WEATHER_*` keys |
| `tests/test_weather.py` | new | rounding, precedence, the request URL, the cache, the backoff, the budget, the stub server |
| `tests/test_weather_parse.py` | new | `weather_hours` on real-shaped payloads, including the empty-not-ready case |
| `tests/test_heat_fit.py` | new | the fit on a hand-computed dataset, every gate condition, the oracle |
| `tests/test_weather_live.py` | new | `per_run_weather` time-weighting and the adjusted views against real Postgres |
| `tests/test_heat_oracle.py` | new | an independent Python recomputation of the fit and the adjusted values |
| `tests/test_dashboards.py`, `test_dashboard_sql_live.py` | changed | the new panel SQL runs as `grafana_ro` |
| `tests/test_briefing_message.py`, `test_weekly_message.py` | changed | the new wording, at the line limit |
| `docs/PHASE8_VERIFY.md` | new | §10 |
| `PLAN.md` | changed | Phase 8 built |

No new Python dependency: the request is `urllib.request` (§3.1), exactly like
`collector/briefing/llm.py` and `notify.py`.

---

## 2. Where each run was

`run_samples` carries no GPS (001: `activity_id, t_s, hr_bpm, speed_m_per_s,
cadence_spm, distance_m, power_w, altitude_m`), and neither does `runs`. So the
position has to come from a raw document, with a configured fallback.

### 2.1 The sources, in order

| # | Source | Status |
|---|---|---|
| 1 | `raw/activity/<activity_id>.json` → `summaryDTO.startLatitude`, `summaryDTO.startLongitude` | **UNCONFIRMED.** The only detail sample in the repo is an indoor run and carries no GPS (`docs/API_NOTES.md` §"No altitude"). The 20 activity-**list** rows in `samples/activities_recent.json` have 80 fields and **no** latitude or longitude, so the list is not a source. Whether Garmin's detail endpoint returns `startLatitude` at all is the first thing verify batch 3 checks |
| 2 | `analysis_config.weather_home_lat` / `weather_home_lon` | set by you in the verify doc (I do not guess them); used when the detail has no position |

Precedence is decided **per run, once**, at normalize time, and recorded:

* `runs.start_lat` / `runs.start_lon` are written from the detail when present, and
  left NULL when it is not;
* `per_run_weather.position_source` says `run`, `home` or `none`, so a reader can
  always tell a real location from the fallback. A run with `none` (no position, no
  home set) gets **no** weather and says so — it is never given the home coordinates
  silently.

### 2.2 Privacy: 0.1°, before anything leaves the house

Position is rounded to **one decimal degree** (~11 km at the equator, ~8.7 km of
longitude at 38° N) *in the parser*, before it is written to `runs`, before it is
used in a filename, and before it is in a URL. Nothing unrounded is ever stored or
logged:

```python
def round_position(value: float | None) -> float | None:
    """One decimal degree, and no negative zero."""
    if value is None:
        return None
    rounded = round(float(value) + 0.0, 1)     # + 0.0 turns -0.0 into 0.0
    return 0.0 if rounded == 0 else rounded
```

Rounding is `round()`, i.e. round-half-to-even on the *binary* value, and the tests
pin the exact cases that matter: `37.774929 → 37.8`, `37.85 → 37.9`,
`-122.45 → -122.5`, `12.25 → 12.2` (half-to-even), and `-0.04 → -0.0 → 0.0`. The
last one is the reason for the `+ 0.0` guard: `-0.0` formats as `-0.0` and would
create a second directory for the same place.

Both columns are `numeric`, not `double precision`, so `w.lat = rr.lat` in §4.1 is an
**exact** comparison; `0.1` is not representable in binary, and a float join on
rounded coordinates is a bug waiting for its second run.

### 2.3 Columns used, and the migration that creates each

The Phase 7 lesson: a view that names a column which does not exist fails only on the
first real run. Every column this phase reads:

| Column | Migration | Note |
|---|---|---|
| `runs.activity_id`, `indoor`, `start_time`, `start_time_local`, `duration_s`, `moving_duration_s`, `distance_m`, `avg_hr_bpm`, `max_hr_bpm`, `avg_speed_m_per_s`, `activity_training_load`, `source_file` | 001 | **there is no `runs.local_date`** — a local date is always `start_time_local::date` |
| `runs.start_lat`, `runs.start_lon` | **012** | `numeric(4,1)` / `numeric(5,1)`, nullable |
| `weather_hourly.*` | **012** | |
| `analysis_config.key`, `value`, `description` | 004 | |
| `analysis_cfg(text)` → numeric, `analysis_tz()` → text | 004 | |
| `aerobic_efficiency.activity_id`, `local_date`, `moving_duration_s`, `avg_hr_bpm`, `m_per_min_per_bpm`, `rolling_median_m_per_min_per_bpm` | 005 | the views *do* have `local_date` |
| `fitness_estimate.activity_id`, `local_date`, `indoor`, `vo2max_est`, `valid_windows`, `skipped_reason` | 009 | materialized |
| `fitness_trend.date`, `estimates`, `trend_vo2max_est` | 009 | plain view |
| `runs_overview.activity_id`, `local_date`, `start_time_local`, `distance_km`, `avg_pace_s_per_km`, `avg_hr_bpm`, `moving_duration_s` | 007 | |
| `wellness_daily.resting_hr_bpm` | 001 | not read here; named because 009 reads it |
| `collector_state.*` | 003 | untouched |
| `briefing_log`, `weekly_log` | 008, 010 | untouched |

No new column is added to any Phase 1–7 table except `runs.start_lat/start_lon`.

---

## 3. Fetching the weather

### 3.1 The exact request

`https://archive-api.open-meteo.com/v1/archive` — free, no key, historical
re-analysis. One request per `(lat, lon, day)`:

```
GET https://archive-api.open-meteo.com/v1/archive
      ?latitude=37.8
      &longitude=-122.4
      &start_date=2026-11-08
      &end_date=2026-11-08
      &hourly=temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m
      &timezone=America%2FLos_Angeles
      &timeformat=unixtime
```

| Parameter | Value | Why |
|---|---|---|
| `latitude`, `longitude` | the rounded position, 1 dp | already rounded; the request never carries more |
| `start_date`, `end_date` | same day, the run's **local** date | one day per file, so the cache key is `(lat, lon, day)` |
| `hourly` | `temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m` | exactly the four series; `relative_humidity_2m` is kept though dew point is the analysis input, because it is free in the same response and tells us humidity as well |
| `timezone` | `analysis_config_text.time_zone`, URL-encoded (`America%2FLos_Angeles`) | the *hours* are local hours, which is what a local run's clock needs |
| `timeformat` | `unixtime` | the response's `time` array is epoch **seconds**, so there is no naive-local-time ambiguity at the DST fall-back hour (`2026-11-01T01:00` exists twice) |
| `wind_speed_10m` unit | km/h by default | stored as `wind_kmh`; the column name says so |

**UNCONFIRMED:** the parameter names, the exact response shape, and whether
`timeformat=unixtime` composes with `timezone=` as described. I have no network. The
plan is written so that a wrong guess fails loudly rather than silently: the parser
raises `ParseError` when `hourly.time` is missing, and accepts either integer epochs
or ISO strings (converted with `analysis_tz()`), so a response that ignores
`timeformat` still lands correctly.

Expected response shape (from the API documentation, unverified here):

```json
{"latitude": 37.8, "longitude": -122.4, "timezone": "America/Los_Angeles",
 "utc_offset_seconds": -28800, "hourly_units": {"temperature_2m": "°C", ...},
 "hourly": {"time": [1794200400, ...],
            "temperature_2m": [12.4, ...], "dew_point_2m": [9.1, ...],
            "relative_humidity_2m": [81, ...], "wind_speed_10m": [7.2, ...]}}
```

Values may be `null` for individual hours; those become NULL, never 0.

### 3.2 The lag, and how it is handled

The re-analysis archive is not real-time: the most recent days only exist in the
*forecast* API first, so a run from this morning may come back with an all-null day
for several days. **UNCONFIRMED:** the exact delay (commonly quoted as ~5 days for
ERA5; the endpoint may serve `best_match` sooner).

The rule, and it is a rule the tests pin:

* if a day comes back with **no non-null hour**, the file is **not written**, the
  attempt is recorded as `pending`, and the run counts as "no weather yet";
* `weather_request_log` remembers the attempt, so the day is retried, not retried
  *every hour*: a `pending` day waits `weather_retry_after_hours` (default 6) before
  the next try, which keeps the per-cycle budget for genuinely new days;
* a run whose weather is pending is never stored as NULL-forever: the `weather`
  stage recomputes the wanted set from the database on every cycle, so the day is
  picked up as soon as the archive has it.

### 3.2b Recent days: the forecast endpoint, and which source wins

Retrying the archive is the right answer for the *analysis* (a week later the history
is correct forever), but the wrong answer for the **briefing**, which talks about
yesterday: with a multi-day archive lag, `warm: 24 °C` would arrive four days after
the run. So there is a second tier:

```
GET https://api.open-meteo.com/v1/forecast
      ?latitude=37.8&longitude=-122.4
      &hourly=temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m
      &timezone=America%2FLos_Angeles
      &timeformat=unixtime
      &past_days=3&forecast_days=0
```

* used only when the archive came back `pending` **and** the day is within
  `weather_recent_days` (default 7) of today — an older pending day just waits;
* `past_days` is sized to `today − day` (1..7), so the request asks for the smallest
  window that contains the day;
* the response is cached under a **different** path,
  `raw/weather_recent/<lat>_<lon>/<date>.json`, so a reader (and the rollback) can
  always tell which endpoint a number came from, and `weather_hourly.source_file` says
  so per row;
* **the archive wins.** `normalize` reads `raw/weather_recent/` **before**
  `raw/weather/`, so when the archive catches up the same `(lat, lon, ts)` is
  overwritten with the re-analysis value; `weather-backfill --force` re-fetches the
  archive for days older than `weather_recent_days` and quietly upgrades them. Both
  halves of that rule have a test (§7.2), because "the stale copy wins" is a bug
  nobody would notice for months;
* `WEATHER_FORECAST_URL` (env) is the base URL, so the stub server can stand in.

**UNCONFIRMED:** that `past_days=7&forecast_days=0` returns all seven days, and that
the field names match the archive's. Verify batch 4a prints one response's first row
and its day count.

### 3.3 The cache, and the file

`raw/weather/<lat>_<lon>/<YYYY-MM-DD>.json`, written with the existing
`storage.atomic_write_json`, the response **verbatim** (so `normalize --all` can
rebuild `weather_hourly` with no network, like every other raw file):

```
raw/weather/37.8_-122.4/2026-11-08.json
raw/weather/37.8_-122.4/2026-11-09.json
```

The directory name is `f"{lat:.1f}_{lon:.1f}"` — always one decimal, so `37.8` and
`-122.4` are the same directory every time, and `0.0` (never `-0.0`) is what a
zero coordinate writes. A file that exists is never re-requested unless
`weather-backfill --force` is given: weather for a past day does not change, except
while the archive is still filling in, which is exactly what the `pending` rule
covers (no file was written, so there is nothing to overwrite).

### 3.4 One request at a time, budgeted

| Knob | Env key | Default | Why |
|---|---|---|---|
| requests per cycle | `WEATHER_MAX_REQUESTS_PER_CYCLE` | 5 | an hourly cycle must stay short; 5 also keeps us far inside the free tier |
| spacing | `WEATHER_REQUEST_SPACING_S` | 2.0 | the same politeness `garmin/client.py` applies |
| timeout | `WEATHER_TIMEOUT_S` | 30 | one HTTP request |
| retry delay | `weather_retry_after_hours` (**config key**) | 6 | the pending backoff above |
| base URL (archive) | `WEATHER_BASE_URL` | `https://archive-api.open-meteo.com/v1/archive` | overridable so a stub server can stand in for it in tests, and so a mirror is possible |
| base URL (recent) | `WEATHER_FORECAST_URL` | `https://api.open-meteo.com/v1/forecast` | the second tier of §3.2b |
| recent-day window | `weather_recent_days` (**config key**) | 7 | beyond this, a pending day waits for the archive |

A failure is **contained per run**: `failed += 1`, a metric, a log line, and the
cycle carries on — the same contract as a failed Garmin file. Three consecutive
failures for the same day are not retried until the backoff passes; a 404/400 is not
retried at all (it will never succeed) and is recorded as `rejected`.

### 3.5 Where the stages plug in

`collector run` (and therefore `serve`) becomes:

```
state -> sync -> normalize -> weather (fetch raw) -> normalize --only weather
      -> refresh views (run_hr_drift, fitness_estimate) -> heat (refit) -> publish
```

* the `weather` stage reads the **database** (`runs` + `weather_home_*`) to decide
  what is missing, which is why it comes after the first normalize: a run that
  arrived in this cycle's sync has a position by then;
* `normalize --only weather` re-reads only `raw/weather/`, so the second pass costs
  one directory walk, not a walk of the whole store;
* `heat` refits **after** the matview refresh, because it reads `fitness_estimate`
  (§4.3) and must see this cycle's runs, not last cycle's.

Both new stages count as stages in `StageOutcome`/`CycleResult`, so `collector run`
prints them and `serve` logs them like the other two. A weather failure is
**contained** (`failed>0`, exit 1 as today, `GarminFilesFailing` covers it) and never
fatal; a heat-fit failure is contained too, and leaves the previous `heat_fit` row in
place (the adjustment keeps working with the last good slope).

`collector weather-backfill [--since YYYY-MM-DD] [--limit N] [--dry-run] [--force]`
walks the same wanted set oldest-first, with the same spacing, printing one line per
batch and a summary (`weather: fetched=N cached=M pending=P failed=F`). ~300 outdoor
runs at 2 s spacing is about **10 minutes** for the full history — it needs no
checkpoint table: the wanted set is derived from the database, so re-running resumes
for free (the Phase 3 backfill argument).

---

## 4. Storage, and the views

### 4.1 The tables (`migrations/012_weather.sql`)

```sql
alter table runs add column start_lat numeric(4,1);
alter table runs add column start_lon numeric(5,1);
comment on column runs.start_lat is
    'Rounded start latitude (1 decimal degree, ~11 km) from the run detail JSON, or '
    'NULL when Garmin did not record one. Never stored unrounded.';
comment on column runs.start_lon is
    'Rounded start longitude (1 decimal degree). See start_lat.';

create table weather_hourly (
    lat            numeric(4,1) not null,
    lon            numeric(5,1) not null,
    ts             timestamptz  not null,
    temperature_c  real,
    dew_point_c    real,
    humidity_pct   real,
    wind_kmh       real,
    source_file    text         not null,
    loaded_at      timestamptz  not null default now(),
    primary key (lat, lon, ts)
);
comment on table weather_hourly is
    'Hourly weather from Open-Meteo''s historical archive, one row per hour at a '
    'rounded position (0.1 degree, ~11 km) and an absolute instant. Rebuilt from '
    'raw/weather/<lat>_<lon>/<date>.json by normalize --all.';
comment on column weather_hourly.ts is
    'Start of the hour, as an absolute instant. Open-Meteo is asked for unixtime, so '
    'the DST fall-back hour exists twice and both rows are distinct.';
comment on column weather_hourly.temperature_c is
    'Air temperature at 2 m (degrees Celsius), Open-Meteo hourly series temperature_2m.';
comment on column weather_hourly.dew_point_c is
    'Dew point at 2 m (degrees Celsius), dew_point_2m. The analysis predictor: it '
    'combines heat and humidity in one number.';
comment on column weather_hourly.humidity_pct is
    'Relative humidity at 2 m (per cent), relative_humidity_2m. Stored for context.';
comment on column weather_hourly.wind_kmh is
    'Wind speed at 10 m (km/h, Open-Meteo''s default unit), wind_speed_10m.';

create table weather_request_log (
    lat             numeric(4,1) not null,
    lon             numeric(5,1) not null,
    day             date         not null,
    attempts        smallint     not null default 1,
    last_attempt_at timestamptz  not null default now(),
    outcome         text         not null,
    detail          text,
    primary key (lat, lon, day),
    constraint weather_request_log_outcome
        check (outcome in ('fetched', 'cached', 'pending', 'failed', 'rejected'))
);
comment on table weather_request_log is
    'One row per (position, day) the collector has asked about: how many attempts, '
    'when the last one was, and what it produced. Drives the pending backoff -- a day '
    'the archive does not have yet is retried after weather_retry_after_hours, not '
    'every cycle, so the per-cycle budget goes to genuinely new days.';
```

### 4.2 `per_run_weather` — the run, mapped onto hours

```sql
create or replace view per_run_weather as
with cfg as (
    -- 0 is "not set": 0,0 is a real place and a terrible default, so it can never be
    -- mistaken for a configured home.
    select nullif(analysis_cfg('weather_home_lat'), 0) as home_lat,
           nullif(analysis_cfg('weather_home_lon'), 0) as home_lon
),
spans as (
    select r.activity_id,
           r.indoor,
           r.start_time,
           r.start_time
             + make_interval(secs => coalesce(r.moving_duration_s::double precision,
                                              r.duration_s::double precision, 0)) as end_time,
           -- The rounded position the run itself carries, else home; numeric, so the
           -- join below is an exact comparison.
           round(coalesce(r.start_lat, c.home_lat), 1) as lat,
           round(coalesce(r.start_lon, c.home_lon), 1) as lon,
           case when r.start_lat is not null and r.start_lon is not null then 'run'
                when c.home_lat is not null and c.home_lon is not null then 'home'
                else 'none' end as position_source
      from runs r
      cross join cfg c
     where r.start_time is not null
),
overlap as (
    select s.activity_id,
           w.ts, w.temperature_c, w.dew_point_c, w.humidity_pct, w.wind_kmh,
           extract(epoch from (
               least(w.ts + interval '1 hour', s.end_time) - greatest(w.ts, s.start_time)
           ))::numeric as overlap_s
      from spans s
      join weather_hourly w
        on w.lat = s.lat
       and w.lon = s.lon
       -- half-open hourly buckets: a run that ends on the hour does not borrow the
       -- next hour's weather
       and w.ts < s.end_time
       and w.ts + interval '1 hour' > s.start_time
     where s.indoor is not true                    -- indoor conditions are unknown
),
means as (
    select s.activity_id,
           s.indoor,
           s.position_source,
           s.start_time,
           (s.start_time at time zone analysis_tz())::date           as local_date,
           extract(epoch from (s.end_time - s.start_time))           as span_s,
           count(o.ts)                                               as hours,
           coalesce(sum(o.overlap_s), 0)                             as covered_s,
           -- time-weighted means: each hour counts for the seconds of the run inside it
           sum(o.temperature_c::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.temperature_c is not null), 0)
                                                                     as temperature_c,
           sum(o.dew_point_c::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.dew_point_c is not null), 0)
                                                                     as dew_point_c,
           sum(o.humidity_pct::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.humidity_pct is not null), 0)
                                                                     as humidity_pct,
           sum(o.wind_kmh::numeric * o.overlap_s)
               / nullif(sum(o.overlap_s) filter (where o.wind_kmh is not null), 0)
                                                                     as wind_kmh
      from spans s
      left join overlap o using (activity_id)
     group by s.activity_id, s.indoor, s.position_source, s.start_time, s.end_time
),
gated as (
    select m.*,
           -- a run whose hours only partly overlap the data gets no mean at all,
           -- rather than a mean of whatever happened to be there
           m.covered_s >= analysis_cfg('weather_min_coverage') * nullif(m.span_s, 0)
                                                       as covered_enough
      from means m
)
select activity_id,
       indoor,
       position_source,
       local_date,
       start_time,
       hours,
       covered_s,
       case when covered_enough then temperature_c end     as temperature_c,
       case when covered_enough then dew_point_c   end     as dew_point_c,
       case when covered_enough then humidity_pct  end     as humidity_pct,
       case when covered_enough then wind_kmh      end     as wind_kmh,
       case when indoor then 'indoor'                      -- never faked
            when position_source = 'none' then 'no position'
            when coalesce(covered_s, 0) <= 0 then 'no data yet'
            when not covered_enough then 'partial coverage'
       end                                                 as weather_note
  from gated;

comment on view per_run_weather is
    'One row per run: its weather, time-weighted over the hourly rows that overlap '
    'it, at a position rounded to 0.1 degree. weather_note says why a run has no '
    'numbers -- indoor, no position, no data yet, partial coverage -- so an absent '
    'value is never mistaken for a cold day.';
```

One row per run, always — the left join means a run without weather still appears,
with NULL means and a `weather_note` that says why. `weather_note` is the "say so in
the data" the brief asks for; nothing is invented.

### 4.3 The heat fit — `heat_fit`, and the gate

#### The model

Per metric (efficiency, VO₂):

```
y_i = a + b · x_i + e_i
```
| symbol | meaning | unit |
|---|---|---|
| `y_i` | the run's value: `aerobic_efficiency.m_per_min_per_bpm`, or `fitness_estimate.vo2max_est` | m/min/bpm, ml/kg/min |
| `x_i` | the run's mean dew point, `per_run_weather.dew_point_c` | °C |
| `b` | **the heat slope**: how much y falls per +1 °C of dew point | y-unit per °C |
| `a` | intercept | y-unit |

`b` is estimated by **Theil–Sen**: the median of all pairwise slopes
`(y_j − y_i)/(x_j − x_i)` over pairs with `x_j > x_i`. It is robust to the one hot
race and the one cool outlier that least squares would chase, it needs no
distributional assumption, and it is the brief's own first suggestion.

**Uncertainty** is **Sen's 95 % CI**, the standard companion: with `n` points and
the `N` pairwise slopes that exist sorted (pairs with equal dew point have no slope,
so `N ≤ n(n−1)/2`), the rank offset is
`C = round(z · sqrt((n(n−1)(2n+5) − Σ t(t−1)(2t+5)) / 18))` — Kendall's Var(S), with
`t` the sizes of groups of runs sharing a dew point — and the interval is between the
`(N−C)/2`-th and `(N+C)/2 + 1`-th ordered slopes. It is computed with
`row_number()` in the same statement, and the interval is stored. `z` is
`weather_fit_ci_z` (1.96) in `analysis_config`, not a literal in SQL.

Which predictor: the plan fits **both** dew point and temperature with ordinary
least squares **only to rank them** (`R²` is two aggregates), stores both `R²`
values, and uses the better one. Dew point is the expected winner because it folds
temperature and humidity into one number, which is exactly the mechanism at issue —
but the data decides, and the verify doc prints the comparison.

#### The adjustment

Correct the observed value to a reference condition:

```
y_adj = y + b · (x_ref − x)
```
| symbol | meaning | unit |
|---|---|---|
| `x_ref` | `weather_reference_dew_point_c` (10 °C) | °C |
| `x` | the run's dew point | °C |
| `b` | the fitted slope (negative when heat costs efficiency) | y-unit per °C |

Sign check: `b < 0` and a hot run (`x = 20 > x_ref`) gives `x_ref − x = −10`, so
`b · (−10) > 0` — the observed value is **raised** toward what it would have been in
cool conditions. ✓

#### The gate (honesty)

The adjustment is **on** only when **all** of these hold; otherwise `gate_on = false`
and every adjusted column equals the observed value:

| # | Condition | Why it can fail |
|---|---|---|
| 1 | `n >= weather_fit_min_runs` (25) | 12 runs cannot separate heat from fitness |
| 2 | the dew-point **spread** (`max − min`) `>= weather_fit_min_spread_c` (4 °C) | a Pacific-November-only history has no heat to measure |
| 3 | Sen's CI **excludes zero** (`ci_low` and `ci_high` have the same sign) | the honest test of `b ≠ 0` |
| 4 | the slope is **negative** (`ci_high < 0`) | a *positive* slope is not a heat effect — it is fitness, wind or course — and using it would hide the very thing we are measuring |

Condition 4 is stricter than condition 3 on purpose. A positive, significant slope
is a real finding worth printing in the verify doc; it is not a licence to adjust.

`gate_reason` records which condition decided (`ok`, `too few runs`,
`not enough spread`, `slope not significant`, `slope not negative`), so the weekly
message and the verify doc never have to re-derive it.

#### `heat_fit`

```sql
create table heat_fit (
    metric                text         primary key,
    predictor             text         not null,
    n_runs                integer      not null,
    slope                 numeric      not null,
    intercept             numeric      not null,
    ci_low                numeric      not null,
    ci_high               numeric      not null,
    slope_pct_per_unit    numeric,
    center_y              numeric,
    reference_value       numeric      not null,
    spread                numeric      not null,
    r2_dew_point          numeric,
    r2_temperature        numeric,
    gate_on               boolean      not null,
    gate_reason           text         not null,
    computed_at           timestamptz  not null default now(),
    constraint heat_fit_metric check (metric in ('efficiency', 'vo2max')),
    constraint heat_fit_predictor check (predictor in ('dew_point_c', 'temperature_c'))
);
```

`slope_pct_per_unit = slope / nullif(center_y, 0) * 100` is what turns the number
into the sentence *"+1 °C dew point = −0.5 % efficiency"*; `center_y` is the median
of `y`, so the percentage is relative to a typical easy run, not to the intercept.

Both the slope and the CI bounds come out of `percentile_cont`, which returns
**double precision** — the columns are `numeric`, so every one of them is cast on the
way in (the Phase 4 lesson, which cost a whole view). The rank arithmetic is clamped
(`greatest(1, …)`, `least(N, …)`) so a tiny history with three pairs cannot index off
the end.

**No circularity.** The fit reads the **observed** value and `per_run_weather`, never
an `*_adj` view (which would be reading its own output). That is why `heat.py` joins
`aerobic_efficiency` and `fitness_estimate` directly, and why the adjusted views come
after it in dependency order, not before.

Refit is one statement (`insert … on conflict (metric) do update`), run after the
matviews refresh. Its shape, with the two parts that are easy to get wrong spelled
out:

```sql
with points as (
    -- one row per run with a value and a dew point, tagged by metric.
    -- NOTE: the OBSERVED columns, never an *_adj view -- the fit cannot read its
    -- own output.
    select 'efficiency'::text as metric, a.local_date,
           a.m_per_min_per_bpm::numeric                    as y,
           w.dew_point_c::numeric                          as x_dew,
           w.temperature_c::numeric                        as x_temp
      from aerobic_efficiency a
      join per_run_weather w using (activity_id)
     where a.m_per_min_per_bpm is not null
       and w.dew_point_c is not null and w.temperature_c is not null
    union all
    select 'vo2max'::text, f.local_date,
           f.vo2max_est::numeric, w.dew_point_c::numeric, w.temperature_c::numeric
      from fitness_estimate f
      join per_run_weather w using (activity_id)
     where f.vo2max_est is not null
       and w.dew_point_c is not null and w.temperature_c is not null
),
rank_stats as (
    -- R2 of both predictors (ranking only) plus the spread and the centre.
    -- Aggregates only: no regression type, no extension, no Python.
    select metric,
           count(*)                                                          as n,
           max(x_dew)  - min(x_dew)                                          as spread,
           (percentile_cont(0.5) within group (order by y))::numeric         as center_y,
           sum(x_dew  * x_dew ) - sum(x_dew )^2 / count(*)                   as sx2_dew,
           sum(x_temp * x_temp) - sum(x_temp)^2 / count(*)                   as sx2_temp,
           sum(y * y)          - sum(y)^2     / count(*)                     as sy2,
           sum(x_dew  * y)     - sum(x_dew ) * sum(y) / count(*)             as sxy_dew,
           sum(x_temp * y)     - sum(x_temp) * sum(y) / count(*)             as sxy_temp
      from points
     group by metric
),
r2 as (
    select metric, n, spread, center_y,
           power(sxy_dew , 2) / nullif(sx2_dew  * sy2, 0) as r2_dew_point,
           power(sxy_temp, 2) / nullif(sx2_temp * sy2, 0) as r2_temperature
      from rank_stats
),
-- Theil-Sen: the median of pairwise slopes, every pair counted exactly once.
-- x_q > x_p is both the "each pair once" rule and the reason the denominator
-- cannot be zero.
pairs as (
    select p.metric,
           (q.y - p.y) / nullif(q.x_dew - p.x_dew, 0) as slope
      from points p
      join points q on q.metric = p.metric and q.x_dew > p.x_dew
),
ranked as (
    select metric, slope,
           row_number() over (partition by metric order by slope) as rn,
           count(*)    over (partition by metric)                 as n_pairs
      from pairs
),
bounds as (
    -- Sen's CI: C = z * sqrt((n(n-1)(2n+5) - sum t(t-1)(2t+5)) / 18) over the POINTS;
    -- the two ranks are clamped into [1, n_pairs] so a tiny history cannot index
    -- off the end.
    select r2.metric, k.n_pairs,
           greatest(1, ((k.n_pairs - k.c) / 2)::int)      as rn_lo,
           least(k.n_pairs, ((k.n_pairs + k.c) / 2 + 1)::int) as rn_hi
      from r2
      cross join lateral (
          select count(*) as n_pairs,
                 round(analysis_cfg('weather_fit_ci_z')
                       * sqrt((r2.n * (r2.n - 1) * (2 * r2.n + 5) - r2.ties) / 18.0))::int as c
            from pairs p where p.metric = r2.metric
      ) k
),
fit as (
    select b.metric, b.n_pairs,
           (select r.slope from ranked r
             where r.metric = b.metric and r.rn = b.rn_lo)  as ci_low,
           (select r.slope from ranked r
             where r.metric = b.metric and r.rn = b.rn_hi)  as ci_high,
           (select (percentile_cont(0.5) within group (order by r.slope))::numeric
              from ranked r where r.metric = b.metric)      as slope
      from bounds b
)
insert into heat_fit (metric, predictor, n_runs, slope, intercept, ci_low, ci_high,
                      slope_pct_per_unit, center_y, reference_value, spread,
                      r2_dew_point, r2_temperature, gate_on, gate_reason, computed_at)
select f.metric,
       case when r2.r2_dew_point >= r2.r2_temperature then 'dew_point_c'
            else 'temperature_c' end                                    as predictor,
       r2.n,
       f.slope,
       r2.center_y - f.slope * case when r2.r2_dew_point >= r2.r2_temperature
                                    then (select avg(x_dew)  from points p where p.metric = f.metric)
                                    else (select avg(x_temp) from points p where p.metric = f.metric) end,
       f.ci_low, f.ci_high,
       f.slope / nullif(r2.center_y, 0) * 100,                          -- % per degree
       r2.center_y,
       analysis_cfg('weather_reference_dew_point_c'),
       r2.spread,
       r2.r2_dew_point, r2.r2_temperature,
       -- the gate: all four conditions, and the reason when it is off
       (r2.n >= analysis_cfg('weather_fit_min_runs')
        and r2.spread >= analysis_cfg('weather_fit_min_spread_c')
        and f.ci_low * f.ci_high > 0            -- same sign: excludes zero
        and f.ci_high < 0),                     -- and it is a COST, not a gain
       case when r2.n < analysis_cfg('weather_fit_min_runs')                then 'too few runs'
            when r2.spread < analysis_cfg('weather_fit_min_spread_c')       then 'not enough spread'
            when f.ci_low * f.ci_high <= 0                                  then 'slope not significant'
            when f.ci_high >= 0                                             then 'slope not negative'
            else 'ok' end,
       now()
  from fit f
  join r2 using (metric)
on conflict (metric) do update
   set predictor = excluded.predictor, n_runs = excluded.n_runs,
       slope = excluded.slope, intercept = excluded.intercept,
       ci_low = excluded.ci_low, ci_high = excluded.ci_high,
       slope_pct_per_unit = excluded.slope_pct_per_unit, center_y = excluded.center_y,
       reference_value = excluded.reference_value, spread = excluded.spread,
       r2_dew_point = excluded.r2_dew_point, r2_temperature = excluded.r2_temperature,
       gate_on = excluded.gate_on, gate_reason = excluded.gate_reason,
       computed_at = excluded.computed_at;
```

That is the statement the code runs (`collector/heat.py` holds it verbatim, in one
`execute`). Four things in it are load-bearing and each has a test in §7.2: the
predictor comes from the higher `R²`; the slope is the median of `pairs` while the CI
bounds are order statistics of the *same* set, so the two cannot come from different
data; `intercept` is re-derived as `mean_y − slope · mean_x` on the chosen predictor,
because the Theil–Sen line does not pass through the means on its own; and the gate's
four conditions produce both the boolean and the one-line reason.

`collector heat-fit [--dry-run]` runs the statement alone, prints the numbers, and is
idempotent.

### 4.4 The adjusted views

```sql
create or replace view aerobic_efficiency_adj as
select e.activity_id,
       e.local_date,
       e.moving_duration_s,
       e.avg_hr_bpm,
       e.m_per_min_per_bpm,
       w.dew_point_c,
       w.temperature_c,
       w.weather_note,
       f.gate_on,
       case when f.gate_on
            then e.m_per_min_per_bpm
                 + f.slope * (f.reference_value - w.dew_point_c)
            else e.m_per_min_per_bpm end                as m_per_min_per_bpm_adj,
       e.rolling_median_m_per_min_per_bpm
  from aerobic_efficiency e
  left join per_run_weather w using (activity_id)
  left join lateral (
      select * from heat_fit
       where metric = 'efficiency' and predictor = 'dew_point_c'
       order by computed_at desc limit 1
  ) f on true;
```

`fitness_estimate_adj` has the same shape over `fitness_estimate` (`vo2max_est`,
metric `'vo2max'`), and `fitness_trend_adj` is the Phase 7 trend re-derived over the
adjusted column:

```sql
create or replace view fitness_trend_adj as
with days as (
    select generate_series(
               coalesce((select min(local_date) from fitness_estimate_adj),
                        (now() at time zone analysis_tz())::date),
               (now() at time zone analysis_tz())::date,
               interval '1 day')::date as date
),
per_day as (
    select d.date,
           count(a.activity_id)                                        as estimates,
           percentile_cont(0.5) within group (order by a.vo2max_est_adj) as median_adj,
           bool_or(coalesce(a.gate_on, false))                          as heat_adjusted
      from days d
      left join fitness_estimate_adj a
        on a.local_date between d.date - (analysis_cfg('fitness_trend_window_days')::int - 1)
                            and d.date
       and a.vo2max_est_adj is not null
     group by d.date
)
select date,
       estimates,
       round(median_adj::numeric, 1) as median_vo2max_est_adj,
       case when estimates >= analysis_cfg('fitness_trend_min_runs')
            then round(median_adj::numeric, 1) end      as trend_vo2max_est_adj,
       coalesce(heat_adjusted, false)                    as heat_adjusted
  from per_day;
```

Consumers use `*_adj` plus the `heat_adjusted` flag; when the gate is off, `_adj`
equals the observed value by construction, so a panel can plot both series without
branching anywhere but the legend.

### 4.5 Worked example

Two easy runs, same course, same effort, one in February and one in August (invented
numbers with the right shape):

| run | date | pace | avg HR | `m_per_min_per_bpm` | dew point |
|---|---|---|---|---|---|
| A | 2026-02-10 | 3.00 m/s | 138 | `3.00·60/138 =` **1.3043** | 3.0 °C |
| B | 2026-08-04 | 3.00 m/s | 146 | `3.00·60/146 =` **1.2329** | 17.0 °C |

The fit on the whole history gives `b = −0.0050` m/min/bpm per °C, `center_y = 1.2600`,
`x_ref = 10.0`, so `slope_pct_per_unit = −0.0050/1.2600·100 = −0.397` — **"+1 °C dew
point costs 0.4 % of efficiency"**.

| run | arithmetic | `…_adj` | change |
|---|---|---|---|
| A | `1.3043 + (−0.0050)·(10 − 3)` | `1.3043 − 0.035 = ` **1.2693** | −2.7 % |
| B | `1.2329 + (−0.0050)·(10 − 17)` | `1.2329 + 0.035 = ` **1.2679** | +2.8 % |

The two runs are 5.8 % apart observed and 0.1 % apart adjusted: exactly the story the
phase exists to tell. With `gate_on = false` both `…_adj` values would be the observed
ones, and the weekly line would drop `(heat-adjusted)`.

The same arithmetic on the Phase 7 estimate, with `b = −0.10` ml/kg/min per °C and a
run at 20 °C with `vo2max_est = 52.4`: `52.4 + (−0.10)(10 − 20) = 53.4`.

---

## 5. Where it shows up

### 5.1 Panels (Runs dashboard)

Both new series come in **long format** `(time, metric, value)`, because two series in
one panel is what broke the earlier attempt:

**Easy-run efficiency** (existing panel, SQL replaced):

```sql
select (a.local_date::timestamp at time zone analysis_tz()) as time,
       'observed'                                          as metric,
       a.m_per_min_per_bpm                                 as value
from aerobic_efficiency_adj a
where (a.local_date::timestamp at time zone analysis_tz()) between $__timeFrom() and $__timeTo()
union all
select (a.local_date::timestamp at time zone analysis_tz()) as time,
       'heat-adjusted'                                     as metric,
       a.m_per_min_per_bpm_adj                             as value
from aerobic_efficiency_adj a
where (a.local_date::timestamp at time zone analysis_tz()) between $__timeFrom() and $__timeTo()
  and a.gate_on
order by 1
```

**Fitness estimate (VO₂, est.)** the same shape over `fitness_estimate_adj`
(`vo2max_est` / `vo2max_est_adj`, `and a.gate_on` on the adjusted half) plus the
28-day median from `fitness_trend_adj` as a third and fourth member of the same long
format.

**Recent runs** gains two columns, from `per_run_weather`:

```sql
       round(w.temperature_c::numeric, 0) as "°C",
       round(w.dew_point_c::numeric, 0)   as "dew °C",
```

(`temperature_c` is `real`; `round(real, int)` does not exist in PostgreSQL — the cast
is not cosmetic.)

with `left join per_run_weather w using (activity_id)` on the existing
`runs_overview` query; a run with no weather shows an empty cell, not a 0.

Legend note on both panels: *"heat-adjusted = corrected to 10 °C dew point from your
own fit; when the fit is not significant the two lines are identical"* — so nobody
reads a flat pair as "no heat effect measured" by accident.

### 5.2 The morning briefing

`facts.gather` gains the previous day's run's dew point and temperature (from
`per_run_weather`). The run line appends a clause when it was warm:

```
Yesterday: 6.0 km easy, 6:42/km, avg HR 148. warm: 24 °C.
Yesterday: 6.0 km easy, 6:42/km, avg HR 148, warm: 24 °C, dew 19 °C.
```

* the threshold is `briefing_warm_temperature_c` (24 °C) or
  `briefing_warm_dew_point_c` (18 °C) — temperature first in the sentence, dew point
  added only if it also clears its own threshold;
* the clause is a **template** candidate in `_fit`'s list, so it is dropped when the
  line would exceed 70 characters (the Phase 6 discipline: drop a clause, never a
  number);
* the guard is unaffected: the number appears in the template, so a model that keeps
  it passes, and one that invents a different one is rejected.

### 5.3 The weekly summary

The fitness half of line 5 reads `fitness_trend_adj`:

```
… fitness est. 52.4 (up 1.2 in four weeks)
… fitness est. 53.1, heat-adjusted (up 0.9 in four weeks)
```

`(heat-adjusted)` appears only when `heat_adjusted` is true; the number is the
adjusted trend, and the delta is against the adjusted value four weeks ago. Line
length is the same `_fit` chain as Phase 7.

---

## 6. Config, metrics

### 6.1 `analysis_config` (in 012, each with a description)

| Key | Default | Meaning |
|---|---|---|
| `weather_home_lat` | 0 | Home latitude, 1 decimal degree. **0 means "not set"** — you set it in the verify doc |
| `weather_home_lon` | 0 | Home longitude, 1 decimal degree. 0 means not set |
| `weather_reference_dew_point_c` | 10 | The condition adjusted values are corrected to |
| `weather_fit_min_runs` | 25 | Runs with both a value and a dew point before any fit is used |
| `weather_fit_min_spread_c` | 4 | Dew-point spread (`max − min`) the fit needs |
| `weather_fit_ci_z` | 1.96 | The z used for Sen's 95 % CI |
| `weather_retry_after_hours` | 6 | How long a `pending` day waits before the next attempt |
| `weather_min_coverage` | 0.5 | Share of a run's seconds the hourly rows must cover before a mean is published |
| `weather_recent_days` | 7 | A day the archive does not have yet is fetched from the forecast API while it is this recent |
| `briefing_warm_temperature_c` | 24 | The briefing appends `warm:` at or above this temperature |
| `briefing_warm_dew_point_c` | 18 | … or at or above this dew point |

Eleven keys, all with a `description`, as the ground rules require. There is deliberately
**one** `z` (`weather_fit_ci_z`): the confidence interval and the gate read the same
number, so they cannot disagree.

### 6.2 Environment

| Env key | Default |
|---|---|
| `WEATHER_BASE_URL` | `https://archive-api.open-meteo.com/v1/archive` |
| `WEATHER_MAX_REQUESTS_PER_CYCLE` | 5 |
| `WEATHER_REQUEST_SPACING_S` | 2.0 |
| `WEATHER_TIMEOUT_S` | 30 |

### 6.3 Metrics

| Metric | Type | Labels | Source |
|---|---|---|---|
| `garmin_weather_requests_total` | counter | `outcome` = `fetched`, `cached`, `pending`, `failed`, `rejected` | live; restored from `weather_request_log` |
| `garmin_weather_missing` | gauge | — | runs with no weather right now (`per_run_weather` where `weather_note is not null`) |
| `garmin_heat_slope` | gauge | `metric` = `efficiency`, `vo2max` | `heat_fit.slope`, restored at startup |
| `garmin_heat_adjustment_active` | gauge | `metric` | `heat_fit.gate_on` as 0/1, restored at startup |

`garmin_heat_adjustment_active` is the one that must be restored: a label-less gauge
reads 0 from creation, and 0 here means "no adjustment", which is a meaningful and
therefore dangerous default after a restart.

---

## 7. Tests

### 7.1 Every new function, un-mocked

| Function | Called for real by |
|---|---|
| `weather.round_position` | `test_weather.py`, on the banker's-rounding edge cases |
| `weather.build_url` | `test_weather.py` (string), **and** through the stub server, whose recorded request is compared to it |
| `weather.fetch_day` | `test_weather.py` against `StubServer` on 127.0.0.1 (never a mock of `urllib`) |
| `weather.wanted` (the planner) | `test_weather.py` with a fake connection, and `test_weather_live.py` against real Postgres |
| `weather.store` (the cache write) | `test_weather.py`, asserting the path and the verbatim body |
| `weather.read_hours` | `test_weather_parse.py` and `test_weather_live.py` |
| `parse.weather_hours` | `test_weather_parse.py` (shape, nulls, empty-day, bad body) |
| `heat.refit` | `test_heat_fit.py` (live, real SQL) and `collector heat-fit` in the verify doc |
| `heat.classify` (the gate) | `test_heat_fit.py` — a pure function over `(n, spread, ci_low, ci_high)` |
| the adjusted views | `test_weather_live.py` and `test_heat_oracle.py` |
| `briefing` `_warm_clause`, weekly `_fitness_phrase` | `test_briefing_message.py`, `test_weekly_message.py` |

### 7.2 Every condition, and the test that fails without it

The Phase 7 lesson: a fixture that satisfies every condition at once passes with the
whole condition deleted. One condition per test, each asserting the **other side**:

| Condition | Test that must fail if it is removed |
|---|---|
| `round(x, 1)` in the parser | `test_an_unrounded_position_never_reaches_the_database`: insert a detail with `37.774929`, assert `runs.start_lat == 37.8` and `select count(*) … where start_lat <> round(start_lat,1)` is 0 |
| `-0.0 → 0.0` | `test_negative_zero_is_written_as_zero`, asserting the filename `0.0_-0.0` never appears and the value is `0.0` |
| precedence: run before home | `test_a_run_position_beats_home`: home set to something else, both present, `position_source = 'run'` |
| home before none | `test_home_is_used_when_the_detail_has_no_position`, and `test_no_position_and_no_home_is_none` (`weather_note = 'no position'`) |
| `indoor is not true` in `overlap` | `test_a_treadmill_run_gets_no_weather_numbers`: same position and hour as an outdoor run, `temperature_c is null`, `weather_note = 'indoor'` |
| the half-open hour join (`w.ts < end and w.ts + 1h > start`) | `test_a_run_ending_on_the_hour_does_not_borrow_the_next_hour` (hand-computed means for a 59-minute run) |
| the time weighting (`overlap_s`) | `test_a_run_across_two_hours_is_weighted_by_seconds`: one hour at 10 °C, one at 20 °C, a run 25 % in the first → 12.5 °C, not 15 |
| `weather_min_coverage` | `test_a_run_mostly_outside_the_available_hours_gets_no_mean`: 20 % coverage → NULL, and the same run at 80 % → a number |
| `lat/lon` exactness (numeric, not float) | `test_a_position_round_trips_through_the_filename_and_the_join` |
| gate 1 (`n >= min_runs`) | `test_too_few_runs_leaves_the_gate_off` with `n = min_runs − 1`, and `…_at_exactly_min_runs_is_judged` |
| gate 2 (spread) | `test_a_flat_dew_point_history_is_not_fitted` (all runs at 12 °C) and one at exactly `min_spread` |
| gate 3 (CI excludes zero) | `test_a_slope_whose_ci_covers_zero_stays_off` — a hand-built dataset with noise, plus the same data with the noise removed, which is on |
| gate 4 (slope negative) | `test_a_positive_significant_slope_switches_adjustment_off` (gate_reason `slope not negative`) |
| `predictor` choice | `test_the_predictor_with_the_higher_r2_is_chosen`, both orders |
| the "reference − observed" sign | `test_adjustment_raises_a_hot_run_and_lowers_a_cool_one`, with the §4.5 numbers |
| `pending` is not cached | `test_an_all_null_day_writes_no_file` and `test_the_same_day_is_not_asked_again_inside_the_backoff` (stub server sees **one** request in two cycles) |
| budget | `test_the_cycle_makes_at_most_n_requests` (10 wanted, budget 5, stub sees 5) |
| `only='weather'` | `test_the_second_normalize_pass_reads_only_weather_files` |
| recent-before-archive read order | `test_the_archive_value_overwrites_the_recent_one`: the same `(lat, lon, ts)` in both directories with different temperatures, normalised, and `weather_hourly.temperature_c` is the archive's |
| the recent tier's limit | `test_an_old_pending_day_is_not_asked_of_the_forecast_api` (8 days old, archive pending ⇒ no forecast request) |
| the briefing threshold | `test_a_run_at_exactly_the_threshold_says_warm` and `…_a_degree_below_does_not` |
| the weekly `(heat-adjusted)` | `test_the_weekly_says_heat_adjusted_only_when_the_gate_is_on` |

### 7.3 The oracle

`tests/test_heat_oracle.py`: a fixed seed generates ~120 runs with known dew points
and efficiencies; Python recomputes the Theil–Sen slope, Sen's CI, the gate and every
adjusted value from the raw pairs, and compares them with `heat_fit` and the adjusted
views row by row. One test runs the same comparison with the **sign of the correction
flipped** (`y − b(x_ref − x)`) and asserts it **fails** — the oracle cannot pass by
agreeing with itself.

`tests/test_weather_parse.py` uses the three payload shapes that matter: a normal
day, a day with some null hours, and an all-null day (the lag case), plus a body with
no `hourly` key at all, which must raise `ParseError` rather than write an empty file.

---

## 8. What is UNCONFIRMED

| What | Why | How it settles |
|---|---|---|
| **UNCONFIRMED** the detail JSON carries `summaryDTO.startLatitude`/`startLongitude` | the only detail sample in the repo is an indoor run with no GPS; the activity list has no coordinates either | verify batch 3: `python -c` over one outdoor `raw/activity/*.json` (command given) |
| **UNCONFIRMED** the archive API's parameter names, response shape and `timeformat`/`timezone` interaction | no network here; written from the documentation | verify batch 4 (one run's fetch) prints the URL and the first row |
| **UNCONFIRMED** the archive's lag in days for recent runs | commonly ~5 days for ERA5; the endpoint may serve `best_match` sooner | verify batch 4a: fetch a run from yesterday and see which tier answers it |
| **UNCONFIRMED** that `past_days`/`forecast_days=0` behaves as §3.2b assumes | no network here | verify batch 4a prints the day count and the first row |
| **UNCONFIRMED** the real fit on your data (slope, CI, R², which predictor wins) | needs your history | verify batch 6 prints all of it, in words |
| **UNCONFIRMED** that dew point beats temperature on your data | the mechanism says yes; the data decides | verify batch 6 |
| **UNCONFIRMED** that the Phase 7 estimate is stable enough to fit at all | its own spread was unknown until batch 3 of Phase 7 | `heat_fit` row for `vo2max`, or `gate_reason = 'too few runs'` |
| **UNCONFIRMED** Grafana's handling of a long-format series named `heat-adjusted` | standard, but unverified without a browser | verify batch 8 |

## 9. Questions for you

1. **D1 — the predictor.** I plan to fit both and keep the better `R²` (dew point
   expected). Simpler alternative: always dew point, one fewer moving part. Which?
2. **D2 — the reference condition.** 10 °C dew point as the reference
   (`weather_reference_dew_point_c`). Your summers run 12–20 °C and your winters 2–8 °C,
   so 10 °C sits between the seasons — is that the correction you want, or would you
   rather adjust to *your own* median dew point?
3. **D3 — the gate's fourth condition.** A significant *positive* slope switches the
   adjustment off rather than inverting it. That is the conservative choice; confirm?
4. **D4 — the briefing clause.** Dropping the clause when the line is full, or always
   appending `warm: 24 °C` and letting the line run to 75 characters?
5. **D5 — the backfill budget.** ~300 outdoor runs, one request each, 2 s apart ≈ 10
   minutes; `raw/weather` adds roughly 300 small files. Fine, or batch per month
   (`start_date`/`end_date` spanning a month is **one** request per position — cheaper,
   but the cache key stops being a day)?

## 10. `docs/PHASE8_VERIFY.md` — the batches

1. **Build and migrate** — `applied=1 skipped=11`, then `\d weather_hourly`,
   `select count(*) from analysis_config where key in
   ('weather_home_lat','weather_home_lon','weather_reference_dew_point_c',
    'weather_fit_min_runs','weather_fit_min_spread_c','weather_fit_ci_z',
    'weather_retry_after_hours','weather_min_coverage','weather_recent_days',
    'briefing_warm_temperature_c','briefing_warm_dew_point_c');` ⇒ `11`, and the
   `grafana_ro` grants on the four new views.
2. **Container suite** — `OK (skipped=2)`, with `test_weather_live`, `test_heat_fit`
   and `test_heat_oracle` proven to have run.
3. **The coordinate source.** Positions are written by `normalize`, so populate them
   before anything asks for weather:

   ```bash
   docker compose run --rm collector normalize --all        # re-reads every detail
   docker compose exec -T db psql -U garmin -c "
     select count(*) filter (where start_lat is not null) as with_position,
            count(*) as runs from runs;"
   docker compose exec -T db psql -U garmin -c "
     select count(*) from runs where start_lat <> round(start_lat, 1);"   -- 0
   ```

   If `with_position` is 0, the detail JSON does not carry a position and
   `weather_home_lat`/`_lon` are the only source — that is the UNCONFIRMED item in
   §8, and the answer decides nothing else in the plan.
4. **One fetch** — `weather-backfill --limit 1 --dry-run` (prints the URL), then for
   real: the file on disk, one `weather_hourly` row, and the `weather_request_log`
   line. **4a.** A run from *yesterday*: the archive says `pending`, the forecast
   endpoint serves it, the file lands under `raw/weather_recent/`, and
   `select distinct source_file from weather_hourly;` shows the two directories once
   the archive catches up. **4b.** The same day is not re-asked inside the backoff.
5. **The backfill** — the full history, with timing, request count and the
   `pending/failed` tallies.
6. **The fit** — `collector heat-fit --dry-run`, printing `n`, spread, slope, CI,
   `R²` for both predictors, `slope_pct_per_unit` and `gate_reason`, followed by the
   sentence in words: *"+1 °C dew point = −0.4 % efficiency (95 % CI −0.7 to −0.1,
   n = 168, spread 18 °C)"*.
7. **Adjusted vs observed, summer 2025** — the two numbers, `EXPLAIN ANALYZE` on
   `per_run_weather` and `aerobic_efficiency_adj` (each well under a second).
8. **Dashboards** — copy to `.244`, the two new series, the two new table columns.
9. **The briefing and the weekly** — one dry run of each showing `warm:` and
   `(heat-adjusted)` on the right days.
10. **Rollback** — drop the four views and three tables, `alter table runs drop
    column start_lat, drop column start_lon`, delete the eleven keys,
    `rm -rf raw/weather raw/weather_recent`, restore the dashboard and the two panels.

## 11. What I will not be able to verify

Every HTTP response (the parameter names, the archive's lag, the real values), the
real fit and its CI, whether your detail JSON carries a position at all, how the
panels look, and the two wording changes on the phone. What I can verify here: the
rounding and precedence rules, the URL the client builds, the cache and the backoff,
the time-weighted averaging, the fit and the gate against a hand-computed dataset and
an independent oracle, every condition above, and — with `GARMIN_TEST_PG=1` — the
tables, the views and the adjusted series against real Postgres. I will not report
the phase as done until those live tests pass.

---

## 12. Implementation notes (written after the build)

Six things changed or were settled while implementing. Each is small; two were bugs.

1. **Thirteen config keys, not eleven.** The detrending needs `weather_detrend_days`
   (30) and `weather_detrend_min_runs` (5) as thresholds like any other, and adding
   them as literals would have broken the ground rule. The verify doc and batch 1 both
   say 13.
2. **One request per (position, month), not per day.** Your call, and it is also what
   the rest of the store does: `raw/weather/<lat>_<lon>/<YYYY-MM>.json` next to
   `raw/activities/<YYYY-MM>.json`. The backfill is ~40 requests for three years, not
   ~300.
3. **The FIT is the position source, not a last resort.** §2.1 had it as an
   UNCONFIRMED second choice; the FIT records `position_lat`/`position_long` for every
   outdoor run, so `parse.fit_position` reads the first record that carries both and
   `normalize` feeds it into `run_row`. `summaryDTO` stays as the fallback (still
   UNCONFIRMED whether it carries a position at all) and the home coordinates as the
   last resort. Rounding and the per-axis sanity limits live in `parse.round_position`,
   so nothing unrounded exists downstream.
4. **Detrending, and what it costs.** The residuals are `y − median(same metric within
   ±30 days, excluding the run)`. On the oracle fixture the estimator recovers a true
   −0.10 slope as about −0.087: the neighbour median carries a little of the neighbours'
   own heat signal, which attenuates the slope by roughly 10 %. That is why the tests
   assert a 0.03 tolerance and "the interval is entirely negative" rather than "the true
   value is inside the interval" — the honest claims, and they are pinned.
5. **Bug: `round_position` rejected every negative longitude.** The first version
   applied the latitude limit (±90) to both axes, so `-122.4` became `None` and every
   run in the Americas silently lost its position. The test that caught it is
   `test_a_swapped_pair_is_refused_rather_than_stored`; the fix is a `limit=` argument,
   90 for latitude and 180 for longitude.
6. **Bug: mutating a frozen dataclass, twice in one place.** `StageOutcome` is frozen
   (the Phase 6 lesson), so merging the weather-only normalize pass into the first pass's
   outcome is `dataclasses.replace(...)`, not assignment. Also worth knowing: the second
   pass only runs when the fetch actually wrote a file, so a quiet cycle still normalizes
   exactly once.

Also settled in the build: the fit reads the **observed** columns and `per_run_weather`,
never an `*_adj` view (no circularity); `heat_fit` always holds a row per metric, with
`gate_reason = 'too few runs'` and `gate_on = false` when there is nothing to fit, so an
absent adjustment is a recorded fact rather than a missing row.
