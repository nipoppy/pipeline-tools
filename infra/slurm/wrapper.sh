#!/usr/bin/env bash
# Forced command of the end-to-end runner VM's robot node SSH key. Runs the
# action in $SSH_ORIGINAL_COMMAND if it is one of these, and refuses anything
# else:
#
#   stage --pipeline-tools SPEC --timeout-minutes N -- PIPELINE
#       stdin: tar with repo/ and optionally config/. Prints the new JOB id.
#   prefetch JOB   install pipeline-tools and fetch the job's inputs into the cache
#   submit JOB     submit the Slurm job; prints its Slurm job id
#   status JOB     prints one line: staged, prefetched, active STATE,
#                  done EXIT_CODE or ended STATE
#   status none    prints "none", to check the connection
#   log JOB OFFSET stdout: the job's output (slurm.log) from byte OFFSET on,
#                  at most LOG_CHUNK_BYTES of it
#   cancel JOB     cancel the Slurm job; deletes the job if it never started
#   results JOB    stdout: tar with the job's outputs, with the cluster's
#                  paths masked in text files. The job directory is kept,
#                  unmasked, and deleted by a stage JOB_MAX_AGE_DAYS later.
#
# Exit code: 0, or 2 if the action was refused or failed. Progress goes to
# stderr, masked.
set -euo pipefail
umask 077
# shellcheck source=common.sh
source "${BASH_SOURCE[0]%/*}/common.sh"
# Progress, e.g. prefetch's, reaches the workflow log: mask it like the job's
# output. stdout carries tars and ids, so it is left as it is.
exec 2> >(mask_stream "$MASK_SED" >&2)

read -r -a words <<<"${SSH_ORIGINAL_COMMAND:-}"
action=${words[0]:-}

# Log the action with exit code RC (default: the last command's).
# shellcheck disable=SC2329  # called by the EXIT trap
audit() {
    local rc=${1:-$?} client=${SSH_CONNECTION:-local}
    mkdir -p -- "${AUDIT_LOG%/*}"
    printf '%s %s %s exit=%s\n' "$(date -Iseconds)" "${client%% *}" \
        "${words[*]:0:2}" "$rc" >>"$AUDIT_LOG" 2>/dev/null || true
}
trap audit EXIT

