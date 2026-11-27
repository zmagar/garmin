Read `PLAN.md`, `docs/PHASE4_PLAN.md`, `docs/PHASE6_PLAN.md`, `migrations/` (001–008), `collector/` (especially `collector/briefing/`), `grafana/` and `tests/` on `main`. We are doing **Phase 7 only**: (A) a running-fitness estimate ("VO₂ estimate") and (B) a weekly summary pushed to my phone on Sunday evening.

**Write your plan to `docs/PHASE7_PLAN.md` instead of printing it**, then stop and wait for my approval. The plan must include every formula with its inputs and units, the exact SQL of new views, a worked example with numbers, the weekly message template with a worked example, every new metric/rule/config key/panel, and anything you could not confirm, marked UNCONFIRMED.

## Ground rules (unchanged, plus lessons from Phases 5–6)

- Branch `phase-7-fitness-weekly`. Don't commit; I review and push. No network, no SSH. No new Python dependencies.
- **Every function you add runs, un-mocked, in at least one test.** Phase 6 shipped a crash in `refresh_sleep_stage` because only fakes of its neighbours were tested; frozen dataclasses must be exercised for real.
- **Live fixtures must cover "today" and full windows** (28-day load, 60-day HRV baseline, whatever your new views need). Phase 6's live tests failed on the first real-DB run because the fixture stopped at yesterday.
- **Grafana:** never a function call inside a macro argument (Grafana ends the argument at the first `)`); use `(expr) between $__timeFrom() and $__timeTo()`. Dates in tables are `to_char` text, never a bare `date`. Pace is `m:ss` text in tables.
- **Today** is `(now() at time zone analysis_tz())::date`, never `current_date` (the server is UTC).
- Thresholds and constants live in `analysis_config` (migration), with a description each — never typed into SQL, Python or dashboard JSON.

## A. VO₂ estimate (labelled as an estimate everywhere)

Garmin's own VO₂ max is not in the API, so we estimate a trend from runs we already store. Use an established, documented method — propose it and cite the source formula in the plan. The expected shape (adjust if you have a better-founded one, and say why):

1. **Oxygen cost of running** from speed and grade, per sample window, with the ACSM running equation: `VO₂ = 0.2·v + 0.9·v·grade + 3.5` (ml/kg/min, v in m/min, grade as a fraction from `run_samples` altitude over distance, smoothed).
2. **Relative intensity** as % heart-rate reserve: `%HRR = (HR − HR_rest) / (HR_max − HR_rest)`. HR_rest = median `wellness_daily.resting_hr_bpm` of the 7 days before the run. HR_max = config `fitness_hr_max_bpm` if set, else the highest `runs.max_hr_bpm` of the last 365 days, and the plan must show what that is on my data and warn if it looks implausible.
3. **Swain's %HRR ≈ %VO₂R** gives `VO₂max_est = (VO₂ − 3.5) / %HRR + 3.5`.
4. **Only steady, valid windows**: outdoor runs only (treadmill speed comes from the wrist), skip the first N minutes (warm-up, HR lag), 60-second windows with stable pace and HR (define "stable"), %HRR within a config band (e.g. 0.55–0.85), plausible speed. A run gets an estimate only with ≥ M valid windows; its value is the median of the windows.
5. **Trend**: the per-run estimates and a rolling 28-day median. Show how noisy it is on my real history before calling it useful (the verify doc must print the spread).

Deliverables: `migrations/009_fitness.sql` (config keys + a view or materialized view `fitness_estimate` per run and `fitness_trend` per day; say which is materialized and how it is refreshed — the existing post-normalize refresh hook), a Python oracle that recomputes it independently in tests (as `tests/test_views_oracle.py` does for Phase 4), and a Runs-dashboard panel "Fitness estimate (VO₂, est.)" with per-run points and the 28-day median line.

## B. Weekly summary (Sunday evening)

- Sent **Sunday at 18:00 local** (config), for the ISO week Monday–Sunday that is ending. Once per week, deduped in `weekly_log(week_start primary key, …)` like `briefing_log` (same claim/retry/stale-claim rules, same `revoke … from grafana_ro`). Retry until 21:00, then give up and alert.
- Content (facts from views only; template is the source of truth, ≤ 5 lines, title ≤ 40 chars):
  - runs, km (outdoor/treadmill), longest run — vs the previous 4-week average
  - load: end-of-week acute vs chronic and the ratio (respect the Phase 4.1 guard: "not rated" when the base is tiny)
  - sleep: average hours vs baseline, consistency (bedtime SD)
  - HRV: week mean vs the previous week and vs the range
  - fitness estimate: latest 28-day median vs 4 weeks ago, or "not enough steady runs" — never a number from fewer than M runs
- **Reuse, don't copy**, the Phase 6 machinery: `guard.check` (numbers both directions, verdict line, length), the LLM call (cloud and off-LAN refusal, `think: false`, `keep_alive`), and the HA push (`notify.mobile_app_alex_s_iphone_16`, `data.url` to the Runs dashboard, `group`/`thread-id` = `garmin-weekly`). If those need a small refactor to take a different template or verdict word set, do it and keep every Phase 6 test passing unchanged.
- Scheduler: one more deadline in the existing `serve()` loop; must not overlap the hourly :17 cycle or a morning check (advisory lock). Sunday 18:00 must survive the DST change week.
- CLI: `python -m collector weekly [--week YYYY-MM-DD] [--dry-run] [--no-llm] [--force]`, mirroring `briefing`.
- Metrics + rule: last weekly sent timestamp, a deadline gauge and a window-start gauge like Phase 6, and `GarminWeeklyMissed` with `promtool test rules` cases in both seasons: "sent Sunday 18:05, evaluated 21:30 ⇒ quiet", "not sent ⇒ fires", "last week's send only ⇒ fires", "evaluated Sunday 17:00 ⇒ quiet".

## Tests

- Fitness: the formula on hand-computed windows; every window filter (warm-up, stability, %HRR band, treadmill, speed) with a case that is just inside and just outside; HR_max fallback and override; the oracle matches the view on a multi-month fixture; a deliberately broken formula fails the oracle.
- Weekly: template for every combination of present/missing parts; dedupe under two concurrent callers (live); scheduling across DST and the 21:00 give-up; guard cases with weekly numbers; stub Ollama and stub HA servers as in Phase 6.
- Dashboard: the new panel runs as `grafana_ro` in the live panel-SQL test, with macros expanded Grafana's way.

## Verify doc (`docs/PHASE7_VERIFY.md`)

Numbered batches for `.227` and `.244` with expected output: build, migrate (`applied=1 skipped=8`), container tests (`OK (skipped=2)`), the fitness estimate on my real history (count of runs with an estimate, median, spread, the HR_max used), `weekly --dry-run --no-llm` and `--dry-run` for the current week, one real `--force` send, the dashboard copied to `.244` and checked, the rule copied/validated/reloaded on `.244`, rollback.

Don't report the phase as done until the live tests pass against real Postgres, and say clearly what you could not verify.
