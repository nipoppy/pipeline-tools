#!/usr/bin/env bash
# Slurm job: run the end-to-end tier on a prefetched job, offline. Submitted by
# wrapper.sh; Slurm runs a copy of this file, so the install directory is passed
# in.
#
# Writes JOB_DIR/out (report.json, run-info.txt, the work dir's logs: logs/,
# study/.../logs/; Slurm adds slurm.log)
# and, last, JOB_DIR/exit-code with the CLI's exit code (124 if it timed out).
# Its output, which becomes slurm.log, is masked as it is written (see
# mask.sh); the work dir's files keep the real paths.
#
# Usage: job.sh PC_LIB JOB_ID TIME_MINUTES
set -euo pipefail
umask 077
# shellcheck source=common.sh
source "${1:?usage: job.sh PC_LIB JOB_ID TIME_MINUTES}/common.sh"
job_id=${2:-} slurm_minutes=${3:-}
[[ $job_id =~ $JOB_ID_PATTERN ]] || die "invalid job id: $job_id"
valid_minutes "$slurm_minutes" || die "invalid time limit: $slurm_minutes"
job=$JOBS_ROOT/$job_id
[[ -f $job/.staged && -f $job/inputs.json ]] || die "job $job_id isn't prefetched"
installed=$(<"$job/pipeline-tools-installed")
pipeline=$(<"$job/pipeline")
valid_pipeline "$pipeline" || die "invalid pipeline: $pipeline"

# The wrapper streams slurm.log by byte offset, so it is masked here, as it is
# written, rather than when it is sent.
exec > >(mask_stream "$MASK_SED") 2>&1
mask_pid=$!

rc=2
# shellcheck disable=SC2329  # called by the EXIT trap
finish() {
    # Let the masking filter write the last lines before the exit code says
    # the job is done.
    # A pipeline process left behind by a kill may keep the filter open, so
    # wait at most 10 seconds.
    exec >&- 2>&-
    for _ in {1..20}; do
        kill -0 "$mask_pid" 2>/dev/null || break
        sleep 0.5
    done
    printf '%s\n' "$rc" >"$job/exit-code.partial"
    mv -f -- "$job/exit-code.partial" "$job/exit-code"
}
trap finish EXIT
trap 'rc=143; exit 143' TERM INT HUP

# Stop before Slurm's time limit, so the logs and run info are still written.
run_minutes=$((10#$slurm_minutes > 20 ? 10#$slurm_minutes - 10 : 10#$slurm_minutes / 2 + 1))
tmp=${SLURM_TMPDIR:-$job/tmp}
mkdir -p "$job"/{out,work,home,tmp,cache/apptainer} "$tmp"

set_run_env "$job" "$tmp" "$TOOLS_PATH" \
    "PIPELINE_TOOLS_CACHE_FETCH=$PC_LIB/cache-fetch.sh --lookup-only" \
    "PIPELINE_TOOLS_E2E_INPUTS=$job/inputs.json" \
    "PIPELINE_TOOLS_MOUNT_ROOT=$MOUNT_ROOT"
config_args=()
[[ -d $job/input/config ]] && config_args=(--config-dir "$job/input/config")

started=$(date -Iseconds)
log "running the end-to-end tier on $pipeline"
run_check "$job" "$pipeline" "$((run_minutes * 60))" 120 "${config_args[@]}"
[[ $rc -eq 124 ]] && log "timed out after $run_minutes minutes"

cp -- "$job/inputs.json" "$job/out/" 2>/dev/null || true
write_outputs "$job" "$installed" "$pipeline" "$started" "$rc" "$run_minutes" \
    "slurm_job_id=${SLURM_JOB_ID:-unknown}" \
    "slurm_cluster=${SLURM_CLUSTER_NAME:-unknown}" \
    "node=$(hostname)"
