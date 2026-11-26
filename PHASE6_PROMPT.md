Read `PLAN.md`, `docs/PHASE4_PLAN.md`, `docs/PHASE5_PLAN.md`, `migrations/` (001–007), `collector/` and `tests/` on `main`. We are doing **Phase 6 only**: the morning briefing pushed to my phone. **No n8n**: everything lives in the collector, in this repo, under the same tests and review as Phases 1–5. HA sensors and the Runner Sidekick connector are out of scope.

**Write your plan to `docs/PHASE6_PLAN.md` instead of printing it**, then stop and wait for my approval. The plan must include the exact message template with a worked example built from real column names, the full LLM prompt text, the number-check algorithm with examples that pass and fail, every new metric, rule and config key, and anything you could not confirm, marked UNCONFIRMED.

## Ground rules (unchanged)

- Branch `phase-6-briefing`. Don't commit; I review and push.
- No network, no SSH. Give me commands.
- **No new Python dependencies.** HTTP to Ollama and Home Assistant uses `urllib.request` from the standard library.
- Never log or print the HA token. Don't log the briefing text at INFO either: it is health data. DEBUG only.
- Tests: stdlib `unittest`. Live DB tests behind `GARMIN_TEST_PG=1`. Every HTTP call is tested against a local stub server (`http.server` on 127.0.0.1, random port) that records what it received — not with mocks of `urllib`.

## Confirmed facts (2026-11-26)

- Ollama runs on `.227` as a systemd service, `OLLAMA_HOST=0.0.0.0`, `NUM_PARALLEL=1`, `MAX_LOADED_MODELS=1`. From inside the collector container, `http://192.168.0.227:11434/api/version` returns 200.
- Installed models include `hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL` (about 52 tok/s on the P40, no thinking mode), Qwen3.6/3.8 (thinking models, need `"think": false`), `llama3.2:3b-instruct-q8_0`, and several **`:cloud` / `-cloud` models**.
- Home Assistant: `http://192.168.0.244:8123`, reachable from the container (401 without a token). A long-lived token is in `.227`'s `.env` as `HA_TOKEN`. The phone is `notify.mobile_app_alex_s_iphone_16` (NOT `…_iphone`: that is a dead old phone).
- Grafana "This morning" dashboard: `http://192.168.0.244:3000/d/garmin-morning`.
- The server runs UTC. "Today" always means `(now() at time zone analysis_tz())::date`, never `current_date`.

## 1. When the briefing is sent

- Sleep only exists after the watch syncs, so the briefing waits for it. Between **06:00 and 10:00 local**, every **15 minutes**, the scheduler runs a light check: refresh only the current month's `sleep_summaries` (one API request; explain how this fits the Phase 1 refresh rules and the advisory lock), normalize it, then look for today's row in `sleep_daily` with non-null `total_s`.
- When it appears: build and send the briefing. At **10:00** with still no sleep: send anyway, saying sleep is missing.
- **Exactly one briefing per local date**: `migrations/008_briefing.sql` adds `briefing_log(date primary key, sent_at, status, source, title, body, llm_model, llm_ms, error)`. `source` is `template` or `llm`. A failed send is recorded as such and retried at the next 15-minute slot until 10:30, then given up (and alerted, see §5). Grant nothing on it to `grafana_ro` unless you justify it.
- The hourly :17 cycle is unchanged. The 15-minute checks and the :17 cycle must never overlap: reuse the advisory lock, and say what happens when they collide.
- Times, window and interval are config (`analysis_config` or env — say which and why).

## 2. The facts and the template

- One function gathers the facts for a date from the views only: `readiness_daily` (light, reasons), `sleep_vs_baseline` (hours, % of usual, deep+REM, bedtime offset), `hrv_vs_baseline` (last night, band edges), `training_load` (acute, chronic, ratio, guard), and yesterday's run from `runs_overview` if there was one (km, pace m:ss, avg HR, drift). It returns a plain dict of already-rounded values plus their display strings.
- The **template** is the source of truth: deterministic, no LLM. Title fits a lock screen (≤ 40 chars), e.g. `Caution · HRV low`. Body ≤ 4 short lines, e.g.:
  ```
  Sleep 7.5 h (106% of usual), deep+REM 91%.
  HRV 27 ms, below your 31–40 range.
  Load not rated: too little recent training.
  Yesterday: 5.5 km easy, 6:42/km, avg HR 148.
  ```
  Missing inputs say so plainly ("No sleep recorded yet"). Unknown lights never sound alarming.

