#!/usr/bin/env bash
# ==============================================================================
# MASTER GAME RUNNER ENGINE :: ROFI FRONTEND (Wayland / Hyprland)
# ==============================================================================
# Fuzzy, icon-aware Rofi game picker with mount awareness, iGPU launch,
# single-instance locking, state memory, and Rofi custom modi support.
#
# Usage:
#   ./rofi_game_runner.sh                 # dmenu (installed only, or saved filter)
#   ./rofi_game_runner.sh --all           # show all profiles
#   ./rofi_game_runner.sh --installed     # show installed profiles only (resets filter)
#   ./rofi_game_runner.sh --wizard        # interactive action wizard
#   ./rofi_game_runner.sh --help          # help
#
# Rofi custom modi:
#   rofi -show games -modi "games:/path/to/rofi_game_runner.sh --rofi-mode" \
#        -kb-custom-1 "Alt+m" -kb-custom-2 "Alt+u" -kb-custom-3 "Alt+i"
# ==============================================================================

set -Eeuo pipefail
shopt -s inherit_errexit
shopt -s nullglob
shopt -u patsub_replacement

SCRIPT_DIR="$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")"
readonly SCRIPT_DIR
readonly DEFAULT_MASTER="$SCRIPT_DIR/../master_runner.py"
readonly MASTER_RUNNER="${MASTER_RUNNER:-$DEFAULT_MASTER}"
readonly ROFI_CONFIG="${ROFI_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/rofi/config.rasi}"
readonly MEMORY_FILE="${XDG_STATE_HOME:-$HOME/.local/state}/master-runner/rofi_memory"
readonly APP_NAME="master-runner-rofi"
readonly ROFI_THEME_BASE='window { width: 720px; height: 500px; } listview { lines: 10; fixed-height: true; scrollbar: true; } element-text { markup: true; }'

# Keep the launcher UI and profile catalogue off the discrete GPU (pure Wayland).
export __NV_PRIME_RENDER_OFFLOAD=0
export DISABLE_LAYER_NV_OPTIMUS_1=1
export DISABLE_LAYER_NV_PRESENT_1=1

PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
fi
readonly PYTHON_BIN

declare -a TMP_FILES=()

have_cmd() { command -v "$1" >/dev/null 2>&1; }

log_info()  { have_cmd logger && logger -p user.info -t "$APP_NAME" -- "$1" || true; }
log_error() { have_cmd logger && logger -p user.err  -t "$APP_NAME" -- "$1" || true; }

notify() {
    local urgency="$1" title="$2" body="${3:-}" icon="${4:-input-gaming}"
    if have_cmd notify-send; then
        notify-send -u "$urgency" -a "Master Game Runner" -i "$icon" -- "$title" "$body" >/dev/null 2>&1 || true
    fi
}

fatal() {
    local msg="$1" body="${2:-$1}"
    log_error "$msg"
    notify critical "Master Game Runner — Error" "$body" "dialog-error"
    printf 'x %s\n' "$msg" >&2
    exit 1
}

