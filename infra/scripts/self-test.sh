#!/usr/bin/env bash
# Check that the host can run end-to-end jobs. Runs as the job user (e2e-job)
# through sudo, from the heartbeat workflow and at the end of setup-host.sh.
# Exits 1 if any check fails.
set -uo pipefail
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"
require_user "$JOB_USER"
export HOME=/nonexistent
# Apptainer fails if it can't open the current directory, e.g. the caller's home.
cd / || exit 1

failures=0
ok() { log "ok: $*"; }
fail() { log "FAIL: $*"; failures=$((failures + 1)); }

for sub in licenses templateflow data containers; do
    dir=$MOUNT_ROOT/$sub
    if [[ ! -d $dir ]]; then
        fail "$dir is missing"
    elif ! [[ $(findmnt -n -o OPTIONS --target "$dir" 2>/dev/null) =~ (^|,)ro(,|$) ]] || [[ -w $dir ]]; then
        fail "$dir isn't a read-only mount"
    else
        ok "$dir is mounted read-only"
    fi
done

if [[ -r $LICENSE_FILE && -s $LICENSE_FILE ]]; then
    ok "FreeSurfer license is readable"
else
    fail "FreeSurfer license missing or unreadable at $LICENSE_FILE"
fi

if [[ -r $LOCK_FILE ]]; then
    fail "the job user can open $LOCK_FILE (it must not)"
else
    ok "the job user can't take the end-to-end lock"
fi

exposed=0
for dir in "$RUNNERS_ROOT"/*/; do
    [[ -r $dir || -x $dir ]] && exposed=1
done
if ((exposed)); then
    fail "the job user can open runner directories under $RUNNERS_ROOT"
else
    ok "runner directories aren't readable by the job user"
fi

if command -v uv >/dev/null; then ok "$(uv --version)"; else fail "uv not found"; fi

if version=$(apptainer --version 2>/dev/null); then
    ok "$version"
    image=$PC_LIB/selftest.sif
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    run=(apptainer exec --containall --cleanenv --no-home --net --network none
        --bind "$MOUNT_ROOT/licenses:$MOUNT_ROOT/licenses:ro" "$image")
    if [[ ! -f $image ]]; then
        fail "$image is missing (built by setup-host.sh)"
    elif ! APPTAINER_CACHEDIR=$tmp APPTAINER_TMPDIR=$tmp "${run[@]}" /bin/busybox true; then
        fail "apptainer can't run a container with --containall --net --network none"
    else
        ok "apptainer runs containers unprivileged without network"
        links=$(APPTAINER_CACHEDIR=$tmp APPTAINER_TMPDIR=$tmp "${run[@]}" /bin/busybox ip -o link 2>/dev/null |
            grep -vc ': lo:')
        if [[ $links == 0 ]]; then
            ok "container has only a loopback interface"
        else
            fail "container has network interfaces other than lo"
        fi
        if APPTAINER_CACHEDIR=$tmp APPTAINER_TMPDIR=$tmp "${run[@]}" /bin/busybox test -r "$LICENSE_FILE"; then
            ok "license is readable inside the container"
        else
            fail "license isn't readable inside the container"
        fi
    fi
else
    fail "apptainer not found"
fi

free_gb=$(($(df --output=avail -B1 "$JOBS_ROOT" | tail -n1) / 1024 / 1024 / 1024))
if ((free_gb >= MIN_FREE_GB)); then
    ok "$free_gb GB free"
else
    fail "only $free_gb GB free (minimum $MIN_FREE_GB GB)"
fi

if ((failures)); then
    log "$failures check(s) failed"
    exit 1
fi
log "all checks passed"
