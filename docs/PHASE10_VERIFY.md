# Phase 10 verification — CI on every push, then the cleanups

Two parts. **Part A** is the workflow and everything it needs; **Part B** is the deferred
cleanups, which start only after Part A's first run on `phase-10-ci` is green.

**Nothing here has been run by me that needs a host, the network or GitHub.** The offline
suite, the skip contract and the workflow's YAML I could check locally (evidence below);
everything else is a command or a click-path for you, with the output that should appear.

Offline evidence already collected on this branch:

```
python3 -m unittest discover -s tests -t .      ->  Ran 963 tests ... OK (skipped=234)
python3 .github/run_tests.py                    ->  RESULT: ran=963 failures=0 errors=0 skipped=234
                                                    exit 1 (the contract fails without Postgres,
                                                    which is the point)
yamlmini on .github/workflows/ci.yml            ->  parses, 6 steps, 8 env keys
```

---

## Part A

### Batch 1 — the run is green

```bash
cd ~/projects/garmin
git switch phase-10-ci
git status --short | grep -E 'samples/|raw/|\.env$|backups/|\.log$'   # prints nothing
git push -u origin phase-10-ci
```

Then the Actions tab (or `gh run watch --branch phase-10-ci`).

**Paste back:**

1. the `RESULT:` line — expected `ran=<N> failures=0 errors=0 skipped=2`;
2. the two `SKIPPED:` lines — expected exactly
   `tests.test_fit.FitAvailabilityTests.test_a_missing_fitdecode_is_reported_as_a_parse_error`
   and
   `tests.test_metrics.MetricsUnavailableTests.test_a_missing_library_is_reported_with_a_usable_message`;
3. the last line — expected `the skip contract holds: exactly the two availability tests skipped`;
4. the promtool step's `promtool --version` line and its two `SUCCESS` lines.

`<N>` is 963 plus whatever tests this branch added — the contract asserts the **set** of
skips, never the count.

### Batch 2 — prove it can fail

A green badge otherwise only means "the offline suite ran". Break something only a live
database can see:

```bash
git switch -c ci-canary
# tests/test_zones_live.py, ZoneArithmeticTests.test_the_worked_example:
#   {0: 25.0, 1: 15.0, 2: 0.0, 3: 15.0, 4: 0.0, 5: 10.0}   ->  ... {0: 26.0, ...
git commit -am "canary: a number only the live suite can check"
git push -u origin ci-canary
```

Expected: the run goes **red**, and the failing line names
`tests.test_zones_live.ZoneArithmeticTests.test_the_worked_example` with `25.0 != 26.0`
inside the `RESULT:` summary (`failures=1`). That is the proof CI reaches Postgres.

```bash
git push origin --delete ci-canary
git switch phase-10-ci && git branch -D ci-canary
```

**A green Part B canary would mean something else:** that the live tests did not run at
all. If that happens, do not go on to Part B — check `GARMIN_TEST_PG` reached the step.

### Batch 3 — branch protection (your call)

Settings → Branches → **Add branch protection rule** (or Rulesets) for `main`, requiring
the check named `Suite against Postgres 16`.

GitHub may not offer this for a private repository on the free plan. If the setting is not
there, nothing is lost: `CONTRIBUTING.md`'s first line is the same rule, and this document
records that the UI could not enforce it.

### Batch 4 — the promtool version — **answered**

`.244` runs **promtool 3.16.0** (revision `e2e28ad`) and its image is pinned to
`prom/prometheus:v3.16.0`. `ci.yml` downloads `prometheus-3.16.0.linux-amd64.tar.gz` and
verifies it against that release's `sha256sums.txt`, so the rules are validated by the same
promtool that loads them. Nothing to run here.

One follow-up is queued for Part B3: `docs/PHASE3_VERIFY.md` line 469 still names
`prom/prometheus:v3.5.0` for its `promtool test rules` line; it gets `v3.16.0` so the repo
names a single version.

### What CI deliberately does not do

No Grafana, no dashboards rendering, no `.227`, no backups, no briefing or weekly delivery
(they need `HA_TOKEN` and an LLM). The live database tests are the part that has been
catching real bugs; everything else stays in `docs/PHASEn_VERIFY.md`.

---

## Part B

Only after Batch 1 is green. Three commits on `phase-10-ci`.

### Batch 5 — `016_fitness_shared_hr_max.sql`

**Before** the migration, record the numbers to compare against — this is the acceptance
test, and it is yours to run first:

```bash
cd ~/projects/garmin
psql() { docker compose exec -T db psql -U garmin "$@"; }
psql -c "select count(*), round(avg(vo2max_est), 1)
           from fitness_estimate where vo2max_est is not null;"
```

Paste that. Then:

```bash
git pull            # the Part B commits
docker compose build
docker compose run --rm collector migrate            # applied=1 skipped=15
docker compose run --rm collector refresh-views --force
```

Expected: `applied=1 skipped=15` (`016` is the sixteenth file; `015_zones_match_watch.sql`
is already applied).

```bash
# The same query as before: the count and the average must be identical.
psql -c "select count(*), round(avg(vo2max_est), 1)
           from fitness_estimate where vo2max_est is not null;"
```

That equality is the acceptance criterion. If it moves, the migration is wrong — restore
from `backups/` and send me the two lines.

```bash
# The objects came back whole: index, comments, grants, and the shared function agreeing.
psql -c "select indexname from pg_indexes where tablename = 'fitness_estimate';"
psql -c "select count(*) from pg_description d join pg_class c on c.oid = d.objoid
          where c.relname = 'fitness_estimate';"
psql -c "select has_table_privilege('grafana_ro','fitness_estimate','select') as matview,
                has_table_privilege('grafana_ro','fitness_trend','select') as trend,
                has_table_privilege('grafana_ro','fitness_estimate_adj','select') as adj,
                has_table_privilege('grafana_ro','fitness_trend_adj','select') as trend_adj;"
psql -c "select (select analysis_hr_max()) as hr_max,
                (select count(*) from fitness_estimate
                  where vo2max_est is not null
                    and hr_max_bpm is distinct from analysis_hr_max()) as rows_disagreeing,
                (select count(*) from fitness_estimate
                  where vo2max_est is not null) as rows_estimated;"
```

Expected: `fitness_estimate_activity_id_idx`; **14** (13 column comments + the matview
comment); four `t`; `rows_disagreeing = 0` — and `rows_estimated > 0`, because a
comparison over zero rows would pass while proving nothing.

The `vo2max_est is not null` filter is not cosmetic: `fitness_estimate.hr_max_bpm` is the
max over the run's *valid windows*, so a run with no valid window carries NULL there even
though `analysis_hr_max()` is not NULL. NULL is "distinct from" every value, so without
the filter those runs count as disagreements (27 of them, which is exactly what the first
CI run reported).

```bash
docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD:/app:ro" --entrypoint python collector \
  -m unittest tests.test_views_oracle tests.test_fitness_views tests.test_fitness_migration_live -v
```

Expected: green, and `tests.test_views_oracle` **unchanged** — that is the whole point of
the migration.

### Batch 6 — Run detail decimals

The Run detail dashboard's "Time in zones" panel shows `0.3 min` rather than `0.300`.
Nothing to run on `.227`; on `.244` after the `scp` of
`grafana/dashboards/garmin-run-detail.json`, open a run and check that no value shows three
decimals.

### Batch 7 — the verify-doc commands that did not paste

No database work. On a machine with the repo checked out:

```bash
grep -n '^psql ' docs/PHASE9_VERIFY.md | head -3      # the shell function is defined above them
grep -n 'docker compose run --rm -e GARMIN_TEST_PG=1' docs/PHASE8_VERIFY.md docs/PHASE9_VERIFY.md
```

Expected: the first command's lines work once the `psql()` function at the top of that doc
has been pasted exactly once; the second shows `-v "$PWD:/app:ro"` in both files (Phase 8's
single `-v "$PWD:/app/tests:ro"` was the one that mounted too little). `docs/PHASE3_VERIFY.md`
now names `prom/prometheus:v3.16.0`, the same promtool CI downloads and `.244` runs.

---

## What I could not verify

| Claim | Status |
|---|---|
| the suite passes on **3.12** | the `Dockerfile` is `python:3.12-slim`, so it is the same interpreter, but I can only run 3.13 here — **batch 1** |
| exactly two tests skip in CI | the contract **fails loudly** if it is wrong, in both directions — that is the design — but the two-by-design claim itself is only observed in **batch 1** |
| the Prometheus `v3.16.0` release assets exist under those names (the *version* is confirmed: batch 4) | no network here — **batch 1** |
| CI reaches Postgres at all | **batch 2** — the canary is the only proof |
| the badge, the Actions UI, branch protection | **batches 1 and 3** |
| `016` leaves `fitness_estimate`'s numbers untouched | **batch 5** — the before/after query, run by you |