cleanup_all() {
    exec 9>&- 2>/dev/null || true
    if (( ${#TMP_FILES[@]} > 0 )); then
        rm -f -- "${TMP_FILES[@]}" 2>/dev/null || true
    fi
}

release_lock() {
    exec 9>&- 2>/dev/null || true
}

escape_pango() {
    local s="$1" dq='"' sq="'"
    s="${s//&/&amp;}"
    s="${s//</&lt;}"
    s="${s//>/&gt;}"
    s="${s//$dq/&quot;}"
    s="${s//$sq/&apos;}"
    printf '%s' "$s"
}

# Fetch profiles from `master_runner.py list --json` as unit-separator records:
#   pid \x1f name \x1f icon \x1f runtime \x1f gpu \x1f genre \x1f mount_state \x1f installed(1|0)
fetch_profiles_tsv() {
    local show_all="$1"
    local -a cmd=("$PYTHON_BIN" "$MASTER_RUNNER" --plain -q list --json)
    [[ "$show_all" == "true" ]] && cmd+=(--all)

    local json
    json="$("${cmd[@]}" 2>/dev/null)" || return 1
    [[ -n "$json" ]] || return 1

    if have_cmd jq; then
        jq -r '
            .[] | [
                .id,
                .name,
                (.icon // "applications-games"),
                (.runtime // "native"),
                (.gpu // "auto"),
                (.genre // ""),
                (.mount_state // "unmounted"),
                (if .installed then "1" else "0" end)
            ] | map(tostring | gsub("[\r\n\t\u001f]"; " ")) | join("\u001f")
        ' <<<"$json"
    else
        "$PYTHON_BIN" -c '
import json, sys
def clean(v):
    return str(v).replace("\r", " ").replace("\n", " ").replace("\t", " ").replace("\x1f", " ").strip()
for p in json.load(sys.stdin):
    fields = (
        clean(p.get("id", "")),
        clean(p.get("name", "")),
        clean(p.get("icon") or "applications-games"),
        clean(p.get("runtime") or "native"),
        clean(p.get("gpu") or "auto"),
        clean(p.get("genre") or ""),
        clean(p.get("mount_state") or "unmounted"),
        "1" if p.get("installed") else "0",
    )
    sys.stdout.write("\x1f".join(fields) + "\n")
' <<<"$json"
    fi
}

_spawn_detached() {
    release_lock
    local -a argv=("$@")
    if have_cmd uwsm && [[ -n "${UWSM_ID:-}" ]]; then
        setsid -f uwsm app -- "${argv[@]}" </dev/null >/dev/null 2>&1 || true
    elif have_cmd hyprctl && [[ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]]; then
        local cmd_str=""
        printf -v cmd_str '%q ' "${argv[@]}"
        hyprctl dispatch exec -- "${cmd_str% }" >/dev/null 2>&1 || \
            setsid -f "${argv[@]}" </dev/null >/dev/null 2>&1 || true
    else
        setsid -f "${argv[@]}" </dev/null >/dev/null 2>&1 || true
    fi
}

# ------------------------------------------------------------------------------
# Rofi custom modi provider (runs BEFORE single-instance dmenu locking)
# Protocol: ROFI_RETV == 0 -> initial list, 1 -> launch, 10 -> mount,
#           11 -> unmount, 12 -> launch on iGPU (ROFI_INFO=pid)
# ------------------------------------------------------------------------------
rofi_mode_main() {
    if [[ -z "$PYTHON_BIN" || ! -r "$MASTER_RUNNER" ]]; then
        printf '\0message\x1f<span color="#cc6666">master_runner.py unavailable: %s</span>\n' \
            "$(escape_pango "$MASTER_RUNNER")"
        exit 0
    fi

    case "${ROFI_RETV:-0}" in
        0)
            printf '\0prompt\x1f🎮 Games\n'
            printf '\0message\x1f<span alpha="70%%">Enter</span> launch  <span alpha="40%%">•</span>  <span alpha="70%%">Alt+i</span> iGPU  <span alpha="40%%">•</span>  <span alpha="70%%">Alt+m</span> mount  <span alpha="40%%">•</span>  <span alpha="70%%">Alt+u</span> unmount\n'
            printf '\0markup-rows\x1ftrue\n'
            printf '\0use-hot-keys\x1ftrue\n'

            local raw=""
            raw="$(fetch_profiles_tsv "false" || true)"
            if [[ -z "$raw" ]]; then
                raw="$(fetch_profiles_tsv "true" || true)"
            fi
            local pid name icon runtime gpu genre mstate installed
            while IFS=$'\x1f' read -r pid name icon runtime gpu genre mstate installed; do
                [[ -z "$pid" ]] && continue
                local esc_name detail display
                esc_name="$(escape_pango "$name")"
                if [[ -n "$genre" ]]; then
                    detail="$(escape_pango "$runtime • $genre • $mstate")"
                else
                    detail="$(escape_pango "$runtime • $gpu • $mstate")"
                fi
                display="${esc_name} <span size='small' alpha='55%'>${detail}</span>"
                printf '%s\0icon\x1f%s\x1finfo\x1f%s\n' "$display" "${icon:-applications-games}" "$pid"
            done <<<"$raw"
            ;;
        1|10|11|12)
            local pid="${ROFI_INFO:-}"
            [[ -z "$pid" ]] && exit 0
            local action="launch" gpu_override=""
            case "${ROFI_RETV}" in
                10) action="mount" ;;
                11) action="unmount" ;;
                12) action="launch"; gpu_override="integrated" ;;
            esac
            case "$action" in
                launch)
                    local -a extra_args=()
                    if [[ -n "$gpu_override" ]]; then
                        extra_args=(--gpu "$gpu_override")
                        notify normal "Launching $pid (iGPU)" "" "input-gaming"
                    else
                        notify normal "Launching $pid" "" "input-gaming"
                    fi
                    _spawn_detached "$PYTHON_BIN" "$MASTER_RUNNER" run "$pid" "${extra_args[@]}"
                    ;;
                mount)
                    notify normal "Mounting $pid" "" "drive-harddisk"
                    _spawn_detached "$PYTHON_BIN" "$MASTER_RUNNER" mount "$pid"
                    ;;
                unmount)
                    notify normal "Unmounting $pid" "" "media-eject"
                    _spawn_detached "$PYTHON_BIN" "$MASTER_RUNNER" unmount "$pid"
                    ;;
            esac
            ;;
        *) exit 0 ;;
    esac
    exit 0
}

