#!/usr/bin/env bash
# Kill leftover job-user processes and delete every job directory. Runs as the
# job user (e2e-job) through sudo, from the runner hooks while they hold the
# end-to-end lock exclusively.
set -euo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"
require_user "$JOB_USER"

e2e_lock_is_held_exclusively ||
    die "the end-to-end lock isn't held exclusively; run this from a runner hook"
kill_own_strays
wipe_dir_contents "$JOBS_ROOT"
log "job user cleaned up"
