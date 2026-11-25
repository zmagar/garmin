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
| sleep (one day) | `/sleep-service/sleep/dailySleep?date=` | **Flat object**, not wrapped in `dailySleepDTO`. **Not fetched since Phase 3**: on 54 nights on `.227` the response was identical to the `dailySleepSummariesByDate` entry for the same date, field for field, so the summaries are the only sleep source. The endpoint still works if a single night is ever needed |
| sleep summaries | `/sleep-service/sleep/dailySleepSummariesByDate?startDate=&endDate=` | ~3.8 KB/day. **Confirmed:** each entry carries the same fields as the single-day call (45 shared fields, values identical on the night compared in Phase 2), plus `breathingDisruptionSeverity`, `dailyNapDTOS`, `kidSleepNote` |
| hrv (one day) | `/hrv-service/hrv/{date}` | `hrvSummary` + `hrvReadings` (overnight samples) |
| hrv summaries | `/hrv-service/hrv/daily/{start}/{end}` | **Wrapper object** `{"hrvSummaries": [...], "userProfilePk": N}` — one entry per day |
| body battery | `/wellness-service/wellness/bodyBattery/reports/daily?startDate=&endDate=` | Flat array, one entry per day: `date`, `charged`, `drained`, `bodyBatteryValuesArray` = `[[epoch_ms, level], ...]` (only **2 points per day** in the capture, so max/min of that array is Garmin's own high/low) |
| daily summaries | `/usersummary-service/v2/dailysummaries?startDate=&endDate=` | **Wrapper object** `{"data": [...]}`. Resting HR is `data[].heartRate.restingValue` (Phase 2, confirmed) |
| heart rate (day) | `/wellness-service/wellness/dailyHeartRate?date=` | ~31 KB/day; intraday samples. Not needed for MVP |
| HR zones | `/biometric-service/heartRateZones/v2` | |
| stress | `/usersummary-service/stats/stress/daily/{start}/{end}` | **Max 28 days per request** (29+ → `400` with an empty body); flat array, one entry per day: `{calendarDate, values}`, where **`values` is an object** — `overallStressLevel`, `highStressDuration`, `lowStressDuration`, `mediumStressDuration`, `restStressDuration` (seconds). `overallStressLevel` is Garmin's daily average; `daily_summaries[].stress.avgLevel` carries the same number |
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
entry per day (`{calendarDate, values}`), which is what makes the merge a plain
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

`calendarDate`, `sleepStartTimestampLocal/GMT`, `sleepEndTimestampLocal/GMT`, `sleepTimeSeconds`, `deepSleepSeconds`, `lightSleepSeconds`, `remSleepSeconds`, `awakeSleepSeconds`, `unmeasurableSleepSeconds`, `napTimeSeconds`, `awakeCount`, `avgHeartRate`, `avgSleepStress`, `averageRespirationValue` (+ lowest/highest), `averageSpO2Value` (+ lowest/highest, `averageSpO2HRSleep`), `sleepScores` (nested: per-component qualifiers + the overall score at **`sleepScores.overall.value`**, with `sleepScores.overall.qualifierKey`; confirmed in Phase 2), `sleepNeed`, `nextSleepNeed`, `sleepScoreFeedback`, `sleepScoreInsight`, `sleepWindowConfirmed`, `retro`, `userNote`.

A day the watch was not worn comes back as an object with **every field null**
(`calendarDate` included) — not an error. Phase 2 turns that into no row at all.

## HRV fields

`hrvSummary`: `calendarDate`, `lastNightAvg`, `weeklyAvg`, `status` (e.g. `BALANCED`), plus `lastNight5MinHigh`, `feedbackPhrase` and a `baseline` object
(`balancedLow`, `balancedUpper`, `lowUpper`, `markerValue`) — confirmed in the
sample; the month file carries the same fields per day, wrapped as
`{"hrvSummaries": [...]}`. `hrvReadings`: timestamped overnight values.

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

## Confirmed in Phase 2 (normalize)

Re-read of the same samples while building the normalized tables. These are the
facts `collector/parse.py` relies on, checked field by field.

### Sleep

- Single-day `dailySleep` and a `dailySleepSummariesByDate` entry have the same
  shape: of 48 keys, **45 are shared and identical** on the one night present in
  both samples (2026-11-08). The summary entry adds `breathingDisruptionSeverity`,
  `dailyNapDTOS`, `kidSleepNote`.
- On `.227` that was checked over **54 nights of real data in Phase 3: 0
  differing fields**. That is why `sync` stopped downloading the per-day sleep
  endpoint; `raw/sleep/` is read-only legacy, and `normalize` still prefers any
  file already there.
- Overall score path: `sleepScores.overall.value` (+ `.qualifierKey`). Present on
  2-year-old nights too.
- A night without data is an object with every field null, `calendarDate`
  included (2021-11-10 sample). No date ⇒ no row.
- `avgHeartRate` is null on the 2024-11-09 sample while everything else is
  populated, so it must be nullable, not zero.

### HRV

- The month endpoint returns `{"hrvSummaries": [...], "userProfilePk": N}` — a
  wrapper object, **not** a bare array. Each entry: `calendarDate`,
  `lastNightAvg`, `weeklyAvg`, `lastNight5MinHigh`, `status`, `feedbackPhrase`,
  `baseline{balancedLow, balancedUpper, lowUpper, markerValue}`.
- No unit is carried anywhere in the payload; the numbers are on Garmin's ms
  (rMSSD) scale.

### Wellness

- `dailysummaries` → `{"data": [...]}`; resting HR is
  `data[].heartRate.restingValue` (53 on 2026-11-08, same as
  `dailyHeartRate.restingHeartRate`).
- `bodyBattery/reports/daily` → `[].bodyBatteryValuesArray` holds **2 points**
  per day (`[[epoch_ms, level], ...]`). Max/min of those points equals
  `daily_summaries[].bodyBattery.maxValue/minValue` on all 7 checked days.
- `stress/daily/{start}/{end}` → `[].values` is an **object**
  (`overallStressLevel`, `*StressDuration` in seconds), not a value array.
  `overallStressLevel` equals `daily_summaries[].stress.avgLevel` on all 7 days.

### Activities (search list) vs activity detail

- List rows carry `activityTrainingLoad` (20/20) and `elevationGain`
  (13/20 — absent for `treadmill_running`, `elliptical`, `indoor_cycling`).
  `beginTimestamp` (epoch ms) is present in all rows and is the cleanest UTC
  start; `startTimeGMT` is the same instant spelled `"YYYY-MM-DD HH:MM:SS"`.
- Activity detail spells `startTimeGMT`/`startTimeLocal` with a `T` and a
  fractional second (`"2026-11-09T00:37:30.0"`), and the zone is only in
  `timeZoneUnitDTO.timeZone` — the payload never carries a UTC offset.
- Detail has **no `lapDTOs`**; laps must come from the FIT. `summaryDTO` has no
  `aerobicTrainingEffect` key: Garmin's aerobic Training Effect is
  `summaryDTO.trainingEffect` (`trainingEffectLabel` confirms it), and the list
  row calls the same number `aerobicTrainingEffect`.
- `summaryDTO.elevationGain` is **unconfirmed** — the only detail sample is a
  treadmill run, which has no elevation field. `runs.elev_gain_m` therefore falls
  back to the activity-list row's `elevationGain`.

### FIT (`<id>_ACTIVITY.fit`)

Verified by decoding the binary of the sample run (1299 records, 2 laps):

| Fact | Evidence |
|---|---|
| `lap` field numbers | `total_elapsed_time` 7, `total_timer_time` 8, `total_distance` 9 (/100), `avg_speed` 13 / `enhanced_avg_speed` 110 (/1000), `max_speed` 14 / `enhanced_max_speed` 111, `avg_heart_rate` 15, `max_heart_rate` 16, `avg_cadence` 17, `avg_power` 19, `total_ascent` 21, `total_descent` 22 |
| `session` field numbers | `start_time` 2, `total_elapsed_time` 7, `total_distance` 9, `avg_heart_rate` 16, `max_heart_rate` 17, `avg_cadence` 18, `avg_power` 20 (`enhanced_avg_speed` 124) |
| `record` field numbers | `heart_rate` 3, `cadence` 4, `distance` 5 (/100), `power` 7, `enhanced_speed` 73 (/1000), `fractional_cadence` 53, `altitude` 2 / `enhanced_altitude` 78 (/5, −500) |
| Cadence unit | per leg: laps carry 71 and 70 rpm while the API's `averageRunCadence` is 142.58 spm — a factor of 2 |
| No altitude | this indoor run records no `altitude`/`enhanced_altitude` at all, and no GPS (`position_lat`/`position_long`); so both map to NULL and the semicircle conversion stays unverified |
| Invalid sentinels | `0xFFFF` (uint16), `0x7FFFFFFF` (sint32) appear for "no value" (e.g. `total_ascent` on a treadmill) and must become NULL, never a number |
| Ground contact | `stance_time` 40 / `stance_time_percent` 41 are `0xFFFF` in every record of this file, so per-sample GCT is unavailable here (the API's `summaryDTO.groundContactTime` is 324 ms) |
