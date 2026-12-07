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
dest="" license="" templateflow=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --dest) dest=$2; shift 2 ;;
        --freesurfer-license) license=$2; shift 2 ;;
        --templateflow) templateflow=true; shift ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ -n $dest ]] || { echo "usage: install.sh --dest DIR [--freesurfer-license FILE] [--templateflow]" >&2; exit 2; }

umask 077
mkdir -p -- "$dest"
dest=$(cd "$dest" && pwd)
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

log "installing $TOOLS_REQUIREMENTS into $TOOLS_VENV"
[[ -x $TOOLS_VENV/bin/python ]] || python3 -m venv "$TOOLS_VENV"
# shellcheck disable=SC2086  # a space-separated list of requirements
"$TOOLS_VENV/bin/python" -m pip install --quiet --upgrade $TOOLS_REQUIREMENTS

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
