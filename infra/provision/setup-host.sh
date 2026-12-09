#!/usr/bin/env bash
# Provision or update the end-to-end runner VM. Runs as root on Ubuntu 26.04 LTS.
# Idempotent: re-run it after pulling a new pipeline-tools version to update
# the host scripts. Runner registration is separate (install-runner.sh).
#
# Usage: setup-host.sh [--volume DEVICE] [--freesurfer-license FILE]
#   --volume              block device for /srv/nipoppy-pipelines-e2e-runner (e.g. /dev/vdb).
#                         Formatted as ext4 only if it has no filesystem yet.
#   --freesurfer-license  FreeSurfer license file to install, or to replace the
#                         installed one with. Default: keep the installed license.
set -euo pipefail
infra=$(cd "${BASH_SOURCE[0]%/*}/.." && pwd)
# shellcheck source=../scripts/common.sh
source "$infra/scripts/common.sh"
require_user root

VOLUME_MOUNT=/srv/nipoppy-pipelines-e2e-runner
LICENSES_SRC=$VOLUME_MOUNT/licenses

volume="" license=""
while [[ $# -gt 0 ]]; do
    case $1 in
        --volume) need_value "$@"; volume=$2; shift 2 ;;
        --freesurfer-license) need_value "$@"; license=$2; shift 2 ;;
        *) die "unknown argument: $1" ;;
    esac
done
[[ -z $license || (-f $license && -s $license) ]] ||
    die "--freesurfer-license: $license isn't a non-empty file"

# shellcheck source=/dev/null
source /etc/os-release
[[ ${ID:-} == ubuntu ]] || die "this script supports Ubuntu only"
[[ ${VERSION_ID:-} == 26.04 ]] || log "warning: written for Ubuntu 26.04, found ${VERSION_ID:-?}"

# --- Packages -------------------------------------------------------------------
log "installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q ca-certificates curl git jq sudo cron util-linux \
    busybox-static python3 python3-venv squashfs-tools \
    software-properties-common unattended-upgrades
if ! grep -rqs 'apptainer/ppa' /etc/apt/sources.list.d/; then
    add-apt-repository -y ppa:apptainer/ppa
    apt-get update -q
fi
# The non-setuid package: containers run in unprivileged user namespaces.
apt-get install -y -q apptainer

# Ubuntu 24.04 and later restrict unprivileged user namespaces to programs with an
# AppArmor profile that allows them. Recent Apptainer packages ship one.
if [[ $(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0) == 1 &&
    ! -e /etc/apparmor.d/apptainer ]]; then
    log "adding the AppArmor profile for Apptainer"
    cat >/etc/apparmor.d/apptainer <<'EOF'
# Allow Apptainer to create unprivileged user namespaces (added by pipeline-tools).
abi <abi/4.0>,
include <tunables/global>
profile apptainer /usr/libexec/apptainer/bin/starter{,-suid} flags=(unconfined) {
  userns,
  include if exists <local/apptainer>
}
EOF
    apparmor_parser -r /etc/apparmor.d/apptainer
fi

cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

# --- uv -------------------------------------------------------------------------
asset=uv-x86_64-unknown-linux-gnu
if [[ -n $UV_VERSION ]]; then
    uv_url=https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$asset.tar.gz
else
    uv_url=https://github.com/astral-sh/uv/releases/latest/download/$asset.tar.gz
fi
if ! command -v uv >/dev/null || { [[ -n $UV_VERSION ]] && [[ $(uv --version) != "uv $UV_VERSION"* ]]; }; then
    log "installing uv from $uv_url"
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/$asset.tar.gz" "$uv_url"
    curl -fsSL -o "$tmp/$asset.tar.gz.sha256" "$uv_url.sha256"
    (cd "$tmp" && sha256sum -c "$asset.tar.gz.sha256")
    tar -C "$tmp" -xzf "$tmp/$asset.tar.gz"
    install -m 0755 "$tmp/$asset/uv" "$tmp/$asset/uvx" /usr/local/bin/
    rm -rf -- "$tmp"
fi

# --- Volume -----------------------------------------------------------------------
install -d -m 0755 "$VOLUME_MOUNT"
if [[ -n $volume ]]; then
    [[ -b $volume ]] || die "$volume isn't a block device"
    if ! blkid "$volume" >/dev/null; then
        log "formatting $volume"
        mkfs.ext4 -q -L pipeline-tools "$volume"
    fi
    uuid=$(blkid -s UUID -o value "$volume")
    if ! grep -q "UUID=$uuid " /etc/fstab; then
        echo "UUID=$uuid $VOLUME_MOUNT ext4 defaults,nofail 0 2" >>/etc/fstab
        systemctl daemon-reload
    fi
    mountpoint -q "$VOLUME_MOUNT" || mount "$VOLUME_MOUNT"
