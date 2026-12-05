# Phase 9 — Time in heart-rate zones, and perceived effort

**Status:** proposed, awaiting approval. Nothing below is implemented; no file in the
repository has been touched except this plan.

Two things Garmin Connect shows that this project does not:

* **A — time in heart-rate zones**, per run and per ISO week, computed from
  `run_samples` (the FIT records we already store);
* **B — perceived effort**: the watch's post-run "How did it feel?" answer, stored per
  run and shown beside Garmin's own training load.

Out of scope, deliberately: any change to the morning briefing or the weekly message
text, any coaching or plan advice, and writing anything back to Garmin.

---

## 0. What the real data says (Step 0, answered)

You ran the survey on `.227`. The output was:

```
files with an RPE: 20
first and last date: 2025-05-21 2026-10-19
field names seen: {'directWorkoutFeel': 20, 'directWorkoutRpe': 20}
RPE values -> count: {30: 5, 40: 5, 50: 3, 60: 4, 80: 3}
Feel values -> count: {25: 2, 50: 8, 75: 10}
```

Read off that, and **confirmed rather than assumed**:

| Field | Observed | Conclusion |
|---|---|---|
| `summaryDTO.directWorkoutRpe` | 30, 40, 50, 60, 80 — every value a multiple of 10, range 30–80 | **10–100 in steps of 10**, so `rpe = value / 10` on a 1–10 scale (80 → 8.0). A value of 0 would mean "no answer", and `null` does too, so 0 is never stored as a rating |
| `summaryDTO.directWorkoutFeel` | 25, 50, 75 — every value a multiple of 25 | **0–100 in steps of 25**, the five Garmin words. 0 and 100 were never observed in these 20 runs, so their words are UNCONFIRMED (§8) |
| both fields | present in the same 20 files | but they are parsed **independently**, because a future run may carry one and not the other |
| coverage | 20 of your runs, 2025-05-21 → 2026-10-19 | the watch only started prompting in May 2025, so most historical runs have no RPE — which is exactly why every `rpe` column is NULL-not-0 |

`feel_label` mapping as implemented (0/25/50/75/100):

| raw | label |
|---|---|
| 0 | `very weak` |
| 25 | `weak` |
| 50 | `moderate` |
| 75 | `strong` |
| 100 | `very strong` |

Anything else (a value that is not a multiple of 25) maps to NULL rather than being
rounded into a word it might not be.

---

## 1. Files

| File | New/changed | What |
|---|---|---|
| `migrations/014_hr_zones_effort.sql` | new | `analysis_hr_max()` and `analysis_hr_max_ok()`; six `analysis_config` keys; `runs.rpe_raw`/`feel_raw`; materialized `run_hr_zones` + unique index; `weekly_hr_zones`; `runs_overview` re-created with three appended columns; comments on everything; `grafana_ro` grants |
| `collector/parse.py` | changed | `run_row` reads `directWorkoutRpe`/`directWorkoutFeel` into `rpe_raw`/`feel_raw` (raw, NULL when absent) |
| `collector/normalize.py` | changed | `TABLES["runs"]` gains the two columns |
| `collector/db.py` | changed | `REFRESH_TARGETS["run_hr_zones"] = ("run_samples", "runs")` |
| `grafana/dashboards/garmin-runs.json` | changed | a new "Time in zones" row (stacked weekly bars) and three new columns on Recent runs |
| `grafana/dashboards/garmin-run-detail.json` | changed | one horizontal bar of minutes per zone for the selected run |
| `tests/test_zones_oracle.py` | new | the Python reimplementation of zone seconds, compared row by row with `run_hr_zones`, plus the mutation checks |
| `tests/test_zones_live.py` | new | `analysis_hr_max()` agreement with `fitness_estimate`, the zero-second bands, the coverage of a hand-built run, grants |
| `tests/test_parse.py` | changed | RPE/feel present, absent, `null`, and a value that is not a multiple of 25 |
| `tests/test_db_live.py` | changed | `014_hr_zones_effort` added to the migration-order expectation |
| `tests/test_dashboards.py` | changed | the three panels: long format, macro rule, colours, `to_char` dates |
| `docs/PHASE9_VERIFY.md` | new | §7 |
| `PLAN.md` | changed | a Phase 9 section |

No new dependency, and no threshold in Python or in a view: the six zone numbers are
`analysis_config` rows (ground rule 5).

---

## 2. A — HR_max is shared, not copied

### 2.1 The two functions

`009_fitness.sql` derives HR_max in a self-contained CTE and then applies a
plausibility band in a filter. Those are two different things, and the phase keeps them
apart so that `fitness_estimate`'s published output cannot move:

