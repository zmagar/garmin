# Phase 2 verification (`.227`, `/opt/docker/garmin`)

Phase 2 = Postgres + `normalize`. No scheduling, no derived metrics, no Grafana
dashboards yet (Phases 3–5). `raw/` stays the source of truth: the database can
be rebuilt from it at any time with `normalize --all`.

Everything below is run on `.227`. **The steps that touch `.227` were not run by
the agent** — no network, no SSH — so treat them as the acceptance test, not as
a report of a passing run. The offline test suite (`python3 -m unittest`) *was*
run locally; see §11.

## 0. One-time preparation

```bash
cd /opt/docker/garmin
git pull
cp -n .env.example .env          # if you do not have one yet
${EDITOR:-vi} .env
```

Fill in, in `.env`:

| Variable | What it is |
|---|---|
| `GARMIN_PERSONAL_API_KEY` | unchanged from Phase 1 |
| `PG_PASSWORD` | password of the `garmin` owner role. Also the DB name and the user name. `docker compose` refuses to start while it is empty |
| `GRAFANA_RO_PASSWORD` | password for the read-only `grafana_ro` role Grafana on `.244` will use. Applied by `migrate`; never in a SQL file, never logged |

Generate them with `openssl rand -base64 24` (twice). Nothing else changed:
`REFERENCE_DAYS`, `UID`/`GID`, `TZ` keep their Phase 1 values.

`backups/` is git-ignored (`.gitignore`) and is created by `backup-pre.sh`.

## 1. Build

```bash
docker compose build collector
```

The image now carries `psycopg[binary]==3.3.9`, `fitdecode==0.11.0` and the
`migrations/` directory. If a pin is wrong, this is where it fails — nothing
further will run.

## 2. Start the database and check the port binding

```bash
docker compose up -d db && docker compose ps
```

Expected: `db` is `running (healthy)`; `collector` is not started (it is a
one-shot jobs container, `restart: "no"`).

```bash
ss -ltn | grep 5433
```

Expected, exactly this shape:

```
LISTEN 0  200  192.168.0.227:5433  0.0.0.0:*
```

**`0.0.0.0:5433` or `*:5433` is a failure** — that would expose the database to
every network the host is on. The compose file publishes on the LAN address
only, so `docker compose up` refuses to start on a host that does not own
`192.168.0.227`.

## 3. Migrations

```bash
docker compose run --rm collector migrate 2>&1 | tee migrate1.log
```

Expected stdout:

```
migrate: applied=2 skipped=0
```

and, on stderr, one line per applied file plus the target (never the password):

```
2026-11-23T21:05:11-0800 INFO    migrate: target garmin@db:5432/garmin
2026-11-23T21:05:11-0800 INFO    applied 001_init.sql
2026-11-23T21:05:12-0800 INFO    applied 002_grafana_ro.sql
2026-11-23T21:05:12-0800 INFO    grafana_ro password set from GRAFANA_RO_PASSWORD
```

Second run — a no-op:

```bash
docker compose run --rm collector migrate 2>&1 | tee migrate2.log
```

```
migrate: applied=0 skipped=2
```

If `GRAFANA_RO_PASSWORD` is empty you get
`WARNING GRAFANA_RO_PASSWORD is empty: grafana_ro exists but cannot log in
until it is set in .env and \`migrate\` is run again` instead of the INFO line —
`migrate` still succeeds, and re-running it after filling the variable sets the
password.

Check the schema and the role:

```bash
docker compose exec db psql -U garmin -c '\dt'
docker compose exec db psql -U garmin -c 'select version, applied_at from schema_migrations order by version;'
docker compose exec db psql -U garmin -c '\du grafana_ro'
```

Expected: 7 tables (`activities`, `hrv_daily`, `normalize_state`, `run_laps`,
`run_samples`, `runs`, `schema_migrations`, `sleep_daily`, `wellness_daily` —
9 rows), two `schema_migrations` rows (`001_init`, `002_grafana_ro`), and
`grafana_ro` **without** `Superuser`/`Create role`/`Create DB` attributes.

## 4. Normalize (first load)

```bash
docker compose run --rm collector normalize --all 2>&1 | tee norm1.log
```

Expected, one line on stdout:

```
normalized: files=214 rows=9127 failed=0
```

(The numbers depend on your `raw/`. `files` counts raw files read, and the three
month files of one wellness month count as three. `rows` counts rows parsed out
of them; the per-file stderr lines say how many the database actually changed.)

Second run — reads the same files again and changes nothing:

