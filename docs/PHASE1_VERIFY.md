# Phase 1 verification (`.227`, `/opt/docker/garmin`)

Phase 1 = client + raw store. No Postgres, no normalize, no scheduling yet.

## 0. One-time preparation

```bash
cd /opt/docker/garmin

# Host directories must exist and be owned by you: Docker creates missing
# bind-mount targets as root, which the container user then cannot write to.
mkdir -p raw data

cp -n .env.example .env
# Fill in GARMIN_PERSONAL_API_KEY, and check UID/GID against `id -u` / `id -g`.
# TZ decides what "today" means inside the container (default America/Los_Angeles).
${EDITOR:-vi} .env
```

`raw/` and `data/` are git-ignored. `data/token.json` is the 24 h token cache
(mode 600); deleting it just forces a fresh token exchange.

## 1. Build

```bash
docker compose build collector
```

Compose reads `.env` for the API key **and** for the `${UID}`/`${GID}`/`${TZ}`
substitutions, so the build fails fast if `.env` is missing.

## 2. First sync — last 3 days

```bash
docker compose run --rm collector sync --since $(date -d '-3 days' +%F) 2>&1 | tee sync1.log
```

Expected, per request, one line on stderr:

```
2026-11-22T09:14:03-0800 INFO    GET /sleep-service/sleep/dailySleepSummariesByDate 200 412ms
2026-11-22T09:14:05-0800 INFO    write sleep_summaries/2026-11-19_2026-11-22.json (15611 B, missing)
2026-11-22T09:14:07-0800 INFO    skip sleep/2026-11-20.json (exists)
```

and exactly one summary line on stdout:

```
done: since=2026-11-19 until=2026-11-22 written=26 skipped=0 runs=8 failed=0 api_requests=31
```

(`written=26` = 5 range files + 4 per-day sleep files + 1 activity list +
8 run details + 8 FITs; `runs=8` matches `ls raw/fit | wc -l`. The
`api_requests` value depends on how many runs and activity pages you have.)

`api_requests` counts HTTP responses including retries and the token exchange.

## 3. Raw store contents

```bash
ls raw/sleep | tail -3            # the last 3 dates, e.g. 2026-11-20 2026-11-21 2026-11-22
ls raw/fit | wc -l                # = number of runs in those days
ls raw                             # activities activity body_battery daily_summaries fit hrv_summaries sleep sleep_summaries stress
```

`raw/sleep/<date>.json` is the single-day `dailySleep` response;
`raw/<endpoint>/<start>_<end>.json` is one range response per ≤ 28-day chunk;
`raw/fit/<id>.fit` is already unzipped; `raw/activity/<id>.json` is the detail.

## 4. Freshness: recent files refetch, older files skip

```bash
# An older range: nothing cached yet.
docker compose run --rm collector sync --since $(date -d '-10 days' +%F) --until $(date -d '-5 days' +%F) 2>&1 | tee sync2.log

# Same range again: every file exists and is older than REFRESH_DAYS, so the
# whole run must make no HTTP requests at all.
docker compose run --rm collector sync --since $(date -d '-10 days' +%F) --until $(date -d '-5 days' +%F) 2>&1 | tee sync3.log
```

```bash
grep '^done' sync3.log      # expect api_requests=0
```

```
done: since=2026-11-12 until=2026-11-17 written=0 skipped=36 runs=12 failed=0 api_requests=0
```

(`skipped=36` = 5 range files + 6 per-day sleep files + 1 activity list + 12 run
details + 12 FITs. Counts scale with your data.)

`REFRESH_DAYS=2` means *today and yesterday*: a file is refetched when the last
date it covers is today or yesterday. Per-file, not per-run -- so on a second
`sync --since $(date -d '-3 days' +%F)` the two oldest per-day sleep files are
skipped while the range files and the activity list are refetched.

Note: `sync1`'s own range *does* touch the recent window, so re-running step 2
legitimately refetches those files (reason `recent` in the log) instead of
printing `api_requests=0`. That is the point of `REFRESH_DAYS`: today's sleep
and today's runs are still being written by the watch.

Per-run files (`raw/activity/<id>.json`, `raw/fit/<id>.fit`) are immutable:
they are skipped even inside the recent window, and only `--force` replaces them.

## 5. Secret-leak check

```bash
grep -iE 'apikey|bearer|authorization|eyJ' sync*.log && echo LEAK || echo ok
```

The client logs method, **path only** (query strings and headers are never
logged), status and duration. The official library's own INFO lines are
suppressed to WARNING, so there is exactly one line per HTTP request.

## 6. Ownership

```bash
stat -c '%U %n' raw data | sort -u   # both must be you (alex), not root
stat -c '%a %U %n' data/token.json   # 600, you
```

## 7. Optional: full re-fetch

```bash
docker compose run --rm collector sync --since $(date -d '-3 days' +%F) --force 2>&1 | tee sync-force.log
```

`--force` rewrites every file in the range, including the immutable per-run
files. Writes are atomic (temp file + fsync + rename), so an interrupted run
never leaves half-written JSON behind.

## 8. Exit codes and the summary line

| stdout line | exit | meaning |
|---|---|---|
| `done: ... failed=0 ...` | 0 | every file in the range is in place |
| `failed: ... failed=N ...` | 1 | the range was walked, but N individual files could not be stored (a 4xx for that one file, or a ZIP without a `.fit`). Re-running retries exactly those files. |
| *(no line)* | 1 | fatal: bad API key, exhausted retries (429/5xx/network), unreadable local file |
| *(no line)* | 2 | bad usage, e.g. `--since` after `--until` |

`failed=` exists so one strange activity cannot block the rest of a range: each
file is fetched, stored and counted independently.

## 9. Known limits (deliberate, Phase 1)

- **Filenames encode the requested range.** A later run with a different
  `--until` writes a new chunk file and leaves the old one in place. The old file
  is still valid data, it is simply never read again by that range.
- **A missed run longer than `REFRESH_DAYS` leaves a gap.** If the last chunk was
  written while its newest day was still incomplete and you then skip more than
  `REFRESH_DAYS` days, that file no longer counts as recent. Target a newer range
  or pass `--force`. A daily/hourly sync (Phase 3) cannot hit this.
- **Per-day sleep duplicates data that is also in the sleep summaries.** It is
  written because the summary payload is not yet proven complete; drop it later
  if it is.
- **Container runs as your UID, not root.** `raw/` and `data/` must exist on the
  host before the first run (`mkdir -p raw data`), otherwise Docker creates them
  as root and the collector cannot write.