```sql
-- The value every model in this database uses as HR_max: the config override when it
-- is set, otherwise the SECOND-highest runs.max_hr_bpm over the whole history (one
-- cadence-lock spike must not set it), and NULL when fewer than
-- fitness_hr_max_min_runs runs carry a max_hr_bpm at all.
create or replace function analysis_hr_max() returns numeric
language sql stable as $$
    select coalesce(
               nullif(analysis_cfg('fitness_hr_max_bpm'), 0),
               case when h.runs_with_max_hr >= analysis_cfg('fitness_hr_max_min_runs')
                    then h.hr_max_bpm end
           )
      from (
          select (array_agg(max_hr_bpm order by max_hr_bpm desc))[2] as hr_max_bpm,
                 count(*)                                            as runs_with_max_hr
            from runs
           where max_hr_bpm is not null
      ) h
$$;

comment on function analysis_hr_max() is
    'The HR_max used by the fitness estimate, the heart-rate zones and anything else '
    'in this database: analysis_config.fitness_hr_max_bpm when it is not 0, otherwise '
    'the second-highest runs.max_hr_bpm over the whole history (one cadence-lock spike '
    'must not set it), NULL when fewer than fitness_hr_max_min_runs runs carry a '
    'max_hr_bpm. Plausibility is a separate question: see analysis_hr_max_ok().';

-- The plausibility gate, on its own so no caller has to remember both thresholds.
create or replace function analysis_hr_max_ok() returns boolean
language sql stable as $$
    select analysis_hr_max() between analysis_cfg('fitness_hr_max_min_bpm')
                                 and analysis_cfg('fitness_hr_max_max_bpm')
$$;

comment on function analysis_hr_max_ok() is
    'True when analysis_hr_max() is inside the plausible band '
    '(fitness_hr_max_min_bpm..fitness_hr_max_max_bpm). A model that fails this must '
    'produce no number rather than a wrong one.';
```

### 2.2 `009_fitness.sql` is not touched

The two functions are added, and **nothing else changes**. `fitness_estimate` stays the
materialized view it is, with its own `hr_max_history` CTE, and so does everything that
depends on it (`fitness_trend`, `aerobic_efficiency_adj`, `fitness_estimate_adj`,
`fitness_trend_adj`). `014` does not drop, recreate or re-grant any of them: a
drop-and-recreate on a view the Phase 7 oracle measures is exactly the kind of change
that is safe in theory and expensive in the one place you find out it was not.

The two copies of the derivation are kept honest by **tests, not by hope** (§5.3): the
live suite builds five fixture histories and asserts that `analysis_hr_max()` and
`analysis_hr_max_ok()` return what `fitness_estimate` itself derived for the same rows —
override set, fewer than `fitness_hr_max_min_runs` runs, an implausibly low value, an
implausibly high one, and a normal one. If the two ever disagree, a test fails on the
next run rather than a panel drifting quietly by a few bpm.

**Future cleanup (not this phase):** once the drift test has been green for a while,
`009`'s CTE can be replaced by a call to `analysis_hr_max()` and the duplication retired.
That is a one-line change with a full oracle behind it, and it belongs in its own
migration after this one has proven itself.

### 2.3 The zones

Boundaries are percentages of that one HR_max, in `analysis_config`:

| Key | Default | Meaning |
|---|---|---|
| `hr_zone_1_pct` | 0.50 | lower bound of zone 1 |
| `hr_zone_2_pct` | 0.60 | lower bound of zone 2 |
| `hr_zone_3_pct` | 0.70 | lower bound of zone 3 |
| `hr_zone_4_pct` | 0.80 | lower bound of zone 4 |
| `hr_zone_5_pct` | 0.90 | lower bound of zone 5 |
| `hr_zone_gap_cap_s` | 10 | the most a single sample may stand for |

Zone assignment, with **lower bound inclusive and upper bound exclusive**:

```
zone 0:  hr <  0.50·HR_max          (warm-up, walking, standing)
zone 1:  0.50·HR_max <= hr < 0.60·HR_max
zone 2:  0.60·HR_max <= hr < 0.70·HR_max
zone 3:  0.70·HR_max <= hr < 0.80·HR_max
zone 4:  0.80·HR_max <= hr < 0.90·HR_max
zone 5:  hr >= 0.90·HR_max          (no upper bound: a max-effort sample is zone 5)
```

A sample with **no HR is not counted** — and this is the one place where "not counted"
has to be enforced by a `where`, not by a `case`: a NULL in a `case` chain silently
falls through to `else`, which would file every missing pulse under zone 5.

### 2.4 Time per sample

`run_samples` holds one row per 5 s mark **that had a real FIT record near it**, so a
pause is a gap, not a row. The weight of a row is therefore:

```
weight_s = least(next_t_s - t_s, hr_zone_gap_cap_s)     -- hr_zone_gap_cap_s = 10
weight_s = 5                                            -- the last row of a run
```

so a 5 s gap counts 5 s, a 60 s pause counts 10 s, and the closing row counts 5 s. The
five there is the sample grid (`SAMPLE_STEP_S`), not a threshold: it is what the next
mark would have been.

### 2.5 `run_hr_zones` — materialized, one row per (run, zone)

