# Phase 9 verification — time in HR zones, and perceived effort

Batches 0-4, 6, 7 and 8 run on `.227` in the collector's compose directory; batch 5 runs
on `.244` (and on your desktop for the `scp`).

**Nothing in this file has been run by me.** No host, no database, no Grafana here, so
every expected value below is a prediction: if one disagrees with what you see, the
prediction is the thing that is wrong, and the batch says which file to look at.

`docker compose exec -T db psql -U garmin` is abbreviated below as `psql`.

---

## Batch 0 — build and migrate

```bash
cd ~/projects/garmin
git switch phase-9-zones-effort
docker compose build
docker compose run --rm collector migrate
```

Expected:

```
applied=1 skipped=13
```

`014_hr_zones_effort` is the one applied. If it prints `applied=0`, the file is not in
the image: check that `Dockerfile` still does `COPY migrations ./migrations`.

```bash
docker compose run --rm collector refresh-views --force
```

Expected: one block per materialized view, in the order `run_hr_drift`,
`run_hr_zones`, `fitness_estimate`, each with a duration in ms. `run_hr_zones` on ~400
runs should be fast (it reads `run_samples` once).

```bash
psql -c "select count(distinct activity_id) as runs_zoned,
                count(*) as rows,
                round(sum(seconds)/3600.0, 1) as zoned_hours
           from run_hr_zones;"
```

Expected: `rows` **exactly six times** `runs_zoned` (six bands per zoned run, zeros
included), `runs_zoned` a little under your run count (see batch 2 for who is missing
and why), `zoned_hours` in the low hundreds.

```bash
psql -c "select analysis_hr_max() as hr_max, analysis_hr_max_ok() as plausible;"
```

Expected: the same HR_max the fitness panel has been drawing (a plausible value,
`plausible = t`). If `plausible = f`, the zone work stops here: nothing will be zoned.

```bash
psql -c "select has_table_privilege('grafana_ro','run_hr_zones','select') as zones,
                has_table_privilege('grafana_ro','weekly_hr_zones','select') as weekly,
                has_table_privilege('grafana_ro','runs_overview','select') as overview;"
```

Expected: three `t`.

---

## Batch 1 — the effort columns got loaded

```bash
psql -c "select count(*) as with_rpe, min(rpe_raw) as lo, max(rpe_raw) as hi
           from runs where rpe_raw is not null;"
psql -c "select feel_raw, count(*) from runs where feel_raw is not null group by 1 order by 1;"
```

Expected (from your Step 0 survey): `with_rpe = 20`, `lo = 30`, `hi = 80`; feel values
only 25, 50 and 75, in counts 2 / 8 / 10. Anything else means the parser is reading a
different field or rescaling something it should not.

The data is only in the rows if `normalize` re-read the activity files — `014` adds the
**columns**, and a re-read fills them:

```bash
docker compose run --rm collector normalize --all
psql -c "select count(*) from runs where rpe_raw is not null;"   -- 20 again
```

`normalize --all` is the honest way to do it: the run rows are re-read from
`raw/activity/*.json`, and rows whose file did not change report `changed: 0` for every
other column.

---

## Batch 2 — the coverage check (the gate on trusting the weighting)

This is the number that decides whether the zone arithmetic is believable, and it is
**two-sided**: stop if the median is outside 0.9–1.1 **or** if more than half the runs
are outside 0.9–1.1.

```bash
psql -P pager=off -c "
with per_run as (
    select r.activity_id,
           coalesce(sum(z.seconds), 0) / nullif(r.moving_duration_s, 0) as ratio
      from runs r
      left join run_hr_zones z on z.activity_id = r.activity_id
     where r.indoor is not true and r.moving_duration_s > 0
     group by r.activity_id, r.moving_duration_s
)
select count(*) filter (where ratio is not null)   as runs_zoned,
       count(*) filter (where ratio is null)       as runs_not_zoned,
       round(percentile_cont(0.5) within group (order by ratio)::numeric, 3) as median_ratio,
       count(*) filter (where ratio not between 0.9 and 1.1) as outside_0_9_1_1
  from per_run;"
```

Expected: `median_ratio` between **0.900 and 1.100**, and `outside_0_9_1_1` a minority
of `runs_zoned`. A run with a long traffic light legitimately sums below its moving time
(a 60 s gap counts 10 s), so a median a few percent under 1.0 is normal.

