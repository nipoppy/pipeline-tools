#!/usr/bin/env bash
# ACTIONS_RUNNER_HOOK_JOB_STARTED: runs as the runner user before each job.
# A non-zero exit fails the job before any step runs.
#
# 1. Refuses pull requests from forks, unless the repo is in ALLOWED_FORK_PR_REPOS
#    (e2e.yml checks this too), and workflows not in ALLOWED_WORKFLOWS.
# 2. Deletes earlier jobs' workspaces and the runner user's home contents.
# 3. Kills leftover job-user processes and deletes job directories, if no other
#    runner's job holds the end-to-end lock (see take_cleanup_lock).
set -euo pipefail
# shellcheck source=../scripts/common.sh
source /usr/local/lib/pipeline-tools/common.sh

log "job started: ${GITHUB_REPOSITORY:-?} (${GITHUB_EVENT_NAME:-?}) run ${GITHUB_RUN_ID:-?}"

if [[ -n ${GITHUB_EVENT_PATH:-} && -r $GITHUB_EVENT_PATH ]]; then
    head_repo=$(jq -r '.pull_request.head.repo.full_name // empty' "$GITHUB_EVENT_PATH")
    if [[ -n $head_repo && $head_repo != "${GITHUB_REPOSITORY:-}" ]]; then
        fork_allowed=false
        for repo in $ALLOWED_FORK_PR_REPOS; do
            if [[ ${GITHUB_REPOSITORY:-} == "$repo" ]]; then fork_allowed=true; fi
        done
        $fork_allowed ||
            die "refusing a pull request from a fork ($head_repo): ${GITHUB_REPOSITORY:-?} isn't in ALLOWED_FORK_PR_REPOS in /etc/pipeline-tools/host.conf" 1
    fi
fi

# A reusable workflow's jobs see the caller's ref here, so callers are listed.
# Jobs can't change GITHUB_* variables.
allowed=false
for workflow in $ALLOWED_WORKFLOWS; do
    if [[ ${GITHUB_WORKFLOW_REF:-} == "$workflow" ]]; then allowed=true; fi
done
$allowed ||
    die "refusing workflow ${GITHUB_WORKFLOW_REF:-?}: not in ALLOWED_WORKFLOWS in /etc/pipeline-tools/host.conf" 1

# Earlier workspaces. _actions, _temp and _tool already belong to this job and
# are deleted by job-completed.sh.
if [[ -n ${RUNNER_TEMP:-} ]]; then
    work=$(dirname "$RUNNER_TEMP")
    if [[ ${work##*/} == _work && $work == "$RUNNERS_ROOT"/* ]]; then
        find "$work" -mindepth 1 -maxdepth 1 ! -name '_*' -exec rm -rf -- {} +
        [[ -n ${GITHUB_WORKSPACE:-} ]] && mkdir -p -- "$GITHUB_WORKSPACE"
    fi
fi

home=$(getent passwd "$(id -un)" | cut -d: -f6)
[[ $home == /home/?* ]] && wipe_dir_contents "$home"

if take_cleanup_lock; then
    (cd / && sudo -n -u "$JOB_USER" "$PC_LIB/job-cleanup.sh")
else
    log "another runner's job holds the end-to-end lock; not cleaning up the job user"
fi