```sql
create materialized view run_hr_zones as
with cfg as (
    select analysis_hr_max()                                   as hr_max_bpm,
           analysis_hr_max() * analysis_cfg('hr_zone_1_pct')   as z1,
           analysis_hr_max() * analysis_cfg('hr_zone_2_pct')   as z2,
           analysis_hr_max() * analysis_cfg('hr_zone_3_pct')   as z3,
           analysis_hr_max() * analysis_cfg('hr_zone_4_pct')   as z4,
           analysis_hr_max() * analysis_cfg('hr_zone_5_pct')   as z5,
           analysis_cfg('hr_zone_gap_cap_s')                   as gap_cap_s
),
-- Only runs a zone model can be applied to: a run needs a usable HR_max.
zoned as (
    select r.activity_id,
           r.indoor,
           coalesce((r.start_time at time zone analysis_tz())::date,
                    r.start_time_local::date)                  as local_date,
           c.hr_max_bpm
      from runs r
      cross join cfg c
     where analysis_hr_max_ok()
),
weighted as (
    select s.activity_id, s.t_s, s.hr_bpm,
           least(coalesce(lead(s.t_s) over (partition by s.activity_id order by s.t_s)
                          - s.t_s,
                          5),
                 (select gap_cap_s from cfg))                  as weight_s
      from run_samples s
      join zoned using (activity_id)
     -- A sample without a pulse belongs to no zone. Enforced here: in the CASE below
     -- a NULL would fall through to ELSE and be filed as zone 5.
     where s.hr_bpm is not null
),
banded as (
    select w.activity_id, w.weight_s,
           case when w.hr_bpm <  c.z1 then 0
                when w.hr_bpm <  c.z2 then 1
                when w.hr_bpm <  c.z3 then 2
                when w.hr_bpm <  c.z4 then 3
                when w.hr_bpm <  c.z5 then 4
                else 5 end                                         as zone
      from weighted w
      cross join cfg c
)
select b.activity_id,
       z.zone,
       z2.indoor,
       z2.local_date,
       z2.hr_max_bpm,
       sum(case when b.zone = z.zone then b.weight_s else 0 end)::numeric as seconds
  from banded b
  join zoned z2 using (activity_id)
  cross join generate_series(0, 5) as z(zone)
 group by b.activity_id, z.zone, z2.indoor, z2.local_date, z2.hr_max_bpm;

create unique index run_hr_zones_activity_zone_idx
    on run_hr_zones (activity_id, zone);
```

The `cross join generate_series(0, 5)` is what guarantees **six rows per run even when a
band has no seconds** (`sum(... else 0)`), so a stacked panel never loses a band and the
sum of a run's six rows is its zoned time.

A run gets **no rows at all** in two cases, both deliberate (D1):

* its HR_max is unusable (none derivable, or outside the plausibility band) — the model
  does not apply;
* it has **no sample with a pulse** — every `run_samples.hr_bpm` is NULL, so there is no
  time to attribute to any band. The `where w.hr_bpm is not null` in `banded` makes this
  fall out of the grouping for free, and §5.2 mutation 5 is what proves it.

> **Amended in review (2026-12-04):** the filter sits in `banded`, AFTER the weights. In
> `weighted` (the first version) it removed dropout samples before `lead()`, so the sample
> before a dropout stretched over it and its seconds were filed in that sample's zone;
> `test_a_sample_without_a_pulse_is_not_counted` and the three oracle tests caught it.

Both are "we cannot say", never "you spent zero minutes in every zone": a row of zeros is
a measurement, and there was none. §7 batch 2 counts both kinds and names the reason.

Comments on the view and on `seconds`/`zone`/`hr_max_bpm` say the formula, the
inclusive/exclusive convention, and that `seconds` is capped per gap.

### 2.6 `weekly_hr_zones` — a view

```sql
create or replace view weekly_hr_zones as
select date_trunc('week', z.local_date)::date      as week_start,
       extract(isoyear from z.local_date)::int     as iso_year,
       extract(week    from z.local_date)::int     as iso_week,
       z.zone,
       sum(z.seconds)                              as seconds,
       round(sum(z.seconds) / 60.0, 1)             as minutes,
       count(distinct z.activity_id)               as runs
  from run_hr_zones z
 group by 1, 2, 3, 4;
```

`date_trunc('week', …)` is ISO — Monday — which is the same week start
`weekly_volume.week_start` uses, so the two panels line up on the same x axis. Outdoor
and treadmill runs are together, as the brief asks.

### 2.7 Wiring

* `collector/db.py`: `REFRESH_TARGETS["run_hr_zones"] = ("run_samples", "runs")` — a new
  FIT file, a re-read run, or a changed `max_hr_bpm` all move the numbers.
* `grafana_ro`: `grant select on run_hr_zones, weekly_hr_zones`.
* `alter default privileges` from `002` would cover future tables, not views; the grant
  is explicit.

---

## 3. B — Perceived effort

### 3.1 `runs` columns (raw, as the API gives them)

