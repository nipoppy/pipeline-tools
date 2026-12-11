#!/usr/bin/env bash
# Run the end-to-end tier for a workflow job as a Slurm job on the cluster, over
# SSH to the robot node, whose key only allows the actions of
# infra/slurm/wrapper.sh. Runs as the runner user; submit.sh calls it while it
# holds the end-to-end lock when E2E_BACKEND=slurm.
#
# Usage: slurm-submit.sh --input DIR --output DIR --pipeline-tools SPEC
#                        --timeout-minutes N --prefetch-timeout-minutes M
#                        -- PIPELINE
#        slurm-submit.sh --check
# INPUT holds repo/ and optionally config/. The job's outputs are unpacked into
# OUTPUT. The Slurm job's output is shown on stderr while it runs.
# Staging and prefetch (which builds images that aren't cached yet) get M
# minutes. N minutes start after them and cover submit, the Slurm queue and the
# run.
# Exit code: the CLI's (0 all checks passed, 1 a check failed, 2 the checks
# couldn't run), or 124 if it timed out. --check exits 0 if the robot node
# answers or E2E_BACKEND isn't slurm, else 1.
set -euo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"

# No BatchMode: it turns off keyboard-interactive, and Alliance robot nodes
# accept an automation key only after a keyboard-interactive step that asks
# nothing.
cluster=(
    ssh -F none -i "$SLURM_KEY" -o IdentitiesOnly=yes
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$SLURM_KNOWN_HOSTS"
    -o ConnectTimeout=30 -o ServerAliveInterval=60 -o ServerAliveCountMax=5
    "$SLURM_USER@$SLURM_HOST"
)

require_cluster_settings() {
    [[ -n $SLURM_HOST && -n $SLURM_USER ]] || die "set SLURM_HOST and SLURM_USER in host.conf"
}

if [[ ${1:-} == --check ]]; then
    if [[ $E2E_BACKEND != slurm ]]; then
        log "E2E_BACKEND is $E2E_BACKEND: no cluster to check"
        exit 0
    fi
    require_cluster_settings
    if [[ $(timeout 120 "${cluster[@]}" status none </dev/null) == none ]]; then
        log "ok: the robot node answers on $SLURM_HOST"
        exit 0
    fi
    log "FAIL: no answer from the robot node on $SLURM_HOST"
    exit 1
fi

parse_submit_args "$@"
require_cluster_settings

# start_deadline MINUTES PHASE: the deadline is MINUTES from now; PHASE names
# it in the timeout message.
start_deadline() {
    budget=$1 phase=$2
    deadline=$(($(date +%s) + 10#$budget * 60))
}
seconds_left() { echo $((deadline - $(date +%s))); }
timed_out() { log "$phase timed out after $budget minutes${1:+ ($1)}"; }
start_deadline "$prefetch_minutes" "staging and prefetch"

job="" finished=false waited_pid=""
chunk=$(mktemp)
answer=$(mktemp)
# shellcheck disable=SC2329  # called by the traps
cleanup() {
    # The runner sends TERM a few seconds after INT: finish cancelling first.
    trap '' TERM INT HUP
    rm -f -- "$chunk" "$answer"
    # Stop the cluster call in progress, e.g. a long prefetch. It holds the
    # end-to-end lock, which the job-completed hook waits for.
    if [[ -n $waited_pid ]]; then
        kill -- "$waited_pid" 2>/dev/null || true
    fi
    if [[ -n $job ]] && ! $finished; then
        log "cancelling $job"
        timeout 300 "${cluster[@]}" cancel "$job" </dev/null || true
        timeout 300 "${cluster[@]}" results "$job" </dev/null >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT
trap 'exit 143' TERM INT HUP

# Run a command in the background and wait for it. Bash runs a trap only once
# the foreground command ends, so this lets a cancelled workflow job cancel
# the Slurm job straight away instead of after a long prefetch or sleep.
waited() {
    "$@" <&0 &
    waited_pid=$!
    local rc=0
    wait "$waited_pid" || rc=$?
    waited_pid=""
    return "$rc"
}

# Print the Slurm job's output that is new since the last call. Stops after
# 20 chunks, so that a job printing very fast can't hold up the polling.
log_offset=0
show_job_output() {
    local size round
    for round in {1..20}; do
        timeout 120 "${cluster[@]}" log "$job" "$log_offset" </dev/null >"$chunk" || return 0
        size=$(stat -c %s -- "$chunk")
        ((size > 0)) || return 0
        cat -- "$chunk" >&2
        log_offset=$((log_offset + size))
    done
}

# Send the results to OUTPUT and exit with RC.
finish() {
    local rc=$1
    show_job_output
    if ! timeout 1800 "${cluster[@]}" results "$job" </dev/null | tar -C "$output" -xf - --no-same-owner --no-same-permissions; then
        log "couldn't get the results of $job"
        [[ $rc -eq 0 ]] && rc=2
    fi
    finished=true
    exit "$rc"
}

# Run a cluster action with a timeout at the deadline. Exits 124 at the deadline.
before_deadline() {
    local left
    left=$(seconds_left)
    ((left > 0)) || { timed_out; exit 124; }
    waited timeout "$left" "${cluster[@]}" "$@"
}

# Exit 124 if RC is a timeout, else die with MESSAGE.
failed() {
    if [[ $1 -eq 124 ]]; then
        timed_out
        exit 124
    fi
    die "$2"
}

rc=0
job=$(tar -C "$input" -cf - . |
    before_deadline stage --pipeline-tools "$spec" --timeout-minutes "$minutes" -- "$pipeline") ||
    rc=$?
[[ $rc -eq 0 ]] || { job=""; failed "$rc" "stage failed"; }
[[ $job =~ $JOB_ID_PATTERN ]] || { job=""; die "unexpected answer to stage"; }
log "staged $job on $SLURM_HOST"

before_deadline prefetch "$job" </dev/null >&2 || failed "$?" "prefetch failed"
# The test's own timeout starts once its inputs are in the cache.
start_deadline "$minutes" "submit, Slurm queue and run"
before_deadline submit "$job" </dev/null >"$answer" || failed "$?" "submit failed"
slurm_id=$(<"$answer")
log "Slurm job $slurm_id submitted"

failures=0 last=""
while true; do
    if (($(seconds_left) <= 0)); then
        timed_out "$last"
        timeout 300 "${cluster[@]}" cancel "$job" </dev/null || true
        waited sleep 30
        finish 124
    fi
    if waited timeout 300 "${cluster[@]}" status "$job" </dev/null >"$answer"; then
        state=$(<"$answer")
        failures=0
    else
        failures=$((failures + 1))
        ((failures < 10)) || die "the robot node didn't answer 10 times in a row"
        state=$last
    fi
    show_job_output
    if [[ $state != "$last" ]]; then
        log "Slurm job $slurm_id: $state"
        last=$state
    fi
    case $state in
        "done "*)
            rc=${state#done }
            [[ $rc =~ ^(0|1|2|124)$ ]] || rc=2
            finish "$rc"
            ;;
        "ended TIMEOUT"*) finish 124 ;;
        "ended "*) log "the Slurm job ended without an exit code"; finish 2 ;;
    esac
    waited sleep "$SLURM_POLL_SECONDS"
done
