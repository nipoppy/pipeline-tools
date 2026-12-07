# shellcheck shell=bash
# Logging and input validation, shared by the end-to-end scripts on the VM and
# on the Slurm cluster. Sourced, not run.

log() { printf '[%s] %s\n' "${0##*/}" "$*" >&2; }

die() {
    log "error: $1"
    exit "${2:-2}"
}

require_user() {
    [[ $(id -un) == "$1" ]] || die "must run as $1, not $(id -un)"
}

# Install nipoppy-pipeline-tools SPEC into a new venv VENV, running git and uv
# as "env -i ENV...". SPEC is a PyPI release, or a commit of
# PIPELINE_TOOLS_GIT_URL that is cloned into SRC.
install_pipeline_tools() {
    local spec=$1 venv=$2 src=$3 install_spec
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
    else
        install_spec="$PIPELINE_TOOLS_PACKAGE==$spec"
    fi
    env -i "${env_args[@]}" uv venv --quiet "$venv" >&2
    env -i "${env_args[@]}" uv pip install --quiet --python "$venv/bin/python" "$install_spec" >&2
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
