# Phase 10 — CI on every push, then the deferred cleanups

**Status:** proposed, awaiting approval. Nothing below is implemented; the only file
written so far is this plan.

## 0. What re-checking against `main` changed

Branch: `phase-10-ci`, created from `main` before this was written; the untracked plan
came along. Four of my earlier statements were stale, and the corrections are in the
sections below:

| I had said | `main` actually has | Where |
|---|---|---|
| `migrations/` ends at `014`, so `016` would leave a gap | **15 files**, ending `015_zones_match_watch.sql` → B1 is `016_fitness_shared_hr_max.sql` and `applied=1 skipped=15` stands | §10.2 |
| the suite is 959 tests | **963 tests, `OK (skipped=234)`** offline | §3 |
| a third test would skip in CI and had to be deleted | `test_the_functions_agree_with_the_published_estimate` is **gone**; review replaced it with `test_a_plausible_history_passes_the_matviews_hr_gates_too` (DB-gated, using `add_resting_hr`). **Nothing is deleted.** | §3 |
| `promtool` 3.7.3 on `.244` | **answered: 3.16.0** (revision e2e28ad; the image is pinned to `prom/prometheus:v3.16.0`). `ci.yml` pins 3.16.0; `PHASE3_VERIFY.md`'s stale `v3.5.0` is aligned in Part B3 | §2, §12 |

Approved as planned: the `grafana_ro` password fix in `tests/livedb.py` (§4), and the skip
check asserting the **set** in both directions (§3). Part B starts only after the first CI
run on this branch is green.

Read first, as asked: `PLAN.md`, `CONTRIBUTING.md`, `docs/PHASE9_PLAN.md`, `tests/livedb.py`.
One correction up front: **`CONTRIBUTING.md` does not exist**, and neither does
`README.md` — the repo root has `PLAN.md`, ten `PHASEn_PROMPT.md` files and the code.
Part A therefore creates both (§7), minimally.

Two facts found while reading, both of which change details of the brief:

1. **`tests/livedb.py` never sets `grafana_ro`'s password** (`db.migrate(cls.conn)` at
   line 182, no `grafana_ro_password=`). It works on `.227` only because the *real*
   `migrate` already set that cluster-wide role's password. On a fresh CI Postgres the
   role would exist with no password, so the `grafana_ro` tests would **error**
   (`password authentication failed`), not skip. This is blocking, and §4 fixes it.
2. **A third test would skip in CI**, beyond the two the brief names:
   `tests.test_zones_live.DerivationDriftTests.test_the_functions_agree_with_the_published_estimate`
   skips when the fixture produced no estimate row. §3 removes it (it is redundant with
   the CTE comparison that runs unconditionally), and §11 replaces what it was protecting.

---

# Part A — GitHub Actions

## 0.1 Order of work (Part A)

1. `tests/livedb.py` — the password fix (§4). Nothing else can pass on a fresh cluster
   without it.
2. `.github/check_skips.py` + `.github/run_tests.py` + `tests/test_ci_checks.py` — the skip
   contract, its runner and its own test, written before the workflow so the contract can be
   exercised offline.
3. `.github/workflows/ci.yml`, `.github/dependabot.yml`.
4. `README.md`, `CONTRIBUTING.md`.
5. `docs/PHASE10_VERIFY.md`.
6. `python3 -m unittest` offline must stay green (971 now: 963 + the 8 contract tests), and
   `python3 .github/run_tests.py` must **exit 1** here — 234 skips is exactly what a machine
   without Postgres should look like.

## 1. Files

| File | New | What |
|---|---|---|
| `.github/workflows/ci.yml` | new | the whole job: Postgres 16 service, Python 3.12, the suite, the skip contract, promtool 3.16.0, repo hygiene |
| `.github/dependabot.yml` | new | weekly `github-actions` updates |
| `README.md` | new | three sentences + the CI badge + a link to `PLAN.md` |
| `CONTRIBUTING.md` | new | the mergeability rule, the pre-commit check, "no host access in tests" |
| `tests/livedb.py` | changed | pass `grafana_ro_password` to `db.migrate` (§4) |
| `.github/check_skips.py` | new | the skip policy: the two allowed ids, `verdict()` (§3.3) |
| `.github/run_tests.py` | new | CI's entry point: `discover -v` + the contract from `result.skipped` |
| `tests/test_ci_checks.py` | new | the contract checker itself, against synthetic logs |
| `docs/PHASE10_VERIFY.md` | new | the batches you run (§9) |
| `docs/PHASE8_VERIFY.md`, `docs/PHASE9_VERIFY.md`, `docs/PHASE3_VERIFY.md` | changed | Part B3: the `psql()` function, the `$PWD:/app:ro` mount, one promtool tag |

