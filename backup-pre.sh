#!/usr/bin/env bash
# Pre-backup Postgres dump for the nightly /opt/docker tar on .227.
#
# The nightly job runs this before tarring the stack, so every backup carries a
# consistent `pg_dump -Fc` of the normalized data (raw/ is the real source of
# truth, this is the fast path back). The 3 newest dumps are kept.
#
#   ./backup-pre.sh && ls -la backups/
set -euo pipefail
cd "$(dirname "$0")"

mkdir -p backups
target="backups/garmin-$(date +%F).dump"
partial="${target}.part"

# Write to a partial name and rename only on success: a failed pg_dump must not
# leave a truncated file behind that looks like a real backup and evicts a good
# one when the retention below runs.
cleanup() { rm -f -- "$partial"; }
trap cleanup EXIT

# pg_dump runs inside the db container: the local socket is trusted, so no
# password is needed here and PGPASSWORD never reaches the environment of this
# script. -T disables TTY allocation so the dump is written to stdout intact.
docker compose exec -T db pg_dump -U garmin -Fc garmin > "$partial"
test -s "$partial" || { echo "pg_dump produced an empty dump" >&2; exit 1; }
mv -f -- "$partial" "$target"

# Keep the 3 newest dumps; the rest are removed.
ls -1t backups/garmin-*.dump | tail -n +4 | while read -r old; do
    rm -f -- "$old"
done
