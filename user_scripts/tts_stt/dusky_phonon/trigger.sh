#!/usr/bin/env bash
# =============================================================================
#  trigger.sh - Dusky Phonon TTS desktop hook (clipboard / selection -> daemon)
#  Target: Arch Linux, Wayland / Hyprland (wl-clipboard), Bash 5.3.20+
#
#  Bind this script to a Hyprland hotkey. It reads the Wayland clipboard (or
#  primary selection with --primary) and dispatches directly over the Unix
#  domain socket so systemd socket activation handles cold starts with a single
#  isolated stdlib Python invocation on the hot path.
# =============================================================================
set -Eeuo pipefail
shopt -s inherit_errexit

# --- locations (runtime-discovered; override with DUSKY_PHONON_* env vars) ----
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DUSKY_HOME="${DUSKY_PHONON_HOME:-}"
if [[ -z "$DUSKY_HOME" ]]; then
    install_path="$CONFIG_HOME/dusky_phonon/install-path"
    if [[ -r "$install_path" ]]; then
        candidate_home=""
        IFS= read -r candidate_home < "$install_path" || true
        if [[ -n "$candidate_home" && -d "$candidate_home" ]]; then
            DUSKY_HOME="$candidate_home"
        fi
    fi
    DUSKY_HOME="${DUSKY_HOME:-$HOME/contained_apps/uv/dusky_phonon}"
fi
VENV_PY="$DUSKY_HOME/.venv/bin/python"
MAIN_PY="$DUSKY_HOME/dusky_main.py"

RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
SOCKET_PATH="${DUSKY_PHONON_SOCKET:-}"
CONFIG_FILE="${DUSKY_PHONON_CONFIG:-$CONFIG_HOME/dusky_phonon/config.toml}"

STANDALONE_LOG="$RUNTIME_DIR/dusky_phonon/daemon.log"
SOCKET_UNIT="dusky_phonon.socket"
SERVICE_UNIT="dusky_phonon.service"
ADHOC_UNIT="dusky_phonon_adhoc.service"
START_TIMEOUT=45          # seconds to wait for a cold daemon
REQUEST_TIMEOUT=120       # seconds to wait for the daemon's acknowledgement

# --- request state ------------------------------------------------------------
ACTION="speak"
SOURCE="clipboard"        # clipboard | primary | text | file | stdin
SOURCE_TEXT=""
SOURCE_FILE=""
MODE=""                   # "" (daemon default) | interrupt | enqueue
VOICE=""
DURATION_DELTA=""
SPEED=""
WAIT=0
NOTIFY=1
LEVEL="DEBUG"

declare -A KV=()

# --- helpers ------------------------------------------------------------------
have() { command -v "$1" >/dev/null 2>&1; }

die() {
    printf 'trigger.sh: %s\n' "$*" >&2
    exit 1
}

notify() {  # summary body urgency
    [[ "$NOTIFY" == 1 ]] || return 0
    have notify-send || return 0
    notify-send -a "Dusky Phonon" -u "$3" -t 2500 \
        -h string:x-canonical-private-synchronous:dusky_phonon "$1" "$2" >/dev/null 2>&1 || true
}

# control client: stdlib only, isolated interpreter, no site-packages (~25-30 ms)
ctl() {
    local -a base_args=(--config "$CONFIG_FILE")
    [[ -n "$SOCKET_PATH" ]] && base_args+=(--socket "$SOCKET_PATH")
    "$VENV_PY" -I -S "$MAIN_PY" "${base_args[@]}" "$@"
}

# full interpreter (ptts / numpy available): diagnostics and inspection only
ctl_full() {
    local -a base_args=(--config "$CONFIG_FILE")
    [[ -n "$SOCKET_PATH" ]] && base_args+=(--socket "$SOCKET_PATH")
    local ld_path="${LD_LIBRARY_PATH:-}" dir
    for dir in /opt/cuda/lib64 /opt/cuda/targets/x86_64-linux/lib; do
        if [[ -d "$dir" && ":$ld_path:" != *":$dir:"* ]]; then
            ld_path="${ld_path:+$ld_path:}$dir"
        fi
    done
    LD_LIBRARY_PATH="$ld_path" "$VENV_PY" "$MAIN_PY" "${base_args[@]}" "$@"
}

