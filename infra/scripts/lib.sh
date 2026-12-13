# shellcheck shell=bash
# Defaults, logging, helpers and input validation, shared by the end-to-end
# scripts on the VM and on the Slurm cluster. Sourced, not run, by common.sh
# before host.conf or cluster.conf, which can override the defaults.

# --- Defaults shared by the VM and the cluster --------------------------------
# shellcheck disable=SC2034  # used by the scripts that source this file
{
    LOG_MAX_MB=20  # bigger log files aren't sent back with the results
    PIPELINE_TOOLS_PACKAGE=nipoppy-pipeline-tools
    PIPELINE_TOOLS_GIT_URL=https://github.com/nipoppy/pipeline-tools.git
    TOOLS_REQUIREMENTS="openneuro-py templateflow"  # the venv of cache-fetch.sh
    UV_VERSION=""  # uv release to install, e.g. 0.9.5. Empty: the latest.
}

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

# install_uv DIR MODE: install uv release UV_VERSION (default: the latest)
# from GitHub into DIR with MODE, checked against the release's checksum,
# unless DIR/uv is already that version. MODE 0755 also installs uvx.
install_uv() {
    local dir=$1 mode=$2 asset=uv-x86_64-unknown-linux-gnu url tmp
    if [[ -x $dir/uv ]] && { [[ -z $UV_VERSION ]] || [[ $("$dir/uv" --version) == "uv $UV_VERSION"* ]]; }; then
        return 0
    fi
    if [[ -n $UV_VERSION ]]; then
        url=https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$asset.tar.gz
    else
        url=https://github.com/astral-sh/uv/releases/latest/download/$asset.tar.gz
    fi
    log "installing uv from $url"
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/$asset.tar.gz" "$url"
    curl -fsSL -o "$tmp/$asset.tar.gz.sha256" "$url.sha256"
    (cd "$tmp" && sha256sum -c --quiet "$asset.tar.gz.sha256")
    tar -C "$tmp" -xzf "$tmp/$asset.tar.gz"
    mkdir -p -- "$dir"
    if [[ $mode == 0755 ]]; then
        install -m "$mode" "$tmp/$asset/uv" "$tmp/$asset/uvx" "$dir/"
    else
        install -m "$mode" "$tmp/$asset/uv" "$dir/"
    fi
    rm -rf -- "$tmp"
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
    # Keep the host's time zone, so the report's times match the scripts'.
    # Only if set: an empty TZ means UTC.
    if [[ -n ${TZ:-} ]]; then
        run_env+=("TZ=$TZ")
    fi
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
        log "removing $path (last used $(date -d "@$mtime" +%F), $((size / 1024 / 1024)) MB)"
        rm -rf -- "$path"
        total=$((total - size))
    done < <(printf '%s\n' "${rows[@]}" | sort -n -k1,1)
}

# prune_cache: delete stale .partial-* staging directories in CACHE_ROOT and
# prune its containers and data to their limits. Hold the cache lock.
prune_cache() {
    find "$CACHE_ROOT" -maxdepth 4 -name '.partial-*' -mmin +1440 -prune \
        -exec rm -rf -- {} + 2>/dev/null || true
    local -a containers data
    shopt -s nullglob
    containers=("$CACHE_ROOT"/containers/*.sif)
    data=("$CACHE_ROOT"/data/openneuro/ds*/*)
    shopt -u nullglob
    prune_entries "$CONTAINERS_MAX_GB" "${containers[@]}"
    prune_entries "$DATA_MAX_GB" "${data[@]}"
}

# run_check JOB PIPELINE SECONDS KILL_AFTER [CHECK_ARG...]: run the end-to-end
# tier on PIPELINE in JOB's repo, with the environment run_env, for at most
# SECONDS. Writes JOB/out/report.json. Sets rc to the CLI's exit code (124 if
# it timed out).
run_check() {
    local job=$1 pipeline=$2 seconds=$3 kill_after=$4
    shift 4
    set +e
    (
        cd "$job/input/repo" || exit 2
        exec timeout --kill-after="$kill_after" "$seconds" \
            env -i "${run_env[@]}" nipoppy-pipeline-tools check "$pipeline" \
            --tiers end-to-end --repo-root . "$@" \
            --work-dir "$job/work" --report "$job/out/report.json"
    )
    rc=$?
    set -e
}

