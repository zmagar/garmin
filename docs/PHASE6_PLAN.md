# Phase 6 — The morning briefing, inside the collector

**Status:** approved 2026-11-26 **with changes** and **built** — §14 records the
seven fixes (the inverted alert rule among them) and where the build differs from
this text. Verification: `docs/PHASE6_VERIFY.md`.

Scope: **the morning briefing only** — the morning check loop, the facts, the
template, the optional Ollama reword with its hard guard, the Home Assistant push,
its log, metrics and alert rule. No n8n. No Home Assistant sensors. No Runner
Sidekick connector.

The rule that shaped every decision below: **the template is the source of truth,
the model only rewords it, and a reword that changes a number is thrown away.**

---

## 1. Files

| File | New/changed | What |
|---|---|---|
| `migrations/008_briefing.sql` | new | `briefing_log` (+ the claim guard), no grant to `grafana_ro` |
| `collector/briefing/__init__.py` | new | package docstring, the exported API |
| `collector/briefing/facts.py` | new | one query over the views for a date → a plain dict of values **and** display strings |
| `collector/briefing/message.py` | new | the template: `render(facts) -> (title, body)`; light words; truncation |
| `collector/briefing/guard.py` | new | the number check, the light-word check, the length check |
| `collector/briefing/llm.py` | new | the Ollama call, the prompt, the cloud/off-LAN refusals |
| `collector/briefing/notify.py` | new | the Home Assistant push (`urllib.request`), token never logged |
| `collector/briefing/run.py` | new | the decision (`wait`/`send`/`retry`/`gave_up`), the log row, the orchestration |
| `collector/serve.py` | changed | a second deadline in the one loop: the 15-minute morning check |
| `collector/sync.py` | changed | `refresh_sleep_summaries()` — **one** API request, one file |
| `collector/runcycle.py` | changed | `refresh_sleep_stage()` — that request plus the normalize it needs |
| `collector/metrics.py` | changed | six briefing metrics, restore from `briefing_log` |
| `collector/config.py` | changed | `BriefingSettings` (14 keys, all env) |
| `collector/db.py` | changed | `read_time_zone()`, `claim_briefing()`, `finish_briefing()`, `read_briefing_rows()` |
| `collector/__main__.py` | changed | the `briefing` subcommand and its four flags |
| `docker-compose.yml` | changed | the new env on the `collector`/`scheduler` services |
| `.env.example` | changed | the 12 keys, documented |
| `monitoring/garmin-rules.yml` | changed | `GarminBriefingMissed` |
| `monitoring/garmin-rules.test.yml` | changed | winter and summer cases for the new rule |
| `tests/test_briefing_facts.py` | new | row → facts, formatting, never `None`/`nan` |
| `tests/test_briefing_message.py` | new | the 24-combination matrix, title/line limits |
| `tests/test_briefing_guard.py` | new | the ten worked examples in §5 plus generated cases |
| `tests/test_briefing_llm.py` | new | prompt, request shape, stub server, refusals |
| `tests/test_briefing_notify.py` | new | stub HA: 200/401/500, exact headers, no token in logs |
| `tests/test_briefing_schedule.py` | new | the window, DST, once per day, retry, give-up |
| `tests/test_briefing_run.py` | new | orchestration with fakes: all paths, flags, exit codes |
| `tests/test_briefing_live.py` | new | live: facts from the real views, claim under two callers |
| `tests/test_serve.py` | changed | two deadlines, no overlap, busy/skip accounting |
| `tests/test_metrics.py` | changed | the new metrics and their restore |
| `tests/test_alerts.py` | changed | `GarminBriefingMissed` joins the rule set |
| `docs/PHASE6_VERIFY.md` | new | §12 of this plan, as batches with expected output |
| `PLAN.md` | changed | Phase 6 marked built, decisions recorded |

Two new modules' worth of behaviour is pure (`message`, `guard`) and takes no I/O at
all, which is why the ten worked examples in §5 can be unit tests rather than
integration tests.

---

## 2. When it runs

### 2.1 The window and its ticks

Local time, from `analysis_config_text.time_zone` (the same zone the views use), never
the server's UTC:

| Key | Default | Meaning |
|---|---|---|
| `BRIEFING_WINDOW_START` | `06:00` | first check of the day |
| `BRIEFING_SEND_ANYWAY` | `10:00` | from here a check sends even without sleep |
| `BRIEFING_LAST_ATTEMPT` | `10:30` | last check that may *send* |
| `BRIEFING_WINDOW_END` | `10:45` | last check of the day; also the alert's deadline |
| `BRIEFING_CHECK_EVERY_MIN` | `15` | spacing |

Ticks are wall-clock: 06:00, 06:15, … 10:45 (20 ticks). Each tick runs
`briefing.morning()`, which decides in this order:

1. a `briefing_log` row for today is already `sent` → `already_sent`, nothing happens
   (this is the normal outcome of the 17 ticks after a 06:30 success — 20 ticks in the
   window, three of them before the send);
2. `now > BRIEFING_WINDOW_END` → the day's window is over: mark `gave_up` and stop.
   The scheduler never gets here (its last tick *is* the window end); a hand run
   after 10:45 does, and it must not push a stale briefing;
3. `now > BRIEFING_LAST_ATTEMPT` → mark the row `gave_up` (if it is `failed`) and stop;
4. today's `sleep_daily` row has a non-null `total_s`, **or** `now >= SEND_ANYWAY` →
   build and send (or retry a previous `failed` attempt);
5. otherwise → `waiting`, nothing happens, one log line at DEBUG.

So "at 10:00 with still no sleep, send anyway, saying sleep is missing" is rule 4 with
the template's "No sleep recorded yet." line, and "retry until 10:30, then give up" is
rules 3–4 together. `garmin_briefing_checks_total{result}` counts each outcome.

### 2.2 The light check: one request, one file, one normalize

Sleep only exists after the watch syncs, so waiting for it means polling it:

```python
# collector/sync.py (new)
def refresh_sleep_summaries(*, client, raw_dir, day, today=None) -> SyncStats:
    """Re-read *this month's* sleep summaries -- one request -- into raw/."""
```

It is four lines of real work around code that already exists: `MonthSpan(month_start,
month_end, request_end=day)`, one `client.sleep_summaries(span.start, span.request_end)`
call, and the existing `_write_json(path, payload, stats, raw_dir, "briefing")`. It is
the **only** endpoint touched and exactly one HTTP request per tick.

**How this fits the Phase 1 refresh rules.** Two reasons it is its own function
rather than a call to `sync()`:

* `sync()` walks *five* range endpoints per month (`sleep_summaries`, `hrv_summaries`,
  `body_battery`, `daily_summaries`, `stress`) plus the activity list and run details.
  The check needs **one** request, and it needs it every 15 minutes; five requests per
  tick would be 100 a morning against an API that sends no rate-limit headers.
* `sync()`'s `_decide_month()` is allowed to say `exists` and skip. For the current
  month it normally says `recent` (because `request_end = today ≥ today − REFRESH_DAYS`),
  but with `REFRESH_DAYS=0` — a supported setting — it would say `exists` and the check
  would poll a file it never refreshes.