**Stop and report if either** the median is outside 0.9–1.1, **or** more than half the
runs are outside it. Paste both numbers in this file either way — the point of the gate
is that the decision was written down before the number was seen.

Who the `runs_not_zoned` are, and why:

```bash
psql -P pager=off -c "
select case when analysis_hr_max_ok() then 'zonable' else 'no usable HR_max' end as why,
       count(*) as runs
  from runs
 where not exists (select 1 from run_hr_zones z where z.activity_id = runs.activity_id)
 group by 1;"
```

Expected: either no rows, or a small count under `no usable HR_max`. A large count means
`analysis_hr_max()` is failing its plausibility gate (batch 0).

---

## Batch 3 — two runs, by eye

```bash
psql -P pager=off -c "
select r.activity_id,
       to_char(r.start_time_local, 'Dy DD Mon') as day,
       r.indoor,
       round(r.moving_duration_s / 60.0, 1)     as moving_min,
       round(r.avg_hr_bpm)                      as avg_hr,
       zv.zone,
       round(zv.seconds / 60.0, 1)              as minutes
  from runs r
  join run_hr_zones zv using (activity_id)
 where r.activity_id in (select activity_id from runs
                          where start_time_local is not null and moving_duration_s > 0
                          order by start_time_local desc limit 2)
 order by r.start_time_local desc, zv.zone;"
```

Expected: two runs, **six rows each**, minutes summing to about `moving_min`, and an easy
run weighted towards Z1/Z2 while an interval run carries Z4/Z5.

Compare the *shape* with Garmin Connect, not the minutes: Garmin may use its own HR_max
and its own zone model, so a few minutes of difference is expected. An **empty Z5 here
where Garmin shows Z5** would be the signal that something real is off.

---

## Batch 4 — the 20 runs with an effort rating

```bash
psql -P pager=off -c "
select to_char(local_date, 'YYYY-MM-DD')   as day,
       to_char(round(rpe, 1), 'FM990.0')   as rpe,
       coalesce(feel_label, '')            as feel,
       round(session_rpe_load)             as srpe,
       round(activity_training_load)       as garmin_load,
       round(moving_duration_s / 60.0)     as moving_min
  from runs_overview
 where rpe is not null
 order by local_date;"
```

Expected: exactly 20 rows, 2025-05-21 … 2026-10-19, `rpe` only from
{3.0, 4.0, 5.0, 6.0, 8.0}, `feel` only from {weak, moderate, strong}.

`srpe` is `rpe × moving_min` and is **not** rescaled (D3): expect it to sit in a
different range from `garmin_load` — Foster's session-RPE runs high where the watch's
load runs low. That is the comparison the two columns exist for, so a mismatch is not a
bug; a *missing* value is:

```bash
psql -c "select count(*) from runs_overview where rpe is null and feel_raw is not null;"  -- 0
psql -c "select count(*) from runs_overview where rpe is null;"                           -- everything else
```

---

## Batch 5 — the dashboards, on `.244`

```bash
scp ~/projects/garmin/grafana/dashboards/garmin-runs.json \
    ~/projects/garmin/grafana/dashboards/garmin-run-detail.json \
    alex@192.168.0.244:/opt/docker/monitoring/grafana/dashboards/
```

Grafana reloads provisioned dashboards within a minute. Then:

* **Runs → Time in zones** — six stacked bands per week, grey at the bottom, minutes on
  the axis, no band missing in a week that had a run.
* **Runs → Recent runs** — `RPE`, `Feel`, `sRPE (RPE×min)`, `Z2 min`, `Z4+ min` present;
  blank on the runs without them (not `0`).
* **Run detail** with a run selected — one horizontal bar per zone, `Z0` grey and `Z5`
  purple.
* A treadmill run on Run detail still shows bars (only *speed* is unreliable on a
  treadmill; the wrist pulse is fine).

And the grants, as the read-only role:

```bash
psql -c "set role grafana_ro;
         select count(*) from run_hr_zones;
         select count(*) from weekly_hr_zones;
         select count(*) from runs_overview where rpe is not null;"
```

Expected: three numbers, the last one 20. An error here means a missing `grant select`.

---

## Batch 6 — the live tests

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 collector \
  python -m unittest tests.test_zones_oracle tests.test_zones_live -v 2>&1 | tail -40
