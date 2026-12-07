#!/usr/bin/env bash
# Prune the persistent caches by size, least recently used first. Runs as root
# from cron (/etc/cron.d/pipeline-tools). Skips the run if an end-to-end job is
# running, so nothing is deleted under a job.
#
# - containers/*.sif: pruned to CONTAINERS_MAX_GB
# - data/openneuro/<id>/<version>: pruned to DATA_MAX_GB
# - templateflow/ and licenses/: never pruned
# - .partial-* staging directories older than a day: deleted
#
# "Last used" is the modification time, refreshed by cache-fetch.sh on every use.
set -euo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"
require_user root

exec 9<"$LOCK_FILE" || die "can't open $LOCK_FILE"
if ! flock -n 9; then
    log "an end-to-end job is running; skipping this run"
    exit 0
fi
exec 8<"$CACHE_LOCK_FILE" || die "can't open $CACHE_LOCK_FILE"
flock -w 600 8 || die "timed out waiting for the cache lock"

# With the lock held no job runs, so leftovers of killed jobs can go too.
pkill -KILL -u "$JOB_USER" 2>/dev/null || true
wipe_dir_contents "$JOBS_ROOT"

find "$CACHE_ROOT" -maxdepth 4 -name '.partial-*' -mmin +1440 -prune \
    -exec rm -rf -- {} + 2>/dev/null || true

shopt -s nullglob
prune_entries "$CONTAINERS_MAX_GB" "$CACHE_ROOT"/containers/*.sif
prune_entries "$DATA_MAX_GB" "$CACHE_ROOT"/data/openneuro/ds*/*

free_gb=$(($(df --output=avail -B1 "$CACHE_ROOT" | tail -n1) / 1024 / 1024 / 1024))
if ((free_gb < MIN_FREE_GB)); then
    log "warning: only $free_gb GB free on the cache volume (minimum $MIN_FREE_GB GB)"
fi
