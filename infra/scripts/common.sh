# shellcheck shell=bash disable=SC2034  # settings are used by the sourcing scripts
# Settings and helpers shared by the end-to-end host scripts. Sourced, not run.
#
# Scripts run through sudo get a reset environment, so settings come only from
# the defaults below and the root-owned /etc/pipeline-tools/host.conf.

# --- Defaults (override in /etc/pipeline-tools/host.conf) -------------------
PC_LIB=/usr/local/lib/pipeline-tools
CACHE_ROOT=/srv/nipoppy-pipelines-e2e-runner/cache      # writable by e2e-cache only
JOBS_ROOT=/srv/nipoppy-pipelines-e2e-runner/jobs        # per-job directories, owned by e2e-job
RUNNERS_ROOT=/srv/nipoppy-pipelines-e2e-runner/runners  # one directory per runner registration
MOUNT_ROOT=/opt/pipeline-tools            # read-only bind mounts of CACHE_ROOT/*
LOCK_DIR=/run/lock/pipeline-tools
JOB_USER=e2e-job
CACHE_USER=e2e-cache
RUNNERS_GROUP=e2e-runners
CONTAINERS_MAX_GB=100
DATA_MAX_GB=40
MIN_FREE_GB=25
JOB_MEMORY_RESERVE_GB=4
LOG_MAX_MB=20
PIPELINE_TOOLS_PACKAGE=nipoppy-pipeline-tools
PIPELINE_TOOLS_GIT_URL=https://github.com/nipoppy/pipeline-tools.git
TOOLS_REQUIREMENTS="openneuro-py templateflow"
TEMPLATEFLOW_PREFETCH="all"
UV_VERSION=""
ALLOWED_WORKFLOWS=""

if [[ -r /etc/pipeline-tools/host.conf ]]; then
    # shellcheck source=../config/host.conf.example
    source /etc/pipeline-tools/host.conf
fi

LOCK_FILE=$LOCK_DIR/e2e.lock          # one heavy job at a time
CACHE_LOCK_FILE=$LOCK_DIR/cache.lock  # cache writes vs prune
REGISTRY_ALLOWLIST=/etc/pipeline-tools/registry-allowlist
LICENSE_FILE=$MOUNT_ROOT/licenses/freesurfer.txt

log() { printf '[%s] %s\n' "${0##*/}" "$*" >&2; }

die() {
    log "error: $1"
    exit "${2:-2}"
}

require_user() {
    [[ $(id -un) == "$1" ]] || die "must run as $1, not $(id -un)"
}

# True if some process holds the end-to-end lock. Reads /proc/locks, so it
# works for users that can't open the lock file.
e2e_lock_is_held() {
    local inode
    inode=$(stat -c %i "$LOCK_FILE" 2>/dev/null) || return 1
    grep -Eq "FLOCK .*:${inode} " /proc/locks
}

# Kill every process of the current user except this shell and its ancestors.
# Only call this while the end-to-end lock is held, so no other job is running.
kill_own_strays() {
    local -A keep=()
    local p=$$ pid round
    local -a pids
    while [[ -n $p && $p -gt 1 ]]; do
        keep[$p]=1
        p=$(ps -o ppid= -p "$p" | tr -d ' ')
    done
    for round in 1 2 3; do
        mapfile -t pids < <(pgrep -u "$(id -u)")
        for pid in "${pids[@]}"; do
            [[ -n ${keep[$pid]:-} || $pid == "$BASHPID" ]] && continue
            kill -KILL "$pid" 2>/dev/null || true
        done
        if ((round < 3)); then sleep 1; fi
    done
    return 0
}

# Delete everything inside a directory, including read-only files.
wipe_dir_contents() {
    local dir=$1
    [[ -d $dir && $dir == /* && $dir != / ]] || return 0
    chmod -R u+rwX -- "$dir" 2>/dev/null || true
    find "$dir" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + 2>/dev/null || true
}

# --- Input validation ---------------------------------------------------------

# A PyPI release (PEP 440 subset) or a 40-character commit SHA.
valid_pipeline_tools_spec() {
    [[ $1 =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?$ ]] ||
        [[ $1 =~ ^[0-9a-f]{40}$ ]]
}

# A pipeline directory relative to the repo root without "..", or zenodo:<id>.
valid_pipeline() {
    local b=$1
    [[ $b =~ ^zenodo:[0-9]+$ ]] && return 0
    [[ $b =~ ^[A-Za-z0-9._+][A-Za-z0-9._+/-]*$ ]] || return 1
    [[ /$b/ != */../* && /$b/ != */./* && $b != *//* ]]
}

valid_minutes() {
    [[ $1 =~ ^[0-9]+$ ]] && ((10#$1 >= 1 && 10#$1 <= 4320))
}