So the briefing always re-reads today's month, once, and skips the decision instead of
fighting it. Everything else about the file is unchanged: same name
(`raw/sleep_summaries/<YYYY-MM>.json`), same atomic write, same fresh mtime. That last
point keeps the Phase 1 bookkeeping honest — the "stored while the month was still
open" marker still fires exactly once after the month ends, and the hourly `:17` cycle's
`recent` rule refetches the same file anyway. The check is a narrower version of what
the hourly cycle already does, not a second way of storing data. If the write fails, the
tick is recorded as failed with the reason and retried at the next one, like any other
contained failure.

Then `runcycle.refresh_sleep_stage()` — a new public wrapper around the existing
`_normalize_stage()` — normalizes **only what changed**: the watermark
(`normalize_state.last_success_at`) is read before the file is written, so the newest
mtime selects exactly that one month file. It reuses the tested accounting
(`files=`, `failed=`, `changed=`) and refreshes the materialized views only if a run
table changed (sleep changes none). It costs one parse of one month file, not a walk
of `raw/`.

Finally the check asks the database the only question it cares about:

```sql
select total_s is not null as ready from sleep_daily where date = %(day)s::date
```

### 2.3 Locks and collisions

The morning check is a collector job like `run`, `backfill` and `normalize`, so it takes
the **same session-level advisory lock** (`COLLECTOR_LOCK_KEY`) around everything it
does: the Garmin request, the normalize, the log row, the send. Three collision cases,
all of them already-solved problems:

| Collision | What happens |
|---|---|
| The `:17` cycle is running when a tick is due | The loop is single-threaded and computes the next deadline only after the cycle returns, so the tick is simply missed. Logged (`skipped 06:30 (the cycle is still running)`) and counted as `result="skipped_overrun"`. The next tick is unaffected. |
| A hand-run `backfill`/`run` holds the lock at a tick | `try_lock()` returns false, nothing runs, logged (`skipped 07:15 (another collector job holds the lock)`) and counted as `result="skipped_busy"`. No waiting, exactly like the scheduled cycle. |
| A morning tick is still running when the `:17` cycle is due | The hourly cycle starts as soon as the tick returns, so the *hourly* slot is late — and `serve()`'s existing arithmetic counts it as a skipped hourly slot in `garmin_slots_skipped_total`, which is where it belongs. Nothing is lost: a tick is one HTTP request plus one month-file parse, seconds, not minutes. |
| Two collectors somehow race for the send | Impossible while the lock is held, and the `briefing_log` claim (§7.2) is a second, database-side guarantee. |

The morning check deliberately does **not** touch `garmin_slots_skipped_total`: that
metric is documented as hourly cycles, and mixing a 15-minute schedule into it would
change what every existing rule and dashboard reads. Its skips get their own label.

### 2.4 DST

Every tick is built as `datetime.combine(day, time(h, m), tzinfo=zone)`, and steps are
wall-clock steps, so "06:00 local" is 06:00 on both sides of a transition and the
02:00 gap never appears in the window (it starts at 06:00). The one place where the
season matters is the **deadline epoch** the alert rule compares against: 10:45 is
18:45 UTC in PST and 17:45 UTC in PDT, and those are the two numbers §8.4 pins.

### 2.5 `serve()` grows a second deadline

`serve()` keeps one loop and gains one parameter:

```python
def serve(*, cycle, clock, stop_event, morning=None, morning_schedule=None, ...):
    while not stop_event.is_set():
        due = next_slot(clock(), minute)                       # the hourly cycle
        if morning is not None:
            due = min(due, next_morning_check(clock(), morning_schedule))
        ...
```

`next_morning_check(now, schedule)` is pure and returns the next tick — tomorrow's
06:00 when today's window is over, so it never starves the hourly track and never
returns a time in the past. `serve()`'s existing "one cycle at startup" and the
skipped-slot arithmetic stay exactly as they are; the morning track is additional
output, not a change to the hourly one.

---

## 3. The facts

### 3.1 The query (views only)

```sql
with day as (select %(day)s::date as d)
select day.d                                            as date,
       r.light, r.reasons, r.load_light,
       r.acwr_previous_day, r.chronic_load_previous_day,
       s.total_s, s.total_ratio, s.deep_rem_ratio,
       s.bed_offset_delta_min, s.nights_in_baseline,
       h.last_night_avg_ms, h.base_mean_ms, h.base_sd_ms, h.band,
       t.acute_load, t.chronic_load, t.acwr, t.days_in_window,
       analysis_cfg('readiness_acwr_yellow')             as acwr_yellow,
       (now() at time zone analysis_tz())::date          as local_today
from day
left join readiness_daily r on r.date = day.d
left join sleep_vs_baseline s on s.date = day.d
left join hrv_vs_baseline   h on h.date = day.d
left join training_load     t on t.date = day.d - 1
```

and, separately, yesterday's run:

```sql
select activity_id, local_date, distance_km, avg_pace_s_per_km, avg_hr_bpm,
       indoor, drift_pct,
       coalesce(avg_hr_bpm <= analysis_cfg('easy_run_max_avg_hr'), false) as easy
from runs_overview
where local_date = %(day)s::date - 1
order by moving_duration_s desc nulls last, start_time_local
limit 1
```

Every column above exists today: `readiness_daily` (light, reasons, load_light,
acwr_previous_day, chronic_load_previous_day), `sleep_vs_baseline` (total_s,
total_ratio, deep_rem_ratio, bed_offset_delta_min, nights_in_baseline),
`hrv_vs_baseline` (last_night_avg_ms, base_mean_ms, base_sd_ms, band),
`training_load` (acute_load, chronic_load, acwr, days_in_window), `runs_overview`
(distance_km, avg_pace_s_per_km, avg_hr_bpm, indoor, drift_pct). `analysis_cfg()` is
the Phase 4 helper that reads `analysis_config`.

Two deliberate choices:

* **`training_load` at `day - 1`, not `day`**: that is what readiness itself uses
  (`readiness_daily.acwr_previous_day`), because yesterday's training is what today's
  body feels. A live test asserts the two agree for the same date.
* **the longest run of yesterday** wins (`order by moving_duration_s desc`), with the
  earlier start as the tie-break. Two runs in a day is normal (a warm-up and a
  session); the briefing mentions one, and "the longest" is the one worth a sentence.

The ACWR line's "your 1.3 line" is `analysis_cfg('readiness_acwr_yellow')`, read in the
same query, not a constant — the same reason Phase 5's dashboards read the thresholds
from `analysis_config`: change the threshold once, in one place, and the briefing, the
readiness light and the charts all move together.

### 3.2 The facts dict

`facts.gather()` returns a plain dict — already-rounded numbers **and** the exact
strings the template prints. The strings are what the number check validates against,
so they are computed once, in one place:

```python
{
  "date": "2026-11-26",
  "light": "yellow",
  "light_word": "Caution",                     # green→Ready, yellow→Caution, red→Rest, unknown→Unknown
  "reasons": ["sleep 78% of usual", "HRV below normal range"],
  "label": "HRV low",                          # the title's tail, from the reason mapping
  "sleep_hours_text": "7.5 h",
  "sleep_pct_text": "106% of usual",
  "deep_rem_text": "deep+REM 91%",
  "bed_text": "bedtime 70 min late",           # only when |Δ| ≥ 45 min
  "hrv_ms_text": "27 ms",
  "hrv_range_text": "31–40",                   # base_mean_ms − base_sd_ms … + base_sd_ms
  "hrv_band": "red",
  "load_state": "guarded",                     # rated | guarded | missing
  "acwr_yellow_text": "1.3",                   # analysis_cfg('readiness_acwr_yellow')
  "load_text": "Load not rated: too little recent training.",
  "run_text": "Yesterday: 5.5 km easy, 6:42/km, avg HR 148.",
}
```

Formatting rules, all pinned by tests:

| Value | Rule | Example |
|---|---|---|
| hours | `total_s / 3600`, one decimal, trailing `.0` dropped → `7 h` | `27000 → 7.5 h` |
| percent of usual | `total_ratio × 100`, rounded to integer + `%` | `1.06 → 106%` |
| deep+REM | `deep_rem_ratio × 100`, rounded to integer + `%` | `0.91 → 91%` |
| pace | `m:ss` from `avg_pace_s_per_km`, **rounded to whole seconds first** (359.6 → 360 → `6:00`, never `5:60`) | `402 → 6:42` |
| distance | one decimal + ` km` | `5.5 km` |
| HRV range | `mean ± readiness_hrv_yellow_sd × SD`, computed in SQL, integers either side of an **en dash** | `31–40` |
| bedtime | `N min later` / `N min earlier`, only when `|Δ| ≥ 45` min; absent otherwise, so the line stays short | `70 min later` |
| missing | a fixed sentence, never a `None` | `No sleep recorded yet.` |

`None` never reaches a string: `gather()` maps every absent input to its sentence at
the boundary, so `message.render()` cannot print `None` and the test for it is a
property over the whole matrix (§10).

### 3.3 The template

```
{light_word}[ · {label}]
{line 1}
{line 2}
{line 3}
{line 4}
```

| Line | Present | Missing / not rated |
|---|---|---|
| 1 | `Sleep 7.5 h (106% of usual), deep+REM 91%.` · with a notable bedtime: `…, deep+REM 91%, bedtime 70 min late.` · no stages: `Sleep 7.5 h (106% of usual).` · no baseline: `Sleep 7.5 h, no baseline yet.` | `No sleep recorded yet.` |
| 2 | green: `HRV 35 ms, inside your 31–40 range.` · yellow: `HRV 27 ms, below your 31–40 range.` · red: `HRV 24 ms, well below your 31–40 range.` · no baseline: `HRV 35 ms, no baseline yet.` | `No HRV recorded yet.` |
| 3 | `Load 0.86 — comfortably under 1.3.` · `Load 1.42 — above your 1.3 line.` · `Load 1.62 — above your 1.5 red line.` (both numbers are `analysis_cfg` values, formatted `1.3` not `1.30`) | guard: `Load not rated: too little recent training.` · missing: `Load not rated: no data yet.` |
| 4 | `Yesterday: 5.5 km easy, 6:42/km, avg HR 148.` · treadmill: `… 5.0 km treadmill …` · drift ≥ 10%: `…, HR drift 12.1%.` | `No run yesterday.` |

Limits: title ≤ **40** characters; body ≤ **4** lines, each ≤ **70** characters; nothing
is ever wrapped or hyphenated — a line that would overflow is shortened by dropping its
optional tail (bedtime, drift) and then the last segment, never a number that stands
alone. Truncation is a test, not an accident.

The `label` in the title comes from `readiness_daily.reasons`, which the readiness view
phrases for humans (`'sleep 78% of usual'`, `'HRV below normal range'`,
`'load ratio 1.42'`). The mapping is explicit and first-match-wins:

| reason starts with | label |
|---|---|
| `sleep` | `sleep short` |
| `HRV` | `HRV low` |
| `load` | `load high` |
| anything else | (ignored) |

No mapped reason → the title is the light word alone (`Ready`, `Caution`, `Rest`,
`Unknown`).

### 3.4 Worked example — everything present

Fixture: `sleep_daily(total_s=27000)`, `sleep_vs_baseline(total_ratio=1.06,
deep_rem_ratio=0.91, bed_offset_delta_min=8)`,
`hrv_vs_baseline(last_night_avg_ms=27, base_mean_ms=35.5, base_sd_ms=4.5, band='red')`,
`training_load(day−1: chronic_load=12)`, `runs_overview(distance_km=5.5,
avg_pace_s_per_km=402, avg_hr_bpm=148, easy=true)`.

```
title: Caution · HRV low
body:
Sleep 7.5 h (106% of usual), deep+REM 91%.
HRV 27 ms, below your 31–40 range.
Load not rated: too little recent training.
Yesterday: 5.5 km easy, 6:42/km, avg HR 148.
```

Title 17 characters, longest line 44. Every number traces to a column: `27000 → 7.5`,
`1.06 → 106%`, `0.91 → 91%`, `27`, `35.5 ± 4.5 → 31–40`, `12 < 15 →` the guard sentence,
`5.5`, `402 → 6:42`, `148`. The bedtime offset (8 min) is below the 45-minute bar, so
it is not printed — and therefore not allowed to appear in the LLM's text either.

### 3.5 Worked example — 09:15, the watch has not synced

```
title: Unknown · no sleep yet
body:
No sleep recorded yet.
HRV 41 ms, inside your 33–48 range.
Load 1.12 — comfortably under 1.3.
No run yesterday.
```

`readiness_daily.light` is `unknown` (its `sleep_light` is `unknown`), which is why the
title says `Unknown` and not `Caution`: an unknown input never sounds alarming. This is
the 10:00 fallback text, exactly as sent.

---

## 4. The optional Ollama reword

Off unless `BRIEFING_LLM_MODEL` is set. Empty = template only, and no fallback is
counted (nothing was attempted).

### 4.1 The request

`POST {BRIEFING_LLM_URL}/api/generate`, JSON, `urllib.request`, timeout
`BRIEFING_LLM_TIMEOUT_S` (default 90 s — a cold 26B load on the P40 is the slow case):

```json
{
  "model": "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL",
  "system": "<the rules below>",
  "prompt": "Summary to reword:\nSleep 7.5 h (106% of usual), deep+REM 91%.\n…\n\nReword it in warmer but equally plain words.",
  "stream": false,
  "think": false,
  "keep_alive": "5m",
  "options": {"temperature": 0.3, "top_p": 0.9, "num_predict": 200, "seed": 42}
}
```

`stream: false` so one object comes back; `think: false` because the installed Qwen
models are thinking models and a reasoning trace would eat the 90-second budget;
`seed` fixed so a given input produces a repeatable output (which is what makes the
stub-server tests meaningful). Response: the `response` field, stripped.

### 4.2 The prompt, in full

