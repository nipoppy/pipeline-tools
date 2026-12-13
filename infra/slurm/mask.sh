# shellcheck shell=bash
# Masking of the cluster's paths and account names in what the end-to-end jobs
# send back: the streamed job output and the results. Sourced, not run, by
# common.sh; it uses nothing else, so tests can source it alone.

# mask_sed_script [--word VALUE PLACEHOLDER | VALUE PLACEHOLDER]...: print a sed
# script that replaces each VALUE with its PLACEHOLDER. VALUEs are replaced
# anywhere, longest first, so a path is masked before one it starts with.
# --word VALUEs are replaced after them, and only as whole words. Empty VALUEs
# are skipped.
mask_sed_script() {
    local value placeholder escaped i
    local -a paths=() words=()
    while (($#)); do
        if [[ $1 == --word ]]; then
            words+=("$2" "$3")
            shift 3
        else
            paths+=("$1" "$2")
            shift 2
        fi
    done
    while IFS=$'\t' read -r _ value placeholder; do
        escaped=$(_mask_escape "$value")
        printf 's|%s|%s|g\n' "$escaped" "$placeholder"
    done < <(
        for ((i = 0; i < ${#paths[@]}; i += 2)); do
            [[ -n ${paths[i]} ]] && printf '%d\t%s\t%s\n' "${#paths[i]}" "${paths[i]}" "${paths[i + 1]}"
        done | sort -t $'\t' -k1,1nr
    )
    for ((i = 0; i < ${#words[@]}; i += 2)); do
        [[ -n ${words[i]} ]] || continue
        escaped=$(_mask_escape "${words[i]}")
        printf 's|\\<%s\\>|%s|g\n' "$escaped" "${words[i + 1]}"
    done
}

# Escape VALUE for the pattern of a s|...|...| sed command.
_mask_escape() {
    printf '%s' "$1" | sed 's/[][\.*^$|/]/\\&/g'
}

# mask_stream SCRIPT: copy stdin to stdout, line by line, masked by SCRIPT.
mask_stream() {
    sed -u -e "$1"
}

# mask_files SCRIPT DIR: mask the files under DIR in place. The results hold
# only logs, JSON and text, which a stray null byte must not let through, so
# files aren't skipped as binary.
mask_files() {
    local script=$1 dir=$2
    find "$dir" -type f -print0 | xargs -0 -r sed -i -e "$script" --
}