if [[ "${1:-}" == "--rofi-mode" ]]; then
    rofi_mode_main
fi

# ------------------------------------------------------------------------------
# Locking & error traps (dmenu / wizard modes)
# ------------------------------------------------------------------------------
readonly LOCK_FILE="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/master_runner_rofi.lock"
umask 077
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    exit 0
fi
trap 'cleanup_all' EXIT

on_unexpected_error() {
    local code=$1 line=$2
    log_error "Unhandled error at line $line (exit $code)."
    notify critical "Master Game Runner — Error" "Unexpected failure at line $line." "dialog-error"
    exit "$code"
}
trap 'on_unexpected_error $? $LINENO' ERR

require_commands() {
    have_cmd rofi || fatal "Missing required command: rofi" "Install rofi (pacman -S rofi-wayland)"
    [[ -n "$PYTHON_BIN" ]] || fatal "Missing required command: python3" "CPython >= 3.15 is required"
    [[ -f "$MASTER_RUNNER" && -r "$MASTER_RUNNER" ]] || \
        fatal "Controller missing: $MASTER_RUNNER" "master_runner.py not found at $MASTER_RUNNER"
}

# ------------------------------------------------------------------------------
# Memory persistence (atomic updates in XDG_STATE_HOME)
# ------------------------------------------------------------------------------
read_memory() {
    local key="$1"
    [[ -f "$MEMORY_FILE" ]] || return 0
    grep -E "^${key}=" "$MEMORY_FILE" 2>/dev/null | tail -n 1 | cut -d'=' -f2- || true
}

write_memory() {
    local key="$1" val="$2"
    local dir tmp
    dir="$(dirname -- "$MEMORY_FILE")"
    mkdir -p -- "$dir"
    tmp="$(mktemp "$dir/.rofi_memory.XXXXXX")"
    if [[ -f "$MEMORY_FILE" ]]; then
        grep -Ev "^${key}=" "$MEMORY_FILE" > "$tmp" 2>/dev/null || true
    fi
    printf '%s=%s\n' "$key" "$val" >> "$tmp"
    mv -f -- "$tmp" "$MEMORY_FILE"
}

