#!/usr/bin/env bash
# Register a persistent GitHub self-hosted runner and run it as a systemd
# service. Runs as root, after setup-host.sh. Idempotent: an already registered
# runner is only refreshed (hooks, service settings).
#
# Usage:
#   install-runner.sh --url https://github.com/ORG --name NAME --user USER \
#       --runner-version X.Y.Z --runner-sha256 HEX [--runner-group e2e] [--labels e2e]
#   install-runner.sh --refresh RUNNER_DIR
#
# The registration token is read from stdin (prompted on a terminal). It is
# never written to disk or passed on a command line.
set -euo pipefail
# The checkout's copy, which setup-host.sh installed.
# shellcheck source=../scripts/common.sh
source "${BASH_SOURCE[0]%/*}/../scripts/common.sh"
require_user root

url="" name="" user="" version="" sha256="" group=e2e labels=e2e refresh=""
while [[ $# -gt 0 ]]; do
    case $1 in
        --url) need_value "$@"; url=$2; shift 2 ;;
        --name) need_value "$@"; name=$2; shift 2 ;;
        --user) need_value "$@"; user=$2; shift 2 ;;
        --runner-version) need_value "$@"; version=$2; shift 2 ;;
        --runner-sha256) need_value "$@"; sha256=$2; shift 2 ;;
        --runner-group) need_value "$@"; group=$2; shift 2 ;;
        --labels) need_value "$@"; labels=$2; shift 2 ;;
        --refresh) need_value "$@"; refresh=$2; shift 2 ;;
        *) die "unknown argument: $1" ;;
    esac
done

# Set KEY=VALUE in the runner's .env, which the runner reads at start.
set_env() {
    local file=$1 key=$2 value=$3
    touch "$file"
    sed -i "/^$key=/d" "$file"
    echo "$key=$value" >>"$file"
}

# Hooks, service hardening and restart for a configured runner directory.
configure_service() {
    local dir=$1 owner unit
    owner=$(stat -c %U "$dir")
    # Holds the runner's credentials. Extracting the runner tarball resets it to 0755.
    chmod 0700 "$dir"
    set_env "$dir/.env" ACTIONS_RUNNER_HOOK_JOB_STARTED "$PC_LIB/hooks/job-started.sh"
    set_env "$dir/.env" ACTIONS_RUNNER_HOOK_JOB_COMPLETED "$PC_LIB/hooks/job-completed.sh"
    chown "$owner:" "$dir/.env"
    chmod 0600 "$dir/.env"

    if [[ ! -f $dir/.service ]]; then
        (cd "$dir" && ./svc.sh install "$owner")
    fi
    unit=$(<"$dir/.service")
    # Jobs run under sudo inside this service's cgroup, so this caps them too.
    local total_gb memory_max_gb
    total_gb=$(awk '/^MemTotal:/ {print int($2 / 1024 / 1024)}' /proc/meminfo)
    memory_max_gb=$((total_gb - JOB_MEMORY_RESERVE_GB))
    ((memory_max_gb >= 4)) || die "only ${total_gb} GB RAM; can't keep ${JOB_MEMORY_RESERVE_GB} GB free"
    install -d -m 0755 "/etc/systemd/system/$unit.d"
    # No NoNewPrivileges: jobs need sudo to reach the job user.
    cat >"/etc/systemd/system/$unit.d/pipeline-tools.conf" <<EOF
# Managed by pipeline-tools infra/provision/install-runner.sh.
[Unit]
RequiresMountsFor=$VOLUME_MOUNT $MOUNT_ROOT/licenses $MOUNT_ROOT/templateflow $MOUNT_ROOT/data $MOUNT_ROOT/containers

[Service]
Restart=always
RestartSec=30
PrivateTmp=yes
ProtectSystem=full
# Memory cap for the runner and its jobs; on OOM the kernel kills the biggest
# process (the pipeline) and the runner keeps going.
MemoryMax=${memory_max_gb}G
MemorySwapMax=0
OOMPolicy=continue
EOF
    systemctl daemon-reload
    systemctl enable --quiet "$unit"
    systemctl restart "$unit"
    log "service $unit running"
}

if [[ -n $refresh ]]; then
    [[ -f $refresh/.runner ]] || die "$refresh isn't a configured runner directory"
    configure_service "$refresh"
    exit 0
fi

[[ $url =~ ^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*$ ]] || die "--url must be https://github.com/<org>"
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "invalid --name"
[[ $user =~ ^[a-z][a-z0-9-]*$ && $user != "$JOB_USER" && $user != "$CACHE_USER" ]] || die "invalid --user"
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "--runner-version must be X.Y.Z"
[[ $sha256 =~ ^[0-9a-f]{64}$ ]] || die "--runner-sha256 must be 64 hex characters"
[[ -x $PC_LIB/hooks/job-started.sh ]] || die "run setup-host.sh first"

# One user per registration: a job can read its own runner's credentials, so
# separate users keep one org's jobs away from the other org's runner.
if ! id "$user" &>/dev/null; then
    useradd --system --create-home --home-dir "/home/$user" --shell /usr/sbin/nologin "$user"
fi
usermod -aG "$RUNNERS_GROUP" "$user"
chmod 0700 "/home/$user"

dir=$RUNNERS_ROOT/$name
install -d -m 0700 -o "$user" -g "$user" "$dir"

if [[ ! -x $dir/config.sh ]]; then
    tarball=actions-runner-linux-x64-$version.tar.gz
    tmp=$(mktemp -d)
    log "downloading runner $version"
    curl -fsSL -o "$tmp/$tarball" "https://github.com/actions/runner/releases/download/v$version/$tarball"
    echo "$sha256  $tmp/$tarball" | sha256sum -c --quiet
    chmod 0644 "$tmp/$tarball"
    chmod 0755 "$tmp"
    runuser -u "$user" -- tar -C "$dir" -xzf "$tmp/$tarball"
    rm -rf -- "$tmp"
    "$dir/bin/installdependencies.sh"
fi

if [[ ! -f $dir/.runner ]]; then
    if [[ -t 0 ]]; then
        read -rsp "Registration token for $url: " token
        echo
    else
        read -r token
    fi
    [[ -n $token ]] || die "no registration token given"
    # The runner reads --token from ACTIONS_RUNNER_INPUT_TOKEN; runuser keeps
    # the environment, so the token stays off the process list.
    (
        cd "$dir"
        export ACTIONS_RUNNER_INPUT_TOKEN=$token
        runuser -u "$user" -- ./config.sh --unattended --url "$url" --name "$name" \
            --runnergroup "$group" --labels "$labels" --work _work
    )
    unset token
fi

configure_service "$dir"