## 3. Optional Ollama rewording, with a hard guard

- Config: `BRIEFING_LLM_MODEL` (default `hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL`), empty = template only. `BRIEFING_LLM_TIMEOUT_S` (default 90, covers a cold model load). `keep_alive` short (propose a value) so the P40 is freed for other users: `MAX_LOADED_MODELS=1` means loading this evicts whatever else is loaded.
- **Health data never leaves the house.** Refuse any model whose name contains `cloud` (`:cloud`, `-cloud`), at config load and again before each call, with a test. Only `192.168.0.227:11434` (configurable host, but no external hosts: reject anything that is not a private/LAN address).
- Call `/api/generate` (or `/api/chat`) with `stream: false`, `"think": false`, low temperature. The prompt gives the model the template text and the facts and asks for the same content in friendlier words: no new facts, no advice, no medical claims, same length limit.
- **Number check:** extract every number from the LLM text (integers, decimals, `m:ss`, ranges like `31–40`, percentages). Every one must appear in the facts' display values (define the normalization: `7.5` vs `7.50`, `106%` vs `106 %`, `6:42` stays `6:42`). Any extra, missing-light, changed or invented number, any length overrun, empty output, timeout or HTTP error ⇒ send the template and count the fallback with its reason. The light word (green/caution/red/unknown or your wording) must match the template's. Show five pass and five fail examples in the plan, and test all of them.

## 4. Sending

- `POST /api/services/notify/mobile_app_alex_s_iphone_16` with `Authorization: Bearer $HA_TOKEN`, JSON `{"title": …, "message": …, "data": {"url": "<Grafana morning URL>", "group": "garmin-briefing"}}` (tapping opens the dashboard; check what the iOS companion app actually expects for `url` and mark UNCONFIRMED if you can't confirm it from the repo).
- HTTP 200 = sent. Anything else = failed, recorded with the status code, never the response body if it could echo the token.

## 5. Commands, metrics, alerts

- `python -m collector briefing [--date YYYY-MM-DD] [--dry-run] [--no-llm] [--force]`. `--dry-run` prints the facts, the template, the LLM text, the number-check verdict and what *would* be sent, and sends nothing. `--force` ignores the once-per-day rule (for testing only, still logged).
- Metrics: last briefing sent timestamp, briefings sent total by `source`, LLM fallbacks total by `reason`, last LLM duration. Persisted and restored across restarts like the Phase 3 metrics (a label-less gauge exports 0 — remember why that mattered).
- Alert rule `GarminBriefingMissed` in `monitoring/garmin-rules.yml`: no briefing for the current local day by 10:45 Pacific. PromQL has no time zones: explain how the rule handles PST/PDT, and pin both seasons with `promtool test rules` cases in `monitoring/garmin-rules.test.yml`.

## 6. Tests

- Template: every combination of present/missing sleep, HRV, load-guard and yesterday's run; title length; no `None`/`nan` ever reaches the text.
- Number check: the plan's examples, plus property-style cases generated from real-looking facts.
- Cloud-model and external-host refusal.
- Scheduling: the 06:00–10:00 window across a DST change, the 10:00 fallback, once per day, retry until 10:30, no overlap with :17.
- Live (GARMIN_TEST_PG): facts from the views on fixture data; `briefing_log` dedupe under two concurrent callers.
- HTTP: stub Ollama (good text, invented number, timeout, 500) and stub HA (200, 401, 500) — assert the exact request bodies and headers, and that the token never appears in logs.

## 7. Verify doc (`docs/PHASE6_VERIFY.md`)

Numbered batches for `.227`, each with the expected output: build, migrate (`applied=1 skipped=7`), container tests (`OK (skipped=2)` — say if the skip count changes and why), `briefing --dry-run --no-llm`, `briefing --dry-run` with the LLM (time it), one real send with `--force` to my phone, the scheduler logs across one morning window, the metrics, the new rule on `.244` (copy from my desktop, promtool, reload), and rollback.

Don't report the phase as done until the live tests pass against real Postgres, and say clearly what you could not verify (Ollama output quality, the phone, the real morning).