```bash
docker compose run --rm collector normalize --all 2>&1 | tee norm2.log
```

```
normalized: files=214 rows=9127 failed=0
```

**The line is identical, and every per-file line now ends in `0 changed, 0 stale
removed`:**

```
2026-11-23T21:09:02-0800 INFO    sleep/2026-11-08.json: 1 row(s) parsed, 0 changed, 0 stale removed
2026-11-23T21:09:02-0800 INFO    fit/25014881498.fit: 262 row(s) parsed, 0 changed, 0 stale removed
```

The upsert compares every column (`WHERE ... IS DISTINCT FROM`), so an unchanged
row keeps its `loaded_at` and is not counted. `grep -c ' 0 changed' norm2.log`
should equal the number of per-file lines.

`stale removed` counts rows deleted before the insert: a re-read FIT is
authoritative for its own laps and 5 s samples, so a file that lost records has
the tail of the previous version removed (`... where activity_id = %s and
t_s > <last mark>`), and a detail file that is no longer a run removes its
`runs` row. On an unchanged file both counters stay at 0.

Then the incremental path, which is what Phase 3 will run hourly:

```bash
docker compose run --rm collector normalize 2>&1 | tee norm3.log
```

```
normalized: files=0 rows=0 failed=0
```

Nothing was modified since the last successful run, so nothing is read at all.
Touch one month file and run again to see the month rebuilt:

```bash
touch raw/stress/2026-11.json
docker compose run --rm collector normalize 2>&1 | tee norm4.log
```

```
normalized: files=3 rows=7 failed=0
```

`files=3` is the point of the design: **a change in one wellness file re-reads
all three files of that month**, so no column can be NULLed by a file that was
not re-read. `rows=7` is that month's days, and `0 changed` appears against them
because only the mtime moved.

A month file that is *absent* is a different matter — see §12: it warns, and
those columns become NULL, because `raw/` is the source of truth.

## 5. Spot checks

```bash
docker compose exec db psql -U garmin -c "select count(*), min(date), max(date) from sleep_daily;"
```

```
 count |    min     |    max     
-------+------------+------------
   xxx | 2024-11-09 | 2026-11-09
```

```bash
docker compose exec db psql -U garmin -c "select * from runs order by start_time desc limit 1;"
```

One row; compare distance, duration, average HR, cadence and training effect
against Garmin Connect by eye. For the sample activity the important ones are
`activity_id 25014881498`, `indoor = t`, `distance_m ≈ 2510.58`,
`duration_s ≈ 1298.018`, `avg_hr_bpm = 134`, `avg_pace_s_per_km ≈ 517.06`,
`avg_cadence_spm ≈ 142.58`, `aerobic_te = 3`, `training_effect_label =
AEROBIC_BASE`, `elev_gain_m = NULL` (a treadmill run has no elevation).

```bash
docker compose exec db psql -U garmin -c "select count(*) from run_samples where activity_id = 25014881498;"
```

```
 count 
-------
   260
```

1299 FIT records over 1298 s, one row per 5 s mark (`t_s` 0 … 1295), the record
nearest each mark kept as-is. Checks that the FIT path really ran:

```bash
docker compose exec db psql -U garmin -c "select lap_no, distance_m, duration_s, avg_hr_bpm, avg_cadence_spm from run_laps where activity_id = 25014881498 order by lap_no;"
docker compose exec db psql -U garmin -c "select sum(distance_m) from run_laps where activity_id = 25014881498;"
```

Lap 1 is 1609.34 m / 856.631 s, lap 2 is 802.94 m / 441.39 s; the sum is close
to `runs.distance_m` (2510.58) — a large mismatch means the FIT scale handling
is wrong, not that the run was odd.

```bash
docker compose exec db psql -U garmin -c "select date, total_s, deep_s, rem_s, score, avg_sleep_hr_bpm from sleep_daily order by date desc limit 3;"
docker compose exec db psql -U garmin -c "select count(*) from wellness_daily where resting_hr_bpm is not null and body_battery_high is not null and avg_stress is not null;"
docker compose exec db psql -U garmin -c "select count(*) from activities where activity_training_load is null;"
```

The last one should be `0` for recent months: `activityTrainingLoad` is in every
activity-list row.

Check that no zeros were invented for missing data:

```bash
docker compose exec db psql -U garmin -c "select count(*) from sleep_daily where total_s = 0;"
docker compose exec db psql -U garmin -c "select count(*) from run_samples where hr_bpm = 0;"
```

Both should be `0`. A night without data is a row of NULLs at most, never zeros.

