# Phase 7 — Fitness estimate (est.) and a Sunday evening weekly summary

**Status:** proposed, awaiting approval. Nothing below is implemented yet.

Two independent halves, both in the collector and under the same tests and review as
Phases 1–6:

* **A — a running-fitness estimate.** Garmin's own VO₂ max is not in the API, so we
  estimate a *trend* from runs we already store, using a published method, and label
  it an estimate everywhere it appears.
* **B — a weekly summary on Sunday evening**, pushing one message to the phone with
  the week's running, load, sleep, HRV and fitness-estimate numbers.

Phase 6's machinery is reused rather than copied: the template-then-guard flow, the
local model with its number check, the Home Assistant push, the once-a-period claim
and the alert-rule shape.

---

## 1. Files

| File | New/changed | What |
|---|---|---|
| `migrations/009_fitness.sql` | new | 21 `analysis_config` thresholds with descriptions; `fitness_estimate` (**materialized**) and `fitness_trend` (view); comments on every column; grants to `grafana_ro` |
| `migrations/010_weekly.sql` | new | `weekly_log` (one row per ISO week) and its `revoke select … from grafana_ro` |
| `collector/weekly/__init__.py` | new | package docstring |
| `collector/weekly/facts.py` | new | the week's facts, one query over the views |
| `collector/weekly/message.py` | new | the weekly template, ≤ 5 lines, title ≤ 40 |
| `collector/weekly/run.py` | new | `decide` / `prepare` / `weekly` / `run_once`, mirroring `briefing/run.py` |
| `collector/briefing/guard.py` | changed | `check(..., verdict=VerdictWords(...))` — an optional verdict-word set, so a weekly message can say `Week` and still be checked. Default keeps Phase 6 behaviour identical |
| `collector/briefing/message.py` | unchanged | the weekly has its own `weekly/message.py`; `Message`, `LINE_LIMIT` and the `_fit` idea are imported, not modified |
| `collector/briefing/llm.py` | changed | `reword(..., system_prompt=…)` — the rules text differs for a weekly message; default keeps Phase 6 behaviour |
| `collector/briefing/notify.py` | changed | `send(..., group=…)` — `garmin-briefing` or `garmin-weekly`; default keeps Phase 6 behaviour |
| `collector/db.py` | changed | the log helpers generalised over the two tables (`claim_log_row` / `finish_log_row` / `read_log_row`), with `claim_briefing` and `claim_weekly` as thin wrappers; weekly metric restore |
| `collector/db.py` | changed | `REFRESH_TARGETS["fitness_estimate"] = ("runs", "run_samples", "wellness_daily")` |
| `collector/metrics.py` | changed | seven weekly metrics, restored from `weekly_log` (the briefing's pattern) |
| `collector/config.py` | changed | `WeeklySettings` (4 schedule keys + a dashboard URL) |
| `collector/serve.py` | changed | a generic `Track`, so the loop has three deadlines instead of two; `next_weekly`, `weekly_window_epochs` |
| `collector/__main__.py` | changed | the `weekly` subcommand; the weekly track wired into `serve` |
| `grafana/dashboards/garmin-runs.json` | changed | one new panel: **Fitness estimate (VO₂, est.)** |
| `docker-compose.yml`, `.env.example` | changed | the weekly env keys |
| `monitoring/garmin-rules.yml` | changed | `GarminWeeklyMissed` |
| `monitoring/garmin-rules.test.yml` | changed | four weekly cases, both seasons |
| `tests/test_fitness_views.py` | new | the formula on hand-computed windows; every window filter, just inside and just outside |
| `tests/test_fitness_oracle.py` | new | a multi-month fixture recomputed independently in Python (`GARMIN_TEST_PG=1`), including a deliberately broken formula that must fail |
| `tests/test_weekly_facts.py` | new | row → facts, formatting, every combination of missing parts |
| `tests/test_weekly_message.py` | new | the template matrix, title/line limits |
| `tests/test_weekly_schedule.py` | new | Sunday 18:00, the 21:00 give-up, DST in both directions, the ISO week that is ending |
| `tests/test_weekly_run.py` | new | every decision path with fakes, plus the guard and the stub servers |
| `tests/test_weekly_live.py` | new | facts from the real views on a fixture that reaches **today**; the claim under two callers |
| `docs/PHASE7_VERIFY.md` | new | §9 |
| `PLAN.md` | changed | Phase 7 built, decisions recorded |

Nothing new is added to `requirements.txt`: the Google-style equations are arithmetic,
the HTTP is `urllib.request`, and the tests are stdlib `unittest`.

---

## Part A — the fitness estimate

### 2. The method, and where it comes from

Three published pieces, applied to 60-second windows of a run we already store:

1. **The oxygen cost of running** — the ACSM running equation (*ACSM's Guidelines for
   Exercise Testing and Prescription*, running equation):

   ```
   VO2_ml_kg_min = 0.2 · v + 0.9 · v · grade + 3.5
   ```
   | symbol | meaning | unit |
   |---|---|---|
   | `v` | speed | **m/min** (so `speed_m_per_s × 60`) |
   | `grade` | incline as a fraction, `Δaltitude / Δdistance` | m/m (dimensionless) |
   | `3.5` | resting oxygen uptake, 1 MET | ml/kg/min |
   | `VO2_ml_kg_min` | oxygen cost of running at that speed and grade | ml/kg/min |

2. **Relative intensity** — heart-rate reserve (*Karvonen*):

   ```
   %HRR = (HR − HR_rest) / (HR_max − HR_rest)
   ```
   `HR` is the window's mean `run_samples.hr_bpm`, `HR_rest` the median resting rate of
   the previous days (`wellness_daily.resting_hr_bpm`), `HR_max` from config or from
   the data (§3).

3. **%HRR ≈ %VO₂R** — Swain & Leutholtz, *Metabolic calculations* (ACSM resource
   manual): at steady state the percentage of heart-rate reserve equals the percentage
   of oxygen-uptake reserve, and `VO₂R = VO₂ − 3.5`. Inverted:

   ```
   VO2max_est = (VO2_ml_kg_min − 3.5) / %HRR + 3.5
   ```

Nothing here is a measurement. It is one number per run with a wide error bar, which
is why it is called an **estimate**, why the panel's title says `(est.)`, why every
column comment says it, and why §5 prints the spread on your real history before
anyone reads the trend.

### 3. The inputs, as-of the run

| Input | Where it comes from | Rule |
|---|---|---|
| `hr_rest_bpm` | `wellness_daily.resting_hr_bpm`, median | the `fitness_rest_window_days` (7) days **before** the run's local date; needs `fitness_rest_days_min` (3) non-null days, else no estimate |
| `hr_max_bpm` | `analysis_config.fitness_hr_max_bpm` if > 0, else the highest `runs.max_hr_bpm` | the fallback looks back `fitness_hr_max_lookback_days` (365) days **up to and including** the run's date — never into the future, or the oracle could not reproduce it |
| plausibility | `fitness_hr_max_min_bpm` (150), `fitness_hr_max_max_bpm` (210) | outside that band, or `hr_max < hr_rest + 20`, the run gets **no** estimate and `skipped_reason = 'implausible max HR'`. The verify doc prints the value your data yields |
| `grade` | `run_samples.altitude_m` and `distance_m` over the window | least-squares slope of altitude on distance over the window, `regr_slope(altitude_m, distance_m)` (see §20.1); needs a positive distance ≥ `fitness_min_distance_m` (50 m) and `|grade| ≤ fitness_grade_max` (0.15) |
| speed | `run_samples.speed_m_per_s` mean | must be within `fitness_speed_min_m_per_s` (1.5) and `fitness_speed_max_m_per_s` (6.0) m/s |
| outdoor only | `runs.indoor` | a treadmill's speed comes from the wrist, not from GPS; those runs are recorded with `skipped_reason = 'treadmill'` |
| warm-up | `fitness_warmup_s` (300) | windows that start before 5 minutes are ignored: heart rate lags the effort |

### 4. What counts as a valid window

A window is `fitness_window_s` (60) seconds of a run, indexed by
`floor(t_s / 60)`, and it is used only if **all** of these hold:

| Rule | Threshold key | Just inside | Just outside |
|---|---|---|---|
| enough samples in the window | `fitness_window_min_samples` = 10 | 10 samples | 9 samples |
| the samples span enough time | `fitness_window_span_s` = 50 | span 55 s | span 45 s |
| altitude is present for every sample | — | 10 of 10 | 9 of 10 |
| distance ≥ minimum | `fitness_min_distance_m` = 50 | 120 m | 40 m |
| grade is not a GPS cliff | `fitness_grade_max` = 0.15 | 0.14 | 0.16 |
| pace is steady | `fitness_speed_cv_max` = 0.05 | CV 0.04 | CV 0.06 |
| heart rate is steady | `fitness_hr_range_max_bpm` = 8 | range 7 | range 9 |
| speed is plausible | `fitness_speed_min_m_per_s` / `_max` = 1.5 / 6.0 | 1.6 m/s | 1.4 m/s |
| intensity is in band | `fitness_hrr_min` / `_max` = 0.55 / 0.85 | 0.60 | 0.50 |

`CV` is `stddev_samp(speed) / avg(speed)` over the window; the HR range is
`max(hr) − min(hr)`.

A run gets an estimate only with at least `fitness_min_windows` (5) valid windows, and
its value is the **median** of those windows' estimates. The median is deliberate: one
bad window (a traffic light, a hill spike) must not move the number.

### 5. Worked example

A run on **2026-11-24** (Tuesday). `wellness_daily.resting_hr_bpm` for 17–23 November
is 48, 52, 50, 51, 49, 50, 47 → median **50**. The highest `runs.max_hr_bpm` in the
365 days to 24 November is **190**, and `fitness_hr_max_bpm` is 0, so `HR_max = 190`.

**Window 1** (t = 300…360 s): 13 samples, mean speed 3.000 m/s, mean HR 150, HR range
6, speed CV 0.021, altitude 100.00 → 103.00 m, distance 0.0 → 180.0 m.

| step | arithmetic | result |
|---|---|---|
| speed in m/min | `3.000 × 60` | **180.0 m/min** |
| grade | `(103.00 − 100.00) / (180.0 − 0.0) = 3 / 180` | **0.016667** |
| oxygen cost | `0.2 × 180 + 0.9 × 180 × 0.016667 + 3.5 = 36 + 2.70 + 3.5` | **42.20 ml/kg/min** |
| %HRR | `(150 − 50) / (190 − 50) = 100 / 140` | **0.714286** |
| VO₂max est. | `(42.20 − 3.5) / 0.714286 + 3.5 = 54.18 + 3.5` | **57.68** |

**Window 2** (t = 360…420 s): mean speed 3.200 m/s, flat (grade 0.0), mean HR 160.

| step | arithmetic | result |
|---|---|---|
| speed | `3.200 × 60` | 192.0 m/min |
| oxygen cost | `0.2 × 192 + 0 + 3.5` | 41.90 |
| %HRR | `(160 − 50) / 140` | 0.785714 |
| VO₂max est. | `(41.90 − 3.5) / 0.785714 + 3.5 = 48.87 + 3.5` | 52.37 |

Five valid windows in the run: `57.68, 57.31, 57.90, 54.02, 57.55`.

| run's estimate | |
|---|---|
| sorted | 54.02, 57.31, 57.55, 57.68, 57.90 |
| median | **57.55** → stored as `57.6` (one decimal, rounded half up) |

Two things this example is designed to show: the second window is **lower** despite
the higher heart rate (the pace rose more than the effort did — flat versus 1.7 %
uphill), and one outlier (54.02) barely moves the median. That is the noise §5 is
about, and why the number is a trend rather than a score.

### 6. `migrations/009_fitness.sql`

#### 6.1 The thresholds

Every constant is a row, with a description, per the ground rules:

```sql
insert into analysis_config (key, value, description) values
    ('fitness_hr_max_bpm',            0, 'HR_max used by the fitness estimate. 0 = derive it '
                                        'from the highest runs.max_hr_bpm in the lookback window'),
    ('fitness_hr_max_lookback_days', 365, 'How far back the derived HR_max looks, up to the run date'),
    ('fitness_hr_max_min_bpm',       150, 'Below this the derived HR_max is implausible and no '
                                          'estimate is produced'),
    ('fitness_hr_max_max_bpm',       210, 'Above this the derived HR_max is implausible'),
    ('fitness_rest_window_days',       7, 'Days before a run the resting heart rate is taken over'),
    ('fitness_rest_days_min',          3, 'Nights of resting HR needed before a run is estimated'),
    ('fitness_warmup_s',             300, 'Windows starting before this many seconds are ignored '
                                          '(heart rate lags the effort)'),
    ('fitness_window_s',              60, 'Length of one estimation window'),
    ('fitness_window_min_samples',    10, 'Samples a window needs (5 s samples: 10 of 13)'),
    ('fitness_window_span_s',         50, 'Seconds a window must span to be used'),
    ('fitness_speed_cv_max',        0.05, 'Maximum coefficient of variation of speed in a window'),
    ('fitness_hr_range_max_bpm',       8, 'Maximum max-min heart rate inside a window'),
    ('fitness_hrr_min',             0.55, 'Lowest %HRR a window may have (below is not steady effort)'),
    ('fitness_hrr_max',             0.85, 'Highest %HRR a window may have (above is not steady state)'),
    ('fitness_speed_min_m_per_s',    1.5, 'Slowest speed a window may average (m/s)'),
    ('fitness_speed_max_m_per_s',    6.0, 'Fastest speed a window may average (m/s)'),
    ('fitness_grade_max',           0.15, 'Largest |grade| a window may have (GPS altitude is noisy)'),
    ('fitness_min_distance_m',        50, 'Distance a window must cover for a usable grade'),
    ('fitness_min_windows',            5, 'Valid windows a run needs before it gets an estimate'),
    ('fitness_trend_window_days',     28, 'Rolling window of the fitness trend median'),
    ('fitness_trend_min_runs',         3, 'Estimates needed in the window before a trend is published')
on conflict (key) do nothing;
```

#### 6.2 `fitness_estimate` — one row per run, materialized

Materialized for the same reason `run_hr_drift` is: it aggregates every 5-second
sample of every run, and the dashboards read it on every refresh. It is refreshed by
the existing post-normalize hook — `REFRESH_TARGETS["fitness_estimate"] =
("runs", "run_samples", "wellness_daily")`, in `collector/db.py` — so a changed
resting heart rate re-derives the runs it affects, and nothing else has to know.

```sql
create materialized view fitness_estimate as
with cfg as (
    select analysis_cfg('fitness_hr_max_bpm')           as hr_max_override,
           analysis_cfg('fitness_hr_max_lookback_days') as lookback_days,
           analysis_cfg('fitness_hr_max_min_bpm')       as hr_max_min,
           analysis_cfg('fitness_hr_max_max_bpm')       as hr_max_max,
           analysis_cfg('fitness_rest_window_days')     as rest_window_days,
           analysis_cfg('fitness_rest_days_min')        as rest_days_min,
           analysis_cfg('fitness_warmup_s')             as warmup_s,
           analysis_cfg('fitness_window_s')             as window_s,
           analysis_cfg('fitness_window_min_samples')   as min_samples,
           analysis_cfg('fitness_window_span_s')        as min_span_s,
           analysis_cfg('fitness_speed_cv_max')         as speed_cv_max,
           analysis_cfg('fitness_hr_range_max_bpm')     as hr_range_max,
           analysis_cfg('fitness_hrr_min')              as hrr_min,
           analysis_cfg('fitness_hrr_max')              as hrr_max,
           analysis_cfg('fitness_speed_min_m_per_s')    as speed_min,
           analysis_cfg('fitness_speed_max_m_per_s')    as speed_max,
           analysis_cfg('fitness_grade_max')            as grade_max,
           analysis_cfg('fitness_min_distance_m')       as min_distance_m,
           analysis_cfg('fitness_min_windows')          as min_windows
),
per_run as (
    select r.activity_id,
           r.local_date,
           r.indoor,
           c.*,
           rest.hr_rest_bpm,
           rest.rest_days,
           seen.hr_max_bpm                                       as hr_max_seen_bpm,
           coalesce(nullif(c.hr_max_override, 0), seen.hr_max_bpm) as hr_max_bpm
      from runs r
     cross join cfg c
     cross join lateral (
         select percentile_cont(0.5) within group (order by w.resting_hr_bpm) as hr_rest_bpm,
                count(*)                                                      as rest_days
           from wellness_daily w
          where w.resting_hr_bpm is not null
            and w.date between r.local_date - c.rest_window_days::int
                           and r.local_date - 1
     ) rest
     cross join lateral (
         select max(h.max_hr_bpm) as hr_max_bpm
           from runs h
          where h.max_hr_bpm is not null
            and h.local_date between r.local_date - c.lookback_days::int
                                 and r.local_date
     ) seen
     where r.start_time_local is not null
),
window_rows as (
    select s.activity_id,
           floor(s.t_s / p.window_s)::int as window_no,
           s.t_s, s.hr_bpm, s.speed_m_per_s, s.distance_m, s.altitude_m
      from run_samples s
      join per_run p using (activity_id)
     where p.indoor is not true
),
window_stats as (
    select activity_id, window_no,
           min(t_s)                                as t_first,
           max(t_s) - min(t_s)                     as span_s,
           count(*)                                as samples,
           count(altitude_m)                       as altitude_samples,
           count(hr_bpm)                           as hr_samples,
           count(speed_m_per_s)                    as speed_samples,
           avg(hr_bpm)                             as hr_bpm,
           avg(speed_m_per_s) * 60                 as speed_m_min,
           stddev_samp(speed_m_per_s)              as speed_sd,
           max(hr_bpm) - min(hr_bpm)               as hr_span,
           max(distance_m) - min(distance_m)       as distance_m,
           max(altitude_m) - min(altitude_m)       as altitude_gain_m
      from window_rows
     group by activity_id, window_no
),
windows_ok as (
    select w.*,
           p.local_date,
           p.hr_rest_bpm, p.hr_max_bpm, p.hr_max_seen_bpm,
           p.hrr_min, p.hrr_max,
           case when p.hr_max_bpm > p.hr_rest_bpm
                then (w.hr_bpm - p.hr_rest_bpm) / (p.hr_max_bpm - p.hr_rest_bpm)
           end                                              as hrr,
           case when w.distance_m > 0
                then w.altitude_gain_m / w.distance_m
           end                                              as grade,
           p.min_windows
      from window_stats w
      join per_run p using (activity_id)
     where w.t_first >= p.warmup_s
       and w.span_s >= p.min_span_s
       and w.samples >= p.min_samples
       and w.altitude_samples = w.samples          -- a grade needs altitude everywhere
       and w.hr_samples = w.samples                -- and an intensity needs a pulse
       and w.speed_samples = w.samples
       and w.distance_m >= p.min_distance_m
       and w.speed_m_min / 60 between p.speed_min and p.speed_max
       -- nullif: a window whose distance is zero is dropped, not a division by zero
       and abs(w.altitude_gain_m) / nullif(w.distance_m, 0) <= p.grade_max
       and w.speed_sd / nullif(w.speed_m_min / 60, 0) <= p.speed_cv_max
       and w.hr_span <= p.hr_range_max
),
window_estimates as (
    select w.activity_id,
           w.local_date,
           w.min_windows,
           w.hr_bpm,
           w.speed_m_min,
           w.grade,
           w.hr_max_bpm,
           w.hr_rest_bpm,
           (0.2 * w.speed_m_min + 0.9 * w.speed_m_min * w.grade + 3.5) as vo2_ml_kg_min,
           ((0.2 * w.speed_m_min + 0.9 * w.speed_m_min * w.grade + 3.5) - 3.5)
               / w.hrr + 3.5                                          as vo2max_est
      from windows_ok w
     where w.hrr between w.hrr_min and w.hrr_max
),
per_run_estimate as (
    select activity_id,
           min(local_date)                                       as local_date,
           count(*)                                              as valid_windows,
           percentile_cont(0.5) within group (order by vo2max_est
                                              )::numeric         as vo2max_est,
           avg(vo2_ml_kg_min)                                    as vo2_avg_ml_kg_min,
           avg(hr_bpm)                                           as hr_avg_bpm,
           avg(speed_m_min)                                      as speed_avg_m_min,
           avg(grade)                                            as grade_avg,
           max(hr_max_bpm)                                       as hr_max_bpm,
           max(hr_rest_bpm)                                      as hr_rest_bpm,
           max(min_windows)                                      as min_windows
      from window_estimates
     group by activity_id
)
select r.activity_id,
       r.local_date,
       r.indoor,
       e.valid_windows,
       -- round() has no (double precision, int) overload: cast first, or the
       -- whole statement fails to plan (the Phase 4 lesson, repeated here)
       round(e.vo2max_est, 1)                                    as vo2max_est,
       round(e.vo2_avg_ml_kg_min::numeric, 1)                    as vo2_avg_ml_kg_min,
       round(e.hr_avg_bpm::numeric, 0)                           as hr_avg_bpm,
       round(e.speed_avg_m_min::numeric, 1)                       as speed_avg_m_min,
       round(e.grade_avg::numeric, 3)                             as grade_avg,
       e.hr_max_bpm,
       e.hr_rest_bpm,
       r.hr_max_bpm                                              as garmin_max_hr_bpm,
       case
           when r.indoor then 'treadmill'
           when p.rest_days is null or p.rest_days < p.rest_days_min
               then 'no resting heart rate'
           when p.hr_max_bpm is null
               then 'no max heart rate'
           when p.hr_max_bpm < p.hr_max_min or p.hr_max_bpm > p.hr_max_max
               then 'implausible max HR'
           when e.valid_windows is null
               then 'no steady window'
           when e.valid_windows < e.min_windows
               then 'not enough steady windows'
       end                                                       as skipped_reason
  from runs r
  join per_run p using (activity_id)
  left join per_run_estimate e using (activity_id)
 where r.start_time_local is not null;

create unique index fitness_estimate_activity_id_idx
    on fitness_estimate (activity_id);
```

`CONCURRENTLY` needs that unique index, exactly as `run_hr_drift` has one.

#### 6.3 `fitness_trend` — per day, a plain view

Small (one row per day since the first estimate), so it is a view over the
materialized one, not a second matview:

```sql
create view fitness_trend as
with days as (
    select generate_series(
               coalesce((select min(local_date) from fitness_estimate),
                        (now() at time zone analysis_tz())::date),
               (now() at time zone analysis_tz())::date,
               interval '1 day'
           )::date as date
),
per_day as (
    select d.date,
           count(f.activity_id)                                        as estimates,
           percentile_cont(0.5) within group (order by f.vo2max_est)   as median_vo2max_est
      from days d
      left join fitness_estimate f
        on f.local_date between d.date - (analysis_cfg('fitness_trend_window_days')::int - 1)
                            and d.date
       and f.vo2max_est is not null
     group by d.date
)
select date,
       estimates,
       round(median_vo2max_est::numeric, 1) as median_vo2max_est,
       case when estimates >= analysis_cfg('fitness_trend_min_runs')
            then round(median_vo2max_est::numeric, 1) end         as trend_vo2max_est
  from per_day;
```

`trend_vo2max_est` is NULL below `fitness_trend_min_runs` — the "never a number from
fewer than M runs" rule, enforced in one place.

#### 6.4 Comments and grants

Every column of both relations gets a `comment on column` naming its formula and its
unit (the Phase 4 rule), including `vo2max_est`'s wording: *"an estimate from the ACSM
running equation and Swain's %HRR ≈ %VO2R, not a measurement; median of the run's
valid 60-second windows."* Then:

```sql
grant select on fitness_estimate to grafana_ro;
grant select on fitness_trend to grafana_ro;
```

---

### 7. The oracle

`tests/test_fitness_oracle.py`, in the shape of `tests/test_views_oracle.py`:

* **generate** — a fixed seed, ~120 days ending **today**, with 60+ nights of resting
  HR (so the 7-day median always exists), 130+ outdoor runs with 5-second samples, and
  the edge cases that break a formula: treadmill runs, runs with no altitude, a window
  with a GPS cliff (grade 0.4), a window at 0.50 and one at 0.90 %HRR, a run with 4
  valid windows and one with 5, a run whose HR_max comes from itself, and a run with a
  config override.
* **recompute** — the same three equations and every filter of §4, written a second
  time in Python, with no SQL in common. Compared row by row with `fitness_estimate`
  and `fitness_trend`.
* **the broken formula** — the oracle takes a `formula` argument; one test swaps the
  ACSM coefficient `0.9` for `0.8` and asserts the comparison *fails*, so the oracle
  cannot pass by agreeing with itself.

---

### 8. The dashboard panel

One panel added to `garmin-runs`, title **`Fitness estimate (VO₂, est.)`**, type
`timeseries`, `id: 6`, `gridPos: {h: 8, w: 24, x: 0, y: 26}` (below Recent runs), unit
`none`, description: *"Estimated from the ACSM running equation and %HRR ≈ %VO2R over
the valid 60-second windows of each run. An estimate, not a measurement; the steady
line is the 28-day median."*

```sql
select (f.local_date::timestamp at time zone analysis_tz()) as time,
       f.vo2max_est                                        as "per run (est.)"
from fitness_estimate f
where (f.local_date::timestamp at time zone analysis_tz()) between $__timeFrom() and $__timeTo()
  and f.vo2max_est is not null
union all
select (t.date::timestamp at time zone analysis_tz()) as time,
       t.trend_vo2max_est                             as "28-day median (est.)"
from fitness_trend t
where (t.date::timestamp at time zone analysis_tz()) between $__timeFrom() and $__timeTo()
  and t.trend_vo2max_est is not null
order by 1
```

The macro rule holds: `$__timeFrom()` and `$__timeTo()` take no argument, because
Grafana ends a macro argument at the first `)`. The expression is converted to
`timestamptz` with `analysis_tz()` before it is compared, so a daily point sits at
local midnight. Per-run points are drawn as points, the median as a line, with a
per-run colour override on the first series only (no threshold numbers in the JSON).

---

## Part B — the weekly summary

### 9. When it is sent

| Key | Default | Meaning |
|---|---|---|
| `WEEKLY_SEND_AT` | `18:00` | first attempt, **Sunday**, local time from `analysis_config_text` |
| `WEEKLY_CHECK_EVERY_MIN` | `15` | retry spacing inside the window |
| `WEEKLY_LAST_ATTEMPT` | `21:00` | last check that may still send |
| `WEEKLY_WINDOW_END` | `21:15` | last check; also the alert's deadline |
| `WEEKLY_DASHBOARD_URL` | `http://192.168.0.244:3000/d/garmin-runs` | `data.url` on the push |

Ticks: 18:00, 18:15 … 21:15 (14 checks). The decision table is Phase 6's, with
"have sleep" replaced by "the week has data":

1. a `weekly_log` row for this ISO week is `sent` → `already_sent`;
2. `now > WEEKLY_WINDOW_END` → `gave_up`;
3. `now > WEEKLY_LAST_ATTEMPT` → `gave_up` (and the row is marked, if it was `failed`);
4. otherwise → `send` (or retry a `failed` attempt). No "waiting" state: unlike sleep,
   a week's data is already in the database by Sunday evening.

**The week is the ISO week that is ending**: `week_start` is the Monday of the Sunday's
own ISO week (`today − (isoweekday − 1)`, and Sunday's `isoweekday` is 7, so
`today − 6`), `week_end = week_start + 6 = today`. `weekly_log.week_start` is the
primary key, so "once per week" is the same shape as "once per day" in Phase 6.

**Scheduler.** `serve()` currently carries two deadlines (the hourly cycle and the
morning window). Adding a third by copying the morning parameters would duplicate the
loop, so it becomes a list of tracks:

```python
@dataclass(frozen=True)
class Track:
    name: str                                  # "cycle" | "morning" | "weekly"
    next_due: Callable[[datetime], datetime]   # the next instant this track wants
    job: Callable[[], Any]
```

`serve(..., extra_tracks=(...))` picks the earliest `next_due` each iteration, runs
that job, and recomputes. The existing `morning=`/`morning_schedule=`/`on_morning=`
arguments stay, building a `Track` internally, so **every Phase 6 `serve` test passes
unchanged**. `next_weekly(now, schedule)` is pure: the next Sunday tick strictly after
`now`, or next Sunday's 18:00 when the window is over.

**DST.** 18:00 and 21:15 exist on every Sunday in both directions (the transitions are
at 02:00), so the ticks are wall-clock steps like the morning window's. The only thing
the season changes is the **absolute epoch** the deadline gauge carries: 21:15 is
05:15 UTC the next day in PST and 04:15 UTC in PDT. That epoch is pinned in
`tests/test_weekly_schedule.py` and in the promtool cases (§12).

**Overlap.** The same single loop and the same advisory lock as every other job: a
weekly check that is due while a cycle runs is served after it (and the cycle's slot is
counted as skipped, exactly as Phase 6 documented); a weekly check whose lock is held
by a hand-run `backfill` logs `skipped 18:00 (another collector job holds the lock)` and
waits for the next tick.

### 10. The facts

`collector/weekly/facts.py`, one query, views only:

```sql
with bounds as (
    select %(week_start)s::date          as week_start,
           %(week_start)s::date + 6      as week_end
)
select b.week_start,
       b.week_end,
       coalesce(v.runs, 0)                    as runs,
       coalesce(v.distance_km, 0)             as distance_km,
       coalesce(v.outdoor_km, 0)              as outdoor_km,
       coalesce(v.treadmill_km, 0)            as treadmill_km,
       prev.avg_km                            as previous_4w_avg_km,
       longest.activity_id                    as longest_activity_id,
       longest.distance_km                    as longest_km,
       longest.avg_pace_s_per_km              as longest_pace_s_per_km,
       longest.indoor                         as longest_indoor,
       t.acute_load, t.chronic_load, t.acwr,
       rd.load_light,
       sl.nights                              as sleep_nights,
       sl.avg_hours,
       sl.avg_ratio,
       c.bed_sd_min,
       h.week_mean_ms,
       h.previous_week_ms,
       h.low_ms,
       h.high_ms,
       h.band,
       f.trend_vo2max_est                     as fitness_est,
       f.four_weeks_ago                       as fitness_4w_ago,
       (now() at time zone analysis_tz())::date as local_today
from bounds b
left join weekly_volume v       on v.week_start = b.week_start
left join lateral (
    select avg(p.distance_km) as avg_km
      from weekly_volume p
     where p.week_start between b.week_start - 28 and b.week_start - 7
) prev on true
left join lateral (
    select ro.activity_id, ro.distance_km, ro.avg_pace_s_per_km, ro.indoor
      from runs_overview ro
     where ro.local_date between b.week_start and b.week_end
     order by ro.distance_km desc nulls last
     limit 1
) longest on true
left join training_load    t  on t.date  = b.week_end
left join readiness_daily  rd on rd.date = b.week_end
left join lateral (
    select count(*) filter (where s.total_s is not null) as nights,
           avg(s.total_s) / 3600.0                       as avg_hours,
           avg(s.total_ratio)                            as avg_ratio
      from sleep_vs_baseline s
     where s.date between b.week_start and b.week_end
) sl on true
left join sleep_consistency c on c.date = b.week_end
left join lateral (
    select x.week_mean_ms,
           (select y.week_mean_ms from hrv_vs_baseline y
             where y.date = b.week_start - 1)                      as previous_week_ms,
           x.base_mean_ms - analysis_cfg('readiness_hrv_yellow_sd') * x.base_sd_ms as low_ms,
           x.base_mean_ms + analysis_cfg('readiness_hrv_yellow_sd') * x.base_sd_ms as high_ms,
           x.band
      from hrv_vs_baseline x
     where x.date = b.week_end
) h on true
left join lateral (
    select y.trend_vo2max_est,
           (select z.trend_vo2max_est from fitness_trend z
             where z.date = b.week_end - 28)                        as four_weeks_ago
      from fitness_trend y
     where y.date = b.week_end
) f on true;
```

One row, always — every optional part is a `left join lateral … on true`, so a week
with no runs still produces a facts row full of NULLs rather than no row at all.

`readiness_daily.load_light` at `week_end` is read rather than recomputed: the Phase 4.1
guard ("too little recent training to compare") lives in one place, and the weekly
message must not invent a second copy of it.

### 11. The template

Title ≤ 40 characters, **five** lines ≤ 70 each, verdict word `Week`:

```
Week {iso_week} · {distance_km} km
{runs} runs, {distance_km} km ({±delta} on your 4-week average).
{outdoor_km} km outdoor, {treadmill_km} km treadmill; longest {longest_km} km.
Load ...
Sleep ...
HRV ..., fitness est. ...
```

Line by line, with every branch:

| Line | Present | Missing / not rated |
|---|---|---|
| 1 | `{runs} runs, {km} km ({delta} on your 4-week average).` — `delta` is `+1.2` / `−0.8` / `level with`, and `(first week on record)` when there is no 4-week average | `No runs this week.` |
| 2 | `{outdoor} km outdoor, {treadmill} km treadmill; longest {km} km.` | omitted when there were no runs |
| 3 | `Load {acwr} at week end — above your {yellow} line.` / `… above your {red} red line.` / `… comfortably under {yellow}.` | `Load not rated: too little recent training.` · `Load not rated: no data yet.` |
| 4 | `Sleep {h} h a night ({pct} of usual), bedtime SD {sd} min.` · without a baseline: `Sleep {h} h a night, no baseline yet.` | `No sleep recorded this week.` |
| 5 | `HRV {ms} ms ({±delta} on last week, {inside/below/well below} {low}–{high}); fitness est. {est} ({±delta} in four weeks).` · with either half missing: `HRV {ms} ms, {inside/below} {low}–{high}.` / `Fitness est. {est}.` / `Fitness est.: not enough steady runs yet.` | `No HRV and no fitness estimate yet.` |

Title examples: `Week 47 · 32.4 km` (17), `Week 47 · no runs` (17).

The week number is `week_start.isocalendar()[1]`, computed in Python, **not** read from
`weekly_volume.iso_week`: a week with no runs has no row in that view, and the title
still has to name the week.

#### 11.1 Worked example — a normal week

The week is the one ending **Sunday 2026-11-22**, ISO week 47 (`week_start`
2026-11-16). Sources: `weekly_volume` for 2026-W47 (`runs=5, distance_km=32.4, outdoor_km=30.4,
treadmill_km=2.0`), the four previous weeks averaging 28.3 km, the longest run
`runs_overview` 12.0 km, `training_load` at week end `acwr=1.42`,
`readiness_daily.load_light='green'`, `sleep_vs_baseline` over the week
(`avg_hours=7.3, avg_ratio=0.96`), `sleep_consistency.bed_sd_min=42`,
`hrv_vs_baseline` at week end (`week_mean_ms=41, previous_week_ms=39,
low_ms=33, high_ms=48, band='green'`), `fitness_trend` at week end
(`trend_vo2max_est=52.4`, four weeks ago `51.2`).

The 52.4 is a 28-day median, so it is not comparable with §5's single run (57.55, two
days later, week 48): the median of a noisy series sits below its high points, which is
exactly why the message quotes the median and the panel draws both.

