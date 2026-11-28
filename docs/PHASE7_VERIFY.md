# Phase 7 — verification

Branch `phase-7-fitness-weekly`. Run from `~/projects/garmin` on **`.227`** unless a
batch says `.244`. Everything here is unverified by the assistant (no network, no
SSH, no Postgres, no Grafana, no Ollama, no phone here).

## 1. Build and migrate

```bash
docker compose build
docker compose run --rm collector migrate
```

Expected: `migrate: applied=2 skipped=8`.

```bash
docker compose exec -T db psql -U garmin -c "
  select count(*) from analysis_config where key like 'fitness_%';"     # 22
docker compose exec -T db psql -U garmin -c "
  select has_table_privilege('grafana_ro','weekly_log','select');"      # f
docker compose exec -T db psql -U garmin -c "
  select has_table_privilege('grafana_ro','fitness_estimate','select');" # t
```

## 2. The container suite

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 collector python -m unittest 2>&1 | tail -3
```

Expected: `OK (skipped=2)` — only `tests.test_fit.FitAvailabilityTests`. The live
modules (`test_fitness_views`, `test_weekly_live`, `test_views_live`,
`test_views_oracle`, `test_db_live`, `test_briefing_live`, `test_dashboard_sql_live`)
must have **run**, not skipped:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 collector \
  python -m unittest tests.test_fitness_views tests.test_weekly_live -v 2>&1 | tail -30
```

The oracle case that matters is `OracleTests::test_a_broken_formula_fails_the_oracle`
(it must pass, i.e. the wrong coefficient must disagree) and
`OracleTests::test_the_view_agrees_with_the_independent_recomputation`.

## 3. The estimate on your real history

```bash
docker compose run --rm collector refresh-views --force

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
  select activity_id, local_date, garmin_max_hr_bpm
    from fitness_estimate
   where garmin_max_hr_bpm is not null
   order by garmin_max_hr_bpm desc limit 5;"

docker compose exec -T db psql -U garmin -c "
  select extract(year from local_date)::int as year,
         count(*) filter (where vo2max_est is not null) as with_estimate,
         count(*) as runs
    from fitness_estimate group by 1 order by 1;"
```

What to look at:

* **the HR_max in use** — `select distinct hr_max_bpm from fitness_estimate where
  vo2max_est is not null;` should be one or two numbers. The derive rule takes the
  *second* highest `runs.max_hr_bpm` over the whole history, so a single spike cannot
  move it. If the result is outside 150–210 every run says `implausible max HR`: set
  `fitness_hr_max_bpm` (`update analysis_config set value = 185 where key =
  'fitness_hr_max_bpm';`) then `refresh-views --force`.
* **the spread** — `sd` is the honest answer to "is this a trend?". Expect several
  units; the panel's 28-day median is the readable part.
* **the top five max HRs** — if the second-highest looks like a cadence-lock spike
  (a run whose `avg_hr_bpm` was normal), set `fitness_hr_max_bpm` by hand.
* **per-year counts** — 2023 should not be empty: the derive rule deliberately uses
  the whole history rather than an as-of window.

### 3b. The window funnel

The query that says *which* filter is eating your runs. Run it, then relax the one
that matters and `refresh-views --force`:

```bash
docker compose exec -T db psql -U garmin -P pager=off -c "
with cfg as (
    select analysis_cfg('fitness_warmup_s') as warmup_s,
           analysis_cfg('fitness_window_min_samples') as min_samples,
           analysis_cfg('fitness_window_span_s') as min_span_s,
           analysis_cfg('fitness_min_distance_m') as min_distance_m,
           analysis_cfg('fitness_speed_min_m_per_s') as speed_min,
           analysis_cfg('fitness_speed_max_m_per_s') as speed_max,
           analysis_cfg('fitness_grade_min') as grade_min,
           analysis_cfg('fitness_grade_max') as grade_max,
           analysis_cfg('fitness_speed_cv_max') as cv_max,
           analysis_cfg('fitness_hr_range_max_bpm') as hr_range_max,
           analysis_cfg('fitness_hrr_min') as hrr_min,
           analysis_cfg('fitness_hrr_max') as hrr_max
),
s as (
    select r.activity_id, r.indoor, r.local_date,
           floor(sm.t_s / 60)::int as window_no, sm.t_s, sm.hr_bpm,
           sm.speed_m_per_s, sm.distance_m, sm.altitude_m
      from runs r
      join run_samples sm on sm.activity_id = r.activity_id
),
w as (
    select activity_id, window_no, min(t_s) as t_first,
           max(t_s) - min(t_s) as span_s, count(*) as samples,
           count(altitude_m) as alt_samples, count(hr_bpm) as hr_samples,
           avg(hr_bpm) as hr, avg(speed_m_per_s) * 60 as speed_m_min,
           stddev_samp(speed_m_per_s) as speed_sd,
           max(hr_bpm) - min(hr_bpm) as hr_span,
           max(distance_m) - min(distance_m) as distance_m,
           (array_agg(altitude_m order by t_s))[1] as alt_first,
           (array_agg(altitude_m order by t_s desc))[1] as alt_last,
           bool_or(indoor) as indoor
      from s group by activity_id, window_no
)
select count(*) as all_windows,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)) as after_warmup,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)
                          and samples >= (select min_samples from cfg)
                          and span_s >= (select min_span_s from cfg)) as after_samples_span,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)
                          and alt_samples = samples and hr_samples = samples) as after_presence,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)
                          and alt_samples = samples and hr_samples = samples
                          and distance_m >= (select min_distance_m from cfg)) as after_distance,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)
                          and alt_samples = samples and hr_samples = samples
                          and distance_m >= (select min_distance_m from cfg)
                          and speed_m_min / 60 between (select speed_min from cfg) and (select speed_max from cfg)) as after_speed,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)
                          and alt_samples = samples and hr_samples = samples
                          and distance_m >= (select min_distance_m from cfg)
                          and speed_m_min / 60 between (select speed_min from cfg) and (select speed_max from cfg)
                          and (alt_last - alt_first) / nullif(distance_m, 0) between (select grade_min from cfg) and (select grade_max from cfg)) as after_grade,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)
                          and alt_samples = samples and hr_samples = samples
                          and distance_m >= (select min_distance_m from cfg)
                          and speed_m_min / 60 between (select speed_min from cfg) and (select speed_max from cfg)
                          and (alt_last - alt_first) / nullif(distance_m, 0) between (select grade_min from cfg) and (select grade_max from cfg)
                          and speed_sd / nullif(speed_m_min / 60, 0) <= (select cv_max from cfg)) as after_speed_cv,
       count(*) filter (where not indoor and t_first >= (select warmup_s from cfg)
                          and alt_samples = samples and hr_samples = samples
                          and distance_m >= (select min_distance_m from cfg)
                          and speed_m_min / 60 between (select speed_min from cfg) and (select speed_max from cfg)
                          and (alt_last - alt_first) / nullif(distance_m, 0) between (select grade_min from cfg) and (select grade_max from cfg)
                          and speed_sd / nullif(speed_m_min / 60, 0) <= (select cv_max from cfg)
                          and hr_span <= (select hr_range_max from cfg)) as after_hr_range
  from w;"
```

