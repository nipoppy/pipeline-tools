# shellcheck shell=bash
# Logging and input validation, shared by the end-to-end scripts on the VM and
# on the Slurm cluster. Sourced, not run.

log() { printf '[%s] %s\n' "${0##*/}" "$*" >&2; }

die() {
    log "error: $1"
    exit "${2:-2}"
}

# need_value "$@": die unless option $1 has a value. For option parsers.
need_value() {
    [[ $# -ge 2 && -n $2 ]] || die "$1 needs a value"
}

require_user() {
    [[ $(id -un) == "$1" ]] || die "must run as $1, not $(id -un)"
}

# Install nipoppy-pipeline-tools SPEC into a new venv VENV, running git and uv
# as "env -i ENV...". SPEC is a PyPI release, or a commit of
# PIPELINE_TOOLS_GIT_URL that is cloned into SRC. Prints what was installed:
# the release, or the full SHA of the commit, also when SPEC is a tag object's.
install_pipeline_tools() {
    local spec=$1 venv=$2 src=$3 install_spec installed
    shift 3
    local -a env_args=("$@")
    if [[ $spec =~ ^[0-9a-f]{40}$ ]]; then
        # Only commits reachable from a branch or tag of the upstream repo: GitHub
        # also serves fork commits by SHA through the upstream URL.
        env -i "${env_args[@]}" git clone --quiet --no-checkout --filter=blob:none \
            "$PIPELINE_TOOLS_GIT_URL" "$src" >&2
        if [[ -z $(git -C "$src" for-each-ref --contains "$spec" refs/remotes refs/tags 2>/dev/null) ]]; then
            die "commit $spec isn't on a branch or tag of $PIPELINE_TOOLS_GIT_URL"
        fi
        env -i "${env_args[@]}" git -C "$src" -c advice.detachedHead=false checkout --quiet "$spec" >&2
        install_spec=$src
        installed=$(git -C "$src" rev-parse HEAD)
    else
        install_spec="$PIPELINE_TOOLS_PACKAGE==$spec"
        installed=$spec
    fi
    env -i "${env_args[@]}" uv venv --quiet "$venv" >&2
    env -i "${env_args[@]}" uv pip install --quiet --python "$venv/bin/python" "$install_spec" >&2
    printf '%s\n' "$installed"
}

# set_run_env JOB TMP PATH_DIRS [VAR=VALUE...]: set the array run_env to the
# environment of the end-to-end CLI for the job directory JOB. PATH is the job's
# venv, then PATH_DIRS. The VAR=VALUE entries are appended.
# shellcheck disable=SC2034  # run_env is used by the sourcing scripts
set_run_env() {
    local job=$1 tmp=$2 path_dirs=$3
    shift 3
    # APPTAINER_* variables act as command-line flags for every apptainer call
    # made by Nipoppy: no host environment, no home, no host /tmp, no network.
    # TemplateFlow in the container must not try to update its read-only cache.
    run_env=(
        "HOME=$job/home"
        "PATH=$job/venv/bin:$path_dirs"
        "LANG=C.UTF-8"
        "TMPDIR=$tmp"
        "PYTHONUNBUFFERED=1"
        "APPTAINER_CACHEDIR=$job/cache/apptainer"
        "APPTAINER_TMPDIR=$tmp"
        "APPTAINER_CONTAINALL=1"
        "APPTAINER_CLEANENV=1"
        "APPTAINER_NO_HOME=1"
        "APPTAINER_NET=1"
        "APPTAINER_NETWORK=none"
        "APPTAINERENV_TEMPLATEFLOW_AUTOUPDATE=0"
        "$@"
    )
}

# prune_entries MAX_GB ENTRY...: delete the least recently used entries (by
# modification time) until the total size is at most MAX_GB. Entries modified
# at or after the epoch time KEEP_SINCE (default: never) are counted but kept.
prune_entries() {
    local max_bytes=$(($1 * 1024 * 1024 * 1024))
    shift
    [[ $# -gt 0 ]] || return 0
    local keep_since=${KEEP_SINCE:-}
    local total=0 mtime size path
    local -a rows=()
    for path in "$@"; do
        size=$(du -sb -- "$path" | cut -f1)
        mtime=$(stat -c %Y -- "$path")
        total=$((total + size))
        rows+=("$mtime $size $path")
    done
    log "$(dirname "$1"): $((total / 1024 / 1024 / 1024)) GB in $# entries, limit $((max_bytes / 1024 / 1024 / 1024)) GB"
    while read -r mtime size path; do
        ((total <= max_bytes)) && break
        if [[ -n $keep_since ]] && ((mtime >= keep_since)); then
            log "warning: still over the limit, but the rest is in use"
            break
        fi
        log "removing $path (last used $(date -u -d "@$mtime" +%F), $((size / 1024 / 1024)) MB)"
        rm -rf -- "$path"
        total=$((total - size))
    done < <(printf '%s\n' "${rows[@]}" | sort -n -k1,1)
}

# --- Input validation ---------------------------------------------------------

# A PyPI release (PEP 440 subset) or a 40-character commit SHA.
valid_pipeline_tools_spec() {
    [[ $1 =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?$ ]] ||
        [[ $1 =~ ^[0-9a-f]{40}$ ]]
}

# A pipeline directory relative to the repo root without "..". zenodo:<id>
# isn't supported by the end-to-end tier yet.
valid_pipeline() {
    local b=$1
    [[ $b =~ ^[A-Za-z0-9._+][A-Za-z0-9._+/-]*$ ]] || return 1
    [[ /$b/ != */../* && /$b/ != */./* && $b != *//* ]]
}

# A Slurm end-to-end job id, as printed by stage, e.g.
# job.20261207_1030-mriqc-24.0.2.Gwr7FKdrqZ: local start time, the pipeline's
# directory name, a random string.
# shellcheck disable=SC2034  # used by the scripts that source this file
JOB_ID_PATTERN='^job\.[0-9]{8}_[0-9]{4}-[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\.[A-Za-z0-9]{10}$'

# Print the label of PIPELINE in a job id: its directory name.
job_label() {
    local label=${1##*/}
    label=${label//[^A-Za-z0-9._+-]/-}
    while [[ $label == [._+-]* ]]; do label=${label:1}; done
    label=${label:0:64}
    printf '%s\n' "${label:-pipeline}"
}

valid_minutes() {
    [[ $1 =~ ^[0-9]+$ ]] && ((10#$1 >= 1 && 10#$1 <= 4320))
}