elif ! mountpoint -q "$VOLUME_MOUNT"; then
    log "warning: no --volume given; caches go on the root disk"
fi

# --- Users ------------------------------------------------------------------------
# Runner users (one per registration, created by install-runner.sh) are in
# $RUNNERS_GROUP. The job user runs the CLI and the containers. The cache user
# is the only one that writes the caches. No subuid ranges: no --fakeroot.
getent group "$RUNNERS_GROUP" >/dev/null || groupadd --system "$RUNNERS_GROUP"
id "$JOB_USER" &>/dev/null ||
    useradd --system --home-dir "$JOBS_ROOT" --no-create-home --shell /usr/sbin/nologin "$JOB_USER"
id "$CACHE_USER" &>/dev/null ||
    useradd --system --home-dir "$CACHE_ROOT/.home" --no-create-home --shell /usr/sbin/nologin "$CACHE_USER"

# --- Directories ------------------------------------------------------------------
install -d -m 0755 -o root -g root "$CACHE_ROOT" "$RUNNERS_ROOT" "$MOUNT_ROOT"
install -d -m 0755 -o "$CACHE_USER" -g "$CACHE_USER" \
    "$CACHE_ROOT/containers" "$CACHE_ROOT/templateflow" "$CACHE_ROOT/data" "$CACHE_ROOT/data/openneuro"
install -d -m 0700 -o "$CACHE_USER" -g "$CACHE_USER" "$CACHE_ROOT/.home"
install -d -m 0750 -o root -g "$JOB_USER" "$LICENSES_SRC"
install -d -m 0700 -o "$JOB_USER" -g "$JOB_USER" "$JOBS_ROOT"
if [[ -n $license ]]; then
    install -m 0640 -o root -g "$JOB_USER" "$license" "$LICENSES_SRC/freesurfer.txt"
    log "installed the FreeSurfer license"
fi

# Read-only bind mounts: the paths jobs and setup.yml variables use.
declare -A mounts=(
    [licenses]=$LICENSES_SRC
    [templateflow]=$CACHE_ROOT/templateflow
    [data]=$CACHE_ROOT/data
    [containers]=$CACHE_ROOT/containers
)
for sub in "${!mounts[@]}"; do
    src=${mounts[$sub]} dst=$MOUNT_ROOT/$sub
    # a read-only mount from an earlier run can't be chmod-ed
    mountpoint -q "$dst" || install -d -m 0755 "$dst"
    if ! grep -q "^$src $dst " /etc/fstab; then
        echo "$src $dst none bind,ro,x-systemd.requires-mounts-for=$VOLUME_MOUNT 0 0" >>/etc/fstab
        systemctl daemon-reload
    fi
    mountpoint -q "$dst" || mount "$dst"
    [[ $(findmnt -n -o OPTIONS --target "$dst") =~ (^|,)ro(,|$) ]] || die "$dst isn't mounted read-only"
done

# --- Configuration and scripts ----------------------------------------------------
install -d -m 0755 /etc/pipeline-tools
# The robot node SSH key for E2E_BACKEND=slurm: readable by the runner users,
# not by the job user. ssh accepts a group-readable key owned by root.
install -d -m 0750 -o root -g "$RUNNERS_GROUP" /etc/pipeline-tools/ssh
[[ -e /etc/pipeline-tools/host.conf ]] ||
    install -m 0644 "$infra/config/host.conf.example" /etc/pipeline-tools/host.conf
[[ -e $REGISTRY_ALLOWLIST ]] ||
    install -m 0644 "$infra/config/registry-allowlist.example" "$REGISTRY_ALLOWLIST"
# shellcheck source=../scripts/common.sh
source "$infra/scripts/common.sh"  # pick up host.conf

# Root-owned and not writable by anyone else: sudo runs these as other users.
install -d -m 0755 -o root -g root "$PC_LIB" "$PC_LIB/hooks"
install -m 0644 -o root -g root "$infra/scripts/common.sh" "$infra/scripts/lib.sh" "$PC_LIB/"
for script in submit.sh slurm-submit.sh run-e2e.sh job-cleanup.sh cache-fetch.sh prune-caches.sh self-test.sh; do
    install -m 0755 -o root -g root "$infra/scripts/$script" "$PC_LIB/"
done
install -m 0755 -o root -g root "$infra/hooks/job-started.sh" "$infra/hooks/job-completed.sh" "$PC_LIB/hooks/"

# Lock files, recreated at boot. Only runner users can open the end-to-end
# lock, so a job's processes can't hold it.
cat >/etc/tmpfiles.d/pipeline-tools.conf <<EOF
d $LOCK_DIR 0755 root root -
f $LOCK_FILE 0640 root $RUNNERS_GROUP -
z $LOCK_FILE 0640 root $RUNNERS_GROUP -
f $CACHE_LOCK_FILE 0640 root $CACHE_USER -
z $CACHE_LOCK_FILE 0640 root $CACHE_USER -
EOF
systemd-tmpfiles --create /etc/tmpfiles.d/pipeline-tools.conf

