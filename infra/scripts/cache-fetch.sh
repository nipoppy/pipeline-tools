#!/usr/bin/env bash
# Add an item to the persistent caches, or mark a cached item as used, and print
# its path as the job sees it (under MOUNT_ROOT). On the VM it runs as e2e-cache
# through sudo, and the job user calls it through $PIPELINE_TOOLS_CACHE_FETCH.
# On a Slurm cluster, the same script runs as the cluster account, next to that
# cluster's common.sh.
#
# With --lookup-only, it prints the path of an item that is already cached and
# fails otherwise: it never downloads and takes no lock.
#
# Images and OpenNeuro file trees are downloaded into a staging directory
# without the cache lock, so jobs can fetch at the same time. The lock is taken
# to move them into place, and for everything written in place.
#
# Usage: cache-fetch.sh [--lookup-only] KIND ARGS...
#   cache-fetch.sh image docker://REGISTRY/REPO@sha256:DIGEST
#       -> /opt/pipeline-tools/containers/DIGEST.sif
#   cache-fetch.sh openneuro DATASET_ID VERSION PARTICIPANT [SESSION]
#       -> /opt/pipeline-tools/data/openneuro/DATASET_ID/VERSION
#       (whole tree; imaging files real only for the fetched participants)
#   cache-fetch.sh templateflow TEMPLATE
#       -> /opt/pipeline-tools/templateflow (TEMPLATEFLOW_HOME)
#   cache-fetch.sh templateflow-all
#       fetches or refreshes every TemplateFlow template
#
# Images must be pinned by digest and their registry must be in
# /etc/pipeline-tools/registry-allowlist. Every call also refreshes the
# item's modification time, which prune-caches.sh uses as "last used".
set -euo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"
require_user "$CACHE_USER"
umask 022
export HOME=$CACHE_ROOT/.home PATH=$TOOLS_PATH LANG=C.UTF-8
# The caller's directory (the job's) isn't readable by this user, and find fails there.
cd / || exit 1

lookup_only=false
if [[ ${1:-} == --lookup-only ]]; then
    lookup_only=true
    shift
fi

# Take the cache lock on fd 8, which keeps prune and other writes out, unless
# it's already held or this is only a lookup.
cache_lock_held=false
take_cache_lock() {
    if $lookup_only || $cache_lock_held; then return 0; fi
    exec 8<"$CACHE_LOCK_FILE" || die "can't open $CACHE_LOCK_FILE"
    flock -w 3600 8 || die "timed out waiting for the cache lock"
    cache_lock_held=true
}

# Fail if only looking up, since ITEM isn't cached.
need_download() {
    ! $lookup_only || die "$1 isn't in the cache; it should have been fetched before the job" 1
}

staging() { mktemp -d "$1/.partial-XXXXXXXX"; }

