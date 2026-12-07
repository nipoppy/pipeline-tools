#!/usr/bin/env bash
# Run the end-to-end tier in a fresh job directory. Runs as the job user
# (e2e-job) through sudo, started by submit.sh while it holds the end-to-end lock.
#
# stdin:  tar with repo/ and optionally config/
# stdout: tar with report.json, run-info.txt and the work dir's logs (logs/,
#         study/.../logs/)
# stderr: progress and the CLI's own output
#
# Usage: run-e2e.sh --pipeline-tools SPEC --timeout-minutes N -- PIPELINE
set -euo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"
require_user "$JOB_USER"
umask 077

spec="" minutes=""
while [[ $# -gt 0 ]]; do
    case $1 in
        --pipeline-tools) spec=$2; shift 2 ;;
        --timeout-minutes) minutes=$2; shift 2 ;;
        --) shift; break ;;
        *) die "unknown argument: $1" ;;
    esac
done
[[ $# -eq 1 ]] || die "give exactly one pipeline"
pipeline=$1
valid_pipeline_tools_spec "$spec" || die "invalid --pipeline-tools: $spec"
valid_minutes "$minutes" || die "invalid --timeout-minutes: $minutes"
valid_pipeline "$pipeline" || die "invalid pipeline: $pipeline"

# Every job-user process must be started under the lock; otherwise killing
# leftovers below could hit another job.
e2e_lock_is_held || die "the end-to-end lock isn't held; start this through submit.sh"

# Start clean: leftovers of a job that was killed hard are removed here.
kill_own_strays
wipe_dir_contents "$JOBS_ROOT"

job=$(mktemp -d "$JOBS_ROOT/job.XXXXXXXX")
# shellcheck disable=SC2329  # called by the EXIT trap
cleanup() {
    kill_own_strays
    wipe_dir_contents "$JOBS_ROOT"
}
trap cleanup EXIT
trap 'exit 143' TERM INT HUP

mkdir -p "$job"/{input,out,work,home,tmp,cache/uv,cache/apptainer}
tar -C "$job/input" -xf - --no-same-owner --no-same-permissions
[[ -d $job/input/repo ]] || die "input has no repo/"

# Base environment for everything below: nothing is inherited from the caller.
base_env=(
    "HOME=$job/home"
    "PATH=/usr/local/bin:/usr/bin:/bin"
    "LANG=C.UTF-8"
    "TMPDIR=$job/tmp"
    "UV_CACHE_DIR=$job/cache/uv"
    "UV_NO_CONFIG=1"
    "UV_PYTHON_PREFERENCE=only-system"
)

# --- Install the pinned pipeline-tools into a fresh venv ----------------------
installed=$(install_pipeline_tools "$spec" "$job/venv" "$job/pipeline-tools-src" "${base_env[@]}")

# --- Run the tier --------------------------------------------------------------
config_args=()
[[ -d $job/input/config ]] && config_args=(--config-dir "$job/input/config")

# APPTAINER_* variables act as command-line flags for every apptainer call made
# by Nipoppy: no host environment, no home, no host /tmp, no network.
run_env=(
    "${base_env[@]}"
    "PATH=$job/venv/bin:/usr/local/bin:/usr/bin:/bin"
    "APPTAINER_CACHEDIR=$job/cache/apptainer"
    "APPTAINER_TMPDIR=$job/tmp"
    "APPTAINER_CONTAINALL=1"
    "APPTAINER_CLEANENV=1"
    "APPTAINER_NO_HOME=1"
    "APPTAINER_NET=1"
    "APPTAINER_NETWORK=none"
    "APPTAINERENV_TEMPLATEFLOW_AUTOUPDATE=0"  # disable autoupdates
    "PIPELINE_TOOLS_CACHE_FETCH=sudo -n -u $CACHE_USER $PC_LIB/cache-fetch.sh"
)

started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
log "running the end-to-end tier on: $pipeline"
set +e
(
    cd "$job/input/repo"
    exec timeout --kill-after=300 "$((10#$minutes * 60))" \
        env -i "${run_env[@]}" nipoppy-pipeline-tools check "$pipeline" \
        --tiers end-to-end --repo-root . "${config_args[@]}" \
        --work-dir "$job/work" --report "$job/out/report.json"
) >&2
rc=$?
set -e
[[ $rc -eq 124 ]] && log "timed out after $minutes minutes"

# --- Collect logs and run info ---------------------------------------------------
# Log files and anything under a logs/ directory of the work dir, size-capped,
# at the same paths as in the work dir, which the report's paths are relative to.
(
    cd "$job/work"
    find . -type f -size -"${LOG_MAX_MB}"M \( -path '*/logs/*' -o -name '*.log' \) \
        -exec cp --parents -t "$job/out" -- {} + 2>/dev/null || true
)
{
    echo "pipeline_tools=$installed"
    echo "pipeline=$pipeline"
    echo "started=$started"
    echo "finished=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "exit_code=$rc"
    echo "timeout_minutes=$minutes"
    echo "nipoppy=$("$job/venv/bin/python" -c 'import importlib.metadata as m; print(m.version("nipoppy"))' 2>/dev/null || echo unknown)"
    echo "apptainer=$(apptainer --version 2>/dev/null || echo unknown)"
    echo "kernel=$(uname -r)"
} >"$job/out/run-info.txt"

chmod -R a+rX "$job/out"
tar -C "$job/out" -cf - .
exit "$rc"