# ------------------------------------------------------------------------------
# Generic string menu (wizard)
# ------------------------------------------------------------------------------
run_menu() {
    local prompt="$1" allow_custom="$2" default_selection="${3:-}"
    shift 3
    local options=("$@")
    local selected exit_code=0

    local -a rofi_cmd=(rofi -dmenu -i -p "$prompt" -theme-str "$ROFI_THEME_BASE" -format s)
    [[ "$allow_custom" == "false" ]] && rofi_cmd+=(-no-custom)
    [[ -f "$ROFI_CONFIG" ]] && rofi_cmd+=(-theme "$ROFI_CONFIG")

    if (( ${#options[@]} > 0 )); then
        local sel_row=0 i
        if [[ -n "$default_selection" ]]; then
            for i in "${!options[@]}"; do
                if [[ "${options[$i]}" == "$default_selection" ]]; then
                    sel_row=$i
                    break
                fi
            done
        fi
        rofi_cmd+=(-selected-row "$sel_row")
        selected="$(printf '%s\n' "${options[@]}" | "${rofi_cmd[@]}")" || exit_code=$?
    else
        selected="$("${rofi_cmd[@]}" </dev/null)" || exit_code=$?
    fi

    if [[ $exit_code -eq 0 ]]; then
        printf '%s' "$selected"
        return 0
    fi
    if [[ $exit_code -eq 1 || $exit_code -eq 130 || $exit_code -eq 143 ]] || (( exit_code >= 10 && exit_code <= 28 )); then
        return 1
    fi
    fatal "Rofi failed at '$prompt' (exit $exit_code)"
}

usage() {
    cat <<'EOF'
rofi_game_runner.sh — Rofi frontend for Master Game Runner Engine

USAGE:
  rofi_game_runner.sh [OPTIONS]

OPTIONS:
  --all, -a          Show all profiles (and remember filter)
  --installed        Show installed profiles only (resets saved filter)
  --no-toggle        Don't kill existing rofi (disable toggle behaviour)
  --wizard, -w       Show main wizard (Launch / Mount / Doctor / Validate)
  --rofi-mode        Internal: Rofi custom modi provider
  -h, --help         Show help

KEYS (game picker):
  Enter              Launch selected game
  Alt+i              Launch on iGPU only (battery saver)
  Alt+m              Mount game data (DwarFS + overlay)
  Alt+u              Unmount game data
  Esc                Cancel

ENV:
  MASTER_RUNNER      Override path to master_runner.py
  ROFI_CONFIG        Override Rofi theme path
  TERMINAL           Preferred terminal emulator for wizard diagnostics
EOF
    exit 0
}

# ------------------------------------------------------------------------------
# Actions
# ------------------------------------------------------------------------------
_do_launch() {
    local pid="$1" name="$2" icon="$3" runtime="${4:-}" gpu_override="${5:-}"
    local gpu_note=""
    local -a extra_run_args=()
    if [[ -n "$gpu_override" ]]; then
        extra_run_args=(--gpu "$gpu_override")
        gpu_note=" • $gpu_override"
    fi
    log_info "Launching $name ($pid)$gpu_note"
    notify normal "Launching $name" "$pid • $runtime$gpu_note" "$icon"
    _spawn_detached "$PYTHON_BIN" "$MASTER_RUNNER" run "$pid" "${extra_run_args[@]}"
    printf ':: launching %s (%s)%s\n' "$name" "$pid" "$gpu_note" >&2
}

_do_mount() {
    local pid="$1" name="$2" icon="$3"
    log_info "Mounting $name ($pid)"
    notify normal "Mounting $name" "$pid" "$icon"
    _spawn_detached "$PYTHON_BIN" "$MASTER_RUNNER" mount "$pid"
    printf ':: mounting %s (%s)\n' "$name" "$pid" >&2
}

_do_unmount() {
    local pid="$1" name="$2" icon="$3"
    log_info "Unmounting $name ($pid)"
    notify normal "Unmounting $name" "$pid" "$icon"
    _spawn_detached "$PYTHON_BIN" "$MASTER_RUNNER" unmount "$pid"
    printf ':: unmounting %s (%s)\n' "$name" "$pid" >&2
}

# ------------------------------------------------------------------------------
# Game picker — icon-aware, Pango markup, fuzzy, with memory & custom keybinds
# ------------------------------------------------------------------------------
pick_game() {
    local show_all="$1" default_action="${2:-launch}"
    local tmp_raw rofi_input rofi_out
    tmp_raw="$(mktemp)"
    rofi_input="$(mktemp)"
    rofi_out="$(mktemp)"
    TMP_FILES+=("$tmp_raw" "$rofi_input" "$rofi_out")

    if ! fetch_profiles_tsv "$show_all" > "$tmp_raw"; then
        fatal "Profile discovery failed" "Could not query profiles from $MASTER_RUNNER"
    fi

    if [[ ! -s "$tmp_raw" && "$show_all" == "false" ]]; then
        notify normal "No installed games" "Showing all declared profiles…" "input-gaming"
        show_all="true"
        fetch_profiles_tsv "true" > "$tmp_raw" || true
    fi

    if [[ ! -s "$tmp_raw" ]]; then
        fatal "No displayable profiles" "No profiles found via $MASTER_RUNNER"
    fi

    local -a pids=() displays=() icons=() names=() runtimes=()
    local idx=0 pid name icon runtime gpu genre mstate installed
    while IFS=$'\x1f' read -r pid name icon runtime gpu genre mstate installed; do
        [[ -z "$pid" ]] && continue
        pids[idx]="$pid"
        names[idx]="$name"
        runtimes[idx]="$runtime"
        icons[idx]="${icon:-applications-games}"

        local esc_name esc_runtime esc_gpu esc_genre esc_state detail display state_color
        esc_name="$(escape_pango "$name")"
        esc_runtime="$(escape_pango "$runtime")"
        esc_gpu="$(escape_pango "$gpu")"
        esc_genre="$(escape_pango "$genre")"
        esc_state="$(escape_pango "$mstate")"
        case "$mstate" in
            mounted) state_color="#a6e3a1" ;;
            stale)   state_color="#f38ba8" ;;
            partial) state_color="#f9e2af" ;;
            *)       state_color="#9399b2" ;;
        esac
        if [[ -n "$esc_genre" ]]; then
            if (( ${#esc_genre} > 28 )); then esc_genre="${esc_genre:0:25}…"; fi
            detail="${esc_runtime} <span alpha='40%'>•</span> ${esc_genre}"
        else
            detail="${esc_runtime} <span alpha='40%'>•</span> ${esc_gpu}"
        fi
        detail="${detail} <span alpha='30%'>•</span> <span color='${state_color}'>${esc_state}</span>"
        display="<b>${esc_name}</b>  <span size='small' alpha='55%'>${detail}</span>"
        displays[idx]="$display"
        idx=$((idx + 1))
    done < "$tmp_raw"

    (( ${#pids[@]} > 0 )) || fatal "No displayable profiles" "Profile list empty"

    local last_pid last_idx=0 i
    last_pid="$(read_memory "last_game")"
    if [[ -n "$last_pid" ]]; then
        for i in "${!pids[@]}"; do
            if [[ "${pids[$i]}" == "$last_pid" ]]; then
                last_idx=$i
                break
            fi
        done
    fi

    for i in "${!displays[@]}"; do
        printf '%s\0icon\x1f%s\n' "${displays[i]}" "${icons[i]}" >> "$rofi_input"
    done

    local placeholder mesg theme_str
    if [[ "$show_all" == "true" ]]; then
        placeholder="${#pids[@]} profiles (all)"
    else
        placeholder="${#pids[@]} installed"
    fi
    mesg="<span alpha='70%'>Alt+i</span> iGPU  <span alpha='40%'>•</span>  <span alpha='70%'>Alt+m</span> mount  <span alpha='40%'>•</span>  <span alpha='70%'>Alt+u</span> unmount"
    theme_str="${ROFI_THEME_BASE} entry { placeholder: \"${placeholder}\"; }"

    local -a rofi_args=(
        -dmenu -i -p "🎮 Games" -mesg "$mesg" -markup-rows
        -matching fuzzy -sort -sorting-method fzf -no-custom -format i
        -lines 10
        -kb-custom-1 "Alt+m" -kb-custom-2 "Alt+u" -kb-custom-3 "Alt+i"
        -selected-row "$last_idx"
    )
    [[ -f "$ROFI_CONFIG" ]] && rofi_args+=(-theme "$ROFI_CONFIG")
    rofi_args+=(-theme-str "$theme_str")

    local exit_code=0
    set +e
    rofi "${rofi_args[@]}" < "$rofi_input" > "$rofi_out"
    exit_code=$?
    set -e

    if [[ $exit_code -eq 1 || $exit_code -eq 130 || $exit_code -eq 143 ]]; then
        return 1
    fi

    local sel_idx
    sel_idx="$(head -n 1 "$rofi_out" 2>/dev/null | tr -d '[:space:]')"
    if [[ -z "$sel_idx" ]] || ! [[ "$sel_idx" =~ ^[0-9]+$ ]] || (( sel_idx < 0 || sel_idx >= ${#pids[@]} )); then
        log_error "Invalid selection index: $sel_idx"
        return 1
    fi

    local sel_pid="${pids[sel_idx]}"
    local sel_name="${names[sel_idx]}"
    local sel_icon="${icons[sel_idx]}"
    local sel_runtime="${runtimes[sel_idx]}"
    write_memory "last_game" "$sel_pid"

    case "$exit_code" in
        10) _do_mount "$sel_pid" "$sel_name" "$sel_icon" ;;
        11) _do_unmount "$sel_pid" "$sel_name" "$sel_icon" ;;
        12) _do_launch "$sel_pid" "$sel_name" "$sel_icon" "$sel_runtime" "integrated" ;;
        0)
            case "$default_action" in
                mount)       _do_mount "$sel_pid" "$sel_name" "$sel_icon" ;;
                unmount)     _do_unmount "$sel_pid" "$sel_name" "$sel_icon" ;;
                launch_igpu) _do_launch "$sel_pid" "$sel_name" "$sel_icon" "$sel_runtime" "integrated" ;;
                *)           _do_launch "$sel_pid" "$sel_name" "$sel_icon" "$sel_runtime" ;;
            esac
            ;;
        *) return 1 ;;
    esac
    return 0
}