# Normalize an image name as in docs/contracts.md (Images), e.g.
# docker://nipreps/fmriprep -> docker.io/nipreps/fmriprep.
normalize_image_name() {
    local name=${1,,}
    name=${name#docker://}
    local first=${name%%/*}
    if [[ $name != */* || ($first != *.* && $first != *:* && $first != localhost) ]]; then
        name=docker.io/$name
    fi
    case ${name%%/*} in index.docker.io | registry-1.docker.io) name=docker.io/${name#*/} ;; esac
    if [[ $name == docker.io/* && ${name#docker.io/} != */* ]]; then
        name=docker.io/library/${name#docker.io/}
    fi
    printf '%s\n' "$name"
}

registry_allowed() {
    local name=$1 prefix
    [[ -r $REGISTRY_ALLOWLIST ]] || return 1
    while read -r prefix; do
        [[ -z $prefix || $prefix == \#* ]] && continue
        [[ $prefix == */ ]] || continue  # entries must end with "/"
        [[ $name == "$prefix"* ]] && return 0
    done <"$REGISTRY_ALLOWLIST"
    return 1
}

fetch_image() {
    local ref=$1
    [[ $ref =~ ^(docker://)?([A-Za-z0-9._/:-]+)@sha256:([0-9a-f]{64})$ ]] ||
        die "image must be pinned by digest (NAME@sha256:<64 hex>): $ref"
    local name digest
    name=$(normalize_image_name "${BASH_REMATCH[2]}")
    digest=${BASH_REMATCH[3]}
    registry_allowed "$name" || die "registry not allowed on this host: $name"

    local dir=$CACHE_ROOT/containers dest
    dest=$dir/$digest.sif
    if [[ ! -f $dest ]]; then
        need_download "image $name@sha256:$digest"
        log "pulling $name@sha256:$digest"
        local tmp
        tmp=$(staging "$dir")
        mkdir -p "$tmp/cache" "$tmp/tmp"
        APPTAINER_CACHEDIR=$tmp/cache APPTAINER_TMPDIR=$tmp/tmp \
            apptainer pull --disable-cache "$tmp/image.sif" "docker://$name@sha256:$digest" >&2
        chmod 0644 "$tmp/image.sif"
        take_cache_lock
        # Another job may have fetched the same image meanwhile.
        [[ -f $dest ]] || mv -T "$tmp/image.sif" "$dest"
        rm -rf -- "$tmp"
    fi
    take_cache_lock
    touch -- "$dest"
    printf '%s\n' "$MOUNT_ROOT/containers/$digest.sif"
}

fetch_openneuro() {
    # The whole dataset tree is kept, but only the tested participant (and
    # session) has real imaging files; other participants' imaging files are
    # empty placeholders. Text files (JSON, TSV, ...) are real everywhere.
    # Verify on the VM: OpenNeuro's GitHub mirror keeps text files in git and
    # imaging files as git-annex symlinks, and openneuro-py replaces an empty
    # placeholder when downloading with --include.
    local dataset=$1 version=$2 participant=$3 session=${4:-}
    [[ $dataset =~ ^ds[0-9]{6}$ ]] || die "invalid OpenNeuro dataset id: $dataset"
    [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "invalid OpenNeuro version: $version"
    [[ $participant =~ ^[A-Za-z0-9]+$ ]] || die "invalid participant id: $participant"
    [[ -z $session || $session =~ ^[A-Za-z0-9]+$ ]] || die "invalid session id: $session"
    local parent=$CACHE_ROOT/data/openneuro/$dataset dest tmp
    dest=$parent/$version
    if [[ ! -d $dest ]]; then
        need_download "OpenNeuro $dataset $version"
        log "cloning the file tree of OpenNeuro $dataset $version"
        mkdir -p "$parent"
        tmp=$(staging "$parent")
        git clone --quiet --depth 1 --branch "$version" \
            "https://github.com/OpenNeuroDatasets/$dataset.git" "$tmp/data" >&2
        rm -rf -- "$tmp/data/.git" "$tmp/data/.datalad"
        # git-annex symlinks point at content that isn't there: make them empty files.
        find "$tmp/data" -type l -print0 | while IFS= read -r -d '' link; do
            rm -- "$link" && : >"$link"
        done
        chmod -R a+rX "$tmp/data"
        take_cache_lock
        # Another job may have cloned the same version meanwhile.
        [[ -d $dest ]] || mv -T "$tmp/data" "$dest"
        rm -rf -- "$tmp"
    fi
    # The participant's files are written in place.
    take_cache_lock
    local subject_dir=sub-$participant
    [[ -n $session ]] && subject_dir+=/ses-$session
    local marker=$dest/.pipeline-tools-fetched/${subject_dir//\//_}
    if [[ ! -e $marker ]]; then
        need_download "$subject_dir of OpenNeuro $dataset $version"
        log "downloading $subject_dir of OpenNeuro $dataset $version"
        "$TOOLS_VENV/bin/openneuro-py" download --dataset "$dataset" --tag "$version" \
            --target-dir "$dest" --include "$subject_dir" >&2
        mkdir -p "${marker%/*}"
        : >"$marker"
        chmod -R a+rX "$dest"
    fi
    touch -- "$dest"
    printf '%s\n' "$MOUNT_ROOT/data/openneuro/$dataset/$version"
}

fetch_templateflow() {
    local template=$1
    [[ $template =~ ^[A-Za-z0-9]+$ ]] || die "invalid TemplateFlow template: $template"
    if $lookup_only; then
        [[ -d $CACHE_ROOT/templateflow/tpl-$template ]] || need_download "TemplateFlow $template"
        printf '%s\n' "$MOUNT_ROOT/templateflow"
        return
    fi
    # TemplateFlow manages its own home (skeleton plus downloaded files), so it
    # writes in place; the cache lock keeps prune and other fetches out.
    take_cache_lock
    TEMPLATEFLOW_HOME=$CACHE_ROOT/templateflow "$TOOLS_VENV/bin/python" -c \
        'import sys; from templateflow import api; api.get(sys.argv[1])' "$template" >&2
    chmod -R a+rX "$CACHE_ROOT/templateflow"
    [[ -d $CACHE_ROOT/templateflow/tpl-$template ]] && touch -- "$CACHE_ROOT/templateflow/tpl-$template"
    printf '%s\n' "$MOUNT_ROOT/templateflow"
}

fetch_templateflow_all() {
    ! $lookup_only || die "templateflow-all can't be looked up"
    # api.get with no filters downloads every file of a template; files already
    # present are skipped. Check this against the installed templateflow release.
    take_cache_lock
    TEMPLATEFLOW_HOME=$CACHE_ROOT/templateflow "$TOOLS_VENV/bin/python" -c \
        'from templateflow import api; [api.get(t) for t in api.templates()]' >&2
    chmod -R a+rX "$CACHE_ROOT/templateflow"
    printf '%s\n' "$MOUNT_ROOT/templateflow"
}

case ${1:-} in
    image) [[ $# -eq 2 ]] || die "usage: image REF"; fetch_image "$2" ;;
    openneuro) [[ $# -eq 4 || $# -eq 5 ]] || die "usage: openneuro DATASET_ID VERSION PARTICIPANT [SESSION]"
        fetch_openneuro "$2" "$3" "$4" "${5:-}" ;;
    templateflow) [[ $# -eq 2 ]] || die "usage: templateflow TEMPLATE"; fetch_templateflow "$2" ;;
    templateflow-all) [[ $# -eq 1 ]] || die "usage: templateflow-all"; fetch_templateflow_all ;;
    *) die "usage: cache-fetch.sh [--lookup-only] {image REF | openneuro DATASET_ID VERSION PARTICIPANT [SESSION] | templateflow TEMPLATE | templateflow-all}" ;;
esac