```

Expected: **`OK`**, nothing skipped, `tests.test_zones_live` running all 19 tests
(23 with the oracle). The two modules skip entirely without `GARMIN_TEST_PG=1`, which is
what they do on my machine — so this batch is the only place they have ever really run.

The whole suite, in the container:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 collector python -m unittest 2>&1 | tail -5
```

Expected: `OK (skipped=1)` — the single skip is `tests.test_fit.FitAvailabilityTests`,
by design, because `fitdecode` *is* installed there. Any other skip is a failure.

---

## Batch 7 — three mutations, to watch a test fail

A test that cannot fail is not evidence. Each of these breaks one clause of
`run_hr_zones` and should turn exactly one test red. Do them on a scratch database if
you prefer (`GARMIN_TEST_PG=1` builds and drops its own), otherwise restore afterwards
with the `create materialized view` statement from `migrations/014_hr_zones_effort.sql`.

**Mutation 1 — the inclusive boundary becomes exclusive.**

```bash
psql -c "select 100 < 100 as today, 100 <= 100 as with_the_mutation;"
```

In `014`, change `when w.hr_bpm < c.z1 then 0` to `<=`, refresh, and:

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 collector \
  python -m unittest tests.test_zones_live.ZoneArithmeticTests.test_a_sample_on_a_boundary_belongs_to_the_upper_zone 2>&1 | tail -6
```

Expected: **FAILED**, with `{... 1: 0.0, 2: 10.0 ...}` where `5.0` was expected.

**Mutation 2 — the gap cap disappears.**

Change `least(coalesce(lead(...) - s.t_s, 5), (select gap_cap_s from cfg))` to
`coalesce(lead(...) - s.t_s, 5)`, refresh, and run
`…ZoneArithmeticTests.test_a_pause_counts_the_gap_cap_not_the_pause`: expected
**FAILED** with 70 s in zone 2 instead of 20 s.

**Mutation 3 — a missing pulse becomes zone 5.**

Delete `where s.hr_bpm is not null` from `weighted`, refresh, and run
`…ZoneArithmeticTests.test_a_sample_without_a_pulse_is_not_counted`: expected **FAILED**
with `zone 5 = 5.0`.

Restore the file (`git checkout migrations/014_hr_zones_effort.sql` will not undo a hand
edit to an already-applied migration in the database — re-run the `create materialized
view` block, or restore from the nightly backup) and re-run batch 6 to confirm green.

---

## Batch 8 — rollback

The dashboard JSONs first (`git checkout grafana/dashboards/` restores them from the
branch), then the database:

```bash
psql -c "
  drop view if exists weekly_hr_zones;
  drop materialized view if exists run_hr_zones;
  alter table runs drop column if exists rpe_raw, drop column if exists feel_raw;
  delete from analysis_config where key like 'hr_zone_%';
  delete from schema_migrations where version = '014_hr_zones_effort';"
```

`runs_overview` has to be recreated without its last three columns afterwards — paste the
`create or replace view runs_overview` body from `migrations/007_runs_overview.sql`, which
is the version before this phase. The two functions (`analysis_hr_max`,
`analysis_hr_max_ok`) are harmless left in place; drop them too if you want the schema
exactly as it was:

```bash
psql -c "drop function if exists analysis_hr_max_ok(); drop function if exists analysis_hr_max();"
```

---

## What I could not verify, and how you would know

| Claim | Verified how |
|---|---|
| the zone arithmetic (boundaries, gap cap, closing sample, NULL pulse, empty bands, top band) | batch 6 — Python oracle plus 19 hand-computed live tests |
| the effort values survive the round trip | batches 1 and 4 (the counts are your own Step 0 survey) |
| `analysis_hr_max()` has not drifted from `009`'s derivation | batch 6 (`DerivationDriftTests`, five histories) |
| `runs_overview` kept every old column | the Phase 5/7/8 dashboard tests, plus batch 5's panels still drawing |
| the panels read and render, the colours stack, `grafana_ro` can select | **batch 5 — yours to see** |
| the coverage ratio on real data | **batch 2 — and the gate above decides what happens next** |
| Garmin's zones agree even in shape | **batch 3, by eye** |
| the words for feel 0 and 100 (`very weak`, `very strong`) | **UNCONFIRMED** — never observed in your 20 runs; the mapping is a documented guess |