# ------------------------------------------------------------------------------
# Diagnostics terminal launcher & interactive wizard
# ------------------------------------------------------------------------------
find_terminal() {
    local cand
    for cand in "${TERMINAL:-}" foot kitty alacritty wezterm ghostty rio; do
        [[ -n "$cand" ]] && have_cmd "$cand" && { printf '%s' "$cand"; return 0; }
    done
    return 1
}

run_in_terminal() {
    local title="$1"
    shift
    local term
    if term="$(find_terminal)"; then
        local -a term_cmd=("$term")
        case "$(basename -- "$term")" in
            foot)      term_cmd+=(--app-id="master-runner-${title}" -e) ;;
            kitty)     term_cmd+=(--class="master-runner-${title}" -e) ;;
            alacritty) term_cmd+=(--class="master-runner-${title}" -e) ;;
            wezterm)   term_cmd+=(start --) ;;
            *)         term_cmd+=(-e) ;;
        esac
        _spawn_detached "${term_cmd[@]}" bash -c '"$@"; printf "\n[%s] done — press Enter\n" "$0"; read -r _' "$title" "$@"
    else
        "$@" 2>&1 | head -n 100
        notify normal "Master Game Runner ($title)" "No terminal emulator detected; output sent to stderr/stdout"
    fi
}

