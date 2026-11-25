Read `PLAN.md`, `docs/API_NOTES.md`, `migrations/`, `collector/` and `tests/` on `main`. We are doing **Phase 4 only**: derived numbers as SQL, plus the readiness light. No Grafana dashboards, no alert delivery, no briefing (Phases 5–6).

**Write your plan to `docs/PHASE4_PLAN.md` instead of printing it**, then stop and wait for my approval. The plan must include:
1. Every view/table with its columns, and for each derived column the exact formula, the window it uses and what happens when there isn't enough data.
2. The migration SQL.
3. A worked example per view: a small hand-made input and the output you expect, which becomes a test.
4. Any field you need that you couldn't confirm in `samples/` or the schema, marked UNCONFIRMED.

## Ground rules (unchanged)

- Branch `phase-4-views`. Don't commit; I review and push.
- No network, no SSH. Give me commands for `.227`.
- No new Python dependencies.
- Tests: stdlib `unittest`. SQL can only be tested against real Postgres, so the view tests live with the live DB tests (`GARMIN_TEST_PG=1`, scratch database, tables truncated in `setUp`, any order must pass). Every expected number must be computed by hand in the test, not by running the view.
- Every derived column gets `COMMENT ON` with its formula, so Grafana users (me) can see what a number means.

## 0. Fix stale facts in `PLAN.md` first

- The database is published on **`192.168.0.227:5433`**, not 5432 (Phase 2 text and the Phase 5 datasource line).
- Status line: Phases 0–3 are built and verified on `.227`, and merged.
- API key expiry: 2027-11-09.

## 1. Time and dates (get these right before anything else)

- The Postgres server runs in **UTC**. Every "local" date or time-of-day must use an explicit `AT TIME ZONE 'America/Los_Angeles'` (read from the config table below, not hard-coded in each view). Never rely on the session time zone.
- A sleep row's `date` is the morning you **woke up** (Garmin's `calendarDate`).
- Readiness for day D uses the night that ended on D (sleep and HRV dated D) and training load **up to and including D−1**, because today's training hasn't happened yet when you look at it in the morning.
- Bedtime is a time of day that wraps around midnight. Compare bedtimes as minutes relative to noon (so 23:30 and 00:30 are 60 minutes apart, not 23 hours).

## 2. Config table

`analysis_config(key text primary key, value numeric, description text)`, seeded by the migration and editable with SQL. The views read from it. At least:

| key | default |
|---|---|
| `easy_run_max_avg_hr` | 150 |
| `sleep_baseline_nights` | 28 |
| `hrv_baseline_nights` | 60 |
| `min_baseline_nights` | 14 (below this, baseline columns are NULL, not guessed) |
| `readiness_sleep_ok_ratio` / `_red_ratio` | 0.90 / 0.75 |
| `readiness_hrv_red_sd` | 2 (yellow below mean − 1 SD, red below mean − this) |
| `readiness_acwr_yellow` / `_red` | 1.3 / 1.5 |
| `hr_drift_min_duration_s` | 1200 |

The time zone is stored as text, so use a second small table or a text column. Your choice; explain it.

## 3. Views

Sleep:
- **`sleep_vs_baseline`** (per date): `total_s`; the median of the previous N nights, **excluding the night itself**; the ratio between them; deep + REM share against its baseline; bedtime offset from the median bedtime, in minutes.
- **`sleep_consistency`** (per date): standard deviation of bedtime and of wake time over the trailing 14 nights, in minutes.
- **`hrv_vs_baseline`** (per date): last night's HRV, our 7-day mean, the mean and SD of the previous 60 nights, and a band (`green` / `yellow` / `red` / NULL when the baseline is too short). Include Garmin's own `weekly_avg` and `status` next to ours as a cross-check.

Training:
- **`daily_load`** (one row per calendar day, **zero-filled** with `generate_series`, so rest days count): the sum of `activity_training_load` across **all** activities, plus the count of activities. Report in the plan what share of activities actually have a training load value.
- **`training_load`** (per day): acute = 7-day mean, chronic = 28-day mean, `acwr` = acute ÷ chronic (NULL while chronic is 0 or there are fewer than 28 days of history).
- **`weekly_volume`** (per ISO week, local time): runs, km, moving time, outdoor and treadmill km separately.
- **`aerobic_efficiency`** (per easy **outdoor** run: avg HR ≤ the config value, ≥ 20 min): metres per minute per heartbeat (`speed_m_per_s * 60 / avg_hr_bpm`), plus a rolling median over the last 28 days. Treadmill runs are excluded because their speed comes from the wrist.
- **`run_hr_drift`** (per outdoor run ≥ `hr_drift_min_duration_s`): from `run_samples`, split at half the duration; speed ÷ HR for each half; `drift_pct = (first − second) / first × 100`; ignore samples missing HR or speed. Make this a **materialized view** with a unique index on `activity_id`. Add a `collector refresh-views` step that `normalize` runs (`REFRESH ... CONCURRENTLY`) only when run tables changed. Also record how long the refresh takes on the samples.

Readiness:
- **`readiness_daily`** (per date): the three inputs (HRV band, sleep ratio, ACWR as of D−1), a light per input, an overall `light` = the worst of the three, and `reasons text[]` naming each input that isn't green in plain words (e.g. `'sleep 78% of usual'`, `'HRV below normal range'`, `'load ratio 1.42'`). An input with no baseline is listed as `'… no baseline yet'` and does **not** turn the light yellow on its own. All thresholds come from `analysis_config`.

Skip `vo2_estimate`. It's too noisy from summary data to be worth showing.

## 4. Permissions and checks

- `grafana_ro` must be able to `SELECT` every new view and the materialized view. Add a live test that connects as `grafana_ro` and does so.
- The verify doc (`docs/PHASE4_VERIFY.md`) must include cross-checks against Garmin itself, with expected agreement:
  - our 7-day HRV mean vs Garmin's `weekly_avg` for the last 14 days (should match closely; explain any gap);
  - our weekly km vs what Garmin Connect shows for the last 4 weeks;
  - `readiness_daily` for the last 7 days, with the reasons.
- Plus timing: `explain analyze` on `readiness_daily` and `sleep_vs_baseline` for the full history. Each should take well under a second.

Don't report the phase as done until the live view tests pass against real Postgres, and say clearly that the `.227` steps are unverified by you.