```
title: Week 47 · 32.4 km
body:
5 runs, 32.4 km (+4.1 on your 4-week average).
30.4 km outdoor, 2.0 km treadmill; longest 12.0 km.
Load 1.42 at week end — above your 1.3 line.
Sleep 7.3 h a night (96% of usual), bedtime SD 42 min.
HRV 41 ms (inside 33–48); fitness est. 52.4, up 1.2 in four weeks.
```

That last line is the **second** form, not the first, and that is the point. `_fit` (the
Phase 6 idea, reused) tries these in order and takes the first that fits, so a number
is only dropped when there is no shorter way to say it:

| # | Form | Length |
|---|---|---|
| 1 | `HRV 41 ms (+2 on last week, inside 33–48); fitness est. 52.4 (+1.2 in four weeks).` | 82 ✗ |
| 2 | `HRV 41 ms (inside 33–48); fitness est. 52.4, up 1.2 in four weeks.` | 66 ✓ |

With no fitness estimate the chain ends at `HRV 41 ms (inside 33–48).` (26).

#### 11.2 Worked example — a week with no runs

```
title: Week 47 · no runs
body:
No runs this week.
Load not rated: no data yet.
Sleep 7.1 h a night (94% of usual), bedtime SD 55 min.
HRV 44 ms (up 5, inside 33–48); fitness est.: too few runs.
```

