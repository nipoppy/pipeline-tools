#!/usr/bin/env bash
# Run the end-to-end tier for a workflow job. Runs as the runner user.
#
# Takes the host-wide end-to-end lock. With E2E_BACKEND=local, it takes it
# exclusively (one heavy job at a time), then hands the input to run-e2e.sh as
# the job user over a pipe, so the two users share no files: INPUT goes in as a
# tar on stdin, the outputs come back as a tar on stdout and are unpacked into
# OUTPUT. With E2E_BACKEND=slurm, it takes the lock shared, so each runner can
# have a job on the cluster at once, and slurm-submit.sh runs the job there.
#
# Usage: submit.sh --input DIR --output DIR --pipeline-tools SPEC
#                  --timeout-minutes N --prefetch-timeout-minutes M -- PIPELINE
# INPUT holds repo/ (the checkout) and optionally config/ (policy.yml, setup.yml).
# M is the extra time for fetching inputs, mainly building container images
# that aren't cached yet. slurm-submit.sh gives it to the prefetch before the
# job's own N minutes. Locally, inputs are fetched during the run, so the run
# gets N + M minutes (at most 4320).
# Exit code: run-e2e.sh's, i.e. the CLI's (0 all checks passed, 1 a check failed,
# 2 the checks couldn't run), or 124 if it timed out.
set -euo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"

parse_submit_args "$@"

input=$(realpath -- "$input") output=$(realpath -- "$output")
cd /  # the job user can't enter the runner's directories

case $E2E_BACKEND in
    local) lock_mode=-x ;;
    slurm) lock_mode=-s ;;
    *) die "invalid E2E_BACKEND in host.conf: $E2E_BACKEND" ;;
esac
exec 9<"$LOCK_FILE" || die "can't open $LOCK_FILE"
if ! flock -n "$lock_mode" 9; then
    log "another end-to-end job or a cleanup holds the lock; waiting for it"
    flock "$lock_mode" 9
fi
log "lock acquired"

case $E2E_BACKEND in
    local) ;;
    slurm)
        # The lock stays held: fd 9 is inherited.
        exec "$PC_LIB/slurm-submit.sh" --input "$input" --output "$output" \
            --pipeline-tools "$spec" --timeout-minutes "$minutes" \
            --prefetch-timeout-minutes "$prefetch_minutes" -- "$pipeline"
        ;;
esac

# Locally, images and data are fetched during the run.
minutes=$((10#$minutes + 10#$prefetch_minutes))
((minutes <= 4320)) || minutes=4320

# sudo closes fd 9, so the job user never holds the lock itself.
set +e
tar -C "$input" -cf - . |
    sudo -n -u "$JOB_USER" "$PC_LIB/run-e2e.sh" \
        --pipeline-tools "$spec" --timeout-minutes "$minutes" -- "$pipeline" |
    tar -C "$output" -xf - --no-same-owner --no-same-permissions
status=("${PIPESTATUS[@]}")
set -e

rc=${status[1]}
if [[ ${status[0]} -ne 0 || ${status[2]} -ne 0 ]]; then
    log "passing files to or from the job failed (tar exit codes ${status[0]}, ${status[2]})"
    [[ $rc -eq 0 ]] && rc=2
fi
exit "$rc"