```sql
alter table runs add column rpe_raw  smallint;
alter table runs add column feel_raw smallint;

comment on column runs.rpe_raw is
    'summaryDTO.directWorkoutRpe as Garmin records it: 10-100 in steps of 10, i.e. '
    'the watch''s 1-10 answer times ten (60 = 6/10). NULL when the run has no answer '
    '-- never 0. Source: raw/activity/<activity_id>.json.';
comment on column runs.feel_raw is
    'summaryDTO.directWorkoutFeel as Garmin records it: 0-100 in steps of 25, the '
    'watch''s five "how did it feel" words (25 = weak). NULL when absent, never 0.';
```

`parse.run_row` gains both, reading the two summary fields and converting nothing —
the rescale belongs to the view, so the raw value stays auditable against the file.

### 3.2 `runs_overview` — three appended columns

`create or replace view` can only *append*, so the three land at the end of the select
list and every existing column keeps its position (that is what keeps the Phase 5
dashboards and the Phase 8 panels working).

```sql
create or replace view runs_overview as
select
    r.activity_id,
    r.start_time_local,
    r.start_time_local::date            as local_date,
    r.indoor,
    r.type_key,
    r.distance_m / 1000.0               as distance_km,
    r.moving_duration_s,
    r.avg_pace_s_per_km,
    r.avg_hr_bpm,
    r.max_hr_bpm,
    r.elev_gain_m,
    r.activity_training_load,
    d.drift_pct,
    -- Phase 9, appended: existing columns keep their position so every panel that
    -- names them keeps working.
    case when r.rpe_raw is not null and r.rpe_raw > 0
         then r.rpe_raw / 10.0 end                          as rpe,
    case r.feel_raw when 0 then 'very weak'
                    when 25 then 'weak'
                    when 50 then 'moderate'
                    when 75 then 'strong'
                    when 100 then 'very strong' end         as feel_label,
    case when r.rpe_raw is not null and r.rpe_raw > 0
         then (r.rpe_raw / 10.0) * (r.moving_duration_s / 60.0) end
                                                            as session_rpe_load
from runs r
left join run_hr_drift d on d.activity_id = r.activity_id;
```

Formulas, all three in words as well as in the comments:

| Column | Formula | Unit |
|---|---|---|
| `rpe` | `directWorkoutRpe / 10` | 1–10 scale (NULL when absent) |
| `feel_label` | the five words above, from `0/25/50/75/100` | text (NULL when absent or unexpected) |
| `session_rpe_load` | `rpe × moving minutes` — **Foster's session-RPE** | arbitrary units, comparable to Garmin's `activity_training_load` |

`session_rpe_load` uses **moving** minutes, not elapsed: a 60-minute run with 10 minutes
of traffic lights was 50 minutes of work. It is deliberately not rescaled to match
Garmin's load — the point of §7 batch 4 is to see how the two compare as they are.

---

## 4. Dashboards

### 4.1 Runs — a new "Time in zones" row, stacked weekly bars

Long format `(time, metric, value)`, because six series in one panel is a `metric`
column, not six queries:

```sql
select (w.week_start::timestamp at time zone analysis_tz()) as time,
       'Z' || w.zone                                        as metric,
       w.minutes                                            as value
from weekly_hr_zones w
where (w.week_start::timestamp at time zone analysis_tz()) between $__timeFrom() and $__timeTo()
order by 1
```

* `time` is the week's Monday at local midnight (the same expression every other panel
  uses), so the bars line up with `weekly_volume`.
* Stacking is **normal**: the six zones sum to the week's zoned run time, which is what
  a stacked bar means here. Panel config: `drawStyle: "bars"`, `fillOpacity: 80`,
  `stacking: {mode: "normal", group: "A"}`, unit `m`, legend at the bottom.
* Colours, calm → hot, as fixed overrides by name (so they do not depend on which series
  Grafana happens to order first):

  | series | colour |
  |---|---|
  | `Z0` | `#8e8e8e` (grey — below zone 1 is not training) |
  | `Z1` | `#73BF69` |
  | `Z2` | `#FADE2A` |
  | `Z3` | `#FF9830` |
  | `Z4` | `#F2495C` |
  | `Z5` | `#B877D9` |

* The macro rule holds: `$__timeFrom()` and `$__timeTo()` take no argument, and the
  wrapped expression is `(week_start::timestamp at time zone analysis_tz())`.

### 4.2 Recent runs — five new columns

Appended to the existing `runs_overview` query, all as text so an absent value is an
empty cell rather than a 0:

```sql
       coalesce(to_char(round(o.rpe, 1), 'FM990.0'), '')          as "RPE",
       coalesce(o.feel_label, '')                                 as "Feel",
       coalesce(to_char(round(o.session_rpe_load)::numeric, 'FM9999'), '') as "sRPE (RPE×min)",
       coalesce(to_char(round(z2.seconds / 60.0)::numeric, 'FM9999'), '')  as "Z2 min",
       coalesce(to_char(round(z4.seconds / 60.0)::numeric, 'FM9999'), '')  as "Z4+ min",
```