Four lines: the missing run lines collapse into one sentence rather than three
"nothing" lines, and the fitness half says `too few runs` — the long
`not enough steady runs yet` would push the line to 86 characters.

### 12. Reuse, and the small refactors it needs

| Phase 6 piece | Reused as | What changes |
|---|---|---|
| `guard.check` | the weekly's number/verdict/length check | a new optional `verdict: VerdictWords` parameter. Default `None` builds the four-light words exactly as today, so every Phase 6 test passes unchanged |
| `guard.canonical_numbers` | unchanged | — |
| `llm.reword` | the weekly's reword | a new optional `system_prompt` parameter (the weekly's rules say "the summary starts with the word Week"), default = today's text |
| `llm.assert_local_model` / `assert_local_url` | unchanged | the cloud and off-LAN refusals apply to the weekly for free |
| `notify.send` | the push | a new optional `group` parameter (`garmin-briefing` default, `garmin-weekly` for the weekly), which sets both `data.group` and `data.push["thread-id"]` |
| `run.decide` | the weekly's decision | the weekly needs its own four-line version (no "sleep" branch), so `weekly/run.py` has `decide` with the same shape and its own tests |
| `db.claim_briefing` / `finish_briefing` / `read_briefing_row` | the weekly's log | generalised to `claim_log_row(conn, table, key, *, force=False)` etc. over a whitelist of two tables; `claim_briefing(conn, day, *, force=False)` becomes a wrapper, so nothing at the call sites changes |
| `serve()` | the weekly's deadline | the `Track` list of §9; `morning=` stays as a compatibility argument |
| `Metrics.restore_briefing` | the weekly's restore | `restore_weekly(WeeklyMetrics)` with the same "the log is the counter" logic |
| `monitoring/garmin-rules.yml` | `GarminWeeklyMissed` | the corrected Phase 6 shape: `time() > deadline and on() last_weekly < window_start` |