The last column (`after_hr_range`) should be a small multiple of the number of runs
with an estimate; a column that collapses tells you which filter to loosen in
`analysis_config` (`fitness_grade_min`, `fitness_speed_min_m_per_s`,
`fitness_hrr_min`, …) and `refresh-views --force` re-derives everything.

## 4. `collector weekly --dry-run --no-llm`

```bash
docker compose run --rm collector weekly --dry-run --no-llm
```

Expected: a header (`weekly <Monday>..<Sunday>: week=<n> source=template llm=no`), a
`facts:` line, `title: Week <n> · <km> km`, the template body, and
`would send: … (dry run, nothing sent)`. Nothing is written to `weekly_log`, no
advisory lock is held afterwards, and `psql -c "select * from weekly_log"` is empty.

## 5. `collector weekly --dry-run` (with the model)

```bash
docker compose run --rm collector weekly --dry-run
```

Expected: the same plus `llm: <ms> ms, <chars> chars, verdict=ok` — or
`verdict=rejected (<reason> <detail>)` if the model changed a number, in which case
the template is what would be sent. A wrong number never ships.

## 6. One real send

```bash
docker compose run --rm collector weekly --force
docker compose exec -T db psql -U garmin -c "
  select week_start, status, source, attempts, sent_at from weekly_log
   order by week_start desc limit 3;"
```

Expected: exit 0, the phone shows one message titled `Week <n> · <km> km`, tapping it
opens `http://192.168.0.244:3000/d/garmin-runs`, and the row is `sent`. A second
`weekly` (without `--force`) says `already_sent` and sends nothing.

## 7. The dashboard panel

From your desktop (`.244` is not reachable from `.227`):

```bash
scp ~/projects/garmin/grafana/dashboards/garmin-runs.json <you>@192.168.0.244:/opt/docker/monitoring/grafana/dashboards/
```

Then wait for the provider's 30 s `updateIntervalSeconds` (or restart Grafana) and
open `http://192.168.0.244:3000/d/garmin-runs`. The panel **Fitness estimate (VO₂,
est.)** sits below Recent runs: one point per run, one steady line, the y axis in
ml/kg/min. Check its last value:

```bash
docker compose exec -T db psql -U garmin -c "
  select date, trend_vo2max_est from fitness_trend order by date desc limit 1;"
```

Empty spans mean no estimate in the window; the line is absent until three runs are.

## 8. The rule on `.244`

From your desktop:

```bash
scp ~/projects/garmin/monitoring/garmin-rules.yml \
    <you>@192.168.0.244:/opt/docker/monitoring/prometheus/garmin-rules.yml
scp ~/projects/garmin/monitoring/garmin-rules.test.yml /tmp/
ssh -p 3142 alex@192.168.0.244
docker exec prometheus promtool check config /etc/prometheus/prometheus.yml   # SUCCESS: 7 rules
docker run --rm -v /tmp:/m --entrypoint /bin/promtool prom/prometheus:v3.5.0 \
    test rules /m/garmin-rules.test.yml                                       # SUCCESS
curl -X POST http://localhost:9091/-/reload
curl -s http://localhost:9091/api/v1/rules | grep -o 'GarminWeeklyMissed'
```

`GarminWeeklyMissed` must be `inactive` after a successful send. To prove the alert
path without waiting a week:

```bash
curl -s 'http://localhost:9091/api/v1/query?query=garmin_weekly_deadline_timestamp_seconds'
curl -s 'http://localhost:9091/api/v1/query?query=garmin_last_weekly_timestamp_seconds'
```

Both must exist, and the second must be ≥ the first after a send.

## 9. Rollback

```bash
docker compose exec -T db psql -U garmin -c "drop table if exists weekly_log;"
docker compose exec -T db psql -U garmin -c "drop materialized view if exists fitness_estimate cascade;"
docker compose exec -T db psql -U garmin -c "delete from analysis_config where key like 'fitness_%';"
docker compose exec -T db psql -U garmin -c "delete from schema_migrations where version in ('009_fitness','010_weekly');"
```

On `.244`, restore the previous `garmin-rules.yml` and `garmin-runs.json` from your
last tar backup, then reload Prometheus and restart Grafana.