## 2. `.github/workflows/ci.yml`

```yaml
name: CI

# Every push, every pull request. Nothing here touches .227 or .244: the tests build
# their own database, and the only network the job needs is the GitHub release for
# promtool.
on:
  push:
  pull_request:

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  suite:
    name: Suite against Postgres 16
    runs-on: ubuntu-latest
    timeout-minutes: 15

    services:
      postgres:
        image: postgres:16
        env:
          # The image's POSTGRES_USER is a superuser, which is what the tests need:
          # livedb.py creates and drops a scratch database per test class. On the real
          # host the collector never runs as a superuser.
          POSTGRES_USER: garmin
          # A throwaway password. It guards nothing: an ephemeral database inside an
          # ephemeral runner, with no route in from outside. The real one lives in
          # .env on .227 and is never committed.
          POSTGRES_PASSWORD: ci-throwaway-password
          POSTGRES_DB: postgres
        ports:
          - 5432:5432
        options: >-
          --health-cmd "pg_isready -U garmin -d postgres"
          --health-interval 5s
          --health-timeout 5s
          --health-retries 20

    env:
      # The views must not depend on the runner's zone. If one does, that is a bug to
      # report, not something to paper over with a different TZ here.
      TZ: UTC
      GARMIN_TEST_PG: "1"
      PGHOST: 127.0.0.1
      PGPORT: "5432"
      PGUSER: garmin
      PGPASSWORD: ci-throwaway-password
      # livedb.py connects to this to CREATE/DROP the scratch databases.
      PGDATABASE: postgres
      # Set, so the grafana_ro tests RUN instead of skipping. Throwaway, cluster-local.
      GRAFANA_RO_PASSWORD: ci-throwaway-grafana-password

    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
          cache-dependency-path: requirements.txt

      - name: Install the pinned requirements
        run: |
          python -m pip install --upgrade pip
          pip install -r requirements.txt

      - name: Repo hygiene
        # The same check as the pre-commit one in CONTRIBUTING.md, but on the index:
        # health data, dumps, logs and secrets must never be in `git ls-files`.
        run: |
          bad=$(git ls-files \
                  | grep -E '(^|/)(samples|raw|backups)/|(^|/)\.env$|\.log$' || true)
          if [ -n "$bad" ]; then
            echo "::error::these files must never be committed:"
            echo "$bad"
            exit 1
          fi

      - name: The whole suite, with the skip contract
        # .github/run_tests.py is `unittest discover -v` plus the contract, read from the
        # result object rather than parsed out of the log. Non-zero on a failure, an
        # error, or a skip that is not one of the two by-design complements.
        run: python .github/run_tests.py

      - name: promtool from the official release
        run: |
          set -euo pipefail
          # The version that actually loads these rules: .244 runs promtool 3.16.0
          # (revision e2e28ad) and its image is pinned to prom/prometheus:v3.16.0.
          version=3.16.0
          base="https://github.com/prometheus/prometheus/releases/download/v${version}"
          file="prometheus-${version}.linux-amd64.tar.gz"
          curl -fsSLo "/tmp/${file}"    "${base}/${file}"
          curl -fsSLo /tmp/sha256sums.txt "${base}/sha256sums.txt"
          # A checksum mismatch fails the job: a tampered or truncated tarball is worse
          # than no rules check at all.
          ( cd /tmp && grep " ${file}\$" sha256sums.txt | sha256sum -c - )
          mkdir -p /tmp/prometheus
          tar -xzf "/tmp/${file}" -C /tmp/prometheus --strip-components=1
          /tmp/prometheus/promtool --version
          /tmp/prometheus/promtool check rules monitoring/garmin-rules.yml
          # The promtool test file is the one thing tests/yamlmini.py cannot read (it
          # rejects flow collections on purpose), so this is where it is finally
          # validated for real -- and where the 13 expected alerts are executed.
          /tmp/prometheus/promtool test rules monitoring/garmin-rules.test.yml
```