`system`:

```
You are rewording a personal health summary for the person whose data it is.
You are not a doctor and you give no advice.

Follow every rule:
1. Keep every number exactly as it is written. Do not add a number, drop a number,
   round it, convert it, or write it out in words.
2. Do not add any information that is not in the summary.
3. Do not add advice, causes, diagnoses, or medical claims.
4. Your first line is the verdict word on its own: the summary's verdict word is
   repeated exactly, nothing else on that line. Your second line starts the reworded
   summary.
5. Keep it the same length: at most 4 lines, each under 70 characters. Plain text.
   No lists, no markdown, no emoji, no greeting, no sign-off, no questions.
6. If something is missing in the summary, say that it is missing.
```

`prompt`:

```
Verdict word: {light_word}

Summary to reword:
{the template body, verbatim}

Reply with the verdict word on the first line, then the reworded summary in warmer but
equally plain words.
```

The verdict word is passed once, as a field, and comes back as its own first line —
which is what makes "the light word must match" a check the guard can actually make
(§5.4). The reworded summary is everything after that first line, and that is what gets
sent.

The facts are passed **as the rendered template, not as a data structure**, deliberately.
The guard's allowed set is the numbers the template prints (§5.3), so handing the model
the raw dict would offer it numbers it is not allowed to use (yesterday's acute load of
58, a night count of 28) and turn a good rewording into a rejection. What the model
needs to reword well is the sentences; what it needs to stay inside the guard is exactly
those sentences.

### 4.3 What is refused, twice

* **`cloud` in the model name** (`:cloud`, `-cloud`, `Cloud`) → `ConfigError` when the
  settings are loaded, and `Refusal` again immediately before each call. The installed
  list has cloud models; a typo or a copy-paste must not send health data off the
  machine. Tested at both points.
* **A host that is not on the LAN** → the URL is parsed at config load and again before
  the call. Allowed: a private/loopback IPv4 or IPv6 literal (10/8, 172.16/12,
  192.168/16, 127/8, `::1`, fc00::/7), or a hostname with no dot (`ollama`) or ending
  in `.local`/`.lan`/`.internal`. Everything else — `api.openai.com`, `8.8.8.8`,
  `https://example.com/ollama` — is refused before a byte is sent.

### 4.4 `keep_alive`

`5m`. The briefing is one call a day (plus retries 15 minutes apart), so a model kept
for five minutes frees the P40 for whoever else uses Ollama, and with
`MAX_LOADED_MODELS=1` loading this model evicts whatever was resident — the shorter the
window, the sooner the other user's model comes back. A retry after a timeout reloads
from disk, which is what `BRIEFING_LLM_TIMEOUT_S=90` is sized for.

---

## 5. The number check

The model may reword; it may not restate. This is a deterministic function of two
strings: the template body and the model's text.

### 5.1 Normalisation

| Written as | Canonical | Why |
|---|---|---|
| `7.50`, `7.5`, `7,5` | `7.5` | trailing zeros and the decimal comma are noise |
| `7.0` | `7` | same value as the integer |
| `106%`, `106 %` | `106` | the unit is not part of the number |
| `27ms`, `27 ms` | `27` | ditto |
| `5.5 km`, `5.5km` | `5.5` | ditto |
| `148 bpm`, `148` | `148` | ditto |
| `6:42`, `6:42/km` | `6:42` | a pace stays `m:ss`; `402` is **not** equal to it |
| `31–40`, `31 - 40`, `31 to 40` | `31`, `40` | a range is two numbers |
| `+12`, `-12` | `12`, `12` | the sign is a direction, not a value |

Numbers are compared as canonical strings after that table, so `7.50` passes where the
template says `7.5`, and `0.027` fails where the template says `27`.

### 5.2 Extraction

One scanner over the text, in this order: `m:ss` tokens, then ranges (split into two),
then decimals and integers, each optionally followed by a unit. Digits inside a word
(`HRV2`) are not numbers; a number glued to a letter (`6h`) is. Percentages, thousands
separators and unicode dashes are handled explicitly. The scanner is a pure function
with its own tests, including the tricky `…, deep+REM 91%.` (one number) versus
`…, deep+REM 9.1.` (a decimal).

### 5.3 The allowed set

