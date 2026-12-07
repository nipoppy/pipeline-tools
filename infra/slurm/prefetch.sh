#!/usr/bin/env bash
# Prepare a staged job on the robot node, which has internet access: install
# the pinned pipeline-tools, list the job's inputs with "nipoppy-pipeline-tools
# e2e-inputs", fetch them into the cache, then prune the cache. Run by
# wrapper.sh.
#
# Writes JOB_DIR/venv, JOB_DIR/inputs.json and JOB_DIR/resources ("MEM_MB CPUS
# TIME_MINUTES" of the Slurm job, from the steps' hpc.json, else setup.yml).
#
# Usage: prefetch.sh JOB_DIR
set -euo pipefail
umask 077
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"

job=${1:?usage: prefetch.sh JOB_DIR}
[[ ${job##*/} =~ $JOB_ID_PATTERN && $job == "$JOBS_ROOT"/* && -f $job/.staged ]] ||
    die "not a staged job: $job"
spec=$(<"$job/spec")
pipeline=$(<"$job/pipeline")
valid_pipeline_tools_spec "$spec" || die "invalid pipeline-tools spec: $spec"
valid_pipeline "$pipeline" || die "invalid pipeline: $pipeline"

mkdir -p "$job"/{home,tmp,cache/uv}
base_env=(
    "HOME=$job/home"
    "PATH=$TOOLS_PATH"
    "LANG=C.UTF-8"
    "TMPDIR=$job/tmp"
    "UV_CACHE_DIR=$job/cache/uv"
    "UV_NO_CONFIG=1"
    "${UV_PYTHON_ENV[@]}"
)

log "installing nipoppy-pipeline-tools $spec"
install_pipeline_tools "$spec" "$job/venv" "$job/pipeline-tools-src" "${base_env[@]}" \
    >"$job/pipeline-tools-installed"
log "installed nipoppy-pipeline-tools $(<"$job/pipeline-tools-installed")"
rm -rf -- "$job/cache/uv"

config_args=()
[[ -d $job/input/config ]] && config_args=(--config-dir "$job/input/config")
log "listing the inputs of $pipeline"
(
    cd "$job/input/repo"
    exec env -i "${base_env[@]}" "PATH=$job/venv/bin:$TOOLS_PATH" \
        nipoppy-pipeline-tools e2e-inputs "$pipeline" --repo-root . \
        "${config_args[@]}" --output "$job/inputs.json"
) >&2

# Reads the file with the tools venv's Python, not the job's.
read_inputs() {
    "$TOOLS_VENV/bin/python" -I -c "$1" "$job/inputs.json"
}

read_inputs '
import json, sys
data = json.load(open(sys.argv[1]))
# A skipped pipeline has no entry: 0 0 0, which submit raises to its floors.
mem = cpus = minutes = 0
for entry in data["pipelines"].values():
    slurm, source = entry["slurm"], entry["slurm_source"]
    mem, cpus, minutes = (int(slurm[k]) for k in ("mem_mb", "cpus", "time_minutes"))
    mem_from, cpus_from, time_from = (source[k] for k in ("mem", "cpus", "time"))
    print(
        f"requested: {mem} MB from {mem_from}, {cpus} CPUs from {cpus_from}, "
        f"{minutes} minutes from {time_from}",
        file=sys.stderr,
    )
print(mem, cpus, minutes)
' >"$job/resources"

mapfile -t requests < <(read_inputs '
import json, sys
data = json.load(open(sys.argv[1]))
for key, reason in data["skipped"].items():
    print(f"skipped {key}: {reason}", file=sys.stderr)
for entry in data["pipelines"].values():
    for kind in ("image", "dataset"):
        print("\t".join(entry[kind]))
')

started=$(date +%s)
if [[ ! -e $CACHE_ROOT/.templateflow-fetched ]]; then
    log "fetching every TemplateFlow template (once)"
    "$PC_LIB/cache-fetch.sh" templateflow-all >/dev/null
    : >"$CACHE_ROOT/.templateflow-fetched"
fi
for request in "${requests[@]}"; do
    IFS=$'\t' read -r -a args <<<"$request"
    case ${args[0]:-} in
        image | openneuro) ;;
        *) die "unexpected input kind: ${args[0]:-}" ;;
    esac
    log "fetching ${args[*]}"
    "$PC_LIB/cache-fetch.sh" "${args[@]}" >/dev/null
done
# Fetching refreshed this job's entries, so pruning keeps them.
"$PC_LIB/prune-cache.sh" --keep-since "$started" || log "warning: pruning the cache failed"
[[ -s $LICENSE_FILE ]] || log "warning: no FreeSurfer license at $LICENSE_FILE"
log "inputs ready"