**`sha256sums.txt`** lists `  <file>` (two spaces) per line; `grep " ${file}$"` plus
`sha256sum -c -` checks exactly that one file. **UNCONFIRMED:** that release `v3.16.0`
publishes `prometheus-3.16.0.linux-amd64.tar.gz` and `sha256sums.txt` — the version itself
is confirmed (`.244` runs promtool 3.16.0, revision `e2e28ad`), the asset names are not; I
have no network here. If the step 404s, the fix is one line (the asset name), and the verify
doc says how to read the real asset list.

## 3. The skip contract — derived from runs, not from reading code

### 3.1 The measurements

**Offline, `GARMIN_TEST_PG` unset** (`python3 -m unittest discover -s tests -t .`):

```
Ran 963 tests in 9.717s

OK (skipped=234)
```

234 skips, and every one of them is one of three reasons:

| Count | Reason | In CI |
|---|---|---|
| 197 | `set GARMIN_TEST_PG=1 to run the live database tests` | **run** — the variable is set and `psycopg` is installed |
| 30 | `prometheus_client is not installed here` | **run** — `requirements.txt` installs `prometheus-client==0.26.0` |
| 7 | `fitdecode is not installed here` | **run** — `requirements.txt` installs `fitdecode==0.11.0` |

**Locally with `GARMIN_TEST_PG=1`** (no `psycopg` here, so the gate falls through to the
next check):

```
Ran 963 tests in 7.718s

OK (skipped=234)
      7 skipped 'fitdecode is not installed here'
     30 skipped 'prometheus_client is not installed here'
    197 skipped 'psycopg is not installed here'
```

The **same 963** and the **same 234 test IDs** — only the reason on those 197 changed.
That is the useful fact: the gate is `GARMIN_TEST_PG` *then* `psycopg`, so a machine with
the driver installed (CI) flips those 197 from skip to run, and nothing else moves.

**The live half is yours to confirm.** `tests/livedb.py` needs a reachable Postgres, which
I do not have; batch 1 of the verify doc is where the 197 either run or a real failure
appears. What I can prove here is the arithmetic of the skip set, not the run.

### 3.2 The expected CI skip set

Exactly two, and both are "the dependency *is* present, so the absence path cannot run"
complements. Their IDs, taken from the verbose run above (they show `ok` here precisely
because the libraries are missing, which is what flips them in CI):

```
tests.test_fit.FitAvailabilityTests.test_a_missing_fitdecode_is_reported_as_a_parse_error
tests.test_metrics.MetricsUnavailableTests.test_a_missing_library_is_reported_with_a_usable_message
```

So CI must print `OK (skipped=2)` with exactly those two lines. Since `phase-10-ci`
carries no new tests, the run count stays **963**; the check does not assert that number
(it grows every phase) — it asserts the set.

### 3.3 The check, and why it does not parse the log

The first attempt parsed the verbose log. The measurement says that was wrong: a backwards
scan of `... skipped` lines found **222** unique ids against a summary of **234**, and it
attributed skips to two tests that had actually **passed**. Two structural causes:
`unittest` wraps a long id *or* a docstring onto the following lines, and a *reason string*
can contain the word "skipped" (the weekly scheduler prints
`weekly: skipped 18:00 (another collector job holds the lock)`).

So the ids come from the result object. `.github/run_tests.py`:

```python
suite = unittest.defaultTestLoader.discover("tests", top_level_dir=".")
result = unittest.TextTestRunner(verbosity=2).run(suite)   # the same -v log a human reads
unexpected, missing = verdict(result.skipped)              # (test, reason) pairs
```

`result.skipped` is authoritative — no regex, no wrapping. First try here:
`RESULT: ran=963 failures=0 errors=0 skipped=234`, which the log parse had got wrong.

`.github/check_skips.py` keeps the policy as pure functions, so it can be unit-tested:

```python
ALLOWED = frozenset({
    "tests.test_fit.FitAvailabilityTests"
    ".test_a_missing_fitdecode_is_reported_as_a_parse_error",
    "tests.test_metrics.MetricsUnavailableTests"
    ".test_a_missing_library_is_reported_with_a_usable_message",
})


def test_id(test: object) -> str:
    """``tests.test_mod.Class.method``; a ``_SubTest`` id loses its parameter suffix."""
    name = test.id() if hasattr(test, "id") else str(test)
    if " " in name:
        name = name.split(" ", 1)[0]
    return name


def verdict(skipped):
    """``(unexpected, missing)`` -- both must be empty."""
    found = {test_id(item[0] if isinstance(item, tuple) else item) for item in skipped}
    return found - ALLOWED, ALLOWED - found
```

