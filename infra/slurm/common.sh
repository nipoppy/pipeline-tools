# shellcheck shell=bash disable=SC2034  # settings are used by the sourcing scripts
# Settings and helpers of the end-to-end scripts on the Slurm cluster. Sourced,
# not run. Installed next to lib.sh, cache-fetch.sh and cluster.conf.
#
# The scripts run as the cluster account: from the robot node SSH key's forced
# command (wrapper.sh), or as a Slurm job (job.sh). Settings come only from the
# defaults below and cluster.conf.

# Unset under env -i and in some Slurm environments.
USER=${USER:-$(id -un)}

# --- Defaults (override in cluster.conf) ----------------------------------------
PC_LIB=${BASH_SOURCE[0]%/*}
# Site-specific, so no default: set them in cluster.conf.
CACHE_ROOT=""
JOBS_ROOT=""
SLURM_ACCOUNT=""
JOB_NAME_PREFIX=nipoppy-e2e-
# Modules loaded before running anything. They must give apptainer. Empty: use
# what is on PATH. Without versions they are the defaults, which the login
# environment already has, so nothing is reloaded.
MODULES="StdEnv apptainer"
# Python of the venvs: a uv-managed build, not a module. Alliance's Python
# modules refuse PyPI's manylinux wheels, so pip and uv would compile packages.
PYTHON_VERSION=3.14
# Upper limits on what a job may ask for.
MAX_MEM_MB=65536
MAX_CPUS=16
MAX_TIME_MINUTES=4320
# Cache size limits, in GB (see prune-cache.sh). TemplateFlow and licenses
# are never pruned.
CONTAINERS_MAX_GB=500
DATA_MAX_GB=40
# Largest input tar that stage accepts, in MB.
MAX_INPUT_MB=200
# Job directories, with the full study, are kept for inspection after their
# results are sent. The next stage deletes those older than this.
JOB_MAX_AGE_DAYS=30

# Other paths to mask in what the jobs send back, as VALUE=PLACEHOLDER pairs
# separated by spaces, e.g. "/project/123456=<project_dir>". The job and cache
# directories, $SCRATCH, $HOME, the account and the user are always masked.
MASK_EXTRA=""

# lib.sh adds the defaults shared with the runner VM.
# shellcheck source=../scripts/lib.sh
source "$PC_LIB/lib.sh"
# shellcheck source=mask.sh
source "$PC_LIB/mask.sh"

if [[ -r $PC_LIB/cluster.conf ]]; then
    # shellcheck source=cluster.conf.example
    source "$PC_LIB/cluster.conf"
fi

[[ -n $CACHE_ROOT && -n $JOBS_ROOT && -n $SLURM_ACCOUNT ]] ||
    die "set CACHE_ROOT, JOBS_ROOT and SLURM_ACCOUNT in $PC_LIB/cluster.conf"
# Resolved, because paths given to the container must be real: /project/<group>
# is a symlink that doesn't exist inside the container. Both forms are masked.
cache_root_set=$CACHE_ROOT jobs_root_set=$JOBS_ROOT
CACHE_ROOT=$(readlink -m -- "$CACHE_ROOT")
JOBS_ROOT=$(readlink -m -- "$JOBS_ROOT")
# On the cluster, the job sees the caches where they are.
MOUNT_ROOT=$CACHE_ROOT
CACHE_USER=$(id -un)
CACHE_LOCK_FILE=$CACHE_ROOT/.lock
REGISTRY_ALLOWLIST=$PC_LIB/registry-allowlist
LICENSE_FILE=$CACHE_ROOT/licenses/freesurfer.txt
TOOLS_VENV=$PC_LIB/venv
UV_BIN_DIR=$PC_LIB/bin
PYTHON_DIR=$PC_LIB/python
# Wrapper actions and their outcome, one line each.
AUDIT_LOG=${JOBS_ROOT%/*}/wrapper.log
# Most bytes of job output that one log action sends.
LOG_CHUNK_BYTES=1048576

# The sed script that masks the cluster's paths, account and user in the job's
# output and results (see mask.sh).
mask_args=(
    "$JOBS_ROOT" "<jobs_dir>" "$jobs_root_set" "<jobs_dir>"
    "$CACHE_ROOT" "<cache_dir>" "$cache_root_set" "<cache_dir>"
    "${SCRATCH:-}" "<scratch_dir>" "$HOME" "<home_dir>"
)
for pair in $MASK_EXTRA; do
    [[ $pair == ?*=?* ]] || die "MASK_EXTRA: expected VALUE=PLACEHOLDER, not $pair"
    mask_args+=("${pair%%=*}" "${pair#*=}")
done
MASK_SED=$(mask_sed_script "${mask_args[@]}" --word "$SLURM_ACCOUNT" "<account>" --word "$USER" "<user>")
unset pair mask_args cache_root_set jobs_root_set

# Load MODULES. A forced SSH command runs in a non-login shell, which hasn't
# set up the module command.
load_modules() {
    [[ -n $MODULES ]] || return 0
    set +u
    if ! type module &>/dev/null; then
        # shellcheck disable=SC1091
        source /etc/profile || true
    fi
    # shellcheck disable=SC2086  # a space-separated list of modules
    module load $MODULES || die "can't load modules: $MODULES"
    set -u
}
load_modules
# Alliance's Python settings must not reach the uv-managed Python.
unset PYTHONPATH PIP_CONFIG_FILE
TOOLS_PATH=$TOOLS_VENV/bin:$UV_BIN_DIR:$PATH
# uv settings for creating venvs with the managed Python that install.sh installed.
UV_PYTHON_ENV=(
    "UV_PYTHON=$PYTHON_VERSION"
    "UV_PYTHON_INSTALL_DIR=$PYTHON_DIR"
    "UV_PYTHON_PREFERENCE=only-managed"
    "UV_PYTHON_DOWNLOADS=never"
    "UV_LINK_MODE=copy"
)
