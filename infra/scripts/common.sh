# shellcheck shell=bash disable=SC2034  # settings are used by the sourcing scripts
# Settings and helpers shared by the end-to-end host scripts. Sourced, not run.
#
# Scripts run through sudo get a reset environment, so settings come only from
# the defaults below and the root-owned /etc/pipeline-tools/host.conf.

# --- Defaults (override in /etc/pipeline-tools/host.conf) -------------------
PC_LIB=/usr/local/lib/pipeline-tools
VOLUME_MOUNT=/srv/nipoppy-pipelines-e2e-runner  # the data volume
CACHE_ROOT=$VOLUME_MOUNT/cache      # writable by e2e-cache only
JOBS_ROOT=$VOLUME_MOUNT/jobs        # per-job directories, owned by e2e-job
RUNNERS_ROOT=$VOLUME_MOUNT/runners  # one directory per runner registration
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
E2E_BACKEND=local                         # local: run on this host; slurm: on a cluster
SLURM_HOST=""                             # the cluster's robot node
SLURM_USER=""                             # the cluster account
SLURM_POLL_SECONDS=60

# shellcheck source=lib.sh
source "${BASH_SOURCE[0]%/*}/lib.sh"

if [[ -r /etc/pipeline-tools/host.conf ]]; then
    # shellcheck source=../config/host.conf.example
    source /etc/pipeline-tools/host.conf
fi

LOCK_FILE=$LOCK_DIR/e2e.lock          # one heavy job at a time
CACHE_LOCK_FILE=$LOCK_DIR/cache.lock  # cache writes vs prune
REGISTRY_ALLOWLIST=/etc/pipeline-tools/registry-allowlist
SLURM_KEY=/etc/pipeline-tools/ssh/id_ed25519-cc_robot  # readable by RUNNERS_GROUP only
SLURM_KNOWN_HOSTS=/etc/pipeline-tools/ssh/known_hosts
TOOLS_VENV=$PC_LIB/venv                 # openneuro-py and templateflow
TOOLS_PATH=/usr/local/bin:/usr/bin:/bin  # PATH of cache-fetch.sh
LICENSE_FILE=$MOUNT_ROOT/licenses/freesurfer.txt

# True if some process holds the end-to-end lock. Reads /proc/locks, so it
# works for users that can't open the lock file.
e2e_lock_is_held() {
    local dev inode id
    read -r dev inode < <(stat -c '%d %i' "$LOCK_FILE" 2>/dev/null) || return 1
    # /proc/locks names the file MAJOR:MINOR:INODE, with the device in hex.
    printf -v id '%02x:%02x:%s' \
        $((((dev >> 8) & 0xfff) | ((dev >> 32) & ~0xfff))) \
        $(((dev & 0xff) | ((dev >> 12) & ~0xff))) "$inode"
    grep -q " FLOCK .* $id " /proc/locks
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