**Both directions fail.** An unexpected skip is the obvious one; a *missing* expected skip
means `fitdecode` or `prometheus-client` did not install, so the two complements quietly
stopped being complements.

`tests/test_ci_checks.py` (8 tests) covers: the allowlist is exactly those two ids; both
ids name tests that still exist, so a rename cannot silently drop coverage; an extra skip
fails; a missing one fails; nothing-skipped fails; `(test, reason)` pairs are accepted; a
`_SubTest` id is reduced to its case.

CI exit codes: `0` contract holds, `1` failure / error / breach, `2` nothing discovered.

Two things fell out of writing it:

* `.github/workflows/ci.yml` and `.github/dependabot.yml` are added to
  `tests/test_yamlmini.py`'s `FILES`, so the repository's own parser checks the workflow on
  every push — a stray tab now fails a test rather than a run;
* the local behaviour is deliberately loud: without Postgres, `python .github/run_tests.py`
  exits **1** and lists 234 unexpected skips. That is what a machine with no database should
  look like, and it is why the contract is not wired into `python -m unittest`.

## 4. `tests/livedb.py` must set the role's password (blocking)

```python
# before
cls.applied, cls.skipped = db.migrate(cls.conn)

# after
# grafana_ro is a CLUSTER-wide role, created by 002_grafana_ro.sql without a password
# and given one by `migrate` from the environment. On .227 the real `migrate` had
# already done that, which is why the tests passed there while never setting it here.
# In CI the role is brand new, so the password has to be applied in the scratch run or
# every connect_as(...) test errors instead of skipping.
cls.applied, cls.skipped = db.migrate(
    cls.conn,
    grafana_ro_password=os.environ.get("GRAFANA_RO_PASSWORD", "").strip() or None,
)
```

`os` is already imported in that module. No production code changes.

## 5. Python 3.12 — the same version as production

The `Dockerfile` is `FROM python:3.12-slim`, so the brief's 3.12 is not a compromise: it
is exactly what `.227` runs. (My own `python3 -m unittest` runs here have been 3.13,
which is why the local numbers can differ from CI's by nothing but luck; nothing in the
tree is 3.13-only — no PEP 695 `type` aliases, no 3.13-only `match` forms, and
`datetime.UTC`/`zoneinfo`/`tomllib` are all ≥3.11.)

The pinned `requirements.txt` is installed unchanged, so CI tests the same wheels the
image does.

## 6. `README.md` and `CONTRIBUTING.md` (neither exists)

`README.md`, as small as it can honestly be:

```markdown
# Garmin

[![CI](https://github.com/zmagar/garmin/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/zmagar/garmin/actions/workflows/ci.yml)

A collector for one person's Garmin Connect data: it syncs from the Personal API, stores
the raw payloads and FIT files, normalises them into Postgres, and publishes derived
views for Grafana, a morning briefing and a weekly summary.

The design, the phase history and every decision are in [PLAN.md](PLAN.md).
How to work on it: [CONTRIBUTING.md](CONTRIBUTING.md).
```

`CONTRIBUTING.md`:

```markdown
# Working on this repository

- **A branch is mergeable only when CI is green on its last commit.** That is the rule
  that stands in when a repository-plan restriction means the GitHub setting cannot.
- Every phase gets its own branch and its own `docs/PHASEn_PLAN.md` + `PHASEn_VERIFY.md`.
  `main` is never written to directly.
- **Never commit** health data or secrets. Before every commit:

  ```bash
  git status --short | grep -E 'samples/|raw/|\.env$|backups/|\.log$'
  ```

  It must print nothing. `samples/` and `raw/` are gitignored, and CI checks
  `git ls-files` again on every push.
- Tests are stdlib `unittest`, no new dependencies without an exact pin:

  ```bash
  python -m unittest                       # offline; live tests skip
  GARMIN_TEST_PG=1 python -m unittest      # needs Postgres; nothing skips but two
  ```

- Live tests build and drop their own `garmin_test_*` scratch database. They never touch
  a real database, a real host, or the network.
```

Both files are new; `PLAN.md` stays the place for design and history.

## 7. `.github/dependabot.yml`

```yaml
version: 2
updates:
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
    open-pull-requests-limit: 3
```

