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
2026-11-22T09:14:05-0800 INFO    write sleep_summaries/2026-11.json (49611 B, missing)
2026-11-22T09:14:07-0800 INFO    write activities/2026-11.json (8812 B, missing)
```

There is no per-day sleep file any more: since Phase 3 `sync` does not call the
single-day sleep endpoint at all (54 nights on `.227` showed it is identical to
the summaries entry for the same date). Any `raw/sleep/<date>.json` written by an
older version is left alone and still wins in `normalize`.

and exactly one summary line on stdout:

```
done: since=2026-11-20 until=2026-11-23 written=26 skipped=0 runs=8 failed=0 api_requests=29
```

The raw store is on a **calendar-month grid**, so a 3-day request still fetches
its whole month (from the 1st, never past today):

`written=26` = 5 range files + 1 activity list (all `2026-11.json`) + 4 per-day
sleep files + 8 run details + 8 FITs. `runs=8` matches `ls raw/fit | wc -l`.
`api_requests` depends on how many runs and activity pages you have, and counts
HTTP responses including retries and the token exchange; stress costs **two**
requests per month (Garmin caps that endpoint at 28 days), the other four
endpoints one.

## 3. Raw store contents

```bash
ls raw/sleep | tail -3            # the last 3 dates, e.g. 2026-11-21 2026-11-22 2026-11-23
ls raw/fit | wc -l                # = number of runs in those days
ls raw                             # activities activity body_battery daily_summaries fit hrv_summaries sleep sleep_summaries stress
ls raw/sleep_summaries            # 2026-11.json -- one file per month, nothing else
```

| Path | What it holds |
|---|---|
| `raw/<endpoint>/<YYYY-MM>.json` | one range response per calendar month (`sleep_summaries`, `hrv_summaries`, `body_battery`, `daily_summaries`, `stress`). `stress/<YYYY-MM>.json` is merged from two requests — the 1st..15th and the 16th..month end — because that endpoint rejects ranges over 28 days |
| `raw/activities/<YYYY-MM>.json` | the whole activity list for that month |
| `raw/sleep/<date>.json` | **legacy** single-day `dailySleep` responses from before Phase 3 — no longer fetched, still read by `normalize` |
| `raw/activity/<id>.json` | one run's detail |
| `raw/fit/<id>.fit` | one run's FIT, already unzipped |

The month name comes from the month itself, so **a given date always lands in
the same file**, whichever `--since` asked for it. Files from the older
`<start>_<end>.json` layout are not read any more and are not deleted; remove
them by hand if you want a clean tree.

## 4. Freshness: recent months refetch, complete months skip

A month file is fetched when it is missing, when `--force` is given, while its
clipped end is inside `REFRESH_DAYS` (default 2 = today and yesterday), and
**once after the month ends if it was stored while the month was still open**.

That last rule is why a month first collected on the 10th is revisited after the
30th: the final days were still being written by the watch. The marker is the
file's **mtime** — no sidecar — so a refetch (a fresh atomic write) moves it past
the month end and the rule cannot fire twice. (With `REFRESH_DAYS` above 2 the
recent window can also revisit a just-ended month for a day or two; that is the
same harmless refetch, and it still settles.)

```bash
# Last month has ended, so its files are final once written.
PREV_START=$(date -d "$(date +%Y-%m-01) -1 month" +%F)
PREV_END=$(date -d "$(date +%Y-%m-01) -1 day" +%F)

docker compose run --rm collector sync --since "$PREV_START" --until "$PREV_END" 2>&1 | tee sync2.log
docker compose run --rm collector sync --since "$PREV_START" --until "$PREV_END" 2>&1 | tee sync3.log

grep '^done' sync3.log      # expect api_requests=0
```

```
done: since=2026-10-01 until=2026-10-31 written=0 skipped=61 runs=12 failed=0 api_requests=0
```

(`skipped=61` = 6 month files + 31 per-day sleep files + 12 run details +
12 FITs. Counts scale with your data.) On the 1st of a month this example is
still "recent" for yesterday, which is the last day of last month — the reason
string in the log says which rule fired.

The completion refresh, end to end (works on any month that has ended):

```bash
# Pretend October was stored while it was still running...
touch -d "2026-10-05 12:00" raw/sleep_summaries/2026-10.json