with two lateral joins, each on **the run itself** (D2 — the columns describe the run in
that row, not its week):

```sql
  left join lateral (
      select sum(z.seconds) as seconds from run_hr_zones z
       where z.activity_id = o.activity_id and z.zone = 2
  ) z2 on true
  left join lateral (
      select sum(z.seconds) as seconds from run_hr_zones z
       where z.activity_id = o.activity_id and z.zone >= 4
  ) z4 on true
```

`sRPE (RPE×min)` is the column header, and the value stays **unconverted** (D3):
perceived effort times moving minutes, in its own arbitrary units, deliberately not
rescaled to Garmin's `activity_training_load` so the comparison in §7 batch 4 means
something. The panel description says so in a sentence.

### 4.3 Run detail — one horizontal bar

Panel `bargauge`, `orientation: horizontal`, one query, seven rows (zone plus total):

```sql
select 'Z' || z.zone                     as "zone",
       round(z.seconds / 60.0, 1)        as "minutes"
from run_hr_zones z
where z.activity_id = $activity_id
order by z.zone
```

The `activity_id` variable already exists in that dashboard (Phase 5), so the panel
inherits it. If the run has no rows, the panel says "No data" — which is the correct
statement for a treadmill run with no usable HR_max.

Dates in tables stay `to_char` text (ground rule), and no panel gains a
`current_date`: the two time filters use the macro pair only.

---

## 5. Tests

### 5.1 The oracle (`tests/test_zones_oracle.py`, live)

A Python reimplementation of the zone arithmetic, written from §2.3–§2.4, and compared
row by row with `run_hr_zones` on generated runs:

```python
def zones_for(samples, hr_max, pcts=(0.50, 0.60, 0.70, 0.80, 0.90), gap_cap=10):
    """samples: [(t_s, hr_bpm)], ascending. Returns {zone: seconds} for zones 0-5."""
    out = {zone: 0.0 for zone in range(6)}
    bounds = [pct * hr_max for pct in pcts]
    for index, (t_s, hr) in enumerate(samples):
        if hr is None:
            continue                                    # not counted at all
        weight = 5 if index == len(samples) - 1 else min(samples[index + 1][0] - t_s, gap_cap)
        zone = 0
        for boundary in bounds:
            if hr >= boundary:
                zone += 1
        out[zone] += weight
    return out
```

The fixture generator produces runs that exercise every branch: a steady hour, a run
with a 60 s pause (gap cap), a run whose last sample is 30 s before the end (the closing
5 s), a run with missing HR in the middle, samples exactly on a boundary
(`hr == 0.60·HR_max` → zone 2), a run with all samples below zone 1, and a treadmill run
(which must still be zoned — the fit only excludes treadmills for *speed* reasons).

Assertions: `seconds` per (run, zone) equal to the oracle's to 1e-9; six rows for every
zoned run; the sum of a run's rows equal to the oracle's total; and zero for a band with
no samples **present** rather than absent.

### 5.2 Mutation checks

Each is a single-character (or single-token) edit to the view. The plan pins them and
the verify doc shows them failing — a test that cannot fail is not a test.

| # | Mutation in `run_hr_zones` | Wrong answer it produces | Caught by |
|---|---|---|---|
| 1 | `when w.hr_bpm <  c.z1` → `<=` | a sample exactly on 60 % moves from zone 2 to zone 1 | `test_a_sample_on_a_boundary_belongs_to_the_upper_zone` |
| 2 | `least(...)` → bare `coalesce(...)` | a 60 s pause counts 60 s instead of 10 | `test_a_pause_counts_the_gap_cap_not_the_pause` |
| 3 | `coalesce(lead(...), 5)` → `coalesce(..., 0)` | the last sample of every run contributes nothing | `test_the_last_sample_counts_five_seconds` |
| 4 | `coalesce(lead(...), 5)` → `coalesce(..., 10)` | … counts the cap instead of the grid | same test, other direction |
| 5 | `where s.hr_bpm is not null` removed | NULL HR falls through `else` into **zone 5** | `test_a_sample_without_a_pulse_is_not_counted` |
| 6 | `generate_series(0, 5)` → `(1, 5)` | the zone-0 band disappears from every run and the panel | `test_every_zoned_run_has_six_rows` |
| 7 | `sum(case … else 0)` → `sum(case … end)` | empty bands become NULL instead of 0 | `test_an_empty_band_is_zero_not_null` |
| 8 | `else 5` → `else 4` | maximum-effort samples land in zone 4 | `test_the_top_of_the_scale_stays_in_zone_five` |
| 9 | `analysis_hr_max_ok()` → `analysis_hr_max() is not null` | runs with an implausible HR_max get zoned anyway | `test_an_implausible_hr_max_produces_no_rows` |

The verify doc runs mutations 1, 2 and 5 (the three that change published numbers most
quietly) by hand in `psql` and shows the failing test output.

### 5.3 The drift guard for the duplicated derivation (`tests/test_zones_live.py`)