wizard_main() {
    local choice last_main
    local -a opts=(
        "🎮  Launch Game"
        "⚡  Launch Game (iGPU)"
        "💾  Mount Game Data"
        "📤  Unmount Game Data"
        "🔍  Toggle Filter (installed / all)"
        "🩺  Doctor (system diagnostics)"
        "✅  Validate Profiles"
        "📂  Open Profiles Folder"
        "🚪  Exit"
    )
    while true; do
        last_main="$(read_memory "wizard_main")"
        choice="$(run_menu "Master Game Runner" false "$last_main" "${opts[@]}")" || return 0
        [[ -n "$choice" && "$choice" != "🚪  Exit" ]] && write_memory "wizard_main" "$choice"
        case "$choice" in
            "🎮  Launch Game")
                pick_game "$SHOW_ALL" "launch" || true
                ;;
            "⚡  Launch Game (iGPU)")
                pick_game "$SHOW_ALL" "launch_igpu" || true
                ;;
            "💾  Mount Game Data")
                pick_game "$SHOW_ALL" "mount" || true
                ;;
            "📤  Unmount Game Data")
                pick_game "true" "unmount" || true
                ;;
            "🔍  Toggle Filter"*)
                if [[ "$SHOW_ALL" == "true" ]]; then SHOW_ALL="false"; else SHOW_ALL="true"; fi
                write_memory "show_all" "$SHOW_ALL"
                notify normal "Filter updated" "show_all=$SHOW_ALL"
                ;;
            "🩺  Doctor"*)
                run_in_terminal "doctor" "$PYTHON_BIN" "$MASTER_RUNNER" doctor
                ;;
            "✅  Validate"*)
                run_in_terminal "validate" "$PYTHON_BIN" "$MASTER_RUNNER" validate --all
                ;;
            "📂  Open Profiles"*)
                if have_cmd xdg-open; then
                    _spawn_detached xdg-open "$(dirname -- "$MASTER_RUNNER")/profiles"
                fi
                ;;
            *) return 0 ;;
        esac
    done
}

# ------------------------------------------------------------------------------
# CLI & entry
# ------------------------------------------------------------------------------
SHOW_ALL=""
SHOW_WIZARD="false"
NO_TOGGLE="false"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --all|-a)    SHOW_ALL="true"; shift ;;
        --installed) SHOW_ALL="false"; shift ;;
        --no-toggle) NO_TOGGLE="true"; shift ;;
        --wizard|-w) SHOW_WIZARD="true"; shift ;;
        --help|-h)   usage ;;
        --rofi-mode) shift ;;
        --) shift; break ;;
        -*) printf 'unknown option: %s\n' "$1" >&2; usage ;;
        *) break ;;
    esac
done

main() {
    require_commands

    if [[ -n "$SHOW_ALL" ]]; then
        write_memory "show_all" "$SHOW_ALL"
    else
        local mem_filter
        mem_filter="$(read_memory "show_all")"
        SHOW_ALL="$([[ "$mem_filter" == "true" ]] && echo "true" || echo "false")"
    fi

    # Toggle behaviour: second press closes active rofi window.
    if [[ "$NO_TOGGLE" == "false" ]] && pgrep -x rofi >/dev/null 2>&1; then
        pkill -x rofi 2>/dev/null || true
        exit 0
    fi

    if [[ "$SHOW_WIZARD" == "true" ]]; then
        wizard_main
        exit 0
    fi

    pick_game "$SHOW_ALL" || exit 0
}

main "$@"