# write_outputs JOB INSTALLED PIPELINE STARTED RC MINUTES [LINE...]: copy the
# work dir's step logs (logs/) and the study's Nipoppy logs (study/logs/) to
# JOB/out, at most LOG_MAX_MB each, and write JOB/out/run-info.txt with the
# given LINEs at the end.
write_outputs() {
    local job=$1 installed=$2 pipeline=$3 started=$4 rc=$5 minutes=$6
    shift 6
    # At the same paths as in the work dir, which the report's paths are
    # relative to. The pipelines' own logs, in the derivatives, stay behind.
    (
        cd "$job/work" || exit 0
        for dir in logs study/logs; do
            [[ -d $dir ]] || continue
            find "$dir" -type f -size -"${LOG_MAX_MB}"M \
                -exec cp --parents -t "$job/out" -- {} + 2>/dev/null || true
        done
    )
    {
        echo "pipeline_tools=$installed"
        echo "pipeline=$pipeline"
        echo "started=$started"
        echo "finished=$(date -Iseconds)"
        echo "exit_code=$rc"
        echo "timeout_minutes=$minutes"
        printf '%s\n' "$@"
        echo "nipoppy=$("$job/venv/bin/python" -c 'import importlib.metadata as m; print(m.version("nipoppy"))' 2>/dev/null || echo unknown)"
        echo "apptainer=$(apptainer --version 2>/dev/null || echo unknown)"
        echo "kernel=$(uname -r)"
    } >"$job/out/run-info.txt"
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
# job-20261207_1030-mriqc-24.0.2-Gwr7FKdrqZ: local start time, the pipeline's
# directory name, a random string.
# shellcheck disable=SC2034  # used by the scripts that source this file
JOB_ID_PATTERN='^job-[0-9]{8}_[0-9]{4}-[A-Za-z0-9][A-Za-z0-9._+-]{0,63}-[A-Za-z0-9]{10}$'

# Print the label of PIPELINE in a job id: its directory name.
job_label() {
    local label=${1%/}
    label=${label##*/}
    label=${label//[^A-Za-z0-9._+-]/-}
    while [[ $label == [._+-]* ]]; do label=${label:1}; done
    label=${label:0:64}
    printf '%s\n' "${label:-pipeline}"
}

valid_minutes() {
    [[ $1 =~ ^[0-9]+$ ]] && ((10#$1 >= 1 && 10#$1 <= 4320))
}

# parse_submit_args ARG...: parse and check the arguments of submit.sh and
# slurm-submit.sh into input, output, spec, minutes, prefetch_minutes and
# pipeline, or die.
# shellcheck disable=SC2034  # used by the scripts that source this file
parse_submit_args() {
    input="" output="" spec="" minutes="" prefetch_minutes=""
    while [[ $# -gt 0 ]]; do
        case $1 in
            --input) need_value "$@"; input=$2; shift 2 ;;
            --output) need_value "$@"; output=$2; shift 2 ;;
            --pipeline-tools) need_value "$@"; spec=$2; shift 2 ;;
            --timeout-minutes) need_value "$@"; minutes=$2; shift 2 ;;
            --prefetch-timeout-minutes) need_value "$@"; prefetch_minutes=$2; shift 2 ;;
            --) shift; break ;;
            *) die "unknown argument: $1" ;;
        esac
    done
    [[ $# -eq 1 ]] || die "give exactly one pipeline"
    pipeline=$1
    [[ -d $input/repo ]] || die "--input must contain repo/"
    [[ -d $output ]] || die "--output must be an existing directory"
    valid_pipeline_tools_spec "$spec" || die "invalid --pipeline-tools: $spec"
    valid_minutes "$minutes" || die "invalid --timeout-minutes: $minutes"
    valid_minutes "$prefetch_minutes" || die "invalid --prefetch-timeout-minutes: $prefetch_minutes"
    valid_pipeline "$pipeline" || die "invalid pipeline: $pipeline"
}
