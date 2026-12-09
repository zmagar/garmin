# Working on this repository

- **A branch is mergeable only when CI is green on its last commit.** That is the rule, and
  it stands in when a repository-plan restriction means the GitHub branch-protection
  setting is not on offer.
- Every phase gets its own branch and its own `docs/PHASEn_PLAN.md` + `docs/PHASEn_VERIFY.md`
  pair. `main` is never written to directly. The plan comes first and is approved before any
  edit.
- **Never commit health data or secrets.** Before every commit:

  ```bash
  git status --short | grep -E 'samples/|raw/|\.env$|backups/|\.log$'
  ```

  It must print nothing. `samples/` and `raw/` are gitignored, and CI checks `git ls-files`
  again on every push.
- Tests are stdlib `unittest`, and a new dependency needs an exact pin first:

  ```bash
  python -m unittest                          # offline: the live tests skip
  GARMIN_TEST_PG=1 python -m unittest         # needs Postgres: nothing skips but two
  ```

  The two that still skip are complements — they fire because `fitdecode` and
  `prometheus-client` *are* installed, so the "missing dependency" path cannot run. CI
  enforces exactly that set (`.github/check_skips.py`).
- Live tests build and drop their own `garmin_test_*` scratch database. They never touch a
  real database, a real host, or the network.
- Thresholds live in `analysis_config` (a row with a `description`), never typed into SQL,
  Python or a dashboard.
