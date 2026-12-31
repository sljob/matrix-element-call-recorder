#!/usr/bin/env bash
# Shared answers-file loader for the companion scripts.
#
# Usage:
#   source "$(dirname "${BASH_SOURCE[0]}")/lib/answers.sh"
#   load_answers "/root/answers-companions.conf"
#
# The file format mirrors the main installer (installer/answers.py):
#   * KEY=VALUE lines, optional single or double quotes around the value;
#   * an inline '#' comment after a value is stripped (a '#' glued to the
#     value without whitespace is part of it);
#   * ${VAR}/$VAR expand from keys defined EARLIER in the same file;
#   * blank lines and full-line comments are skipped;
#   * anything else is a hard error with the line number: guessing the
#     contents of an answers file is not allowed.
#
# Values land as exported shell variables so the scripts can validate them
# with [[ -n "$KEY" ]] guards. Secrets are never echoed here.

load_answers() {
    local file="${1:-}"
    if [[ -z "$file" || ! -r "$file" ]]; then
        echo "answers file not found or unreadable: ${file:-<none>}" >&2
        echo "usage: <script> /root/answers-companions.conf" >&2
        exit 1
    fi
    local lineno=0 raw key val
    while IFS= read -r raw || [[ -n "$raw" ]]; do
        lineno=$((lineno + 1))
        raw="${raw%$'\r'}"
        # trim leading/trailing whitespace
        raw="${raw#"${raw%%[![:space:]]*}"}"
        raw="${raw%"${raw##*[![:space:]]}"}"
        [[ -z "$raw" || "$raw" == \#* ]] && continue
        if [[ ! "$raw" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            echo "answers file $file: line $lineno is not KEY=VALUE or a comment: $raw" >&2
            exit 1
        fi
        key="${BASH_REMATCH[1]}"
        val="${BASH_REMATCH[2]}"
        val="$(_strip_value "$val" "$key" "$file" "$lineno")"
        val="$(_expand "$val")"
        # export so ${!name} indirection and subprocesses both see it
        export "$key=$val"
    done < "$file"
}

# Strip optional quotes and an inline comment from a raw value.
_strip_value() {
    local raw="$1" key="$2" file="$3" lineno="$4"
    if [[ "$raw" == \"* ]]; then
        # double quoted: allow backslash escapes, stop at the closing quote
        local out="" i=1 ch
        while (( i < ${#raw} )); do
            ch="${raw:i:1}"
            if [[ "$ch" == \\ ]]; then
                out+="${raw:i+1:1}"
                (( i += 2 ))
                continue
            fi
            if [[ "$ch" == '"' ]]; then
                break
            fi
            out+="$ch"
            (( i += 1 ))
        done
        printf '%s' "$out"
        return
    fi
    if [[ "$raw" == \'* ]]; then
        # single quoted: everything up the next single quote is literal
        local rest="${raw:1}"
        printf '%s' "${rest%%\'*}"
        return
    fi
    # unquoted: '#' at the start of a word starts a comment
    local cut=""
    if [[ "$raw" =~ ^([[:space:]]*)# ]]; then
        printf ''
        return
    fi
    if [[ "$raw" == *([[:space:]])\#* ]]; then
        cut="${raw%%\#*}"
        cut="${cut%"${cut##*[![:space:]]}"}"
        printf '%s' "$cut"
        return
    fi
    printf '%s' "$raw"
}

# Expand ${VAR}/$VAR from already-loaded keys; unknown refs stay literal.
_expand() {
    local value="$1" out="" name i=0 ch
    while (( i < ${#value} )); do
        ch="${value:i:1}"
        if [[ "$ch" == '$' ]]; then
            local rest="${value:i}"
            if [[ "$rest" =~ ^\$\{([A-Za-z_][A-Za-z0-9_]*)\} ]]; then
                name="${BASH_REMATCH[1]}"
                if [[ -n "${!name+x}" ]]; then
                    out+="${!name}"
                else
                    out+="${rest%%\}*}}"
                fi
                (( i += ${#BASH_REMATCH[0]} ))
                continue
            fi
            if [[ "$rest" =~ ^\$([A-Za-z_][A-Za-z0-9_]*) ]]; then
                name="${BASH_REMATCH[1]}"
                if [[ -n "${!name+x}" ]]; then
                    out+="${!name}"
                else
                    # Unknown $VAR stays literal, exactly like ${VAR} above and
                    # like the main installer (installer/answers.py). The old
                    # code appended only the name and dropped the '$', which
                    # silently corrupted passwords like 'pa$$word'.
                    out+="${BASH_REMATCH[0]}"
                fi
                (( i += ${#BASH_REMATCH[0]} ))
                continue
            fi
        fi
        out+="$ch"
        (( i += 1 ))
    done
    printf '%s' "$out"
}

# Fail when a required key is empty; call as: require_keys KEY1 KEY2 ...
require_keys() {
    local missing=() key
    for key in "$@"; do
        if [[ -z "${!key:-}" ]]; then
            missing+=("$key")
        fi
    done
    if ((${#missing[@]} > 0)); then
        echo "required keys are empty or unset in the answers file: ${missing[*]}" >&2
        exit 1
    fi
}
