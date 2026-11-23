# Garmin Personal API — Notes from Phase 0

Captured 2026-11-09/10 on `.227` with Garmin's official client (`garmin-connect-personal-api-python`).
Raw samples: `~/garmin-phase0/samples/` on `.227` (git-ignored; copy into `samples/` in the repo locally, never commit).

## Auth

- Base URL: `https://personal.connectapi.garmin.com`
- The API key is exchanged at `POST /personalapitoken-service/personal-api/personal-api-key/token` (`Authorization: ApiKey <key>`) for a JWT bearer token.
- **Token lifetime: 24 h** (confirmed). No refresh tokens; request a new one with the key. The official client caches it and renews it when under 1 h is left.
- Key file: `~/.config/garmin/connect-personal-api-key` (mode 600). Key expiry date: ______ (fill in from Garmin Connect settings).
- **No rate-limit headers** on responses (`HTTP/2 200`, nothing `x-rate*` / `retry-after`). Keep 2 s spacing between requests and back off on 429.

## Endpoints — all returned data

| Sample | Endpoint | Notes |
|---|---|---|
| profile | `/userprofile-service/userprofile/settings` | |
| sleep (one day) | `/sleep-service/sleep/dailySleep?date=` | **Flat object**, not wrapped in `dailySleepDTO` |
| sleep summaries | `/sleep-service/sleep/dailySleepSummariesByDate?startDate=&endDate=` | ~3.8 KB/day; check whether each entry carries the same fields as the single-day call (if so, use it for backfill) |
| hrv (one day) | `/hrv-service/hrv/{date}` | `hrvSummary` + `hrvReadings` (overnight samples) |
| hrv summaries | `/hrv-service/hrv/daily/{start}/{end}` | |
| body battery | `/wellness-service/wellness/bodyBattery/reports/daily?startDate=&endDate=` | |
| daily summaries | `/usersummary-service/v2/dailysummaries?startDate=&endDate=` | Resting HR is expected here; confirm the field name |
| heart rate (day) | `/wellness-service/wellness/dailyHeartRate?date=` | ~31 KB/day; intraday samples. Not needed for MVP |
| HR zones | `/biometric-service/heartRateZones/v2` | |
| stress | `/usersummary-service/stats/stress/daily/{start}/{end}` | **Max 28 days per request** (29+ → `400` with an empty body); flat array, one entry per day (`calendarDate`, `values`) |
| activity search | `/activitylist-service/activities/search/activities?start=&limit=[&startDate=&endDate=&activityType=]` | **Sorted newest first.** `start` is an offset |
| activity detail | `/activity-service/activity/{id}` | Summary in `summaryDTO` |
| FIT download | `/download-service/files/activity/{id}` | ZIP containing `<id>_ACTIVITY.fit` (~75 KB for one run) |

## Range length per request

Measured against the live API on `.227` (2026-11-23, Phase 1 follow-up):

| Endpoint | Longest range accepted | Evidence |
|---|---|---|
| sleep summaries, hrv summaries, body battery, daily summaries | 31 days (a whole calendar month) | `2026-10-01..2026-10-31` → `200` |
| **stress** | **28 days** | `2026-10-01..2026-10-28` → `200`; `..2026-10-29` → **`400` with an empty body (`{}`)** |
| activity search | range-limited only by paging | `start`/`limit` as the offset/page size |

So the collector keeps the **calendar-month grid**
(`raw/<endpoint>/<YYYY-MM>.json`) for every endpoint: from the 1st of the month
to the month end, clipped to today so no future date is ever sent.

**stress is the exception.** A month does not fit in one request, so its month
file is built from two: the **1st..15th** and the **16th..month end** (≤ 16 days
each), with the two day arrays concatenated in `calendarDate` order into the one
`raw/stress/<YYYY-MM>.json`. A stress response is a flat JSON array with one
entry per day (`calendarDate`, `values`), which is what makes the merge a plain
concatenation. If either half fails, the month file is not written at all: it
stays missing, counts as **one** failed file for that run, and the next run
retries it — the same way a 4xx for one night is retried.

The probe below re-checks these limits if Garmin ever changes them. One run asks
for 31 days on each endpoint (6 requests, ~12 s at the default 2 s spacing,
retries off so a refusal is immediate). Expected: five `ok` lines, plus
`FAIL ... HttpError: HTTP 400` for **stress** — that failure is the reason for
the split, not a regression. Anything else failing means the grid itself has to
move to fixed 28-day blocks anchored at 2000-01-03.