`009` keeps its own CTE, so the functions and the matview could drift. Five fixture
histories, each built in the scratch database, each asserting **both** the value and the
gate:

| Fixture | `analysis_hr_max()` | `analysis_hr_max_ok()` | also compared against |
|---|---|---|---|
| normal: 25 runs, `max_hr_bpm` up to 191 | second-highest, 189 | true | `fitness_estimate.hr_max_bpm` and its `skipped_reason` |
| override set: `fitness_hr_max_bpm = 185` with the same runs | 185 | true | same |
| fewer runs than `fitness_hr_max_min_runs` | NULL | **false** (not NULL) | `fitness_estimate.skipped_reason = 'no max heart rate'` |
| implausibly **low**: 25 runs topping out at 120 | 118 (or whatever the second-highest is) | **false** | `skipped_reason = 'implausible max HR'` |
| implausibly **high**: 25 runs topping out at 240 | 238 | **false** | same |

The comparison is not "the numbers look similar": each fixture asserts the function's
verdict **equals** the matview's row for the same data, including the two distinct
`skipped_reason` strings. Both copies break the same way if the config keys change, and
one of them fails a test if only one is edited.

Also asserted:

* `analysis_hr_max_ok()` is a strict boolean — `coalesce(... , false)` — so a missing
  HR_max reads as `false`, not NULL, which is what makes mutation 9 meaningful;
* `set_config('fitness_hr_max_bpm', 185)` moves the function and the matview together;
* a run with **no non-NULL HR samples** has no `run_hr_zones` rows (D1).

### 5.4 Everything else

* `tests/test_parse.py`: RPE and feel **present** (`{"directWorkoutRpe": 60,
  "directWorkoutFeel": 50}` → `60`/`50`), **absent** (both NULL), explicitly **null**
  (NULL), and a feel value that is not a multiple of 25 (`33` → stored raw as 33,
  `feel_label` NULL) — the parser stores what Garmin said, the view refuses to word it.
* `tests/test_views_live.py` (or the new module): `runs_overview`'s three appended
  columns, including `session_rpe_load` arithmetic (`rpe 6 × 45 min = 270`), the NULL
  cases, and that every pre-existing column kept its name and position.
* `tests/test_dashboards.py`: the new panels' SQL contains a `metric`/`value` pair and
  a `union all` where relevant; no `$__timeFilter`; the six zone colours are present as
  fixed overrides; the recent-runs columns use `to_char`; the run-detail panel filters on
  `$activity_id`.
* `tests/test_db_live.py`: `014_hr_zones_effort` in the migration list.
* `tests/test_db.py`: `REFRESH_TARGETS` gains `run_hr_zones` keyed on the two tables.

---

## 6. Config keys added by 014

| Key | Default | Meaning (also the `COMMENT` text) |
|---|---|---|
| `hr_zone_1_pct` | 0.50 | lower bound of zone 1 as a fraction of HR_max; inclusive |
| `hr_zone_2_pct` | 0.60 | lower bound of zone 2 |
| `hr_zone_3_pct` | 0.70 | lower bound of zone 3 |
| `hr_zone_4_pct` | 0.80 | lower bound of zone 4 |
| `hr_zone_5_pct` | 0.90 | lower bound of zone 5; the top zone has no upper bound |
| `hr_zone_gap_cap_s` | 10 | the most seconds one sample may stand for (a pause is not training time) |

Nothing else. HR_max's own keys (`fitness_hr_max_bpm`, `fitness_hr_max_min_runs`,
`fitness_hr_max_min_bpm`, `fitness_hr_max_max_bpm`) are reused unchanged — that is the
point of §2.

---

## 7. `docs/PHASE9_VERIFY.md` — the batches you run

### Batch 1 — build and migrate

```bash
docker compose build
docker compose run --rm collector migrate            # applied=1 skipped=13
docker compose run --rm collector refresh-views --force
docker compose exec -T db psql -U garmin -c "
  select count(distinct activity_id) as runs_zoned, count(*) as rows,
         round(sum(seconds)/3600.0, 1) as hours from run_hr_zones;"
```

Expected: `applied=1 skipped=13`; `rows` exactly six times `runs_zoned`; the hours total
in the low hundreds for ~400 runs. Then:

```bash
docker compose exec -T db psql -U garmin -c "
  select analysis_hr_max() as hr_max, analysis_hr_max_ok() as plausible;"
docker compose exec -T db psql -U garmin -c "
  select has_table_privilege('grafana_ro','run_hr_zones','select') as zones,
         has_table_privilege('grafana_ro','weekly_hr_zones','select') as weekly;"
```

### Batch 2 — the coverage check (the gate on trusting the weighting)