The canonical numbers **in the rendered template**, title and body. Not the raw facts:
a fact we chose not to print (yesterday's acute load of 58, say) is something the model
has no legitimate way to know, so printing it is an invention. Since the LLM is given
the template body verbatim, the template's numbers are exactly the numbers it may use.

### 5.4 The verdict

```python
@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str | None      # number | light | length | empty | timeout | http | refused
    detail: str | None      # the offending token, or the status code
```

Checked in this order, first failure wins:

1. `empty` — nothing, or only whitespace;
2. `light` — the reply's first line, trimmed and lower-cased, is not one of the
   template light's synonyms; or a word belonging to another light appears anywhere in
   the reply. This is why the verdict word is a field of its own in the prompt: a
   missing verdict and a contradictory verdict are both failures, and both are
   distinguishable;
3. `length` — more than 4 body lines (the verdict line does not count), or a body line
   over 70 characters;
4. `number` — an **added** number first (`extra:<n>`: the reply has a canonical
   number the template never printed, which also catches a substitution, since
   `91 → 90` reports `extra:90`), then a **dropped** one (`missing:<n>`: the
   template's multiset of numbers must be contained in the reply's, so a model that
   silently loses `6:42` is rejected).

On `ok=False` the **template** is sent, `source` is `template`, the reason is counted in
`garmin_briefing_llm_fallbacks_total{reason}` and recorded in `briefing_log.error` as
`llm:<reason>`. On `ok=True` the verdict line is dropped and the remaining lines are the
body; the title is always the template's, because a 40-character title is not something
to let a model rewrite.

Light words and synonyms: `Ready`/`ready`, `Caution`/`caution`/`yellow`, `Rest`/`rest`/
`red`, `Unknown`/`unknown`. The template's word (or a synonym of it) must appear, and no
word belonging to another light may. A caution day that says "ready", or a rest day
that says "caution", is thrown away.

### 5.5 Five that pass

Template from §3.4 (light word `Caution`), so every reply starts with a `Caution`
line. `⏎` is a newline; the first segment is the verdict line, and **every** template
number must survive — that is the rule from fix 3.

| # | Model reply | Why it passes |
|---|---|---|
| 1 | `Caution ⏎` + the template body, unchanged | verdict matches, every number equal |
| 2 | `Caution ⏎ Sleep 7.50 h (106 % of usual), deep+REM 91%. ⏎ HRV 27 ms, below your 31–40 range. ⏎ Load 1.42 — above your 1.3 line. ⏎ Yesterday: 5.5 km easy, 6:42/km, avg HR 148.` | `7.50 → 7.5`, `106 % → 106` |
| 3 | `caution ⏎ HRV 27 ms, below your 31–40 range. ⏎ Sleep 7.5 h (106% of usual), deep+REM 91%. ⏎ Yesterday: 5.5 km easy, 6:42/km, avg HR 148. ⏎ Load 1.42 — above your 1.3 line.` | lower-case verdict, lines reordered, nothing lost |
| 4 | `Caution ⏎ Sleep 7.5 h, 106% of usual, 91% deep+REM. ⏎ HRV 27 ms, under 31-40. ⏎ Load 1.42, above your 1.3 line. ⏎ Yesterday 5.5 km easy at 6:42/km, avg HR 148.` | ASCII hyphen in the range, other wording, four body lines |
| 5 | `Caution ⏎ Sleep 7.5 h (106% of usual). ⏎ HRV 27 ms — below 31–40. ⏎ Load not rated: too little training, deep+REM 91%. ⏎ Yesterday: 5.5 km, 6:42/km, 148 bpm.` | rewritten and reflowed, but every number is still there |

### 5.6 Five that fail

| # | Model reply | Reason | Detail |
|---|---|---|---|
| 1 | `Caution ⏎ Sleep 7.5 h (106% of usual), deep+REM 90%. ⏎ …` | `number` | `extra:90` — a changed number |
| 2 | `Caution ⏎ … HRV 0.027 s, below your 31–40 range. ⏎ …` | `number` | `extra:0.027` — converted, not restated |
| 3 | `Ready ⏎` + the template body | `light` | the verdict word is wrong |
| 4 | `Caution ⏎ … Yesterday: 5.5 km easy, 6:42/km, avg HR 148. Aim for 8 h tonight.` | `number` | `extra:8` — invented, and it is advice |
| 5 | the template body plus a fifth line | `length` | more than four body lines |

Three more that the same code path covers: an empty reply (`empty`), a reply with no
verdict line at all (`light`), and a reply that drops `6:42` (`number` /
`missing:6:42`). Every one of these is a case in `tests/test_briefing_guard.py`,
verbatim.

### 5.7 Generated cases

A property test builds ~200 fact sets from real-looking values (sleep 5.0–9.5 h, ratios
0.60–1.40, HRV 18–90 ms, ACWR 0.4–2.2), renders the template, then mutates the text in
ways that must pass (whitespace, trailing zeros, unit spacing, the verdict word in
another case, line reordering) and ways that must fail (one number ±1, one number
removed, one decimal shifted, the verdict swapped, the verdict dropped, a fifth body
line). It asserts the verdict matches the
mutation, which is the part hand-written examples cannot cover.

---

## 6. Sending

```http
POST http://192.168.0.244:8123/api/services/notify/mobile_app_alex_s_iphone_16
Authorization: Bearer <HA_TOKEN>
Content-Type: application/json

{
  "title": "Caution · HRV low",
  "message": "Sleep 7.5 h (106% of usual), deep+REM 91%.\nHRV 27 ms, below your 31–40 range.\nLoad not rated: too little recent training.\nYesterday: 5.5 km easy, 6:42/km, avg HR 148.",
  "data": {
    "url": "http://192.168.0.244:3000/d/garmin-morning",
    "group": "garmin-briefing"
  }
}
```

* **HTTP 200 means sent.** Anything else is a failure, recorded with its status code
  and nothing else: no response body (it cannot contain the token, but it is a remote
  service's text and this is a health-data path), no request headers, ever.
* `urllib.request` with `timeout=BRIEFING_HTTP_TIMEOUT_S` (default 20). Two tries per
  tick: a connection error or a 5xx is retried once, immediately; a 4xx is not (it will
  not fix itself). The result is one `ok`/`failed(reason, code)`.
* The token appears only in `Authorization`: it is never in a log line, never in an
  exception message (the `Request` object is not interpolated into errors), and
  `notify.py`'s tests assert both by capturing the log output around a 401 and a 500
  and searching it for the token.
* `title` and `message` are logged only at **DEBUG** (the body is health data). INFO
  carries `source=template|llm`, `chars=`, `ms=`, `status=` — never the text.
* `data.url` and `data.group`: **UNCONFIRMED** for iOS (§12). Both are sent as
  specified; if tapping the notification does nothing, the fix is one line in
  `notify.py` and the verify doc says which line to check first.

---

## 7. Database: migration 008

### 7.1 `briefing_log`

```sql
create table briefing_log (
    date       date        primary key,          -- the LOCAL date the briefing is for
    status     text        not null,             -- sending | sent | failed | gave_up
    source     text,                             -- template | llm
    sent_at    timestamptz,                      -- when the successful send returned
    title      text,
    body       text,
    llm_model  text,
    llm_ms     integer,
    attempts   smallint    not null default 0,
    error      text,                             -- 'http:500', 'llm:number', 'send refused'
    updated_at timestamptz not null default now(),
    constraint briefing_log_status check (status in ('sending', 'sent', 'failed', 'gave_up')),
    constraint briefing_log_source check (source is null or source in ('template', 'llm'))
);
```

`date` is the **local** date (`(now() at time zone analysis_tz())::date`), the same day
`readiness_daily` uses, so "one briefing per day" and "today's readiness" cannot
disagree. `attempts` is not in the brief's column list: it is what makes "retry until
10:30, then give up" observable in the table (question D2).

### 7.2 The claim: one statement, atomic, no second row

```sql
insert into briefing_log (date, status, attempts)
values (%(date)s, 'sending', 1)
on conflict (date) do update
   set status = 'sending', attempts = briefing_log.attempts + 1, updated_at = now()
 where %(force)s                                    -- `--force` may re-take a sent row
    or briefing_log.status <> 'sent'
   and (briefing_log.status <> 'sending'            -- a killed push goes stale
        or briefing_log.updated_at < now() - interval '10 minutes')
returning attempts
```

A returned row means this caller owns the attempt. No row means someone else already
sent today's briefing (or is sending it) — the caller does nothing. That is the whole
once-per-day mechanism, and it also gives the retry path for free: a `failed` row is
claimable again, a `sent` row never is. The advisory lock makes a race unlikely; this
statement makes it impossible. `tests/test_briefing_live.py` runs two callers at once
and asserts exactly one claim.

### 7.3 Grants — and the grant that must be removed

`migrations/002_grafana_ro.sql` set `alter default privileges in schema public grant
select on tables to grafana_ro`, so **`briefing_log` would be readable by Grafana the
moment it is created**. `008` therefore ends with:

```sql
revoke select on briefing_log from grafana_ro;
```

Justification: the log is delivery bookkeeping — the same numbers are on `/metrics`
(the metrics this phase adds) and the text is already on the phone. Grafana has no
panel that needs it, `readiness_daily` is where a dashboard would read the same facts
from, and a table of health-data sentences is not something to expose to a read-only
role by accident. `collector_state` keeps its grant; it holds no health data.

### 7.4 Restoring the metrics at startup

No counters table: the log **is** the counter source.

```sql
select source, count(*) from briefing_log where status = 'sent' group by source;
select split_part(error, ':', 2) as reason, count(*)
  from briefing_log where error like 'llm:%' group by 1;
select max(sent_at) from briefing_log where status = 'sent';
select llm_ms from briefing_log where llm_ms is not null order by updated_at desc limit 1;
```

`Metrics.restore_briefing(...)` re-applies them with `inc()`/`set()` before the server
starts, exactly like `restore_success()` in Phase 3 — because a label-less gauge reads
**0**, not "absent", and `garmin_last_briefing_timestamp_seconds` reading 0 would fire
`GarminBriefingMissed` on every restart until 10:45. Deviation worth naming: `--force`
resends update the same row, so after a restart the counter reflects rows (1) rather
than sends (2); that is a testing-only path and it is documented in the metric's
comment.

---

## 8. CLI, metrics, alerts

### 8.1 `python -m collector briefing`

| Flag | Effect |
|---|---|
| `--date YYYY-MM-DD` | build for that local date instead of today; sending a past date also needs `--force` (question D4), because a stale briefing is worse than none |
| `--dry-run` | print facts, template, LLM text, the verdict and what *would* be sent; send nothing, write nothing |
| `--no-llm` | skip the model even if `BRIEFING_LLM_MODEL` is set |
| `--force` | ignore the once-per-day rule (still logged, `attempts` still counts) |

Exit codes: `0` sent, or intentionally nothing to do (`waiting`, `already_sent`, dry
run); `1` send failed, gave up, or a config/database error; `2` usage. It takes the
advisory lock like every other job and exits 1 immediately with `BUSY_MESSAGE` if a
cycle holds it.

`--dry-run` output (the shape the verify doc pins):

```
briefing 2026-11-26: light=yellow source=template run=yes llm=yes
facts: sleep=7.5h (106%) deep_rem=91% hrv=27ms band=red load=guarded run=5.5km 6:42/km 148bpm
title: Caution · HRV low
body:
  Sleep 7.5 h (106% of usual), deep+REM 91%.
  HRV 27 ms, below your 31–40 range.
  Load not rated: too little recent training.
  Yesterday: 5.5 km easy, 6:42/km, avg HR 148.
llm: 812 ms, 214 chars, verdict=ok
would send: source=llm, ha=notify/mobile_app_alex_s_iphone_16, url=http://192.168.0.244:3000/d/garmin-morning
```

### 8.2 Metrics

| Metric | Type | Labels | Persisted from |
|---|---|---|---|
| `garmin_last_briefing_timestamp_seconds` | gauge | – | `max(sent_at) where status='sent'` |
| `garmin_briefings_sent_total` | counter | `source=template\|llm` | `count(*) group by source` |
| `garmin_briefing_llm_fallbacks_total` | counter | `reason=timeout\|http\|empty\|length\|number\|light\|refused` | `error like 'llm:%'` |
| `garmin_briefing_llm_duration_seconds` | gauge | – | newest `llm_ms` |
| `garmin_briefing_window_start_timestamp_seconds` | gauge | – | computed: today's 06:00 local, epoch. The rule compares the last send against **this**, not against the deadline (§8.3) |
| `garmin_briefing_deadline_timestamp_seconds` | gauge | – | computed (today's 10:45 local, epoch); set at startup and refreshed on every cycle and every check, so a scheduler that starts at any hour knows today's deadline |
| `garmin_briefing_checks_total` | counter | `result=waiting\|sent\|already_sent\|gave_up\|skipped_busy\|skipped_overrun` | not persisted |

The last two are additions to the brief's list (question D1). `deadline` exists because
PromQL cannot compute "10:45 local" — the collector owns the time zone, so it publishes
the epoch the rule compares against. `checks_total` is the only way to tell "the window
is running and waiting" from "the scheduler is not running at all"; it is deliberately
*not* persisted, because it is a liveness signal (a restart starts a new morning) and a
restored total would be a claim about a process that no longer exists.

### 8.3 The rule

```yaml
      # The briefing is a morning promise: if it has not happened by 10:45 local,
      # say so. Both timestamps come from the collector, so PromQL needs no time
      # zone: 10:45 is 18:45 UTC in PST and 17:45 UTC in PDT, and the collector
      # publishes whichever epoch today's deadline actually is. A rule written as
      # `hour() == 18` would be wrong for half the year; this one cannot be.
      #
      # `last < deadline` would be wrong in the other direction: a normal 07:00
      # briefing is also before 10:45, so it would fire every single morning. The
      # question is "was the last briefing before *today's window opened*?".
      - alert: GarminBriefingMissed
        expr: |
          (time() > garmin_briefing_deadline_timestamp_seconds)
            and on()
          (garmin_last_briefing_timestamp_seconds < garmin_briefing_window_start_timestamp_seconds)
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "No Garmin briefing for today"
          description: "Check 'docker compose logs scheduler | grep briefing' on .227: a failed HA push, a sleep record that never arrived, or a stopped scheduler."
```

### 8.4 The promtool cases

promtool's clock starts at 1970-01-01Z, so the *offsets* between the four instants
are what the cases pin — and they are the real offsets (06:00, +1 h, +4 h 45 m,
+5 h 30 m). The absolute epochs for both seasons are pinned in
`tests/test_briefing_schedule.py` instead (18:45Z in January, 17:45Z in July), because
promtool cannot cheaply evaluate at a 2027 timestamp.

| Case | `eval_time` | `garmin_briefing_deadline_timestamp_seconds` | last sent | Expected |
|---|---|---|---|---|
| Winter: sent at 07:00, evaluated 11:30 | 11:30 PST | 10:45 PST | 07:00 PST (after the window opened) | **quiet** — the case the naive rule got wrong |
| Summer: sent at 07:00, evaluated 11:30 | 11:30 PDT | 10:45 PDT | 07:00 PDT | **quiet** |
| Sent yesterday, evaluated 11:30 | 11:30 PST | 10:45 PST | yesterday 07:00 (before today's 06:00) | fires |
| Before the deadline (10:40) | 10:40 PST | 10:45 PST | yesterday 07:00 | quiet |
| No window-start series (the collector is down) | any | absent | any | quiet — `GarminCollectorStale` covers that case |

The two seasons differ by exactly 3600 s in UTC for the same wall-clock deadline, which
is the point: the rule text is identical, only the published epoch moves.

---

## 9. Config keys

**Env, not `analysis_config`**, for everything timing/model/HTTP shaped, and the reason
is structural: `analysis_config` exists so the *views* and Grafana can read a threshold
in SQL (`readiness_acwr_yellow`, `easy_run_max_avg_hr`), and so a change needs no
redeploy. None of the keys below is read by a view, several are read by the scheduler
loop before it touches the database, and the rest belong to the deployment (they change
with `docker-compose.yml` and `.env`, exactly like `REFRESH_DAYS` and `METRICS_PORT`).
The briefing *does* read two database values: `analysis_config_text.time_zone` (because
"today" must match the views) and the thresholds `easy_run_max_avg_hr`,
`readiness_acwr_*`, `readiness_acwr_min_chronic` (inside SQL, where they already live).

| Env key | Default | Used for |
|---|---|---|
| `HA_URL` | `http://192.168.0.244:8123` | the Home Assistant base URL |
| `HA_TOKEN` | *(empty)* | long-lived token; empty = sending is disabled, `--dry-run` still works |
| `HA_NOTIFY_SERVICE` | `notify/mobile_app_alex_s_iphone_16` | the service path (the iPhone 16, not the dead old phone) |
| `HA_TIMEOUT_S` | `20` | the push request |
| `BRIEFING_DASHBOARD_URL` | `http://192.168.0.244:3000/d/garmin-morning` | `data.url` |
| `BRIEFING_LLM_URL` | `http://192.168.0.227:11434` | Ollama; must be LAN/loopback |
| `BRIEFING_LLM_MODEL` | `hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL` | empty = template only; `cloud` refused |
| `BRIEFING_LLM_TIMEOUT_S` | `90` | one call, cold load included |
| `BRIEFING_LLM_KEEP_ALIVE` | `5m` | how long the P40 keeps the model |
| `BRIEFING_WINDOW_START` | `06:00` | first check |
| `BRIEFING_SEND_ANYWAY` | `10:00` | send without sleep from here |
| `BRIEFING_LAST_ATTEMPT` | `10:30` | last check that may send |
| `BRIEFING_WINDOW_END` | `10:45` | last check; the alert's deadline |
| `BRIEFING_CHECK_EVERY_MIN` | `15` | tick spacing |

All fourteen are validated at load (`ConfigError` with the key name, never a value that
could be a secret), documented in `.env.example`, and passed to both `collector` and
`scheduler` in `docker-compose.yml` (the scheduler is the one that needs them; the
one-shot service needs them for `briefing --dry-run`).

---

## 10. Tests

| Module | What it pins |
|---|---|
| `test_briefing_facts.py` | row→facts mapping; every formatting rule in §3.2; a missing column yields its sentence; no `None`/`nan`/`"{}"` anywhere in the dict |
| `test_briefing_message.py` | the 24-combination matrix (sleep × HRV × 3 load states × run); title ≤ 40 for every case; ≤ 4 lines, each ≤ 70; the reason→label mapping; truncation drops the optional tail before a number |
| `test_briefing_guard.py` | the ten examples of §5.5/§5.6 verbatim; the normalisation table row by row; ~200 generated cases (§5.7); the light table incl. synonyms |
| `test_briefing_llm.py` | the prompt is byte-identical to §4.2; the request body has `stream:false`, `think:false`, `keep_alive`, `options.seed`; `cloud` refused at config *and* call time; `api.openai.com`/`8.8.8.8`/`https://…` refused; stub server returns good text / invented number / 500 / a delayed reply past the timeout |
| `test_briefing_notify.py` | stub HA records the request: 200 → ok; 401 and 500 → failed with the code, one retry on 500 and none on 401; exact header and JSON body; **the token never appears** in captured logs at any level |
| `test_briefing_schedule.py` | `next_morning_check` inside the window, at the window end, after it (tomorrow 06:00), across the 2026-11-01 and 2027-03-14 DST days; the deadline epoch is 18:45Z in January and 17:45Z in July; once per day; retry until 10:30; give-up at the last tick |
| `test_briefing_run.py` | every decision path with fakes; `--dry-run` writes nothing and sends nothing; `--no-llm` never calls the model; `--force` resends; `--date` in the past without `--force` refuses to send; exit codes; the log row is written for `sent`, `failed`, `gave_up` |
| `test_briefing_live.py` | `GARMIN_TEST_PG=1`: facts come out of the real views for fixture rows and match hand-computed values; `training_load` at day−1 agrees with `readiness_daily.acwr_previous_day`; two concurrent claimers → exactly one wins; nothing is granted to `grafana_ro` on `briefing_log` |
| `test_serve.py` | a morning tick runs inside the window and not outside it; a cycle that overruns skips the tick and counts `skipped_overrun`; a held lock counts `skipped_busy` and does not stop the loop; the hourly behaviour is unchanged (the existing 16 tests, untouched) |
| `test_metrics.py` | the six new metrics exist on the private registry; restore from `briefing_log` rows; a restarted process does not report 0 for the last briefing |
| `test_alerts.py` | `GarminBriefingMissed` is in the rule file with both timestamps and `for: 5m`; the promtool test file's cases match the rule's annotations |

All of it is stdlib `unittest`. Every HTTP test runs against
`http.server.HTTPServer` on `127.0.0.1:0` in a daemon thread, which records
`(method, path, headers, body)` for the assertion — nothing mocks `urllib`, so the
request that is asserted is the request that would be sent.

---

## 11. Docs

* `docs/PHASE6_VERIFY.md` — §12, as batches.
* `PLAN.md` — Phase 6 section rewritten to "built", plus decisions: the template is the
  source of truth; the check is one request; the lock is shared; env for timing,
  `analysis_config` for thresholds; the guard's rejection list; the `grafana_ro` revoke.
* `.env.example`, `docker-compose.yml` — the keys of §9.
* `docs/DECISIONS.md` if it exists by then (it does not today; `PLAN.md` §Decisions is
  where these have gone since Phase 2).

---

## 12. `docs/PHASE6_VERIFY.md` — the batches

Each batch is pasted into a terminal on `.227` unless it says otherwise, and each has
its expected output.

1. **Build and migrate** — `docker compose build`, then
   `docker compose run --rm collector migrate` ⇒ `migrate: applied=1 skipped=7`.
   Then `docker compose exec -T db psql -U garmin -c '\d briefing_log'` and
   `… -c "select has_table_privilege('grafana_ro','briefing_log','select');"` ⇒ `f`.
2. **Container suite** — the Phase 5 command plus the new mounts ⇒ `Ran … tests`,
   `OK (skipped=2)`. The two skips are unchanged: no new test needs a library that is
   absent from the image, and every HTTP test runs against a local stub. If the count
   moves, the doc says which module added a skip and why.
3. **`briefing --dry-run --no-llm`** ⇒ the facts, the template, `source=template`, and
   `would send:` with nothing sent.
4. **`briefing --dry-run`** (LLM on) ⇒ the same plus `llm: 812 ms, 214 chars, verdict=ok`,
   timed. A cold start shows the real load time; if it exceeds 90 s the timeout is the
   number to change.
5. **One real send** — `docker compose run --rm collector briefing --force` ⇒ exit 0,
   `sent` in the log, the push on the phone, tapping it opening the dashboard. Then
   `select date, status, source, llm_ms, attempts from briefing_log order by date desc limit 3;`.
6. **The morning window** — leave the scheduler running through one 06:00–10:45 window
   and read `docker compose logs scheduler | grep briefing`: one line per tick, the
   send exactly once, `already_sent` for the rest. With the watch unsynced, the 10:00
   tick sends the "no sleep" text.
7. **Metrics** — `curl -s 192.168.0.227:9466/metrics | grep ^garmin_briefing` (and
   `garmin_last_briefing`), then restart the scheduler and confirm the values survived.
8. **The rule on `.244`** — from the desktop,
   `scp -P 3142 monitoring/garmin-rules.yml monitoring/garmin-rules.test.yml alex@192.168.0.244:/opt/docker/monitoring/prometheus/`,
   then `docker exec prometheus promtool check config /etc/prometheus/prometheus.yml`,
   `docker exec prometheus promtool check rules /etc/prometheus/garmin-rules.yml` ⇒
   `SUCCESS: 6 rules found`, `curl -X POST http://localhost:9091/-/reload`, and a check
   in the Prometheus UI that `GarminBriefingMissed` is inactive.
9. **Rollback** — stop the scheduler, restore `.env`/`compose`/rules backups, and
   `drop table briefing_log` (or leave it; it is inert without the scheduler).

---

## 13. UNCONFIRMED

| What | Why | How it gets settled |
|---|---|---|
| iOS notification `data.url` opens the dashboard on tap, and `data.group` does anything on iOS | `group` is documented for Android; iOS uses `thread-id`. Neither is in this repo | batch 5: tap the notification; if nothing happens, swap `group` for `thread-id` first |
| Home Assistant returns **200** for a successful service call | HA returns 200 with a list of changed states; a 201 would show up as a failure here | batch 5: read the status in `select error from briefing_log` — it is recorded |
| Ollama `/api/generate` response field is `response`, and `think: false` is honoured by this gemma model | the API is documented but this model's template decides whether a reasoning trace appears | batch 4: the dry run prints the raw text and its length |
| the model tag `hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL` resolves as configured | it is what `ollama list` showed on 2026-11-26 | batch 4/5: a wrong tag is an HTTP 404, recorded as `llm:http` |
| Garmin publishes today's sleep summary promptly after the watch syncs | the 15-minute poll assumes the `sleep_summaries` range endpoint sees the new night; the phone app may have it first | batch 6: the log shows the tick at which sleep appeared |
| 52 tok/s is enough for a ~200-token answer inside 90 s including a cold load | measured by you, not reproducible here | batch 4 timing |
| `keep_alive: "5m"` really unloads the model while another user wants the P40 | depends on Ollama's eviction with `MAX_LOADED_MODELS=1` | watch `ollama ps` on `.227` after a briefing |
| the briefing text fits an iPhone lock screen | 4 lines × ≤70 characters is a guess from the platform, not a measurement | batch 5: look at the phone |

## 14. Answers (approved 2026-11-26) — and where the build differs

D1 **keep both**, and **add** `garmin_briefing_window_start_timestamp_seconds`
(today's 06:00 local). D2–D6 approved as proposed. D7: send `data.url`,
`data.group` **and** `data.push["thread-id"]` — iOS groups by `thread-id`, Android by
`group`, and each ignores the other's key.

Seven fixes, all applied:

1. **The rule was inverted.** `last < deadline` is true for a normal 07:00 send, so it
   would have fired every day after 10:45. It now compares the last send against
   today's **window start**:
   `time() > deadline and on() last < window_start`.
   The promtool cases now include "sent at 07:00, evaluated 11:30 ⇒ quiet" in **both**
   seasons, "sent yesterday ⇒ fires", and "evaluated 10:40 ⇒ quiet"; the old
   10:55-only quiet cases are gone, because they proved nothing.
2. **The HRV words follow 005's own band definition.** `band` is yellow when the night
   is below `mean − readiness_hrv_yellow_sd × SD` (which *is* below the printed range)
   and red below `mean − readiness_hrv_red_sd × SD`; the printed range is
   `mean ± readiness_hrv_yellow_sd × SD`, computed in SQL, never a typed 1. So:
   green "inside your 31–40 range", yellow "below your 31–40 range", red "well below
   your 31–40 range". §3.4's example (27 ms against 35.5 ± 4.5, red line 26.5) is
   yellow, and `tests/test_briefing_live.py` checks that the word and
   `hrv_vs_baseline.band` agree row by row.
3. **The guard also requires the template's numbers to survive**: the template's
   multiset must be contained in the reply's, so a dropped number is
   `number` / `missing:<n>`; an added one is `number` / `extra:<n>` (checked first, so
   a substitution reports the number it invented). Pass example #3 of the old §5.5 —
   the one that left out the load and run lines — is now a **fail** example and was
   replaced.
4. **The verdict check.** The first line must be the verdict word (or a synonym: for
   red, `Rest` is accepted there). The anywhere-scan is whole-word and uses
   **ready/caution/red/yellow/green/unknown only** — never "rest", because "the rest
   of the night" is not a verdict. A word the template itself already uses is exempt,
   which is why "above your 1.5 **red** line" does not reject its own text.
5. **Pace rounds first**: 359.6 s becomes 360 s → `6:00`, never `5:60`. Tested, and
   `tests/test_briefing_facts.py` keeps it honest.
6. **The load line names the red line** when the ratio is above it:
   `Load 1.62 — above your 1.5 red line.`, with both thresholds from `analysis_cfg`.
7. **The unknown/no-sleep title is explicit**: the label table has its own entry —
   a day with no sleep row is `Unknown · no sleep yet`, whatever the reasons say — and
   the bedtime phrase is consistently `N min later` / `N min earlier` (only above 45
   minutes, or the line gets too long).

Where the build differs from the §1–§13 text above, all of it cosmetic or
test-driven:

* `facts.gather()` returns a frozen `Facts` dataclass rather than a bare dict; it has
  `as_dict()` for `--dry-run`, so the documented output is unchanged.
* `collector/briefing/guard.py` is its own module (the plan folded it into the model),
  because it is pure and deserves its own tests.
* the CLI prints the facts from `Facts.as_dict()`, so the line reads
  `sleep_hours=7.5 h, hrv_ms=27 ms, …` rather than `sleep=7.5h`.
* `run_of_yesterday` is the longest run of the day (`moving_duration_s desc`), as
  documented; a `left join` on the views means a day with no run is a sentence, not a
  gap.
* the counting of a check a long cycle swallowed lives in `serve()` as
  `count_morning_ticks`, so `garmin_briefing_checks_total{result="skipped_overrun"}`
  is exact rather than inferred.
* `--force` reaches the claim (a flag that only relaxed `decide()` would have been a
  no-op, because the row it wants to re-send is the one the guard protects), a row
  stuck in `sending` is re-claimable after ten minutes, and `gave_up` no longer erases
  the text of the last attempt.
* `window_epochs` clamps today's window start back to a briefing that arrived before
  06:00 (only `--force` can do that), so an early test send cannot make
  `GarminBriefingMissed` fire at 10:45. Every check reads today's `sent_at` back from
  the row before publishing, so a `briefing --force` in another container is followed
  too, not just this process's own sends. The gauges are published only when the
  morning track exists: without `HA_TOKEN` there is no briefing to miss, and the
  gauges stay at 0, which keeps the rule quiet.

## 15. What I will not be able to verify

No network, no SSH, no Ollama, no Home Assistant, no phone. So: the model's output
quality, whether the numbers survive a real reword, the notification actually arriving
and opening the dashboard, and one real morning of the 06:00–10:45 window are all yours
to observe (batches 4–6). What I *can* verify here is the template, the guard, the
schedule arithmetic, the request shapes against stub servers, and — with
`GARMIN_TEST_PG=1` — the facts and the dedupe against real Postgres. I will not report
the phase as done before the live tests pass against a real database.
