# Garmin

[![CI](https://github.com/zmagar/garmin/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/zmagar/garmin/actions/workflows/ci.yml)

A collector for one person's Garmin Connect data: it syncs from the Personal API, keeps the
raw payloads and FIT files, normalises them into Postgres, and publishes derived views for
Grafana, a morning briefing and a weekly summary.

The design, the phase-by-phase history and every decision taken along the way are in
[PLAN.md](PLAN.md). How to work on it — branches, the pre-commit check, the live tests — is
in [CONTRIBUTING.md](CONTRIBUTING.md).