```bash
docker compose exec -T db psql -U garmin -P pager=off -c "
with per_run as (
    select r.activity_id,
           coalesce(sum(z.seconds), 0) / nullif(r.moving_duration_s, 0) as ratio
      from runs r
      left join run_hr_zones z on z.activity_id = r.activity_id
     where r.indoor is not true and r.moving_duration_s > 0
     group by r.activity_id, r.moving_duration_s
)
select round(count(*) filter (where ratio is not null)::numeric, 0) as runs_zoned,
       round(percentile_cont(0.5) within group (order by ratio)::numeric, 3) as median_ratio,
       count(*) filter (where ratio is null) as runs_not_zoned,
       count(*) filter (where ratio not between 0.9 and 1.1) as outside_0_9_1_1
  from per_run;"
```

Expected: `median_ratio` between **0.9 and 1.1**, and `outside_0_9_1_1` a minority
(a run with a long stop legitimately sums below its moving time — the cap is 10 s per
gap).

**Decision rule, two-sided and written down before you run it.** Stop and report — do
not touch the panels — if **either**:

* `median_ratio` is outside **0.9–1.1** (too low: the 5 s grid or the gap cap disagrees
  with the FIT; too high: samples are being counted twice, e.g. a join fan-out), **or**
* more than **half** the runs fall outside 0.9–1.1 (`outside_0_9_1_1` > half of
  `runs_zoned`), which is the same disease spread unevenly rather than concentrated.

Paste both numbers in the verify doc either way, pass or fail — a ratio of 0.97 that
nobody wrote down is not evidence.

Also worth printing while you are there:

```bash
docker compose exec -T db psql -U garmin -P pager=off -c "
  select min(local_date) as first_zoned, max(local_date) as last_zoned from run_hr_zones;"
```

### Batch 3 — two runs, by eye

```bash
docker compose exec -T db psql -U garmin -P pager=off -c "
  select r.activity_id, r.start_time_local::date as date, r.indoor,
         r.moving_duration_s / 60.0 as moving_min, r.avg_hr_bpm,
         zv.zone, round(zv.seconds / 60.0, 1) as minutes
    from runs r
    join run_hr_zones zv using (activity_id)
   where r.activity_id in (
         select activity_id from runs
          where start_time_local is not null and moving_duration_s > 0
          order by start_time_local desc limit 2)
   order by r.start_time_local desc, zv.zone;"
```

Expected: two runs, six rows each, minutes summing to about the run's moving time, and
the easy run's mass in Z1/Z2 while the interval run has Z4/Z5 minutes. **Note for your
comparison:** Garmin may compute its zones from its *own* HR_max and its own
percentage model (and it shows zones by bpm range, not by our second-highest-of-history
rule), so small differences are expected; a *shape* difference (our Z5 empty where
Garmin shows Z5) is what would indicate a real problem.

### Batch 4 — the 20 runs with an RPE

```bash
docker compose exec -T db psql -U garmin -P pager=off -c "
  select local_date,
         to_char(rpe, 'FM990.0')          as rpe,
         coalesce(feel_label, '')         as feel,
         round(session_rpe_load)          as session_load,
         activity_training_load           as garmin_load,
         round(moving_duration_s / 60.0)  as moving_min
    from runs_overview
   where rpe is not null
   order by local_date;"
docker compose exec -T db psql -U garmin -c "
  select count(*) from runs where rpe_raw is not null;       -- 20
  select count(*) from runs where feel_raw is not null;"     -- 20
```