Only `github-actions`, as the brief says. Python dependencies stay hand-pinned: the whole
project's premise is that a version change is a decision, reviewed in a phase.

## 8. What CI does **not** do

* no Grafana, no dashboards rendering, no `.244`
* no `.227`, no `docker compose`, no backups
* no briefing or weekly delivery (they need `HA_TOKEN` and an LLM, neither of which
  belongs in CI)
* no `psql` against a real database

The live DB tests reach *a* Postgres, which is the part that has been catching real bugs.
The rest stays yours to run from `docs/PHASEn_VERIFY.md`.

## 9. `docs/PHASE10_VERIFY.md` — the batches you run

**Batch 1 — the run is green.** After Part A is pushed:

```bash
gh run watch --branch phase-10-ci          # or: the Actions tab
```

Paste back: the `Ran N tests` line, the `OK (skipped=2)` summary, and the two `skipped`
lines from the log (they should be exactly the two in §3). Expected: green on the first
push, or a real failure to fix.

**Batch 2 — prove it can fail.** On a throwaway branch, break one live-only assertion
that the offline suite cannot see (a zone minute is ideal, from Phase 9):

```bash
git switch -c ci-canary
# in tests/test_zones_live.py, ZoneArithmeticTests.test_the_worked_example:
#   {0: 25.0, ...}  ->  {0: 26.0, ...}
git commit -am "canary: a number the offline suite cannot check"
git push -u origin ci-canary
```

Expected: the run goes **red**, and the failing line names
`tests.test_zones_live.ZoneArithmeticTests.test_the_worked_example` with
`25.0 != 26.0`. That is the proof CI reaches the live tests at all — without it, a green
badge only means the offline suite ran. Then:

```bash
git push origin --delete ci-canary && git branch -D ci-canary
```

**Batch 3 — branch protection (your call).** Settings → Branches → add a branch
protection rule (or Rulesets) for `main` requiring the `Suite against Postgres 16` check.
GitHub may not offer this for a private repository on the free plan; if the setting is not
offered, nothing is lost — the CONTRIBUTING rule stands in for it, and this doc records
that it did.

---

# Part B — the deferred cleanups

Only after the first CI run on this branch is green, same branch, separate commits.

## 10. B1 — `fitness_estimate` onto the shared HR_max functions

### 10.1 The dependent objects — and the list must be *proved*

Dropping a materialized view needs every dependent object dropped first. From the
migrations, `fitness_estimate` (created in `009`) is read by:

| Object | Created | Kind | Why it depends |
|---|---|---|---|
| `fitness_trend` | `009` | view | `from fitness_estimate f` |
| `fitness_estimate_adj` | `012` | view | `from fitness_estimate f` |
| `fitness_trend_adj` | `012` | view | over `fitness_estimate_adj` (transitive) |

`aerobic_efficiency*`, `run_hr_drift`, `run_hr_zones`, `readiness_daily`,
`runs_overview` and the `weekly`/`briefing` objects do **not** read it. A live test
(§10.5) walks `pg_depend`/`pg_rewrite` transitively and asserts that the closure is
exactly those three — so the list is evidence, not memory. If it ever comes back with a
fourth name, the migration is wrong and the test says so before it is deployed.

Nothing else has to be recreated: the unique index `fitness_estimate_activity_id_idx`,
the 13 `comment on column fitness_estimate.*`, the matview comment, 4 + 1 + 1 view/column
comments, the three `grant select … to grafana_ro`, and `REFRESH_TARGETS`
(`db.py`) all stay as they are — the objects keep their names, so the refresh hook and
the grants' *targets* are unchanged; only the objects are new, so the grants and comments
are re-issued.

### 10.2 `migrations/016_fitness_shared_hr_max.sql` — or `015`?

`016_fitness_shared_hr_max.sql`, confirmed against the tree: `migrations/` holds **15**
files and ends at `015_zones_match_watch.sql`, so this is the sixteenth and
`applied=1 skipped=15` is the right verify line. (My first draft of this plan said 14
files; that was Phase 9 memory, not `ls`.)

