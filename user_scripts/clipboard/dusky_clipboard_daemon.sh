#!/usr/bin/env bash
#d: Unified Dusky Wayland Clipboard Daemon (cliphist text, cliphist image, wl-clip-persist)
set -euo pipefail
shopt -s nullglob
umask 077

export LC_ALL=C

# Environment loader: pure native bash path extraction
load_env() {
    local env_file="${XDG_CONFIG_HOME:-$HOME/.config}/dusky/settings/cliphist_db_env"
    local line val
    # Match the menu: the file is authoritative and is data, never shell code.
    unset -v CLIPHIST_DB_PATH
    if [[ -f $env_file && ! -L $env_file && -r $env_file ]]; then
        while IFS= read -r line || [[ -n $line ]]; do
            [[ $line =~ ^[[:space:]]*(export[[:space:]]+)?CLIPHIST_DB_PATH[[:space:]]*=[[:space:]]*(.*)$ ]] || continue
            val="${BASH_REMATCH[2]}"
            if   [[ $val =~ ^\"([^\"]*)\" ]]; then val="${BASH_REMATCH[1]}"
            elif [[ $val =~ ^\'([^\']*)\' ]]; then val="${BASH_REMATCH[1]}"
            else val="${val%%[[:space:]]#*}"; val="${val%%[[:space:]]*}"
            fi
            [[ $val == /?* ]] && CLIPHIST_DB_PATH="$val"
        done < "$env_file"
    fi
    export CLIPHIST_DB_PATH="${CLIPHIST_DB_PATH:-${XDG_CACHE_HOME:-$HOME/.cache}/cliphist/db}"
    local db_parent="${CLIPHIST_DB_PATH%/*}"
    if [[ -n "$db_parent" && ! -d "$db_parent" ]]; then
        mkdir -p "$db_parent"
    fi
}

# A watcher starts this callback for each selection event. Keep the watchers
# alive across storage switches: reconnecting would import the old selection.
if [[ ${1:-} == --store ]]; then
    case ${CLIPBOARD_STATE:-} in
        data|sensitive) ;;
        *) exit 0 ;;
    esac
    settings="${XDG_CONFIG_HOME:-$HOME/.config}/dusky/settings"
    mkdir -p -- "$settings"
    exec {backend_fd}<>"$settings/.clipboard_backend.lock"
    if ! flock --shared --timeout 20 "$backend_fd"; then
        printf '[ERROR] Timed out waiting for clipboard backend lock\n' >&2
        exit 1
    fi
    load_env
    # Capture app-marked private copies too; cliphist otherwise skips sensitive.
    export CLIPBOARD_STATE=data
    # Retain the shared lock until cliphist has consumed and committed stdin.
    exec cliphist store
elif (( $# )); then
    printf 'Unknown argument: %s\n' "$1" >&2
    exit 2
fi

# Resolve Wayland display & socket dynamically (zero external forks)
if [[ -z "${WAYLAND_DISPLAY:-}" ]]; then
    for sock in "${XDG_RUNTIME_DIR:-/run/user/${UID:-$(id -u)}}"/wayland-*; do
        if [[ -S "$sock" ]]; then
            export WAYLAND_DISPLAY="${sock##*/}"
            break
        fi
    done
fi

if [[ -z "${WAYLAND_DISPLAY:-}" ]]; then
    echo "[ERROR] WAYLAND_DISPLAY is not set and no Wayland socket found in XDG_RUNTIME_DIR." >&2
    exit 1
fi

load_env

SELF=$(realpath -e -- "${BASH_SOURCE[0]}")
readonly SELF

PERSIST_PID=0
TEXT_PID=0
IMAGE_PID=0
RUNNING=1
RELOAD_REQUESTED=0
CLEANED_UP=0

child_is_live() {
    local pid="$1" stat state
    (( pid > 0 )) || return 1
    [[ -r /proc/$pid/stat ]] || return 1
    IFS= read -r stat < "/proc/$pid/stat" 2>/dev/null || return 1
    stat="${stat##*) }"
    state="${stat%% *}"
    [[ -n $state && $state != [ZXx] ]]
}

start_children() {
    /usr/bin/wl-clip-persist \
        --clipboard regular \
        --write-timeout 8000 \
        --selection-size-limit 104857600 \
        --reconnect-tries 0 \
        --reconnect-delay 100 &
    PERSIST_PID=$!

    /usr/bin/wl-paste --type text --watch "$SELF" --store &
    TEXT_PID=$!

    /usr/bin/wl-paste --type image --watch "$SELF" --store &
    IMAGE_PID=$!
}

cleanup_all() {
    (( CLEANED_UP )) && return 0
    CLEANED_UP=1
    RUNNING=0

    local -a pids=() remaining=()
    local pid i

    for pid in "$PERSIST_PID" "$TEXT_PID" "$IMAGE_PID"; do
        (( pid > 0 )) && pids+=("$pid")
    done
    PERSIST_PID=0
    TEXT_PID=0
    IMAGE_PID=0

    (( ${#pids[@]} )) || return 0

    for pid in "${pids[@]}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done

    # Reap zombies immediately via /proc state and bound graceful shutdown to
    # ~1s so SIGKILL escalation always finishes inside systemd's TimeoutStopSec.
    remaining=("${pids[@]}")
    for (( i = 0; i < 50; i++ )); do
        pids=()
        for pid in "${remaining[@]}"; do
            if child_is_live "$pid"; then
                pids+=("$pid")
            else
                wait "$pid" 2>/dev/null || true
            fi
        done
        remaining=("${pids[@]}")
        (( ${#remaining[@]} )) || return 0
        sleep 0.02
    done

    for pid in "${remaining[@]}"; do
        kill -KILL "$pid" 2>/dev/null || true
    done
    for pid in "${remaining[@]}"; do
        wait "$pid" 2>/dev/null || true
    done
}

# Invoked by the signal trap below.
# shellcheck disable=SC2329
on_term() {
    RUNNING=0
    exit 0
}

# Invoked by the signal trap below.
# shellcheck disable=SC2329
on_hup() {
    # Callbacks read configuration for every event. HUP refreshes only the
    # supervisor's environment; it must not reconnect clipboard watchers.
    RELOAD_REQUESTED=1
}

trap on_term SIGTERM SIGINT
trap on_hup SIGHUP
trap cleanup_all EXIT

start_children

# Kernel-sleeping supervisor loop using bash 5+ wait -p -n
while [[ $RUNNING -eq 1 ]]; do
    if (( RELOAD_REQUESTED )); then
        RELOAD_REQUESTED=0
        load_env
        printf '[INFO] Clipboard configuration reloaded; existing watchers retained\n' >&2
        continue
    fi

    FINISHED_PID=0
    child_status=0
    wait -p FINISHED_PID -n "$PERSIST_PID" "$TEXT_PID" "$IMAGE_PID" 2>/dev/null || child_status=$?
    if [[ $RUNNING -eq 0 ]]; then
        break
    fi
    if (( RELOAD_REQUESTED )); then
        continue
    fi
    # If any daemon unexpectedly terminates, trigger full clean restart via systemd
    if ! child_is_live "$PERSIST_PID" || ! child_is_live "$TEXT_PID" || ! child_is_live "$IMAGE_PID"; then
        printf '[ERROR] Clipboard child exited: pid=%s status=%s (persist=%s text=%s image=%s); requesting service restart\n' \
            "${FINISHED_PID:-unknown}" "$child_status" "$PERSIST_PID" "$TEXT_PID" "$IMAGE_PID" >&2
        cleanup_all
        exit 1
    fi
done

exit 0
