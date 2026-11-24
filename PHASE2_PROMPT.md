Read `PLAN.md` (Phase 2 section), `docs/API_NOTES.md`, the merged Phase 1 code (`collector/`, `garmin/`, `tests/`), and the real samples in `samples/`. We are doing **Phase 2 only**: Postgres + normalize. No scheduling, no Grafana dashboards, no derived metrics (those are Phases 3–4).

Plan mode first. Before editing anything, reply with:
1. The files you'll create/change and what each does.
2. The full SQL for `migrations/001_init.sql`.
3. For every column: which raw file and JSON path it comes from, **checked against `samples/`**. Mark any field you could not find in a sample as UNCONFIRMED; don't guess.
4. The new `docker-compose.yml`.
Then wait for my approval.

## Ground rules (unchanged from Phase 1)

- Branch `phase-2-db`. Don't commit; I review the diff.
- No network access, no SSH. If something needs `.227`, give me the command.
- New dependencies allowed: `psycopg[binary]` and `fitdecode`, pinned to exact versions. Nothing else without asking.
- Tests: stdlib `unittest`, runnable offline with `python3 -m unittest` from the repo root. **Never put real health data in `tests/`**: copy the *shape* of the samples into small fixtures with made-up values.
- The collector must not change behaviour: `sync` works exactly as today.

## Database

- Add a `db` service: `postgres:16` (pin the minor tag), named volume `pgdata`, healthcheck with `pg_isready`, `restart: unless-stopped`.
- Publish 5432 **on the LAN interface only**: `"192.168.0.227:5432:5432"` (Grafana on `.244` reads it). Never `0.0.0.0`.
- Credentials from `.env`: `PG_PASSWORD`, `GRAFANA_RO_PASSWORD` (add both to `.env.example`, empty). DB and owner user are both `garmin`.
- A read-only role `grafana_ro`: `CONNECT` + `USAGE` + `SELECT` on all tables in `public`, plus default privileges so future tables are covered too. Created by a migration, password set from env at migrate time; never written into a SQL file.
- `collector` service gets `PG*` env vars and `depends_on: db (service_healthy)`.

## Migrations

- `migrations/NNN_name.sql`, applied in order by `python -m collector migrate`, recorded in a `schema_migrations(version, applied_at)` table. Each file runs in one transaction. Re-running `migrate` is a no-op.

## Tables (natural keys in brackets)

From `PLAN.md`, adjusted to the Phase 1 raw layout:

| Table | Key | Source |
|---|---|---|
| `sleep_daily` | `[date]` | `raw/sleep/<date>.json` (flat object) |
| `hrv_daily` | `[date]` | `raw/hrv_summaries/<YYYY-MM>.json` (check the real shape: list vs wrapper object) |
| `wellness_daily` | `[date]` | resting HR from `daily_summaries/<YYYY-MM>.json`, Body Battery high/low from `body_battery/`, average stress from `stress/` (`[{calendarDate, values}]`) |
| `activities` | `[activity_id]` | every row of `raw/activities/<YYYY-MM>.json`, all types: type key, start (local + UTC), duration, distance, avg HR, `activityTrainingLoad` if present in list rows (report whether it is) |
| `runs` | `[activity_id]` | `raw/activity/<id>.json` → `summaryDTO`, columns as in `PLAN.md` incl. `indoor` (true for `treadmill_running`) |
| `run_laps` | `[activity_id, lap_no]` | FIT `lap` messages |
| `run_samples` | `[activity_id, t_s]` | FIT `record` messages, downsampled to one row per 5 s (take the record nearest each 5 s mark; no averaging) |

Rules:
- Units in column names (`_s`, `_m`, `_ms`, `_bpm`, `_m_per_s`). Store what Garmin gives; convert only where the name says so (e.g. FIT semicircles → degrees only if you add lat/lon, which is optional).
- Timestamps: `timestamptz` from the GMT fields; dates as `date` from `calendarDate`.
- Every row gets `source_file text` (path relative to `raw/`) and `loaded_at timestamptz`.
- A day entry with no data (Garmin returns nulls for days the watch wasn't worn) becomes a row of NULLs only if it has a date; never invent zeros.

## normalize

- `python -m collector normalize [--since YYYY-MM-DD] [--all]`: reads `raw/` and upserts (`INSERT ... ON CONFLICT (key) DO UPDATE`). One transaction per source file. Running it twice changes nothing; running it after a month file is refreshed updates those days in place.
- Default (no flags): only files modified since the last successful normalize (keep a `normalize_state` row). `--all` rebuilds from every file.
- A file it can't parse is logged and counted (`failed=`), not fatal, like `sync`. One summary line on stdout: `normalized: files=… rows=… failed=…`.
- Parsing (raw JSON/FIT → row dicts) lives in pure functions with no DB access, so it's unit-tested offline. DB code is thin.

## Backups

- Add `backup-pre.sh` at the repo root (mode 755): `docker compose exec -T db pg_dump -U garmin -Fc garmin > backups/garmin-$(date +%F).dump`, keep the 3 newest. The nightly backup job on `.227` runs it automatically before tarring the stack. Tell me the `.gitignore` line for `backups/`; that file is mine to edit.

## Docs

- `docs/PHASE2_VERIFY.md` with these, plus expected output:
  ```bash
  docker compose up -d db && docker compose ps
  ss -ltn | grep 5432                       # must show 192.168.0.227:5432, not 0.0.0.0
  docker compose run --rm collector migrate
  docker compose run --rm collector migrate   # second run: no-op
  docker compose run --rm collector normalize --all 2>&1 | tee norm1.log
  docker compose run --rm collector normalize --all 2>&1 | tee norm2.log   # same row counts, nothing new
  docker compose exec db psql -U garmin -c "select count(*), min(date), max(date) from sleep_daily;"
  docker compose exec db psql -U garmin -c "select * from runs order by start_time desc limit 1;"
  docker compose exec db psql -U garmin -c "select count(*) from run_samples where activity_id = 25014881498;"
  PGPASSWORD=… psql -h 192.168.0.227 -U grafana_ro garmin -c "select count(*) from runs;"          # works
  PGPASSWORD=… psql -h 192.168.0.227 -U grafana_ro garmin -c "delete from runs;"                    # must fail
  ./backup-pre.sh && ls -la backups/
  ```
- Update `PLAN.md` Phase 2 to match what was built, and record decisions in a `## Decisions` entry.

Don't report the phase as done until `python3 -m unittest` passes, and say clearly that the `.227` steps are unverified by you.