`015` re-creates `runs_overview` (for the watch's zone boundaries and the feel wording) —
it does not read `fitness_estimate`, so it changes nothing in §10.1's dependent list.

### 10.3 The SQL, in order

```sql
-- 1. Drop the dependents, innermost first. Their definitions are copied verbatim from
--    012 and 009 -- nothing about them changes, only what they stand on.
drop view if exists fitness_trend_adj;
drop view if exists fitness_estimate_adj;
drop view if exists fitness_trend;

-- 2. Now the materialized view can go (with its index and its comments).
drop materialized view if exists fitness_estimate;
```

Then the recreate, which is `009`'s body with **three** edits:

```sql
create materialized view fitness_estimate as
with cfg as (
    select analysis_cfg('fitness_hr_max_bpm')            as hr_max_override,
           /* ... unchanged, 009 lines 66-81 ... */
),
-- hr_max_history is GONE: analysis_hr_max() is that CTE, published as a function in
-- 014 and used here so there is one derivation in the database instead of two.
per_run as (
    select r.activity_id,
           r.local_date,
           r.indoor,
           c.*,
           rest.hr_rest_bpm,
           rest.rest_days,
           h.hr_max_bpm                                          as hr_max_derived_bpm,
           h.hr_max_bpm
      from (select runs.*, runs.start_time_local::date as local_date from runs) r
     cross join cfg c
     cross join lateral (select analysis_hr_max() as hr_max_bpm) h
     cross join lateral (
         select percentile_cont(0.5) within group (order by w.resting_hr_bpm) as hr_rest_bpm,
                count(*)                                                      as rest_days
           from wellness_daily w
          where w.resting_hr_bpm is not null
            and w.date between r.local_date - c.rest_window_days::int
                           and r.local_date - 1
     ) rest
     where r.start_time_local is not null
),
/* ... the rest of 009, unchanged ... */
```

Three edits, stated exactly:

1. delete the `hr_max_history` CTE (009 lines 91–96);
2. delete `h.runs_with_max_hr,` from `per_run`'s select list (it was never used in the
   output — checked: it appears at 104 and nowhere else) and replace
   `cross join hr_max_history h` with
   `cross join lateral (select analysis_hr_max() as hr_max_bpm) h`;
3. delete the `coalesce(nullif(c.hr_max_override, 0), case when … end)` (106–109) and
   select `h.hr_max_bpm` instead.

Everything else — the window detection, the ACSM/Karvonen/Swain maths, the
`skipped_reason` ladder — is copied unchanged, and `hr_max_derived_bpm` keeps its meaning
(the *derived* value, before the override wins) so no published column changes:

```sql
           -- the derived value, before the override: analysis_hr_max() already
           -- applies the override, so this column needs the derivation alone
           case when h.runs_with_max_hr >= c.hr_max_min_runs then h.hr_max_bpm end,
```

— which is the one place the shared function is *not* enough, and it is not published
anywhere (no `comment on column` for it, not in `fitness_trend`). **D2b** asks a simpler
question: keep `hr_max_derived_bpm` (recomputing the min-runs gate inline, three lines) or
drop the column, since nothing reads it? Recommendation: keep it and keep it honest —
it costs three lines and it is the audit trail for "did the override win?".

Then, in this order, all copied verbatim from where they came from:

```sql
create unique index fitness_estimate_activity_id_idx
    on fitness_estimate (activity_id);                    -- REFRESH ... CONCURRENTLY needs it
-- 13 comment on column fitness_estimate.*  (009 lines 249-...)
-- comment on materialized view fitness_estimate (009)
grant select on fitness_estimate to grafana_ro;

create view fitness_trend as /* verbatim from 009 */
-- 4 comment on column fitness_trend.*, comment on view fitness_trend
grant select on fitness_trend to grafana_ro;

create or replace view fitness_estimate_adj as /* verbatim from 012 */
grant select on fitness_estimate_adj to grafana_ro;

create or replace view fitness_trend_adj as /* verbatim from 012 */
grant select on fitness_trend_adj to grafana_ro;
```

The matview is created **empty** (a `create materialized view` never populates), so the
migration ends with `refresh materialized view fitness_estimate;` — plain, not
`concurrently`, because the index has just been created in this transaction and
`concurrently` cannot run inside one.

### 10.4 `DerivationDriftTests` after this

Once `fitness_estimate` *is* the functions, comparing them with an embedded copy of the
CTE proves nothing. The class becomes:

* the five fixture histories still assert `analysis_hr_max()`'s value and
  `analysis_hr_max_ok()`'s verdict (they are the function's specification);