Expected: exactly 20 rows, dates 2025-05-21 … 2026-10-19, RPE values only from
{3.0, 4.0, 5.0, 6.0, 8.0}, `feel` only from {weak, moderate, strong}, and
`session_load` in the same order of magnitude as `garmin_load` (Foster's session-RPE
runs high when the watch's load is low; that is expected and is why both are shown).

### Batch 5 — the three dashboards, and `grafana_ro`

```bash
scp ~/projects/garmin/grafana/dashboards/garmin-runs.json \
    ~/projects/garmin/grafana/dashboards/garmin-run-detail.json \
    <you>@192.168.0.244:/opt/docker/monitoring/grafana/dashboards/
```

Then, on `.244` (or from your desktop with `-u admin:$GF_ADMIN_PASSWORD`):

* **Runs → Time in zones**: six stacked bands per week, grey at the bottom, minutes on
  the axis, no band missing in a week that had a run.
* **Runs → Recent runs**: `RPE`, `Feel`, `Z2 min`, `Z4+ min` columns present, blank on
  runs without them (not 0).
* **Run detail** with an activity selected: one horizontal bar per zone.
* As `grafana_ro`, which proves the grants exist:

```bash
docker compose exec -T db psql -U garmin -c "
  set role grafana_ro;
  select count(*) from run_hr_zones;
  select count(*) from weekly_hr_zones;
  select activity_id, rpe from runs_overview where rpe is not null limit 1;"
```

### Batch 6 — the live tests

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 collector \
  python -m unittest tests.test_zones_oracle tests.test_zones_live -v 2>&1 | tail -40
```

Expected: everything runs, nothing skips. Then one mutation, by hand, to see a test
fail as designed:

```bash
docker compose exec -T db psql -U garmin -c "
  create or replace view weekly_hr_zones as select 1::date as week_start, 0 as zone,
         0::numeric as minutes;"             -- deliberately broken
docker compose run --rm -e GARMIN_TEST_PG=1 collector \
  python -m unittest tests.test_dashboards 2>&1 | tail -5
docker compose run --rm collector migrate    # re-applies nothing; see the note below
```

**Note in advance:** `014` is not re-run by `migrate` (it is recorded in
`schema_migrations`), so to restore the broken view the honest way is
`drop view weekly_hr_zones;` and re-run the `create or replace` from
`migrations/014_hr_zones_effort.sql`, or restore from the nightly tar backup. The
verify doc says which line to paste.

### Batch 7 — rollback

```bash
docker compose exec -T db psql -U garmin -c "
  drop view if exists weekly_hr_zones;
  drop materialized view if exists run_hr_zones;
  alter table runs drop column if exists rpe_raw, drop column if exists feel_raw;
  delete from analysis_config where key like 'hr_zone_%';
  delete from schema_migrations where version = '014_hr_zones_effort';"
```

Then recreate `runs_overview` without the three columns (the `007` body) and restore the
two dashboard JSONs from the backup.

---

## 8. UNCONFIRMED

| What | Why | How it settles |
|---|---|---|
| **UNCONFIRMED** the words for feel 0 and 100 (`very weak`, `very strong`) | your 20 runs only ever recorded 25, 50 and 75 | one run rated at either extreme, or Garmin's own documentation; until then those two labels are a guess with a comment saying so |
| **UNCONFIRMED** that `directWorkoutRpe` is never 0 (only absent) | no zeros in 20 samples, but "no answer" could be a sentinel rather than `null` | the plan already treats `rpe_raw > 0` as the condition, so a 0 would become NULL `rpe` either way; batch 4's counts would show it |
| **UNCONFIRMED** the coverage ratio on your data | cannot be computed here | batch 2, with the stop rule above |
| **UNCONFIRMED** that Garmin's zone model matches ours even in shape | we use the second-highest max HR of the whole history and five percentages; Garmin uses its own max and may use a different number of zones | batch 3, by eye; a *shape* difference is the signal, not a few minutes |
| **UNCONFIRMED** that recreating `fitness_estimate` in `014` leaves the Phase 7 oracle byte-identical | it should — the CTE and the function are the same SQL — but it is a drop-and-recreate on real data | batch 1 runs `refresh-views --force` and batch 6 runs the Phase 7 oracle unchanged |

## 9. Answers (approved 2026-12-04)

| # | Question | Answer |
|---|---|---|
| — | recreate `fitness_estimate` in `014`? | **No.** `009` is untouched; the functions are used only by the new zone objects, and drift is caught by the five-fixture test in §5.3. Moving the matview onto the shared function is a future cleanup, in its own migration |
| D1 | unzoned runs | **No rows**, and also no rows for a run with **zero non-NULL HR samples**. Never a row of zeros |
| D2 | `Z2 min` / `Z4+ min` | **The run's own minutes**, not its week's |
| D3 | session load | **Unconverted**, column header `sRPE (RPE×min)` |
| D4 | treadmill | **Included, one series** with outdoor runs |
| — | stop rule | **Two-sided**: stop if the median ratio is outside 0.9–1.1 **or** more than half the runs are outside 0.9–1.1. Both numbers get written down either way |

## 10. What I will not be able to verify

No host, no database, no Grafana. So: every number in §7's batches, the coverage ratio,
whether Garmin's zones agree in shape, the five feel words at their extremes, the panels
rendering, and `grafana_ro` reading the two new objects are yours to observe. What I can
verify here is the zone arithmetic (a Python oracle plus the nine mutations), the RPE
and feel parsing, the `analysis_hr_max()` refactor keeping `fitness_estimate` identical
(the Phase 7 oracle, unchanged), the `runs_overview` append keeping every existing column
in place, and the dashboard JSON against the macro and long-format rules. I will not call
the phase done until the live tests pass against real Postgres — on your machine, since
they cannot run on mine.

> **Amended after verification (2026-12-04): zones match the watch (`015`).** Garmin
> Connect's Time in Zones for the 2026-05-22 threshold run agreed with ours on zone 5
> (163+ bpm: 6:32 vs 6.7 min), confirming HR_max 181 and the weighting, but the watch's
> lower zones are not the default percentages: Z1 108–129, Z2 130–147, Z3 148–149,
> Z4 150–162, Z5 163+. `015` sets the five fractions to those boundaries over 181
> (0.5966 / 0.7182 / 0.8176 / 0.8287 / 0.9005, each a hair under the ratio so an integer
> reading on the edge lands where Garmin puts it), only where 014's defaults are still in
> place, and refreshes `run_hr_zones`. It also renames feel 50 to "normal" (the watch's
> word) and rounds `rpe` to one decimal. The arithmetic and oracle tests pin the textbook
> 50–90 % model, because they test how a zone minute is counted, not where the edges sit.