parse_kv() {
    KV=()
    local line key val
    while IFS= read -r line; do
        [[ "$line" == *=* ]] || continue
        key="${line%%=*}"
        val="${line#*=}"
        KV["$key"]="$val"
    done <<< "$1"
}

systemd_user_ok() { have systemctl && systemctl --user show-environment >/dev/null 2>&1; }
socket_unit_present() { systemctl --user cat "$SOCKET_UNIT" >/dev/null 2>&1; }

require_install() {
    [[ -x "$VENV_PY" && -f "$MAIN_PY" ]] || die "Dusky Phonon is not installed at $DUSKY_HOME (run phonon_installer.sh)"
}

# Zero-wake liveness check: proves whether a daemon is running without touching
# the listening systemd socket (connecting to control.sock would cold-boot it).
daemon_running() {
    local lock_dir pid_file pid state line cfg_sock="" in_daemon=0 use_default_unit=1
    if [[ -n "$SOCKET_PATH" ]]; then
        lock_dir="${SOCKET_PATH%/*}"
        use_default_unit=0
    else
        lock_dir="$RUNTIME_DIR/dusky_phonon"
        if [[ -r "$CONFIG_FILE" ]]; then
            while IFS= read -r line; do
                line="${line%%#*}"
                if [[ "$line" =~ ^[[:space:]]*\[([^\]]+)\] ]]; then
                    if [[ "${BASH_REMATCH[1]}" =~ ^[[:space:]]*daemon[[:space:]]*$ ]]; then
                        in_daemon=1
                    else
                        in_daemon=0
                    fi
                elif (( in_daemon )) && [[ "$line" =~ ^[[:space:]]*socket_path[[:space:]]*=[[:space:]]*([\"\'])([^\"\']+)([\"\']) ]]; then
                    cfg_sock="${BASH_REMATCH[2]}"
                    break
                fi
            done < "$CONFIG_FILE"
            if [[ -n "$cfg_sock" ]]; then
                cfg_sock="${cfg_sock/#\~/$HOME}"
                cfg_sock="${cfg_sock//\$\{XDG_RUNTIME_DIR\}/$RUNTIME_DIR}"
                cfg_sock="${cfg_sock//\$XDG_RUNTIME_DIR/$RUNTIME_DIR}"
                cfg_sock="${cfg_sock//\$\{HOME\}/$HOME}"
                cfg_sock="${cfg_sock//\$HOME/$HOME}"
                lock_dir="${cfg_sock%/*}"
                use_default_unit=0
            fi
        fi
    fi

    if (( use_default_unit )) && systemd_user_ok; then
        state=$(systemctl --user is-active "$SERVICE_UNIT" "$ADHOC_UNIT" 2>/dev/null || true)
        while IFS= read -r line; do
            case "$line" in
                active|activating) return 0 ;;
            esac
        done <<< "$state"
    fi

    pid_file="$lock_dir/daemon.pid"
    if [[ -r "$pid_file" ]]; then
        IFS= read -r pid < "$pid_file" || true
        if [[ "$pid" =~ ^[0-9]+$ && -r "/proc/$pid/cmdline" ]]; then
            local -a cmd_args=()
            local arg has_main=0 has_daemon=0
            mapfile -d '' -t cmd_args < "/proc/$pid/cmdline" 2>/dev/null || true
            for arg in "${cmd_args[@]}"; do
                [[ "$arg" == *dusky_main.py ]] && has_main=1
                [[ "$arg" == "daemon" ]] && has_daemon=1
            done
            if (( has_main && has_daemon )); then
                return 0
            fi
        fi
    fi

    return 1
}

wait_ready() {
    local now deadline
    # shellcheck disable=SC2154
    now="$BASH_MONOSECONDS"
    deadline=$(( now + START_TIMEOUT ))
    while (( BASH_MONOSECONDS < deadline )); do
        if ctl ping --timeout 5 >/dev/null 2>&1; then
            return 0
        fi
        sleep 0.2
    done
    notify "Dusky Phonon" "Daemon did not start within $START_TIMEOUT s (see dusky_phonon --logs)" critical
    die "daemon did not become ready within $START_TIMEOUT s (dusky_phonon --logs)"
}

ensure_daemon() {
    if ctl ping --timeout 3 >/dev/null 2>&1; then
        return 0
    fi
    if [[ -z "$SOCKET_PATH" ]] && systemd_user_ok && socket_unit_present; then
        systemctl --user reset-failed "$SERVICE_UNIT" >/dev/null 2>&1 || true
        systemctl --user start "$SOCKET_UNIT" >/dev/null 2>&1 || true
        systemctl --user start "$SERVICE_UNIT" >/dev/null 2>&1 || true
    elif systemd_user_ok && have systemd-run; then
        systemctl --user reset-failed "$ADHOC_UNIT" >/dev/null 2>&1 || true
        local -a run_args=(--config "$CONFIG_FILE")
        [[ -n "$SOCKET_PATH" ]] && run_args+=(--socket "$SOCKET_PATH")
        systemd-run --user --quiet --collect --unit "$ADHOC_UNIT" \
            --property=KillMode=mixed --property=TimeoutStopSec=10 \
            "$VENV_PY" -X utf8 -u "$MAIN_PY" "${run_args[@]}" daemon >/dev/null 2>&1 || true
    else
        mkdir -p "${STANDALONE_LOG%/*}"
        local -a standalone_args=(--config "$CONFIG_FILE")
        [[ -n "$SOCKET_PATH" ]] && standalone_args+=(--socket "$SOCKET_PATH")
        setsid -f "$VENV_PY" -X utf8 -u "$MAIN_PY" "${standalone_args[@]}" daemon >>"$STANDALONE_LOG" 2>&1 </dev/null
    fi
    wait_ready
}

read_selection() {  # clipboard | primary -> stdout (empty when there is no text)
    local sel="$1" types line lower
    local mime_utf8="" mime_plain="" mime_legacy="" mime_any="" mime=""
    local -a flags=() wl_cmd=(wl-paste)
    if [[ -z "${WAYLAND_DISPLAY:-}" ]] || ! have wl-paste; then
        die "Wayland clipboard unavailable (wl-paste and WAYLAND_DISPLAY are required)"
    fi
    have timeout && wl_cmd=(timeout 2s wl-paste)
    [[ "$sel" == primary ]] && flags+=(--primary)
    types=$("${wl_cmd[@]}" "${flags[@]}" --list-types 2>/dev/null || true)
    [[ -n "$types" ]] || return 0

    while IFS= read -r line; do
        line="${line%$'\r'}"
        lower="${line,,}"
        case "$lower" in
            'text/plain;charset=utf-8') mime_utf8="${mime_utf8:-$line}" ;;
            'text/plain')               mime_plain="${mime_plain:-$line}" ;;
            utf8_string|string|text)    mime_legacy="${mime_legacy:-$line}" ;;
            text/*)                     mime_any="${mime_any:-$line}" ;;
        esac
    done <<< "$types"

    mime="${mime_utf8:-${mime_plain:-${mime_legacy:-$mime_any}}}"
    [[ -n "$mime" ]] || return 0
    "${wl_cmd[@]}" "${flags[@]}" --no-newline --type "$mime" 2>/dev/null || true
}

show_help() {
    cat <<'HELP'
Dusky Phonon · read aloud (Gradium Phonon, English)

  Usage  dusky_phonon [INPUT] [OPTIONS]
  Default input: Wayland clipboard

Input
  FILE / --file PATH     Read TXT, Markdown, HTML, PDF or EPUB
  --text "..."           Read text directly
  --primary              Read Wayland primary selection
  -                      Read piped stdin

Speech
  --queue / --interrupt  Queue text or replace current speech
  --voice NAME|PATH      English voice name (e.g. Zoey, Easton) or .safetensors path
  --duration-delta X     Phonon neural rate: -0.50 (faster) to +0.50 (slower)
  --speed X              mpv pitch-preserving playback tempo: 0.50 to 2.00
  --wait                 Wait for completion and report errors
  --no-notify            Disable desktop notifications

Control
  --stop / --pause       Stop playback, or toggle pause
  --status / --ping      Show daemon status or liveness probe
  --reload / --restart   Apply config.toml or restart daemon
  --unload / --kill      Unload model worker or stop daemon

Inspect
  --voices               List local English and custom .safetensors voices
  --doctor / --synth     Check setup or run offline streaming benchmark
  --logs / --debug       Follow normal or DEBUG logs
  --loglevel LEVEL       Change daemon log level at runtime
  -h, --help             Show this help

  Example  dusky_phonon --voice Zoey --speed 1.2 --file book.epub
HELP
}

# --- argument parsing ---------------------------------------------------------
while (( $# > 0 )); do
    case "$1" in
        -h|--help)        show_help; exit 0 ;;
        --primary)        SOURCE="primary" ;;
        --text)           (( $# >= 2 )) || die "--text needs an argument"; SOURCE="text"; SOURCE_TEXT="$2"; shift ;;
        --file)           (( $# >= 2 )) || die "--file needs an argument"; SOURCE="file"; SOURCE_FILE="$2"; shift ;;
        -)                SOURCE="stdin" ;;
        --queue)          MODE="enqueue" ;;
        --interrupt)      MODE="interrupt" ;;
        --voice)          (( $# >= 2 )) || die "--voice needs an argument"; VOICE="$2"; shift ;;
        --duration-delta) (( $# >= 2 )) || die "--duration-delta needs an argument"; DURATION_DELTA="$2"; shift ;;
        --speed)          (( $# >= 2 )) || die "--speed needs an argument"; SPEED="$2"; shift ;;
        --wait)           WAIT=1 ;;
        --no-notify)      NOTIFY=0 ;;
        --stop|--pause|--status|--ping|--unload|--reload|--kill|--restart|--debug|--logs|--voices|--doctor)
                          ACTION="$1" ;;
        --synth)          ACTION="--doctor-synth" ;;
        --loglevel)       (( $# >= 2 )) || die "--loglevel needs an argument"; ACTION="--loglevel"; LEVEL="$2"; shift ;;
        --*)              die "unknown option: $1 (see --help)" ;;
        *)
            if [[ -f "$1" ]]; then
                [[ "$SOURCE" == "file" ]] && die "multiple file arguments are not supported (already got: $SOURCE_FILE)"
                SOURCE="file"
                SOURCE_FILE="$1"
            else
                die "unexpected argument: $1 (use --text for text, --file for files, or see --help)"
            fi
            ;;
    esac
    shift
done

require_install

# --- actions ------------------------------------------------------------------
case "$ACTION" in
    --stop)
        if ! daemon_running; then
            echo "daemon not running - nothing to stop"
            exit 0
        fi
        if out=$(ctl stop --format kv --timeout 5 2>/dev/null); then
            parse_kv "$out"
            if [[ "${KV[was_playing]:-}" == true ]]; then
                notify "Dusky Phonon" "Stopped" low
            fi
        else
            echo "daemon not running - nothing to stop"
        fi
        exit 0 ;;
    --pause)
        if ! daemon_running; then
            notify "Dusky Phonon" "Daemon not running" low
            exit 0
        fi
        if out=$(ctl pause --format kv --timeout 5 2>/dev/null); then
            parse_kv "$out"
            case "${KV[paused]:-}" in
                true)  notify "Dusky Phonon" "Paused" low ;;
                false) notify "Dusky Phonon" "Resumed" low ;;
                *)     notify "Dusky Phonon" "Nothing is playing" low ;;
            esac
        else
            notify "Dusky Phonon" "Daemon not running" low
        fi
        exit 0 ;;
    --status)
        if daemon_running && ctl status --format pretty --timeout 5; then
            exit 0
        fi
        echo "daemon: not running (it starts on demand)"
        if systemd_user_ok && socket_unit_present; then
            sock_state=$(systemctl --user is-active "$SOCKET_UNIT" 2>/dev/null || true)
            svc_state=$(systemctl --user is-active "$SERVICE_UNIT" 2>/dev/null || true)
            printf 'systemd: %s=%s %s=%s\n' "$SOCKET_UNIT" "$sock_state" "$SERVICE_UNIT" "$svc_state"
        fi
        exit 0 ;;
    --ping)     ctl ping --format pretty --timeout 5; exit $? ;;
    --unload)
        if ! daemon_running; then
            echo "daemon not running - model already unloaded"
            exit 0
        fi
        ctl unload --format kv --timeout 10 && echo "model unloaded"
        exit $? ;;
    --reload)
        if ! daemon_running; then
            if ctl config >/dev/null; then
                echo "config valid (daemon not running; changes will apply on next start)"
                exit 0
            fi
            exit 1
        fi
        ctl reload --format pretty --timeout 10
        exit $? ;;
    --loglevel)
        if ! daemon_running; then
            echo "daemon not running - start it or edit [logging] level in $CONFIG_FILE"
            exit 0
        fi
        ctl loglevel "$LEVEL" --format kv --timeout 5
        exit $? ;;
    --voices)       ctl_full voices; exit $? ;;
    --doctor)       ctl_full doctor; exit $? ;;
    --doctor-synth) ctl_full doctor --synth; exit $? ;;
    --kill)
        if daemon_running; then
            ctl shutdown --timeout 5 >/dev/null 2>&1 || true
            if systemd_user_ok; then
                systemctl --user stop "$SERVICE_UNIT" "$ADHOC_UNIT" >/dev/null 2>&1 || true
            fi
            echo "daemon stopped (the socket unit stays active: the next trigger relaunches it)"
        else
            echo "daemon not running (the socket unit stays active: the next trigger relaunches it)"
        fi
        echo "to disable completely:  systemctl --user disable --now $SOCKET_UNIT"
        exit 0 ;;
    --restart)
        if systemd_user_ok && socket_unit_present; then
            systemctl --user reset-failed "$SERVICE_UNIT" >/dev/null 2>&1 || true
            systemctl --user restart "$SERVICE_UNIT" >/dev/null 2>&1 || true
        else
            if daemon_running; then
                ctl shutdown --timeout 5 >/dev/null 2>&1 || true
            fi
            if systemd_user_ok; then
                systemctl --user stop "$SERVICE_UNIT" "$ADHOC_UNIT" >/dev/null 2>&1 || true
            fi
            sleep 0.3
            ensure_daemon
        fi
        wait_ready
        echo "daemon restarted"
        exit 0 ;;
    --debug)
        if [[ -z "$SOCKET_PATH" ]] && systemd_user_ok && socket_unit_present; then
            _cleanup_debug() {
                systemctl --user unset-environment DUSKY_PHONON_LOG_LEVEL >/dev/null 2>&1 || true
                if daemon_running; then
                    local revert_level="INFO" line in_logging=0
                    if [[ -r "$CONFIG_FILE" ]]; then
                        while IFS= read -r line; do
                            line="${line%%#*}"
                            if [[ "$line" =~ ^[[:space:]]*\[([^\]]+)\] ]]; then
                                [[ "${BASH_REMATCH[1]}" =~ ^[[:space:]]*logging[[:space:]]*$ ]] && in_logging=1 || in_logging=0
                            elif (( in_logging )) && [[ "$line" =~ ^[[:space:]]*level[[:space:]]*=[[:space:]]*([\"\'])([^\"\']+)([\"\']) ]]; then
                                revert_level="${BASH_REMATCH[2]^^}"
                                break
                            fi
                        done < "$CONFIG_FILE"
                    fi
                    ctl loglevel "$revert_level" --timeout 5 >/dev/null 2>&1 || true
                fi
            }
            trap _cleanup_debug EXIT
            trap 'exit 130' INT
            trap 'exit 143' TERM
            systemctl --user set-environment DUSKY_PHONON_LOG_LEVEL=DEBUG
            if daemon_running; then
                ctl shutdown --timeout 5 >/dev/null 2>&1 || true
            fi
            systemctl --user stop "$SERVICE_UNIT" >/dev/null 2>&1 || true
            ensure_daemon
            printf 'trigger.sh: DEBUG logging enabled (will auto-revert on exit).\n' >&2
            journalctl --user -f -n 200 -u "$SERVICE_UNIT" -u "$ADHOC_UNIT" || true
            exit 0
        else
            ensure_daemon
            ctl loglevel DEBUG --timeout 5 >/dev/null
        fi
        ;&   # fall through to --logs
    --logs)
        if systemd_user_ok; then
            exec journalctl --user -f -n 200 -u "$SERVICE_UNIT" -u "$ADHOC_UNIT"
        elif [[ -f "$STANDALONE_LOG" ]]; then
            exec tail -n 200 -f "$STANDALONE_LOG"
        else
            die "no log available (daemon never started standalone and no systemd user session)"
        fi ;;
    speak) ;;
    *) die "internal error: unknown action $ACTION" ;;
esac

# --- speak --------------------------------------------------------------------
speak_args=(speak --format kv --client trigger --timeout "$REQUEST_TIMEOUT")
[[ -n "$MODE" ]]           && speak_args+=(--mode "$MODE")
[[ -n "$VOICE" ]]          && speak_args+=(--voice "$VOICE")
[[ -n "$DURATION_DELTA" ]] && speak_args+=(--duration-delta "$DURATION_DELTA")
[[ -n "$SPEED" ]]          && speak_args+=(--speed "$SPEED")

stdin_tmp=""
err_file=""
trap 'rm -f -- "${stdin_tmp:-}" "${err_file:-}"' EXIT

text=""
case "$SOURCE" in
    file)
        [[ -f "$SOURCE_FILE" ]] || die "file not found: $SOURCE_FILE"
        [[ -r "$SOURCE_FILE" ]] || die "cannot read $SOURCE_FILE (permission denied)"
        speak_args+=(--file "$SOURCE_FILE")
        ;;
    clipboard|primary)
        text=$(read_selection "$SOURCE")
        if [[ "$text" != *[![:space:]]* ]]; then
            notify "Dusky Phonon" "Nothing to read: the $SOURCE contains no text" low
            exit 0
        fi
        speak_args+=(--stdin)
        ;;
    text)
        text="$SOURCE_TEXT"
        if [[ "$text" != *[![:space:]]* ]]; then
            notify "Dusky Phonon" "Nothing to read: the $SOURCE contains no text" low
            exit 0
        fi
        speak_args+=(--stdin)
        ;;
    stdin)
        stdin_tmp=$(mktemp)
        cat > "$stdin_tmp"
        has_text=0
        while IFS= read -r _line || [[ -n "$_line" ]]; do
            if [[ "$_line" == *[![:space:]]* ]]; then
                has_text=1
                break
            fi
        done < "$stdin_tmp"
        if (( ! has_text )); then
            notify "Dusky Phonon" "Nothing to read: the $SOURCE contains no text" low
            exit 0
        fi
        speak_args+=(--stdin)
        ;;
esac

run_speak_ctl() {
    if [[ "$SOURCE" == "file" ]]; then
        ctl "$@"
    elif [[ -n "$stdin_tmp" ]]; then
        ctl "$@" < "$stdin_tmp"
    else
        printf '%s' "$text" | ctl "$@"
    fi
}

if (( WAIT )); then
    if ! daemon_running && ! { [[ -z "$SOCKET_PATH" ]] && systemd_user_ok && socket_unit_present; }; then
        ensure_daemon
    fi
    rc=0
    run_speak_ctl "${speak_args[@]}" --wait || rc=$?
    if (( rc == 2 || rc == 3 )); then
        ensure_daemon
        rc=0
        run_speak_ctl "${speak_args[@]}" --wait || rc=$?
    fi
    exit "$rc"
fi

err_file=$(mktemp)
rc=0
out=$(run_speak_ctl "${speak_args[@]}" 2>"$err_file") || rc=$?
if (( rc == 2 || rc == 3 )); then
    # Socket inactive or idle-exit race: start daemon once and retry.
    ensure_daemon
    rc=0
    out=$(run_speak_ctl "${speak_args[@]}" 2>"$err_file") || rc=$?
fi

parse_kv "$out"
case "${KV[event]:-}" in
    accepted)
        segments="${KV[segments]:-0}"
        chars="${KV[chars]:-0}"
        trunc_note=""
        [[ "${KV[truncated]:-}" == true ]] && trunc_note=" (truncated)"
        if [[ "$SOURCE" == "file" ]]; then
            base_name="${SOURCE_FILE##*/}"
            if [[ "${KV[engine_loaded]:-}" == true ]]; then
                notify "Dusky Phonon" "Reading $base_name ($segments segments, $chars chars)$trunc_note" low
            else
                notify "Dusky Phonon" "Loading model... reading $base_name ($segments segments)$trunc_note" low
            fi
        else
            if [[ "${KV[engine_loaded]:-}" == true ]]; then
                notify "Dusky Phonon" "Reading $segments segment(s), $chars characters$trunc_note" low
            else
                notify "Dusky Phonon" "Loading model... reading $segments segment(s)$trunc_note" low
            fi
        fi
        ;;
    deduplicated)
        ;;
    *)
        err="${KV[error]:-}"
        if [[ -z "$err" && -s "$err_file" ]]; then
            err=$(tr '\n' ' ' < "$err_file")
            err="${err% }"
        fi
        err="${err:-unknown error (exit code $rc)}"
        notify "Dusky Phonon error" "$err" critical
        printf 'trigger.sh: %s\n' "$err" >&2
        exit 1 ;;
esac
