Read `PLAN.md` and `docs/API_NOTES.md` first. We are doing **Phase 1 only** (client + raw store). Do not start Phase 2.

Start in plan mode. Before editing anything, reply with:
1. The files you will create, and what each one does.
2. The `docker-compose.yml` you intend to write (collector service only for now, no Postgres yet).
3. Any dependency beyond `garmin-connect-personal-api-python` and the standard library. Ask before adding it.

Then wait for my approval.

Scope:
- Work on branch `phase-1-client`. Never commit to `main`.
- `garmin/client.py`: wrap the official `PersonalApiAuthenticator` + `GarminPersonalApiClient`. Key comes from `GARMIN_PERSONAL_API_KEY` (env, from `.env`). The token cache lives at `/data/token.json` inside the container (a volume), mode 600. On 401: force-refresh the token once, then retry. On 429/5xx: exponential backoff, at most 5 tries. Wait `REQUEST_SPACING_S` (default 2) between requests.
- `collector/sync.py` + `python -m collector sync --since YYYY-MM-DD [--until YYYY-MM-DD] [--force]`:
  - Daily data through the range endpoints, in chunks of 28 days or less: sleep summaries, HRV daily, body battery, daily summaries, stress. Write to `raw/<endpoint>/<start>_<end>.json`.
  - Single-day sleep for each date in the range → `raw/sleep/<date>.json`. We'll drop this later if the summaries turn out to have every field.
  - Activities: page the search newest → oldest until we're past `--since`. Write each page to `raw/activities/page_<offset>.json`. For each activity whose `activityType.typeKey` contains `running`, save the detail (`raw/activity/<id>.json`) and download the FIT file (unzip to `raw/fit/<id>.fit`).
  - Skip any file that already exists unless `--force`. Writes go to a temp file first and are then renamed, so an interrupted run never leaves half-written JSON.
- Logging: one line per request (method, path, status, ms). Never log the key, token, or `Authorization` header.
- `.gitignore`: `.env`, `raw/`, `samples/`, `data/`.

Response shapes: use the real samples in `samples/` (copied from `~/garmin-phase0/samples`). If you need a field that isn't in a sample, stop and ask; don't guess.

Done = these commands pass when I run them on `.227` in `/opt/docker/garmin`:
```bash
docker compose build collector
docker compose run --rm collector sync --since $(date -d '-3 days' +%F)
ls raw/sleep | tail -3                      # the last 3 dates
ls raw/fit | wc -l                          # = number of runs in those days
docker compose run --rm collector sync --since $(date -d '-3 days' +%F)   # second run: all skips, no new requests for existing files
docker compose logs collector 2>&1 | grep -iE 'apikey|bearer|authorization' && echo LEAK || echo ok
```
Don't report the phase as done until you've seen that output yourself, or say clearly that you couldn't run it.
