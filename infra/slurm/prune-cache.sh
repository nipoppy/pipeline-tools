#!/usr/bin/env bash
# Prune the cluster cache by size, least recently used first. prefetch.sh runs
# it after fetching a job's inputs; it can also be run by hand.
#
# - containers/*.sif: pruned to CONTAINERS_MAX_GB
# - data/openneuro/<id>/<version>: pruned to DATA_MAX_GB
# - templateflow/ and licenses/: never pruned
# - .partial-* staging directories older than a day: deleted
#
# "Last used" is the modification time, refreshed by cache-fetch.sh on every
# use. Skips the run while a Slurm job of the end-to-end tier is queued or
# running, since it may need any entry.
#
# Usage: prune-cache.sh [--keep-since EPOCH]
#   --keep-since EPOCH   never delete entries used at or after this time
set -euo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"

KEEP_SINCE=""
if [[ ${1:-} == --keep-since ]]; then
    [[ ${2:-} =~ ^[0-9]+$ ]] || die "usage: prune-cache.sh [--keep-since EPOCH]"
    KEEP_SINCE=$2
fi

if squeue -h -u "$USER" -o %j | grep -q -- "^$JOB_NAME_PREFIX"; then
    log "an end-to-end Slurm job is queued or running; not pruning"
    exit 0
fi
exec 8<"$CACHE_LOCK_FILE" || die "can't open $CACHE_LOCK_FILE"
flock -w 600 8 || die "timed out waiting for the cache lock"

find "$CACHE_ROOT" -maxdepth 4 -name '.partial-*' -mmin +1440 -prune \
    -exec rm -rf -- {} + 2>/dev/null || true

shopt -s nullglob
prune_entries "$CONTAINERS_MAX_GB" "$CACHE_ROOT"/containers/*.sif
prune_entries "$DATA_MAX_GB" "$CACHE_ROOT"/data/openneuro/ds*/*