```bash
cd /opt/docker/garmin
docker compose run --rm --entrypoint python collector - <<'PY'
from datetime import date
from collector.config import Settings
from garmin.client import GarminClient

settings = Settings.from_env()
start, end = date(2026, 10, 1), date(2026, 10, 31)   # 31 days, already past
calls = {
    "sleep summaries": lambda c: c.sleep_summaries(start, end),
    "hrv summaries": lambda c: c.hrv_summaries(start, end),
    "body battery": lambda c: c.body_battery(start, end),
    "daily summaries": lambda c: c.daily_summaries(start, end),
    "stress": lambda c: c.stress(start, end),
    "activity search": lambda c: c.activities(
        offset=0, limit=20, start=start, end=end
    ),
}
with GarminClient(
    api_key=settings.api_key,
    token_cache_file=settings.token_cache_file,
    spacing_s=settings.spacing_s,
    max_attempts=1,
    timeout_s=settings.timeout_s,
) as client:
    for label, call in calls.items():
        try:
            payload = call(client)
            size = len(payload) if hasattr(payload, "__len__") else "?"
            print(f"ok   {label:16s} entries={size}")
        except Exception as exc:
            print(f"FAIL {label:16s} {type(exc).__name__}: {exc}")
PY
```

## Sleep fields (single-day response, top level)

`calendarDate`, `sleepStartTimestampLocal/GMT`, `sleepEndTimestampLocal/GMT`, `sleepTimeSeconds`, `deepSleepSeconds`, `lightSleepSeconds`, `remSleepSeconds`, `awakeSleepSeconds`, `unmeasurableSleepSeconds`, `napTimeSeconds`, `awakeCount`, `avgHeartRate`, `avgSleepStress`, `averageRespirationValue` (+ lowest/highest), `averageSpO2Value` (+ lowest/highest, `averageSpO2HRSleep`), `sleepScores` (nested: per-component qualifiers + overall score; confirm the exact path of the overall value from the sample), `sleepNeed`, `nextSleepNeed`, `sleepScoreFeedback`, `sleepScoreInsight`, `sleepWindowConfirmed`, `retro`, `userNote`.

## HRV fields

`hrvSummary`: `calendarDate`, `lastNightAvg`, `weeklyAvg`, `status` (e.g. `BALANCED`); baseline fields likely also present (check the sample). `hrvReadings`: timestamped overnight values.

## Run fields (`activity/{id}` → `summaryDTO`)

`startTimeLocal/GMT`, `distance`, `duration`, `movingDuration`, `elapsedDuration`, `averageSpeed`, `averageMovingSpeed`, `maxSpeed`, `averageHR`, `maxHR`, `minHR`, `averageRunCadence`, `maxRunCadence`, `strideLength`, `groundContactTime`, `verticalOscillation`, `verticalRatio`, `averagePower`, `maxPower`, `normalizedPower`, `totalWork`, `trainingEffect`, `anaerobicTrainingEffect`, `trainingEffectLabel`, **`activityTrainingLoad`**, `beginPotentialStamina`, `endPotentialStamina`, `minAvailableStamina`, `differenceBodyBattery`, `calories`, `steps`, `moderateIntensityMinutes`, `vigorousIntensityMinutes`, `waterEstimated`.

## Activity types seen (last 20)

`running` (11), `treadmill_running` (4), `elliptical` (2), `road_biking` (2), `indoor_cycling` (1). Older history also has `indoor_cardio`.
Runs = any `typeKey` matching `running` (covers `trail_running` if it appears). Flag `treadmill_running` as indoor: its pace/elevation come from the wrist sensor.

## What's missing

- **VO₂ max:** not present in any JSON response (search for `vo2` across all samples found nothing). Garmin strips it from API data. If wanted, we compute our own estimate from easy-run pace vs HR and label it as an estimate.
- Recovery time and performance condition: not seen either.

## History depth

- **Sleep:** 2 years back has full data (2024-11-09); 5 years back returns an empty record. Probe further back during backfill and stop at the first long run of empty days.
- **HRV:** full record 2 years back (2024-11-09: lastNightAvg 42, BALANCED).
- **Activities:** offset 400 → 2024-04-17; offset 800 → empty. So **400–800 activities total**, the oldest before April 2024.

## Backfill estimate (at 2 s spacing)

- Activities: ≤ 800 × (detail + FIT) ≈ 1,600 requests ≈ **under 1 h**. Only runs need FIT + detail; other types can be search-list rows only.
- Daily data: one request per endpoint per **calendar month**, except stress which needs two → 6 calls × ~35 months back to 2024 ≈ 210 requests ≈ **7 min** — plus one activity search per month. That is coarser than Phase 0's ≤ 28-day chunks and needs fewer requests overall. Fall back to per-day sleep only if the summaries lack fields we need.