`Verifier` for the "unchanged" promise: `tests/test_briefing_*.py` are not edited by
this phase, and the plan's verify batch 1 runs them in the container.

### 13. CLI

`python -m collector weekly [--week YYYY-MM-DD] [--dry-run] [--no-llm] [--force]`

| Flag | Effect |
|---|---|
| `--week` | the Sunday (or any day of the ISO week) to summarise; default = today's week. Sending a week that is not the current one also needs `--force` |
| `--dry-run` | print the facts, the template, the model's text, the verdict and what would be sent; send nothing, write nothing |
| `--no-llm` | skip the model even when `BRIEFING_LLM_MODEL` is set |
| `--force` | ignore the once-per-week rule (still logged) |

Exit codes and the lock behave exactly like `briefing`: `0` sent or nothing to do, `1`
failed or config error, `2` usage, and an immediate `BUSY_MESSAGE` if a cycle holds the
advisory lock.

---

## 14. Metrics, rules, config

### 14.1 Metrics

| Metric | Type | Labels | Restored from |
|---|---|---|---|
| `garmin_last_weekly_timestamp_seconds` | gauge | – | `max(sent_at) from weekly_log where status='sent'` |
| `garmin_weekly_window_start_timestamp_seconds` | gauge | – | computed: this Sunday's 18:00 local, epoch |
| `garmin_weekly_deadline_timestamp_seconds` | gauge | – | computed: this Sunday's 21:15 local, epoch |
| `garmin_weeklies_sent_total` | counter | `source=template\|llm` | `count(*) group by source` |
| `garmin_weekly_llm_fallbacks_total` | counter | `reason=timeout\|http\|conn\|parse\|empty\|length\|number\|light\|refused` | rows with `error like 'llm:%'` |
| `garmin_weekly_llm_duration_seconds` | gauge | – | newest `llm_ms` |
| `garmin_weekly_checks_total` | counter | `result=sent\|already_sent\|gave_up\|failed\|skipped_busy\|skipped_overrun` | not persisted (a liveness signal, as in Phase 6) |