tmp=$(mktemp)
cat >"$tmp" <<EOF
# Managed by pipeline-tools infra/provision/setup-host.sh. Do not edit.
# Runner users hand jobs to the job user; the job user asks the cache user to
# fill the caches. The scripts validate their arguments.
%$RUNNERS_GROUP ALL=($JOB_USER) NOPASSWD: $PC_LIB/run-e2e.sh, $PC_LIB/job-cleanup.sh, $PC_LIB/self-test.sh
$JOB_USER ALL=($CACHE_USER) NOPASSWD: $PC_LIB/cache-fetch.sh
EOF
visudo -cqf "$tmp" || die "generated sudoers file is invalid"
install -m 0440 -o root -g root "$tmp" /etc/sudoers.d/pipeline-tools
rm -f -- "$tmp"

# The weekly TemplateFlow refresh fetches what TEMPLATEFLOW_PREFETCH names.
if [[ $TEMPLATEFLOW_PREFETCH == all ]]; then
    templateflow_cmd="$PC_LIB/cache-fetch.sh templateflow-all"
elif [[ -n ${TEMPLATEFLOW_PREFETCH// /} ]]; then
    [[ $TEMPLATEFLOW_PREFETCH =~ ^[A-Za-z0-9_\ -]+$ ]] || die "invalid TEMPLATEFLOW_PREFETCH: $TEMPLATEFLOW_PREFETCH"
    read -r -a templates <<<"$TEMPLATEFLOW_PREFETCH"
    templateflow_cmd="for t in ${templates[*]}; do $PC_LIB/cache-fetch.sh templateflow \$t; done"
else
    templateflow_cmd=""
fi
cat >/etc/cron.d/pipeline-tools <<EOF
# Managed by pipeline-tools infra/provision/setup-host.sh.
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
30 3 * * * root $PC_LIB/prune-caches.sh 2>&1 | systemd-cat -t pipeline-tools-prune
${templateflow_cmd:+0 4 * * 0 $CACHE_USER ($templateflow_cmd) 2>&1 | systemd-cat -t pipeline-tools-templateflow}
EOF
chmod 0644 /etc/cron.d/pipeline-tools

# --- Tools for cache-fetch.sh -----------------------------------------------------
log "installing cache tools: $TOOLS_REQUIREMENTS"
export UV_CACHE_DIR
UV_CACHE_DIR=$(mktemp -d)
[[ -x $TOOLS_VENV/bin/python ]] || uv venv --quiet --python python3 "$TOOLS_VENV"
# shellcheck disable=SC2086  # a space-separated list of requirements
uv pip install --quiet --python "$TOOLS_VENV/bin/python" $TOOLS_REQUIREMENTS
rm -rf -- "$UV_CACHE_DIR"
unset UV_CACHE_DIR

# --- Self-test image: static busybox, no network needed ---------------------------
if [[ ! -f $PC_LIB/selftest.sif ]]; then
    tmp=$(mktemp -d)
    cat >"$tmp/selftest.def" <<EOF
Bootstrap: scratch
%files
    $(readlink -f "$(command -v busybox)") /bin/busybox
EOF
    APPTAINER_CACHEDIR=$tmp APPTAINER_TMPDIR=$tmp apptainer build --force "$tmp/selftest.sif" "$tmp/selftest.def" >&2
    install -m 0644 "$tmp/selftest.sif" "$PC_LIB/selftest.sif"
    rm -rf -- "$tmp"
fi

# --- TemplateFlow prefetch --------------------------------------------------------
if [[ $TEMPLATEFLOW_PREFETCH == all ]]; then
    log "fetching all TemplateFlow templates (about 15 GB)"
    sudo -n -u "$CACHE_USER" "$PC_LIB/cache-fetch.sh" templateflow-all >/dev/null ||
        log "warning: couldn't fetch all TemplateFlow templates"
else
    for template in $TEMPLATEFLOW_PREFETCH; do
        log "fetching TemplateFlow template $template"
        sudo -n -u "$CACHE_USER" "$PC_LIB/cache-fetch.sh" templateflow "$template" >/dev/null ||
            log "warning: couldn't fetch TemplateFlow template $template"
    done
fi

# --- Existing runners: refresh their service settings -----------------------------
for runner_dir in "$RUNNERS_ROOT"/*/; do
    [[ -f $runner_dir/.service ]] || continue
    log "refreshing the service of ${runner_dir%/}"
    "$infra/provision/install-runner.sh" --refresh "${runner_dir%/}"
done

log "running the self-test"
if sudo -n -u "$JOB_USER" "$PC_LIB/self-test.sh"; then
    log "host ready"
else
    log "self-test failed; a missing FreeSurfer license is expected until it's installed with --freesurfer-license"
fi
