#!/usr/bin/env bash
# ACTIONS_RUNNER_HOOK_JOB_COMPLETED: runs as the runner user after each job,
# including failed and cancelled ones.
#
# 1. Deletes everything under the runner's _work/ (checkouts, _temp, _actions,
#    _tool) and the runner user's home contents.
# 2. Kills leftover job-user processes and deletes job directories, if no other
#    runner's job holds the end-to-end lock.
#
# Best effort: failures are logged but don't change the job's result.
set -uo pipefail
# shellcheck source=../scripts/common.sh
source /usr/local/lib/pipeline-tools/common.sh

log "job completed: ${GITHUB_REPOSITORY:-?} run ${GITHUB_RUN_ID:-?}"

if [[ -n ${RUNNER_TEMP:-} ]]; then
    work=$(dirname "$RUNNER_TEMP")
    if [[ ${work##*/} == _work && $work == "$RUNNERS_ROOT"/* ]]; then
        wipe_dir_contents "$work"
    else
        log "unexpected work directory $work; not deleting it"
    fi
fi

home=$(getent passwd "$(id -un)" | cut -d: -f6)
[[ $home == /home/?* ]] && wipe_dir_contents "$home"

if take_cleanup_lock; then
    (cd / && sudo -n -u "$JOB_USER" "$PC_LIB/job-cleanup.sh") || log "job user cleanup failed"
else
    log "another runner's job holds the end-to-end lock; not cleaning up the job user"
fi
exit 0