## 6. The read-only role, from `.244`

From the Grafana host, as `grafana_ro`:

```bash
PGPASSWORD='the GRAFANA_RO_PASSWORD' psql -h 192.168.0.227 -p 5433 -U grafana_ro garmin -c "select count(*) from runs;"
```

```
 count 
-------
   xxx
```

```bash
PGPASSWORD='the GRAFANA_RO_PASSWORD' psql -h 192.168.0.227 -p 5433 -U grafana_ro garmin -c "delete from runs;"
```

**Must fail** with:

```
ERROR:  permission denied for table runs
```

Default privileges are in place, so a table created by a later migration is
readable without another grant. Check with a throwaway table (as the owner):

```bash
docker compose exec db psql -U garmin -c 'create table scratch_probe(id int);'
PGPASSWORD='…' psql -h 192.168.0.227 -p 5433 -U grafana_ro garmin -c 'select count(*) from scratch_probe;'   # works
docker compose exec db psql -U garmin -c 'drop table scratch_probe;'
```

## 7. Backups

```bash
./backup-pre.sh && ls -la backups/
```

```
-rw-r--r-- 1 alex alex 1048576 Nov 23 21:30 garmin-2026-11-23.dump
```

The dump is written to `garmin-<date>.dump.part` and renamed only when
`pg_dump` succeeded and the file is non-empty, so a failed dump never leaves a
truncated file that would look like a backup and evict a good one.

Run it four times (or with fake dates) and check only three remain:

```bash
ls -1t backups/garmin-*.dump | wc -l    # 3
```

Restoring, if you ever need to:

```bash
docker compose stop collector
docker compose exec -T db pg_restore -U garmin -d garmin --clean --if-exists < backups/garmin-YYYY-MM-DD.dump
```

## 8. Fresh-read behaviour after a raw file changes

```bash
# Rewrite one night with a made-up value and watch it update in place.
docker compose exec db psql -U garmin -c "update sleep_daily set total_s = 1 where date = (select max(date) from sleep_daily);"
docker compose run --rm collector normalize 2>&1 | tail -2      # files=0: raw/ did not change
docker compose exec db psql -U garmin -c "select total_s from sleep_daily where date = (select max(date) from sleep_daily);"   # still 1
docker compose run --rm collector normalize --all 2>&1 | tail -2
docker compose exec db psql -U garmin -c "select total_s from sleep_daily where date = (select max(date) from sleep_daily);"   # back to Garmin's value
```

That is the "the DB is a rebuildable cache of `raw/`" property: any row can be
put back by `--all`, and a plain run never touches a file whose mtime did not
move.

## 9. Per-day sleep vs the sleep summaries (the Phase 3 question)

`normalize` prefers `raw/sleep/<date>.json` and falls back to the
`sleep_summaries/` entry for dates that have no per-day file. If the two are
identical everywhere, Phase 3 can drop the per-day download. Compare them, field
by field, over everything you have:

```bash
cd /opt/docker/garmin
docker compose run --rm --entrypoint python collector - <<'PY'
import json, pathlib
raw = pathlib.Path("raw")
summary = {}
for f in sorted((raw / "sleep_summaries").glob("*.json")):
    for entry in json.loads(f.read_text()):
        if entry.get("calendarDate"):
            summary[entry["calendarDate"]] = entry
differing = 0
compared = 0
for f in sorted((raw / "sleep").glob("*.json")):
    day = json.loads(f.read_text())
    other = summary.get(day.get("calendarDate"))
    if other is None:
        print(f"{f.name}: no summary entry")
        continue
    shared = sorted(set(day) & set(other))
    bad = [key for key in shared if day[key] != other[key]]
    compared += 1
    differing += len(bad)
    extra = f"; summary-only: {', '.join(sorted(set(other) - set(day)))}" if set(other) - set(day) else ""
    print(f"{day['calendarDate']}: {len(shared)} shared fields, {len(bad)} differ"
          + (f" -> {', '.join(bad)}" if bad else "") + extra)
print(f"nights compared: {compared}, differing fields: {differing}")
PY
```

Expected: `differing fields: 0`, with `summary-only` naming the three keys the
summary entry adds (`breathingDisruptionSeverity`, `dailyNapDTOS`, `kidSleepNote`
— none of which `sleep_daily` stores). One such night was compared from the
Phase 0 samples and matched on all 45 shared fields.

## 10. Secret-leak check

```bash
grep -iE 'apikey|bearer|authorization|PGPASSWORD|GRAFANA_RO_PASSWORD' norm*.log migrate*.log && echo LEAK || echo ok
```