# ... then a sync refetches it once (reason "incomplete") ...
docker compose run --rm collector sync --since 2026-10-01 --until 2026-10-31 2>&1 | tee sync4.log
grep 'sleep_summaries/2026-10.json' sync4.log     # line ends in "incomplete)"

# ... and the run after that skips it again.
docker compose run --rm collector sync --since 2026-10-01 --until 2026-10-31 2>&1 | tee sync5.log
grep -c 'skip sleep_summaries/2026-10.json (exists)' sync5.log    # 1
```

Per-day sleep files were dropped in Phase 3 (see `docs/API_NOTES.md`); the
`REFRESH_DAYS` rule now applies to the month grid only. Per-run files
(`raw/activity/<id>.json`, `raw/fit/<id>.fit`) are immutable: they are skipped
even inside the recent window, and only `--force` replaces them. Runs get detail
and FIT only when the run's own date is inside `[since, until]`.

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
docker compose run --rm collector sync --since "$PREV_START" --until "$PREV_END" --force 2>&1 | tee sync-force.log
```

`--force` rewrites every file in the range, including the immutable per-run
files. Writes are atomic (temp file + fsync + rename), so an interrupted run
never leaves half-written JSON behind.

## 8. Exit codes and the summary line

| stdout line | exit | meaning |
|---|---|---|
| `done: ... failed=0 ...` | 0 | every file in the range is in place |
| `failed: ... failed=N ...` | 1 | the range was walked, but N individual files could not be stored (a 4xx for that one file, a ZIP without a `.fit`, a malformed payload). Re-running retries exactly those files. |
| *(no line)* | 1 | fatal: bad API key, exhausted retries (429/5xx/network), unreadable local file |
| *(no line)* | 2 | bad usage, e.g. `--since` after `--until`, or `--since` in the future |

`failed=` exists so one strange activity cannot block the rest of a range: each
file is fetched, stored and counted independently. A fatal error is logged as a
single line truncated to 300 characters, so an HTML error page from Garmin
cannot flood the log.

## 9. Offline tests

No Docker, no network, no third-party packages needed — the suite stubs both
`requests` and `garmin_personal_api` under `tests/stubs/`:

```bash
cd /opt/docker/garmin
python3 -m unittest
```

```
......................................................
----------------------------------------------------------------------
Ran 65 tests in 0.058s

OK
```

What it covers: the month grid (identical files and contents for different
`--since` values, clipping at today, leap Februaries), the once-after-month-end
refresh and its exact boundary (mtime on the month's last day refetches, the day
after does not), the recent window, `--force`, windowed per-day sleep and runs,
activity paging, atomic writes, FIT extraction and its limits, contained vs fatal
HTTP errors, the client's retry/backoff/401-refresh rules, the one-line request
log, the no-secret-in-the-log check, the stress halving (a 31-day month makes
exactly two requests and keeps both halves in date order; a failed half writes
nothing and counts as one file), and the CLI's exit codes plus the
300-character fatal line. Every stored date is derived from `date.today()`, so the
suite behaves the same on any machine on any day.

## 10. Known limits (deliberate, Phase 1)

- **A month is the unit of fetching.** `sync --since $(date +%F)` asks for the
  whole current month, not just today: fewer requests overall, but a 1-day
  request still downloads the month.
- **mtime is the completion marker.** It survives `cp -a`/`rsync -a` and the
  container's own writes; a copy that drops timestamps only costs one extra
  refetch per month. Deleting a month file also deletes the marker, which simply
  means it is fetched again.
- **stress is fetched in halves.** Its endpoint rejects ranges over 28 days (29+
  answers `400` with an empty body), so `stress/<YYYY-MM>.json` costs two requests
  (1st..15th, 16th..month end). A failed half leaves the month file unwritten and
  counts as one failed file. The other four endpoints take a whole month; the
  limits are measured and recorded in `docs/API_NOTES.md`, with a probe to
  re-check them.
- **A month becomes final after its completion refresh.** A run that only reaches
  Garmin later (the watch syncing to the phone the next day) is not in the month
  file any more; `--force` on that month picks it up. Runs are picked up while
  their month is still inside `REFRESH_DAYS`, which normally covers a next-morning
  sync.
- **Per-day sleep duplicates data that is also in the sleep summaries.** It is
  written because the summary payload is not yet proven complete; drop it later
  if it is.
- **Container runs as your UID, not root.** `raw/` and `data/` must exist on the
  host before the first run (`mkdir -p raw data`), otherwise Docker creates them
  as root and the collector cannot write.