# Set job_id and job from words[1], or die if it isn't a job made by stage.
job_arg() {
    [[ ${#words[@]} -eq 2 ]] || die "usage: $action JOB"
    job_id=${words[1]}
    [[ $job_id =~ $JOB_ID_PATTERN ]] || die "invalid job id"
    job=$JOBS_ROOT/$job_id
    [[ -f $job/.staged ]] || die "no such job: $job_id"
}

slurm_id() { cat -- "$job/slurm-job-id" 2>/dev/null || true; }

do_stage() {
    local spec="" minutes="" i=1
    local -a pipelines=()  # exactly one
    while ((i < ${#words[@]})); do
        case ${words[i]} in
            --pipeline-tools) spec=${words[i + 1]:-}; i=$((i + 2)) ;;
            --timeout-minutes) minutes=${words[i + 1]:-}; i=$((i + 2)) ;;
            --) pipelines=("${words[@]:i+1}"); break ;;
            *) die "unknown argument: ${words[i]}" ;;
        esac
    done
    valid_pipeline_tools_spec "$spec" || die "invalid --pipeline-tools: $spec"
    valid_minutes "$minutes" || die "invalid --timeout-minutes: $minutes"
    [[ ${#pipelines[@]} -eq 1 ]] || die "give exactly one pipeline"
    valid_pipeline "${pipelines[0]}" || die "invalid pipeline: ${pipelines[0]}"

    mkdir -p -- "$JOBS_ROOT"
    find "$JOBS_ROOT" -mindepth 1 -maxdepth 1 -name 'job-*' -mtime +"$JOB_MAX_AGE_DAYS" \
        -exec rm -rf -- {} + 2>/dev/null || true
    job=$(mktemp -d "$JOBS_ROOT/job-$(date +%Y%m%d_%H%M)-$(job_label "${pipelines[0]}")-XXXXXXXXXX")
    trap 'rc=$?; rm -rf -- "$job"; audit "$rc"' EXIT
    local limit=$((MAX_INPUT_MB * 1024 * 1024))
    head -c "$((limit + 1))" >"$job/input.tar"
    (($(stat -c %s "$job/input.tar") <= limit)) || die "input is larger than $MAX_INPUT_MB MB"
    mkdir "$job/input"
    tar -C "$job/input" -xf "$job/input.tar" --no-same-owner --no-same-permissions
    rm -- "$job/input.tar"
    [[ -d $job/input/repo ]] || die "input has no repo/"
    printf '%s\n' "$spec" >"$job/spec"
    printf '%s\n' "$minutes" >"$job/minutes"
    printf '%s\n' "${pipelines[0]}" >"$job/pipeline"
    : >"$job/.staged"
    trap audit EXIT
    printf '%s\n' "${job##*/}"
}

# Take the job's lock on fd 9 with flock options, e.g. -n to fail at once if
# it is held. Prefetch holds it, and so does what it starts, so that cancel
# doesn't delete the job under them.
lock_job() {
    exec 9>>"$job/.lock"
    flock "$@" 9
}

do_prefetch() {
    job_arg
    lock_job -n || die "job $job_id is already being prefetched"
    [[ ! -e $job/prefetched && -z $(slurm_id) ]] || die "job $job_id was already prefetched"
    # Killing the ssh client doesn't always stop this, so a cancel that came
    # meanwhile only marks the job, and the job is deleted here.
    local rc=0
    "$PC_LIB/prefetch.sh" "$job" || rc=$?
    if [[ -e $job/cancelled ]]; then
        rm -rf -- "$job"
        die "job $job_id was cancelled"
    fi
    ((rc == 0)) || exit "$rc"
    : >"$job/prefetched"
}

# Print the smaller of two numbers.
min() { if (($1 < $2)); then echo "$1"; else echo "$2"; fi; }

do_submit() {
    job_arg
    [[ -e $job/prefetched ]] || die "job $job_id isn't prefetched"
    [[ -z $(slurm_id) ]] || die "job $job_id was already submitted"
    local mem cpus time minutes
    read -r mem cpus time <"$job/resources"
    minutes=$(<"$job/minutes")
    [[ $mem =~ ^[0-9]+$ && $cpus =~ ^[0-9]+$ && $time =~ ^[0-9]+$ ]] || die "invalid resources"
    valid_minutes "$minutes" || die "invalid timeout"
    # Floors for a job whose pipeline is skipped.
    mem=$(min "$((10#$mem > 1024 ? 10#$mem : 1024))" "$MAX_MEM_MB")
    cpus=$(min "$((10#$cpus > 1 ? 10#$cpus : 1))" "$MAX_CPUS")
    time=$(min "$((10#$time > 15 ? 10#$time : 15))" "$MAX_TIME_MINUTES")
    time=$(min "$time" "$((10#$minutes))")
    mkdir -p -- "$job/out"
    local id
    id=$(sbatch --parsable --account="$SLURM_ACCOUNT" --job-name="$JOB_NAME_PREFIX$job_id" \
        --mem="${mem}M" --cpus-per-task="$cpus" --time="$time" \
        --output="$job/out/slurm.log" --chdir="$job" \
        "$PC_LIB/job.sh" "$PC_LIB" "$job_id" "$time")
    id=${id%%;*}
    [[ $id =~ ^[0-9]+$ ]] || die "unexpected sbatch output: $id"
    printf '%s\n' "$id" >"$job/slurm-job-id"
    log "submitted Slurm job $id: ${mem} MB, $cpus CPUs, $time minutes"
    printf '%s\n' "$id"
}

do_status() {
    if [[ ${words[*]:1} == none ]]; then
        echo none
        return
    fi
    job_arg
    local id state
    id=$(slurm_id)
    if [[ -z $id ]]; then
        if [[ -e $job/prefetched ]]; then echo prefetched; else echo staged; fi
        return
    fi
    if [[ -f $job/exit-code ]]; then
        echo "done $(<"$job/exit-code")"
        return
    fi
    state=$(squeue -h -j "$id" -o %T 2>/dev/null | head -n1)
    if [[ -n $state ]]; then
        echo "active $state"
        return
    fi
    # The job may have finished between the two checks.
    if [[ -f $job/exit-code ]]; then
        echo "done $(<"$job/exit-code")"
        return
    fi
    state=$(sacct -n -X -P -j "$id" -o State 2>/dev/null | head -n1)
    state=${state%% *}
    case $state in
        PENDING | RUNNING | REQUEUED | RESIZING | SUSPENDED | COMPLETING) echo "active $state" ;;
        *) echo "ended ${state:-UNKNOWN}" ;;
    esac
}

do_log() {
    [[ ${#words[@]} -eq 3 && ${words[2]} =~ ^[0-9]{1,15}$ ]] || die "usage: log JOB OFFSET"
    local offset=${words[2]}
    words=("${words[@]:0:2}")
    job_arg
    [[ -f $job/out/slurm.log ]] || return 0
    # tail fails with SIGPIPE when head has sent a full chunk.
    tail -c +"$((10#$offset + 1))" -- "$job/out/slurm.log" | head -c "$LOG_CHUNK_BYTES" || true
}

do_cancel() {
    job_arg
    local id
    id=$(slurm_id)
    if [[ -n $id ]]; then
        scancel "$id"
        log "cancelled Slurm job $id"
    elif lock_job -n; then
        rm -rf -- "$job"
    else
        : >"$job/cancelled"
        log "job $job_id is being prefetched; it is deleted when that ends"
    fi
}

do_results() {
    job_arg
    mkdir -p -- "$job/out"
    chmod -R u+rwX -- "$job/out"
    # A masked copy is sent; the job's own files keep the real paths.
    local masked
    masked=$(mktemp -d -- "$job/out-masked.XXXXXX")
    # shellcheck disable=SC2064  # expand now: masked is local
    trap "rc=\$?; rm -rf -- '$masked'; audit \$rc" EXIT
    cp -a -- "$job/out/." "$masked/"
    mask_files "$MASK_SED" "$masked"
    # tar exits 1 if a file changed while it was read, e.g. by a job still
    # being cancelled; the archive is still valid.
    local rc=0
    tar -C "$masked" -cf - --warning=no-file-changed . || rc=$?
    # Its age counts from now.
    touch -- "$job"
    ((rc <= 1)) || die "couldn't send the results (tar exit code $rc)"
}

case $action in
    stage) do_stage ;;
    prefetch) do_prefetch ;;
    submit) do_submit ;;
    status) do_status ;;
    log) do_log ;;
    cancel) do_cancel ;;
    results) do_results ;;
    *) die "refused: only stage, prefetch, submit, status, log, cancel and results are allowed" ;;
esac