The two label sets are `BRIEFING_SOURCES` and `BRIEFING_FALLBACK_REASONS` reused by
name — same values, one definition, so a new fallback reason is added in one place.
The briefing's labels are untouched: a dashboard that says `garmin_briefings_sent_total`
keeps meaning exactly what it meant.

### 14.2 Rule

```yaml
      # The week is a Sunday-evening promise, checked the same way as the morning
      # briefing: two epochs the collector publishes, so PromQL never needs a zone.
      - alert: GarminWeeklyMissed
        expr: |
          (time() > garmin_weekly_deadline_timestamp_seconds)
            and on()
          (garmin_last_weekly_timestamp_seconds < garmin_weekly_window_start_timestamp_seconds)
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "No Garmin weekly summary this week"
          description: "Check 'docker compose logs scheduler | grep weekly' on .227: a failed HA push, a week with no data, or a stopped scheduler."
```

Four `promtool test rules` cases, the geometry of a real Sunday (18:00 → +3 h → 21:00
last attempt → 21:15 deadline, i.e. offsets 0, 10800, 11700, evaluated at 21:30 =
12600):

| Case | Offsets used | Expected |
|---|---|---|
| sent Sunday 18:05 (offset 300), evaluated 21:30 | window start 0, deadline 11700, last 300 | quiet |
| the same, shifted an hour (the DST season's absolute epochs) | window start 3600, deadline 15300, last 3900, evaluated 16200 | quiet |
| not sent at all (last week's send, offset −82800) | window start 0, deadline 11700, last −82800 | fires |
| evaluated Sunday 17:00, before the window | window start 3600, deadline 15300, last −82800, evaluated 2520 | quiet |

### 14.3 Config keys

`analysis_config` (numbers a view computes with — all 21 in §6.1). Environment (timing,
HTTP, model — the Phase 6 split, for the same reason: nothing in a view reads them):

| Env key | Default |
|---|---|
| `WEEKLY_SEND_AT` | `18:00` |
| `WEEKLY_CHECK_EVERY_MIN` | `15` |
| `WEEKLY_LAST_ATTEMPT` | `21:00` |
| `WEEKLY_WINDOW_END` | `21:15` |
| `WEEKLY_DASHBOARD_URL` | `http://192.168.0.244:3000/d/garmin-runs` |

Everything else — `HA_URL`, `HA_TOKEN`, `HA_NOTIFY_SERVICE`, `BRIEFING_LLM_*` — is
reused as-is; the weekly talks to the same Ollama and the same phone.

---

## 15. Tests

### 15.1 The rule that every new function runs for real

Phase 6 shipped a crash in `refresh_sleep_stage` that no fake could have caught (a
frozen dataclass was mutated). Each new function therefore has a test that calls *it*,
not a fake of its neighbours:

| Function | Called for real by |
|---|---|
| `fitness_estimate` / `fitness_trend` | `tests/test_fitness_views.py` (hand-computed windows, live) and `tests/test_fitness_oracle.py` (multi-month, live) |
| `weekly.facts.gather` | `tests/test_weekly_live.py` against the real views, on a fixture that ends **today** |
| `weekly.facts.*` formatters | `tests/test_weekly_facts.py`, and again through `render` in `tests/test_weekly_message.py` |
| `weekly.message.render` | every combination in `tests/test_weekly_message.py` |
| `weekly.run.decide / prepare / weekly / run_once` | `tests/test_weekly_run.py` drives the real `weekly()` with an in-memory log and a stub HA server — the same shape Phase 6 uses, plus one end-to-end case that runs `run_once` against the live database (`tests/test_weekly_live.py`) |
| `weekly.run` + real HTTP | `run_once` with `StubServer` for both Ollama and HA, asserting the bodies |
| `serve.Track` / `next_weekly` / `weekly_window_epochs` | `tests/test_weekly_schedule.py`, and `tests/test_serve.py` for the loop |
| `db.claim_log_row` / `finish_log_row` / `read_log_row` | `tests/test_weekly_live.py` (real Postgres, two callers) and the existing `tests/test_briefing_live.py` unchanged |
| `metrics.restore_weekly`, the seven gauges/counters | `tests/test_metrics.py` against a real `CollectorRegistry` in the container |

The frozen-dataclass lesson is applied literally: `WeeklyResult`, `WeeklyFacts`,
`WeeklyMessage` and `Track` are frozen, and every one of them is constructed in a test
that reads its fields back.

### 15.2 Fitness tests

`tests/test_fitness_views.py` (live):

* the §5 worked example, window by window (57.68 / 52.37) and the run's median (57.55);
* each §4 filter with a case **just inside** and **just outside**: 10 vs 9 samples,
  span 55 vs 45 s, distance 120 vs 40 m, grade 0.14 vs 0.16, CV 0.04 vs 0.06, HR range
  7 vs 9, speed 1.6 vs 1.4 m/s, %HRR 0.60 vs 0.50;
* `fitness_hr_max_bpm = 0` → derived from the data; set to 180 → used verbatim;
* implausible HR_max (140, 220) → `skipped_reason = 'implausible max HR'`, no number;
* treadmill → `'treadmill'`; 4 valid windows → `'not enough steady windows'`;
* `fitness_trend.trend_vo2max_est` is NULL with 2 estimates and non-NULL with 3;
* a run whose date is *today* is included (the fixture rule from the brief).

### 15.3 Weekly tests

* `tests/test_weekly_message.py`: the matrix of runs present/absent × load rated/guarded/
  missing × sleep present/absent × HRV present/absent × fitness present/absent — 48
  combinations, title ≤ 40, ≤ 5 lines, ≤ 70 characters, and no `None`/`nan`;
* `tests/test_weekly_facts.py`: row → facts, the delta formatting (`+4.1`, `−0.8`,
  `level with`, `first week on record`), and every NULL combination;
* `tests/test_weekly_schedule.py`: the 14 ticks, `next_weekly` inside/after the window,
  the 21:15 give-up, the ISO week that is ending (a Sunday maps to the Monday six days
  earlier; a Monday maps to itself), and both DST Sundays with their epochs;
* `tests/test_weekly_run.py`: `already_sent`, `gave_up`, `send`, `retry`, `busy`, a
  failed push recorded and retried, `--force` re-sending, `--no-llm`, `--dry-run`
  sending nothing, and the guard rejecting a model that changed a number in a *weekly*
  message (the `VerdictWords` refactor);
* `tests/test_weekly_live.py`: the facts from the real views on a fixture ending today,
  the claim under two callers, a `sending` row going stale, and `grafana_ro` unable to
  read `weekly_log`;
* `tests/test_alerts.py`: `GarminWeeklyMissed` present, comparing against the window
  start, with no time zone in the expression;
* `tests/test_serve.py`: three tracks, the weekly running on its Sunday, a cycle
  swallowing a weekly tick counted as `skipped_overrun`, and every Phase 6 case
  unchanged.

### 15.4 Dashboard tests

`tests/test_dashboard_sql_live.py` already walks every panel; the new panel is covered
by it automatically (macros expanded Grafana's way, run as `grafana_ro`, must return
rows). `tests/test_dashboards.py` gains: the panel reads only `fitness_estimate` and
`fitness_trend`, its SQL contains no bare `date` comparison, and its title contains
`est.`.

---

## 16. `docs/PHASE7_VERIFY.md` — the batches

1. **Build and migrate** — `docker compose build`, `docker compose run --rm collector
   migrate` ⇒ `migrate: applied=2 skipped=8`.

   **This is the one place the plan disagrees with the brief**, which expected
   `applied=1 skipped=8`. The work is two things — the fitness views and the weekly log —
   and every other phase kept one concern per migration file (`006` the load guard, `007`
   `runs_overview`, `008` `briefing_log`). If you would rather see a single `009`, say so
   and they merge into it; nothing else changes.

   Then
   `select count(*) from analysis_config where key like 'fitness_%';` ⇒ `21`
   and `select has_table_privilege('grafana_ro','weekly_log','select');` ⇒ `f`.
2. **Container suite** — the Phase 5/6 command plus the new mounts ⇒
   `Ran … tests`, `OK (skipped=2)`, and `grep` proving the fitness and weekly live
   modules ran rather than skipped.
3. **The estimate on your real history** — the numbers §5 promised. A freshly
   migrated `fitness_estimate` is empty (nothing has refreshed it yet), so build it first
   and only then measure:

   ```bash
   docker compose run --rm collector refresh-views --force
   ```


   ```bash
   docker compose exec -T db psql -U garmin -c "
     select count(*) filter (where vo2max_est is not null) as with_estimate,
            count(*)                                        as runs,
            round(percentile_cont(0.5) within group (order by vo2max_est)::numeric, 1) as median,
            round(min(vo2max_est)::numeric, 1) as min,
            round(max(vo2max_est)::numeric, 1) as max,
            round(stddev_samp(vo2max_est)::numeric, 1) as sd
       from fitness_estimate;"
   docker compose exec -T db psql -U garmin -c "
     select skipped_reason, count(*) from fitness_estimate group by 1 order by 2 desc;"
   docker compose exec -T db psql -U garmin -c "
     select max_hr_bpm, count(*) from fitness_estimate
      where vo2max_est is not null group by 1 order by 2 desc limit 5;"
   ```

   Expected shape: 200–400 runs of 465 with an estimate, a median between 40 and 60,
   a standard deviation of several units (the spread is the honest answer to "how
   noisy is it"), and **one or two HR_max values** — if the derived number is 172, the
   fallback is working; if it is 201, set `fitness_hr_max_bpm` and say so.
4. **The oracle** — `… -m unittest tests.test_fitness_oracle -v` ⇒ the comparison
   passes, and the deliberately broken variant fails.
5. **`weekly --dry-run --no-llm`** for the current week ⇒ facts, the template, and
   `would send:` with nothing sent.
6. **`weekly --dry-run`** with the model ⇒ the same plus `verdict=ok`, timed.
7. **One real send** — `docker compose run --rm collector weekly --force` ⇒ exit 0, the
   push on the phone, and
   `select week_start, status, source, attempts from weekly_log order by week_start desc limit 3;`.
8. **The dashboard** — copy `grafana/dashboards/garmin-runs.json` to `.244` (from your
   desktop), restart Grafana, confirm the panel renders and that its last point is the
   same number as `select trend_vo2max_est from fitness_trend order by date desc limit 1;`.
9. **The rule on `.244`** — `scp` the two rule files, `promtool check config`,
   `promtool test rules` inside the image ⇒ `SUCCESS: 7 rules found`, `curl -X POST
   http://localhost:9091/-/reload`, and `GarminWeeklyMissed` inactive after a send.
10. **Rollback** — the reverse of everything: restore the rule files and
    `garmin-runs.json`, `drop materialized view fitness_estimate cascade;`,
    `drop table weekly_log;`, and remove the five env keys.

---

## 17. UNCONFIRMED

| What | Why | How it settles |
|---|---|---|
| UNCONFIRMED — the derived HR_max on your history is a sensible number | I cannot see your data; the fallback takes the highest `max_hr_bpm` of 365 days, which one bad run can inflate | verify batch 3 prints it; if it is above 195 or below 160, set `fitness_hr_max_bpm` |
| UNCONFIRMED — the estimate's spread is small enough to be a *trend* | the plan's honest claim is only that it is computable; §5 shows it is noisy by construction | batch 3's `sd` and the panel over the full history |
| UNCONFIRMED — GPS altitude is good enough for the grade term | Treadmill runs are excluded, but a hilly run's barometric-vs-GPS altitude is not something this repo records | batch 3's `skipped_reason` counts: many `no steady window` rows would mean the grade filter is too strict |
| UNCONFIRMED — `promtool test rules` accepts the weekly case offsets | the same harness as Phase 3/6, and I cannot run promtool here | batch 9 |
| UNCONFIRMED — the phone groups the weekly under its own thread | `thread-id` is what iOS uses and `group` what Android uses; both are sent | batch 7 |
| UNCONFIRMED — Grafana renders a `union all` panel with two different series names | standard, but unverified without a browser | batch 8 |
| UNCONFIRMED — 21 `analysis_config` keys is not too many | each is a threshold a reader may want to change; the alternative is worse (magic numbers in SQL) | your call in review |

## 18. Questions for you

1. **D1 — the method.** ACSM running equation + Swain's %HRR ≈ %VO₂R is the
   best-founded pair I know that needs nothing but speed, grade and heart rate. The
   alternative (Daniels' VDOT from a race performance) needs a race we do not store.
   Confirm the method, or name the one you would rather see?
2. **D2 — `fitness_hr_max_bpm`.** I default it to **0 = derive** (and refuse the run
   when the derived value is outside 150–210). Better to default it to a fixed number
   we pick together after batch 3 prints yours?
3. **D3 — the trend's minimum.** `fitness_trend_min_runs = 3` estimates inside 28 days
   before a trend number appears. Your spec says "never a number from fewer than M
   runs" — is 3 the M you want?
4. **D4 — five lines.** The weekly has six items and five lines, so line 5 carries HRV
   **and** the fitness estimate. Keep that, or drop one item (the longest run is the
   weakest of the six)?
5. **D5 — the weekly's label in the guard.** The message's first line is the bare word
   `Week`, and the four readiness verdicts (`ready`/`caution`/`rest`/`unknown` and their
   colours) are forbidden anywhere in it. Fine?
6. **D6 — a materialized `fitness_estimate`.** It aggregates every sample of every run.
   On your history that is ~86k sample rows and a refresh well under a second, but it
   does mean the estimate is only as fresh as the last normalize. Acceptable, or would
   you rather it were a plain view (slower panels, always fresh)?

## 19. What I will not be able to verify

No network, no SSH, no Postgres, no Grafana, no Ollama, no phone. So: every number in
§16's batches 3–9, the real HR_max, whether the estimate's spread is useful on your
history, `promtool`'s verdict on the new rule, the panel actually rendering, and the
weekly message arriving on a Sunday evening are all yours to observe. What I can verify
here is the arithmetic (an oracle and hand-computed windows), the template, the guard,
the scheduling arithmetic across DST, the request shapes against stub servers, and — with
`GARMIN_TEST_PG=1` — the views and the dedupe against real Postgres. I will not report
the phase as done before the live tests pass against a real database.

---

## 20. Implementation notes (written after the build)

Five things changed while implementing, all of them small and all of them in the
direction of the approved plan:

1. **The grade is a least-squares slope** (review, 2026-11-27). The smoothed
   first-minus-last first implemented here read a straight 1.67 % ramp as 1.53 %
   (the smoothed ends were averaged with a neighbour, the distances were not) and
   that 8 % bias was accepted as a "constant". It is now
   `regr_slope(altitude_m, distance_m)` over the window: signed, exact on a straight
   ramp, every sample weighs in, so one GPS altitude step cannot make a cliff. §5's
   window is again 0.25 m / 15 m = 0.016667 → **57.7**, the downhill one **50.1**,
   and the oracle computes the same slope independently (`ls_slope`).
2. **The weekly's title and the number check.** The model is given the *body*, so the
   guard compares its reply against the body alone (`Message(title=VERDICT_WORD,
   lines=template.lines)`). Comparing against the title as well would demand the week
   number and the kilometres, which the reply's first line is not allowed to print.
3. **Line 5 of the template** comes out as
   `HRV 41 ms (inside 33–48); fitness est. 52.4 (up 1.2 in four weeks).` (67 chars).
   The two longer forms are 86 and 73 and are rejected by `_fit`, exactly as §11.1
   predicted. With no HRV the line starts `No HRV; ` instead of vanishing.
4. **`log_row` over two tables.** `db.claim_briefing`/`finish_briefing`/`read_briefing_row`
   became thin wrappers over `claim_log_row`/`finish_log_row`/`read_log_row` and a
   `LOG_TABLES` whitelist. `BriefingRow` and `BriefingMetrics` are now aliases of
   `LogRow`/`LogMetrics`, so every Phase 6 call site and test is unchanged.
5. **`serve()` grew a `Track`** carrying its own `on_outcome`/`on_skipped`, so the
   weekly arrives as one `extra_tracks` entry and the Phase 6 `morning=` arguments
   keep working. `tests/test_serve.py`'s 22 Phase 6 tests pass untouched; the five new
   ones drive the weekly track through the same fake clock.

Also worth knowing when reading the diff: `fitness_estimate` holds a row for **every
run**, including those with no estimate (`skipped_reason` says why), because that is
what verify batch 3 counts; the panel filters `vo2max_est is not null`.