* **new**: for every published row, `fitness_estimate.hr_max_bpm` equals
  `analysis_hr_max()` — one query, no fixture copy:
  `select count(*) from fitness_estimate where hr_max_bpm is distinct from analysis_hr_max()` → 0;
* the embedded `DERIVATION` string is deleted (§ the brief: "the embedded copy of 009's
  CTE can go").

### 10.5 The tests that make this migration safe

`tests/test_fitness_migration_live.py` (new, live):

1. **`test_the_dependent_list_is_complete`** — walk `pg_depend`/`pg_rewrite` from
   `fitness_estimate` to its full transitive closure and assert it equals
   `{fitness_trend, fitness_estimate_adj, fitness_trend_adj}`. Run **before** the
   migration elsewhere in the suite (it is cheapest as a fixture check in the same module).
2. **`test_the_numbers_do_not_move`** — the one the brief asks for:
   * copy `migrations/` to a temp dir **without** the new file (`shutil.copytree` +
     `unlink`), and `db.migrate(conn, directory=tmp)` on a fresh scratch database, so the
     database is at `014` exactly;
   * seed the Phase 7 oracle fixture (imported from `tests/test_views_oracle.py`, with its
     fixed seed), `refresh materialized view fitness_estimate`;
   * snapshot **every column of every row** of `fitness_estimate` and `fitness_trend`
     (`select * … order by 1`, values as text, so a type change cannot hide);
   * `db.migrate(conn)` on the real directory, which applies only the new file;
   * snapshot again and assert the two are **identical**, row for row and column for
     column;
   * assert the objects came back whole: the unique index exists
     (`pg_indexes.indexname`), 13 column comments on `fitness_estimate` and 4 on
     `fitness_trend` (`pg_description`), and `grafana_ro` can select all four
     (`has_table_privilege`).
3. **`test_the_refresh_hook_still_works`** — `db.refresh_views(scratch_settings,
   force=True)` returns a duration for `fitness_estimate` (which needs the unique index to
   be there, so this also proves `CONCURRENTLY` is still possible).

Plus, unchanged and required to stay green: the whole of `tests/test_views_oracle.py` and
`tests/test_fitness_views.py` (§ Acceptance: "the Phase 7 oracle passes unchanged").

## 11. B2 — one decimal on the Run detail zone bars

`grafana/dashboards/garmin-run-detail.json`, the "Time in zones" `bargauge`:

```json
    "fieldConfig": {
      "defaults": {
        "unit": "m",
        "decimals": 1,
        "min": 0,
        ...
```

and the panel test asserts it, so it cannot silently regress:

```python
def test_the_run_detail_bars_show_one_decimal(self):
    panel = self.panel(self.detail, "Time in zones")
    self.assertEqual(panel["fieldConfig"]["defaults"]["decimals"], 1)
```

The value is already `round(z.seconds / 60.0, 1)` in the SQL, so the panel was showing
`0.300` at the axis' own precision — `0.3 min` beside `1 min` is what the one decimal
fixes.

## 12. B3 — the verify-doc commands that did not paste

Two shapes, both from transcripts of what actually worked on `.227`:

1. **`psql` was never a command.** `docs/PHASE9_VERIFY.md` says "abbreviated below as
   `psql`" and then uses `psql -c "…"` 20-odd times; pasted into a shell that is a
   `command not found`. Each affected doc gets, immediately after its intro:

   ```bash
   # A shell function, so every line below pastes as-is:
   psql() { docker compose exec -T db psql -U garmin "$@"; }
   ```

   `docs/PHASE8_VERIFY.md` already spells out `docker compose exec -T db psql -U garmin`
   everywhere, so it only needs the function for consistency — or nothing, if you prefer
   it left alone; **D4** asks.

2. **`-v "$PWD/tests:/app/tests:ro"` mounted too little.** The image has `collector`,
   `garmin` and `migrations`; a test run also imports `tests/` **and** reaches
   `db.MIGRATIONS_DIR`, so the visible failures came from a half-mounted tree. The working
   form is the whole repo:

   ```bash
   docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD:/app:ro" \
     --entrypoint python collector -m unittest tests.test_weather_live -v
   ```

   One edit in `docs/PHASE8_VERIFY.md` (line 166), and `docs/PHASE9_VERIFY.md` already
   uses `$PWD:/app:ro` — it is the reference for the form.

3. **One version, not two.** `docs/PHASE3_VERIFY.md` line 469 pins
   `prom/prometheus:v3.5.0` for its `promtool test rules` line. With CI at 3.16.0 (D5, the
   version `.244` reports) the doc is updated to `v3.16.0`, so the repo names one version.

## 13. Part B verify, on `.227`

```bash
# 1. Before the migration, record the numbers you will compare against.
psql() { docker compose exec -T db psql -U garmin "$@"; }
psql -c "select count(*), round(avg(vo2max_est), 1) from fitness_estimate where vo2max_est is not null;"

# 2. The migration.
docker compose build
docker compose run --rm collector migrate            # applied=1 skipped=15
docker compose run --rm collector refresh-views --force

# 3. The same query. It must be identical: same count, same average.
psql -c "select count(*), round(avg(vo2max_est), 1) from fitness_estimate where vo2max_est is not null;"

# 4. The objects came back whole.
psql -c "select indexname from pg_indexes where tablename = 'fitness_estimate';"
psql -c "select count(*) from pg_description d join pg_class c on c.oid = d.objoid
          where c.relname = 'fitness_estimate';"        -- 13 columns + 1 view
psql -c "select analysis_hr_max() as hr_max,
                (select count(*) from fitness_estimate
                  where hr_max_bpm is distinct from analysis_hr_max()) as rows_disagreeing;"  -- 0

# 5. The live tests, and the oracle.
docker compose run --rm -e GARMIN_TEST_PG=1 -v "$PWD:/app:ro" --entrypoint python collector \
  -m unittest tests.test_views_oracle tests.test_fitness_views tests.test_fitness_migration_live -v
```

Expected: step 3 identical to step 1; `rows_disagreeing = 0`; the index present; the
oracle green **unchanged**.

---

## 14. Questions

1. ~~D1 — the migration number.~~ **Answered:** `016`, because `015_zones_match_watch.sql`
   exists. `skipped=15` stands.
2. ~~D2 — the third skip.~~ **Withdrawn:** there is no third skip. Review already replaced
   that test with `test_a_plausible_history_passes_the_matviews_hr_gates_too`, which is
   DB-gated and runs in CI. Nothing in `tests/test_zones_live.py` is deleted.
3. **D2b — `hr_max_derived_bpm`.** Keep it in the recreated matview (three extra lines,
   keeps the "did the override win?" audit trail), or drop the unused column?
   (Recommended: keep.)
4. **D3 — the Python version.** No question left: the `Dockerfile` is
   `python:3.12-slim`, so 3.12 it is. (Answered while writing §5.)
5. **D4 — `docs/PHASE8_VERIFY.md`'s `psql` lines.** Leave them fully spelled out, or add
   the same `psql()` shell function for consistency with Phase 9?
6. ~~D5 — `promtool` version.~~ **Answered: 3.16.0** (revision `e2e28ad`), and `.244`'s
   image is now pinned to `prom/prometheus:v3.16.0`. `ci.yml` downloads
   `prometheus-3.16.0.linux-amd64.tar.gz` and verifies it against that release's
   `sha256sums.txt`, exactly as before. `docs/PHASE3_VERIFY.md`'s stale
   `prom/prometheus:v3.5.0` is aligned in Part B3 — a rules file validated by a different
   promtool than the one that loads it is a false green.

## 15. UNCONFIRMED, and what I cannot run

| Thing | Why | How it settles |
|---|---|---|
| the Prometheus `v3.16.0` release assets (`prometheus-3.16.0.linux-amd64.tar.gz`, `sha256sums.txt`) | no network here | the job's own first run; if the name differs, print the release's asset list and change one line |
| that the suite is green on **3.12** | I can only run 3.13 | the first CI run (Batches 1) |
| that exactly two tests skip in CI | inferred from the skip reasons and the gates, not observed | `check_skips.py` fails loudly if it is wrong — that is deliberate |
| that `GRAFANA_RO_PASSWORD` reaches the scratch DB's `grafana_ro` | the livedb fix is untested until it runs on a fresh cluster | the `grafana_ro` tests erroring instead of skipping would say so on the first run |
| the Actions UI, the badge rendering, branch protection availability | no GitHub access | Batches 1 and 3 |
| every Part B number on real data | no host, no database | §13, and the pre/post averages you paste |

Nothing in Part A or B changes `.227`'s running behaviour except the Part B migration,
which is why §13 compares two numbers that must be identical rather than trusting the
oracle alone.
