#!/usr/bin/env bash
# Slurm job: run the end-to-end tier on a prefetched job, offline. Submitted by
# wrapper.sh; Slurm runs a copy of this file, so the install directory is passed
# in.
#
# Writes JOB_DIR/out (report.json, run-info.txt, the work dir's logs: logs/,
# study/.../logs/; Slurm adds slurm.log)
# and, last, JOB_DIR/exit-code with the CLI's exit code (124 if it timed out).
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

rc=2
# shellcheck disable=SC2329  # called by the EXIT trap
finish() {
    printf '%s\n' "$rc" >"$job/exit-code.partial"
    mv -f -- "$job/exit-code.partial" "$job/exit-code"
}
trap finish EXIT
trap 'rc=143; exit 143' TERM INT HUP

# Stop before Slurm's time limit, so the logs and run info are still written.
run_minutes=$((10#$slurm_minutes > 20 ? 10#$slurm_minutes - 10 : 10#$slurm_minutes / 2 + 1))
tmp=${SLURM_TMPDIR:-$job/tmp}
mkdir -p "$job"/{out,work,home,tmp,cache/apptainer} "$tmp"

base_env=(
    "HOME=$job/home"
    "PATH=$TOOLS_PATH"
    "LANG=C.UTF-8"
    "TMPDIR=$tmp"
)
# APPTAINER_* variables act as command-line flags for every apptainer call made
# by Nipoppy: no host environment, no home, no host /tmp, no network.
# TemplateFlow in the container must not try to update its read-only cache.
run_env=(
    "${base_env[@]}"
    "PATH=$job/venv/bin:$TOOLS_PATH"
    "APPTAINER_CACHEDIR=$job/cache/apptainer"
    "APPTAINER_TMPDIR=$tmp"
    "APPTAINER_CONTAINALL=1"
    "APPTAINER_CLEANENV=1"
    "APPTAINER_NO_HOME=1"
    "APPTAINER_NET=1"
    "APPTAINER_NETWORK=none"
    "APPTAINERENV_TEMPLATEFLOW_AUTOUPDATE=0"
    "PIPELINE_TOOLS_CACHE_FETCH=$PC_LIB/cache-fetch.sh --lookup-only"
    "PIPELINE_TOOLS_E2E_INPUTS=$job/inputs.json"
    "PIPELINE_TOOLS_MOUNT_ROOT=$MOUNT_ROOT"
)
config_args=()
[[ -d $job/input/config ]] && config_args=(--config-dir "$job/input/config")

started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
log "running the end-to-end tier on $pipeline"
set +e
(
    cd "$job/input/repo"
    exec timeout --kill-after=120 "$((run_minutes * 60))" \
        env -i "${run_env[@]}" nipoppy-pipeline-tools check "$pipeline" \
        --tiers end-to-end --repo-root . "${config_args[@]}" \
        --work-dir "$job/work" --report "$job/out/report.json"
)
rc=$?
set -e
[[ $rc -eq 124 ]] && log "timed out after $run_minutes minutes"

# Log files and anything under a logs/ directory of the work dir, size-capped,
# at the same paths as in the work dir, which the report's paths are relative to.
(
    cd "$job/work"
    find . -type f -size -"${LOG_MAX_MB}"M \( -path '*/logs/*' -o -name '*.log' \) \
        -exec cp --parents -t "$job/out" -- {} + 2>/dev/null || true
)
cp -- "$job/inputs.json" "$job/out/" 2>/dev/null || true
{
    echo "pipeline_tools=$installed"
    echo "pipeline=$pipeline"
    echo "started=$started"
    echo "finished=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "exit_code=$rc"
    echo "timeout_minutes=$run_minutes"
    echo "slurm_job_id=${SLURM_JOB_ID:-unknown}"
    echo "slurm_cluster=${SLURM_CLUSTER_NAME:-unknown}"
    echo "node=$(hostname)"
    echo "nipoppy=$("$job/venv/bin/python" -c 'import importlib.metadata as m; print(m.version("nipoppy"))' 2>/dev/null || echo unknown)"
    echo "apptainer=$(apptainer --version 2>/dev/null || echo unknown)"
    echo "kernel=$(uname -r)"
} >"$job/out/run-info.txt"
