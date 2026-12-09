#!/usr/bin/env bash
# Install or update the end-to-end scripts on the Slurm cluster. Run it on a
# login node, as the account the jobs run as, from a pipeline-tools checkout.
# Re-run it to update; cluster.conf and registry-allowlist are kept.
#
# Usage: install.sh --dest DIR [--freesurfer-license FILE] [--templateflow]
#   --dest DIR                  install directory, e.g. ~/pipeline-tools-e2e
#   --freesurfer-license FILE   copy FILE into the cache as the license
#   --templateflow              fetch every TemplateFlow template now (about
#                               15 GB) instead of at the first prefetch
set -euo pipefail
src=$(cd "${BASH_SOURCE[0]%/*}/.." && pwd)
# shellcheck source=../scripts/lib.sh
source "$src/scripts/lib.sh"
dest="" license="" templateflow=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --dest) need_value "$@"; dest=$2; shift 2 ;;
        --freesurfer-license) need_value "$@"; license=$2; shift 2 ;;
        --templateflow) templateflow=true; shift ;;
        *) die "unknown argument: $1" ;;
    esac
done
[[ -n $dest ]] || die "usage: install.sh --dest DIR [--freesurfer-license FILE] [--templateflow]"

umask 077
mkdir -p -- "$dest"
# The resolved path, as the key's command= and the venvs' links use it.
dest=$(cd "$dest" && pwd -P)
chmod -R u+w -- "$dest"
install -m 0500 "$src/slurm/wrapper.sh" "$src/slurm/prefetch.sh" "$src/slurm/job.sh" \
    "$src/slurm/prune-cache.sh" \
    "$src/scripts/cache-fetch.sh" "$dest/"
install -m 0400 "$src/slurm/common.sh" "$src/scripts/lib.sh" "$dest/"
[[ -e $dest/cluster.conf ]] || install -m 0600 "$src/slurm/cluster.conf.example" "$dest/cluster.conf"
[[ -e $dest/registry-allowlist ]] ||
    install -m 0600 "$src/config/registry-allowlist.example" "$dest/registry-allowlist"

# shellcheck source=common.sh
source "$dest/common.sh"

# uv, from its GitHub release, checked against the release's checksum.
asset="uv-x86_64-unknown-linux-gnu"
if [[ -n $UV_VERSION ]]; then
    uv_url=https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$asset.tar.gz
else
    uv_url=https://github.com/astral-sh/uv/releases/latest/download/$asset.tar.gz
fi
uv=$UV_BIN_DIR/uv
if [[ ! -x $uv ]] || { [[ -n $UV_VERSION ]] && [[ $("$uv" --version) != "uv $UV_VERSION"* ]]; }; then
    log "installing uv from $uv_url"
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/$asset.tar.gz" "$uv_url"
    curl -fsSL -o "$tmp/$asset.tar.gz.sha256" "$uv_url.sha256"
    (cd "$tmp" && sha256sum -c "$asset.tar.gz.sha256")
    tar -C "$tmp" -xzf "$tmp/$asset.tar.gz"
    mkdir -p -- "$UV_BIN_DIR"
    install -m 0700 "$tmp/$asset/uv" "$UV_BIN_DIR/"
    rm -rf -- "$tmp"
fi

export UV_CACHE_DIR
UV_CACHE_DIR=$(mktemp -d)
log "installing Python $PYTHON_VERSION into $PYTHON_DIR"
env "${UV_PYTHON_ENV[@]}" UV_PYTHON_DOWNLOADS=automatic "$uv" python install --quiet "$PYTHON_VERSION"
# A venv made with another Python (e.g. a module's) is made again.
if [[ -e $TOOLS_VENV && $(readlink -f "$TOOLS_VENV/bin/python") != "$(readlink -f "$PYTHON_DIR")"/* ]]; then
    log "replacing $TOOLS_VENV, which doesn't use the managed Python"
    rm -rf -- "$TOOLS_VENV"
fi
[[ -x $TOOLS_VENV/bin/python ]] || env "${UV_PYTHON_ENV[@]}" "$uv" venv --quiet "$TOOLS_VENV"
log "installing $TOOLS_REQUIREMENTS into $TOOLS_VENV"
# shellcheck disable=SC2086  # a space-separated list of requirements
env "${UV_PYTHON_ENV[@]}" "$uv" pip install --quiet --upgrade --python "$TOOLS_VENV/bin/python" $TOOLS_REQUIREMENTS
rm -rf -- "$UV_CACHE_DIR"

mkdir -p -- "$CACHE_ROOT"/{containers,data,templateflow,licenses,.home} "$JOBS_ROOT"
touch -- "$CACHE_LOCK_FILE"
if [[ -n $license ]]; then
    install -m 0400 "$license" "$LICENSE_FILE"
    log "installed the FreeSurfer license"
fi
if $templateflow; then
    "$dest/cache-fetch.sh" templateflow-all >/dev/null
    : >"$CACHE_ROOT/.templateflow-fetched"
fi

# The scripts and settings run with the account's full rights. Keeping them
# read-only guards against mistakes only, since the account can change that.
chmod a-w -- "$dest"/*.sh "$dest/cluster.conf" "$dest/registry-allowlist"
[[ -s $LICENSE_FILE ]] || log "warning: no FreeSurfer license at $LICENSE_FILE"
log "installed in $dest. The robot node key's forced command is: $dest/wrapper.sh"