`migrate` prints the target as `user@host:port/db` and never the password; the
`ALTER ROLE ... PASSWORD` statement is built client-side and not logged.

## 11. Offline tests

Only the standard library is needed: no Docker, no network, no Postgres, no
`psycopg`, no `fitdecode`.

```bash
cd /opt/docker/garmin
python3 -m unittest
```

```
Ran 285 tests in 0.05s

OK (skipped=37)
```

(Phase 2's own numbers were 160 tests / 7 skips; Phase 3 added the scheduler,
metrics and live-database suites. `docs/PHASE3_VERIFY.md` §11 is the current
test procedure — including the rule that only **one** test may skip inside the
container.)

The 7 skips are the FIT tests: they need `fitdecode`, which is only installed in
the image. **Run the suite inside the container as well** — there the FIT tests
must run, not skip:

```bash
docker compose run --rm -v "$PWD/tests:/app/tests:ro" --entrypoint python collector -m unittest
```

```
Ran 285 tests in 0.21s

OK
```

Zero skips. If any `fitdecode`-dependent test fails there, the reader's
scale/offset handling is the first place to look (`collector/parse.py`,
`_field_value`).

What the suite covers, beyond Phase 1's 65 tests:

* every JSON parser field by field (`tests/test_parse.py`), including "a payload
  without a date is not a row" and "missing values stay NULL, never 0";
* the 5 s downsample: nearest record, exact ties, no averaging, nothing invented
  past the last record;
* the FIT path end to end on a FIT file the test builds byte by byte — laps,
  samples, `x2` cadence, FIT "invalid" sentinels becoming NULL;
* the two incremental guarantees (`tests/test_normalize.py`): changing only
  `stress/` re-reads all three wellness files and keeps resting HR and Body
  Battery intact, and re-reading `sleep_summaries/` never overwrites a date that
  has a per-day file;
* per-file transactions, the watermark, `--since`, `--all`, an unreadable file
  being counted (`failed=`) instead of aborting the run, and a broken wellness
  month being skipped rather than written half-empty;
* the stale-row pruning (a detail that is no longer a run removes its `runs`
  row; `--since` never prunes), and the warning for a missing wellness month
  file;
* the SQL `collector/db.py` builds, without a database (`tests/test_db.py`): one
  statement per chunk, parameter order following the column order, the
  `ON CONFLICT`/`IS DISTINCT FROM` shape, bounded deletes, migration
  bookkeeping (apply, skip, name the failing file), and the rule that the
  watermark only advances when `failed=0`.

## 12. Known limits (deliberate, Phase 2)

- **A deleted raw file is not detected.** The watermark is mtime-based, so
  removing a file under `raw/` leaves its rows in place until the next
  `normalize --all`. That is the rebuild path, and it is cheap. The exception is
  a wellness month file: once any file of that month is re-read, the month is
  rebuilt from what is on disk, so a missing file's columns become NULL (with a
  warning naming it) rather than keeping a value nothing on disk supports.
- **`failed=` does not advance the watermark.** A run with failures keeps the
  previous watermark, so the next run retries the bad file (and re-reads
  everything after the last good run — harmless, the upserts are idempotent).
- **"Not a run" must be explicit.** A re-read detail deletes its `runs` row only
  when the document says so (`activityTypeDTO.typeKey` is present and is not a
  running type). A payload that cannot be identified at all — no `typeKey`, no
  `activityId` — is counted in `failed=` instead, so an unexpected 200 body can
  never delete good data.
- **A FIT file without its detail JSON is loaded anyway.** `run_laps` and
  `run_samples` have no foreign key to `runs` on purpose: a contained 4xx in
  `sync` can leave one side missing, and the data that did arrive is still good.
- **`--since` is a date floor on rows, not a fetch filter.** It re-reads every
  file and drops rows dated before it.
- **No lat/lon.** FIT `position_lat`/`position_long` are not stored; the only
  FIT sample has none (treadmill), so the conversion from semicircles is
  unverified and unnecessary for Phases 3–5.
- **`hrv_daily.*_ms` is an inference.** The payload carries no unit for
  `lastNightAvg`/`weeklyAvg`; the values match Garmin's ms (rMSSD) scale. If that
  is wrong, it is a rename, not a data change.
- **`run_samples.altitude_m` is unverified.** No sample FIT records altitude
  (the treadmill run has none), so the field is mapped from the FIT profile and
  stays NULL until an outdoor run is loaded.
