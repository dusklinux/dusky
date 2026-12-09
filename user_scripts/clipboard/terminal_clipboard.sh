#!/usr/bin/env bash
#==============================================================================
# FZF CLIPBOARD MANAGER — v4.3            (Wayland / Hyprland)
#==============================================================================
# HARD target stack. No legacy fallbacks, no shims, no X11, no version probes
# for anything older than the following:
#
#   Arch Linux rolling · kernel 7.3+ · systemd 262+
#   bash      5.3+     (SRANDOM, printf -v, {fd} auto-alloc, globskipdots,
#                       assoc arrays, wait -p)
#   fzf       0.75.0+  (transform / bg-transform / bg-cancel, reload-sync,
#                       change-query, change-preview[-label], change-header,
#                       --id-nth, --track,
#                       --scheme=history, --raw / toggle-raw / --gutter-raw,
#                       wrap-word, --preview-wrap-sign, --no-input,
#                       FZF_PROMPT / FZF_PREVIEW_LABEL / FZF_INPUT_STATE)
#   cliphist  0.7+     (-preview-width / CLIPHIST_PREVIEW_WIDTH, multi-line
#                       stdin for `delete`)
#   wl-clipboard 2.3+ · wl-clip-persist 0.5+ · Hyprland latest · coreutils 9.x
#   util-linux (flock) · file · gawk 5.4+ · perl · bat · chafa 1.18+
#   kitten (kitty 0.49+) · b2sum
#
# Invocation interface:
#   <no args>           interactive menu
#   --list              emit the fzf item stream
#   --preview T ID      render the preview pane
#   --backend           emit the current database path
#   --copy T ID [DB GEN] copy one entry (shared Rofi frontend)
#   --decode ID [DB GEN] emit original bytes (shared Rofi thumbnails)
#   --help-pane         render the help overlay          (change-preview target)
#   --toggle-help       emit fzf actions toggling help              (transform)
#   --toggle-vim        flip VIM_MODE + emit fzf actions            (transform)
#   --vim-init          emit fzf actions for the current mode       (transform)
#   --key-escape        context sensitive Esc handler               (transform)
#   --confirm-wipe      two stage wipe confirmation                 (transform)
#   --capture-size      persist current preview geometry
#   --move-preview D    left|right|up|down|hidden                   (transform)
#   --resize-preview D  left|right|up|down                          (transform)
#   --batch-pin FILE    --batch-delete FILE   --wipe   --prune-cache
#   --doctor            environment diagnostics
#   --version   --help
#
# WHY NO `errexit`: `return 1` is used pervasively as ordinary control flow and
# errexit's inheritance rules inside command substitution and pipelines would
# silently truncate preview output. `nounset` + `pipefail` + explicit status
# checks are used instead.
#==============================================================================

set -o nounset -o pipefail
shopt -s nullglob extglob globskipdots
umask 077

# UTF-8 character semantics for display; byte-oriented reads select LC_ALL=C.
export LC_ALL=C.UTF-8

: "${HOME:?HOME is not set}"

#==============================================================================
# CONSTANTS / PATHS
#==============================================================================
readonly VERSION='4.3'

readonly XDG_DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
readonly XDG_CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
readonly XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"

readonly SETTINGS_DIR="$XDG_CONFIG_HOME/dusky/settings"
readonly USER_STATE_FILE="$SETTINGS_DIR/clipboard_state"
readonly STATE_LOCK_FILE="$SETTINGS_DIR/.clipboard_state.lock"
readonly BACKEND_LOCK_FILE="$SETTINGS_DIR/.clipboard_backend.lock"
readonly DB_ENV_FILE="$SETTINGS_DIR/cliphist_db_env"
readonly PINS_DIR="$XDG_DATA_HOME/rofi-cliphist/pins"

# Volatile store. XDG_RUNTIME_DIR is the canonical systemd managed per-user
# tmpfs (0700, wiped on logout) — strictly better than /dev/shm, which is world
# traversable. /dev/shm is used only when there is no session runtime dir at
# all (bare TTY); this is a capability branch, not a legacy shim.
if [[ -n ${XDG_RUNTIME_DIR:-} && -d ${XDG_RUNTIME_DIR:-} && -w ${XDG_RUNTIME_DIR:-} ]]; then
    readonly CACHE_DIR="$XDG_RUNTIME_DIR/cliphist-fzf"
elif [[ -d /dev/shm && -w /dev/shm ]]; then
    readonly CACHE_DIR="/dev/shm/cliphist-fzf-$UID"
else
    readonly CACHE_DIR="$XDG_CACHE_HOME/rofi-cliphist/images"
fi

readonly SEP=$'\x1f'                 # ASCII US: stripped from every payload
readonly TAB=$'\t'
readonly TMP_PREFIX='.clipfzf'       # single prefix => single cleanup glob

readonly ICON_PIN='󰐃'
readonly ICON_IMG='󰋩'
readonly ICON_BIN='󰏖'

# cliphist truncates `list` previews to -preview-width characters (default 100)
# BEFORE we ever see them, so the search index can never be wider than this
# number no matter what we do downstream. Keep list truncation aligned with it.
readonly CLIP_PREVIEW_WIDTH=480
readonly LIST_TRUNC=480
readonly PREVIEW_TEXT_LIMIT=50000
readonly CACHE_TTL_MIN=1440

_wipe_sec="${CLIPFZF_WIPE_ARM_SECONDS:-5}"
[[ $_wipe_sec == +([0-9]) && $((10#$_wipe_sec)) -gt 0 ]] || _wipe_sec=5
readonly WIPE_ARM_SECONDS="$((10#$_wipe_sec))"
unset -v _wipe_sec

readonly MARK_VIM='🅝'
readonly MARK_SEARCH='󰍉'
readonly LABEL_PREVIEW=' 󰈙 Preview '
readonly LABEL_HELP=' 󰌵 Help '
readonly PROMPT_NORMAL='  '
readonly PROMPT_VIM=" $MARK_VIM q:quit /:search > "
readonly PROMPT_SEARCH=" $MARK_SEARCH > "
readonly HEADER_WIPE=" 󰀦  Alt-W again within ${WIPE_ARM_SECONDS}s to WIPE THE ENTIRE HISTORY "

# Keys owned by vim normal mode. Declared in exactly ONE place so the
# bind / unbind / rebind sets can never drift out of sync.
readonly VIM_KEYS='j,k,g,G,J,K,v,V,q,/'

SELF=$(realpath -e -- "${BASH_SOURCE[0]}") || { printf 'cannot resolve self\n' >&2; exit 1; }
readonly SELF
readonly SCRIPT_NAME="${SELF##*/}"

# Export the resolved path and reference it as a plain "$VAR" so every fzf
# binding string stays pure 7-bit ASCII with zero action-argument metacharacters.
export CLIPFZF_SELF="$SELF"
# Expanded by fzf's child Bash, not while building the binding.
# shellcheck disable=SC2016
readonly SELF_REF='"$CLIPFZF_SELF"'

declare -a _TMPFILES=()
declare -A STATE=()
declare -A _UPDATES=()
_STATE_FD=''
_BACKEND_LOCK_FD=''
readonly SCRIPT_PID="$BASHPID"
SESSION_OWNED=0

# parse_item outputs. Globals (not namerefs) to avoid both the circular
# reference hazard of `local -n x=$1` and a subshell per item.
P_TYPE=''
P_ID=''
P_DB=''
P_GENERATION=''
DB_GENERATION=''

#==============================================================================
# DEFAULTS + VALIDATION TABLE
#==============================================================================
declare -rA STATE_DEFAULTS=(
    [PREVIEW_LAYOUT]='right,45%,wrap-word'
    [PREVIEW_LAST]='right,45%,wrap-word'
    [VIM_MODE]='false'
    [MAX_CLIP_ITEMS]='5000'
    [MAX_CLIP_AGE_DAYS]='7'
)

readonly LAYOUT_RE='^(hidden|(up|down|left|right),([0-9]{1,2})%(,[A-Za-z0-9_~%:+-]+)*)$'
readonly VISIBLE_LAYOUT_RE='^(up|down|left|right),([0-9]{1,2})%(.*)$'

#==============================================================================
# TINY HELPERS (fork-free wherever physically possible)
#==============================================================================
have() { command -v -- "$1" &>/dev/null; }              # builtin: zero forks
log_err() { printf '\e[31m[ERROR]\e[0m %s\n' "$*" >&2; }
is_uint() { [[ ${1:-} == +([0-9]) ]]; }                 # extglob, no regex engine
is_pin_hash() { [[ ${1:-} == +([[:xdigit:]]) && ${#1} -eq 16 ]]; }
kitty_purge() { printf '\033_Ga=d,d=A\033\134'; }

# Query-free Linux Wayland terminal family detection via env markers and /proc.
# Sets $REPLY to the detected family or ''.
detect_terminal_family() {
    local term="${TERM:-}" tprog="${TERM_PROGRAM:-}"
    local family='' comm stat pid depth=0

    if   [[ -n ${KITTY_WINDOW_ID:-}${KITTY_PID:-} || $term == *kitty* ]]; then family=kitty
    elif [[ $tprog == ghostty || -n ${GHOSTTY_RESOURCES_DIR:-}${GHOSTTY_BIN_DIR:-} \
            || $term == *ghostty* ]];                                     then family=ghostty
    elif [[ $tprog == WezTerm || -n ${WEZTERM_PANE:-}${WEZTERM_EXECUTABLE:-} ]]; then family=wezterm
    elif [[ $term == foot* || $tprog == foot ]];                          then family=foot
    elif [[ -n ${KONSOLE_VERSION:-}${KONSOLE_DBUS_SESSION:-} ]];          then family=konsole
    elif [[ -n ${ALACRITTY_WINDOW_ID:-}${ALACRITTY_SOCKET:-} || $term == alacritty* ]]; then family=alacritty
    elif [[ ${TERMINAL_NAME:-} == contour || -n ${CONTOUR_VERSION:-} ]];  then family=contour
    elif [[ $tprog == vscode ]];                                          then family=vscode
    elif [[ $term == *sixel* || $term == mlterm* || $term == yaft* ]];    then family=sixelterm
    fi

    if [[ -z $family ]]; then
        pid="$PPID"
        while is_uint "$pid" && (( pid > 1 && depth++ < 12 )); do
            [[ -r /proc/$pid/comm ]] || break
            IFS= read -r comm < "/proc/$pid/comm" || break
            case $comm in
                kitty)               family=kitty ;;
                ghostty)             family=ghostty ;;
                wezterm-gui|wezterm) family=wezterm ;;
                foot|footclient)     family=foot ;;
                konsole)             family=konsole ;;
                alacritty)           family=alacritty ;;
                contour)             family=contour ;;
                mlterm|yaft)         family=sixelterm ;;
            esac
            [[ -n $family ]] && break
            [[ -r /proc/$pid/stat ]] || break
            IFS= read -r stat < "/proc/$pid/stat" || break
            stat="${stat##*) }"; stat="${stat#* }"; stat="${stat%% *}"
            is_uint "$stat" || break
            pid="$stat"
        done
    fi

    REPLY="$family"
    return 0
}

uses_kitty_graphics() {
    case ${CLIPFZF_IMAGE_BACKEND:-auto} in
        icat|kitty-icat|placeholder|icat-placeholder|kitty|kitty-chafa) return 0 ;;
        auto)
            detect_terminal_family
            [[ $REPLY == kitty || $REPLY == ghostty ]]
            return ;;
        *) return 1 ;;
    esac
}

notify() {
    local title="$1" msg="${2:-}" urgency="${3:-normal}"
    have notify-send && notify-send -u "$urgency" -a Clipboard \
        -h string:x-canonical-private-synchronous:cliphist-fzf \
        -- "󰅍 $title" "$msg" 2>/dev/null
    [[ $urgency == critical ]] && log_err "$title${msg:+: $msg}"
    return 0
}

die() { notify "$1" "${2:-}" critical; exit 1; }

#==============================================================================
# SESSION / TEMP LIFECYCLE
#==============================================================================
# Every interactive run owns "$CACHE_DIR/session.<pid>.<rand>" and exports it to
# all children through CLIPFZF_SESSION. Nothing session scoped is written to a
# shared path, so concurrent invocations cannot clobber each other.
SESSION_DIR="${CLIPFZF_SESSION:-}"

ensure_private_dir() {
    [[ -d $1 && ! -L $1 && -O $1 ]] && return 0
    [[ -e $1 || -L $1 ]] && return 1
    mkdir -p -- "$1" 2>/dev/null || return 1
    [[ -d $1 && ! -L $1 && -O $1 ]]
}

setup_dirs() { ensure_private_dir "$PINS_DIR" && ensure_private_dir "$CACHE_DIR"; }

# Only accept session directories created by this script's current naming scheme.
if [[ -n $SESSION_DIR ]]; then
    [[ $SESSION_DIR == "$CACHE_DIR"/session.+([0-9]).+([[:alnum:]]) \
       && -d $SESSION_DIR && ! -L $SESSION_DIR && -O $SESSION_DIR ]] ||
        SESSION_DIR=''
fi

# new_tmp DIR TAG  ->  $REPLY
# Fork-free replacement for mktemp: `set -C` uses O_EXCL|O_CREAT, SRANDOM
# supplies 32 bits of kernel CSPRNG entropy, and umask 077 fixes the mode.
new_tmp() {
    local dir="$1" tag="$2" i
    ensure_private_dir "$dir" || return 1
    for ((i = 0; i < 16; i++)); do
        REPLY="$dir/$TMP_PREFIX-$tag-$BASHPID-$SRANDOM"
        set -C
        if : 2>/dev/null >"$REPLY"; then
            set +C
            _TMPFILES+=("$REPLY")
            return 0
        fi
        set +C
    done
    REPLY=''
    return 1
}

untrack_tmpfile() {
    local i
    for i in "${!_TMPFILES[@]}"; do
        [[ ${_TMPFILES[i]} == "$1" ]] && { unset '_TMPFILES[i]'; return 0; }
    done
    return 0
}

remove_tmpfile() {
    [[ -n ${1:-} ]] || return 0
    rm -f -- "$1" 2>/dev/null
    untrack_tmpfile "$1"
}

cleanup() {
    # A pipeline or command substitution must never clean up its parent's
    # temporary files or interactive session.
    [[ $BASHPID == "$SCRIPT_PID" ]] || return 0

    local tmp
    for tmp in "${_TMPFILES[@]}"; do
        [[ -n $tmp ]] && rm -f -- "$tmp" 2>/dev/null
    done

    if (( SESSION_OWNED )); then
        uses_kitty_graphics && kitty_purge
        [[ -n $SESSION_DIR && -d $SESSION_DIR ]] &&
            rm -rf -- "$SESSION_DIR" 2>/dev/null
    fi
    return 0
}
# EXIT covers INT/TERM as well, because those handlers `exit`, re-entering EXIT.
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap '' HUP          # a closing ephemeral terminal must not kill a mid-write

#==============================================================================
# STATE FILE I/O
#==============================================================================
# Concurrency model
# -----------------
#   readers : lock-free. `mv -f` (rename(2)) is atomic within a directory, so a
#             reader either sees the whole old file or the whole new file.
#   writers : MUST hold an exclusive flock for the *entire* read-modify-write.
#==============================================================================
state_lock() {
    [[ -n $_STATE_FD ]] && return 0
    ensure_private_dir "$SETTINGS_DIR" || return 1
    exec {_STATE_FD}<>"$STATE_LOCK_FILE" || { _STATE_FD=''; return 1; }
    flock -x -w 3 "$_STATE_FD" && return 0
    exec {_STATE_FD}>&-
    _STATE_FD=''
    return 1
}

state_unlock() {
    [[ -n $_STATE_FD ]] || return 0
    exec {_STATE_FD}>&-
    _STATE_FD=''
    return 0
}

# Populate STATE[] from defaults + file, validating every value. The settings
# file is parsed, never sourced.
state_load() {
    local key line val
    for key in "${!STATE_DEFAULTS[@]}"; do STATE["$key"]="${STATE_DEFAULTS[$key]}"; done
    if [[ -f $USER_STATE_FILE && ! -L $USER_STATE_FILE && -r $USER_STATE_FILE ]]; then
        while IFS= read -r line || [[ -n $line ]]; do
            [[ $line =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=[[:space:]]*(.*)$ ]] || continue
            key="${BASH_REMATCH[1]}"
            [[ -v STATE_DEFAULTS[$key] ]] || continue
            val="${BASH_REMATCH[2]}"
            if   [[ $val =~ ^\"([^\"]*)\" ]]; then val="${BASH_REMATCH[1]}"
            elif [[ $val =~ ^\'([^\']*)\' ]]; then val="${BASH_REMATCH[1]}"
            else val="${val%%[[:space:]]#*}"; val="${val%%[[:space:]]*}"
            fi
            STATE["$key"]="$val"
        done < "$USER_STATE_FILE"
    fi

    local layout edge pct rest

    for key in PREVIEW_LAYOUT PREVIEW_LAST; do
        layout="${STATE[$key]}"

        if [[ $key == PREVIEW_LAYOUT && $layout == hidden ]]; then
            continue
        fi

        if [[ $layout =~ $LAYOUT_RE && $layout =~ $VISIBLE_LAYOUT_RE ]]; then
            edge="${BASH_REMATCH[1]}"
            pct=$((10#${BASH_REMATCH[2]}))
            rest="${BASH_REMATCH[3]}"

            (( pct < 10 )) && pct=10
            (( pct > 90 )) && pct=90
            STATE["$key"]="$edge,$pct%$rest"
        else
            STATE["$key"]="${STATE_DEFAULTS[$key]}"
        fi
    done
    [[ ${STATE[VIM_MODE]} == true ]] || STATE[VIM_MODE]=false
    is_uint "${STATE[MAX_CLIP_ITEMS]}"    || STATE[MAX_CLIP_ITEMS]="${STATE_DEFAULTS[MAX_CLIP_ITEMS]}"
    is_uint "${STATE[MAX_CLIP_AGE_DAYS]}" || STATE[MAX_CLIP_AGE_DAYS]="${STATE_DEFAULTS[MAX_CLIP_AGE_DAYS]}"
    return 0
}

# Stage KEY VALUE pairs. Values are whitelisted so nothing can break the
# KEY="value" grammar.
state_stage() {
    local v
    while (( $# >= 2 )); do
        v="${2//[^[:alnum:]_,.:%~+ -]/}"
        _UPDATES["$1"]="$v"
        STATE["$1"]="$v"
        shift 2
    done
    return 0
}

# Rewrite the settings file preserving comments and key order. MUST be called
# with the state lock held.
state_flush() {
    (( ${#_UPDATES[@]} )) || return 0
    local tmp line key
    local -A seen=()
    new_tmp "$SETTINGS_DIR" state || return 1
    tmp="$REPLY"
    {
        if [[ -f $USER_STATE_FILE && ! -L $USER_STATE_FILE ]]; then
            while IFS= read -r line || [[ -n $line ]]; do
                if [[ $line =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*= ]]; then
                    key="${BASH_REMATCH[1]}"
                    if [[ -v _UPDATES[$key] ]]; then
                        [[ -v seen[$key] ]] && continue
                        seen["$key"]=1
                        printf '%s="%s"\n' "$key" "${_UPDATES[$key]}"
                        continue
                    fi
                fi
                printf '%s\n' "$line"
            done < "$USER_STATE_FILE"
        fi
        for key in "${!_UPDATES[@]}"; do
            [[ -v seen[$key] ]] || printf '%s="%s"\n' "$key" "${_UPDATES[$key]}"
        done
    } >"$tmp" || { remove_tmpfile "$tmp"; return 1; }

    if mv -f -- "$tmp" "$USER_STATE_FILE" 2>/dev/null; then
        untrack_tmpfile "$tmp"
        _UPDATES=()
        return 0
    fi
    remove_tmpfile "$tmp"
    return 1
}

# Convenience wrapper: one complete transaction.
state_set() {
    local rc=0
    state_lock || return 1
    state_load
    state_stage "$@"
    state_flush || rc=1
    state_unlock
    return $rc
}

seed_state_file() {
    [[ -e $USER_STATE_FILE || -L $USER_STATE_FILE ]] && return 0
    ensure_private_dir "$SETTINGS_DIR" || return 1
    local tmp
    new_tmp "$SETTINGS_DIR" seed || return 1
    tmp="$REPLY"
    {
        printf '%s\n' \
            '# =============================================================================' \
            '# CLIPBOARD MANAGER USER SETTINGS  (managed by terminal_clipboard.sh)' \
            '# =============================================================================' \
            '# fzf preview window layout: hidden | <right|left|up|down>,<10-90>%,<opts...>' \
            "PREVIEW_LAYOUT=\"${STATE_DEFAULTS[PREVIEW_LAYOUT]}\"" \
            '' \
            '# Last *visible* layout, restored when the pane is un-hidden' \
            "PREVIEW_LAST=\"${STATE_DEFAULTS[PREVIEW_LAST]}\"" \
            '' \
            '# Keybinding mode: "false" = standard, "true" = vim normal mode' \
            "VIM_MODE=\"${STATE_DEFAULTS[VIM_MODE]}\"" \
            '' \
            '# Reserved for external pruning; this menu does not enforce these limits' \
            "MAX_CLIP_ITEMS=\"${STATE_DEFAULTS[MAX_CLIP_ITEMS]}\"" \
            "MAX_CLIP_AGE_DAYS=\"${STATE_DEFAULTS[MAX_CLIP_AGE_DAYS]}\""
    } >"$tmp" || { remove_tmpfile "$tmp"; return 1; }
    # link(2) is O_EXCL by definition: never clobber a file another process
    # created between our -e test and now.
    local rc=0
    if ! ln -- "$tmp" "$USER_STATE_FILE" 2>/dev/null; then
        [[ -f $USER_STATE_FILE && ! -L $USER_STATE_FILE ]] || rc=1
    fi
    remove_tmpfile "$tmp"
    return "$rc"
}

#==============================================================================
# CLIPHIST BACKEND BINDING
#==============================================================================
init_backend_env() {
    # Hyprland / systemd may export a stale CLIPHIST_DB_PATH from a previous
    # persistence mode; the env file written by 390_clipboard_persistance.py is
    # authoritative. It is parsed, never sourced.
    unset -v CLIPHIST_DB_PATH
    local line val
    if [[ -f $DB_ENV_FILE && ! -L $DB_ENV_FILE && -r $DB_ENV_FILE ]]; then
        while IFS= read -r line || [[ -n $line ]]; do
            [[ $line =~ ^[[:space:]]*(export[[:space:]]+)?CLIPHIST_DB_PATH[[:space:]]*=[[:space:]]*(.*)$ ]] || continue
            val="${BASH_REMATCH[2]}"
            if   [[ $val =~ ^\"([^\"]*)\" ]]; then val="${BASH_REMATCH[1]}"
            elif [[ $val =~ ^\'([^\']*)\' ]]; then val="${BASH_REMATCH[1]}"
            else val="${val%%[[:space:]]#*}"; val="${val%%[[:space:]]*}"
            fi
            # Absolute paths only: a relative path would resolve against
            # whatever cwd the compositor happened to hand us.
            [[ $val == /?* ]] && CLIPHIST_DB_PATH="$val"
        done < "$DB_ENV_FILE"
    fi
    export CLIPHIST_DB_PATH="${CLIPHIST_DB_PATH:-$XDG_CACHE_HOME/cliphist/db}"
    # Widen the search index (cliphist truncates list previews itself).
    export CLIPHIST_PREVIEW_WIDTH="$CLIP_PREVIEW_WIDTH"
}

backend_mode_label() {
    if [[ $CLIPHIST_DB_PATH == "${XDG_RUNTIME_DIR:-/run/user/$UID}/cliphist.db" ]]; then
        REPLY=RAM
    else
        REPLY=DISK
    fi
}

# Resolve the backend while holding the switcher's shared lock, and retain it
# until the complete operation finishes. The interactive picker holds no lock
# while waiting for input, so storage can still be switched while it is open.
cmd_backend_path() { printf '%s\n' "$CLIPHIST_DB_PATH"; }

backend_command() {
    local rc=0 lock_mode=--shared
    ensure_private_dir "$SETTINGS_DIR" || return 1
    exec {_BACKEND_LOCK_FD}<>"$BACKEND_LOCK_FILE" || { _BACKEND_LOCK_FD=''; return 1; }
    # A wipe replaces the database. It must not interleave with readers between
    # validating a selected row and decoding that row.
    [[ $1 != cmd_wipe ]] || lock_mode=--exclusive
    if ! flock "$lock_mode" --timeout 15 "$_BACKEND_LOCK_FD"; then
        exec {_BACKEND_LOCK_FD}>&-
        _BACKEND_LOCK_FD=''
        log_err 'Timed out waiting for clipboard storage switch'
        return 1
    fi
    init_backend_env
    if [[ $1 == cmd_list && ! -e $CLIPHIST_DB_PATH ]]; then
        # cliphist creates a missing database on its first read. Initialize it
        # before assigning a generation to rows that concurrent stores may add.
        cliphist list &>/dev/null || :
    fi
    DB_GENERATION=$(stat -L --printf='%d:%i:%w' -- "$CLIPHIST_DB_PATH" 2>/dev/null) || DB_GENERATION=''
    export CLIPFZF_DB_GENERATION="$DB_GENERATION"
    "$@" || rc=$?
    exec {_BACKEND_LOCK_FD}>&-
    _BACKEND_LOCK_FD=''
    return "$rc"
}

# cliphist's stdin protocol is "<id>\t<anything>". A here-string costs zero
# forks, unlike `printf ... | cliphist`.
cliphist_decode() { cliphist decode <<< "$1$TAB"; }

cliphist_decode_to_file() {
    is_uint "$1" || return 1
    cliphist_decode "$1" >"$2" 2>/dev/null
}

# decode_entry_to_tmp ID DIR TAG -> $REPLY
decode_entry_to_tmp() {
    local id="$1" dir="$2" tag="${3:-dec}" tmp

    new_tmp "$dir" "$tag" || return 1
    tmp="$REPLY"

    if cliphist_decode_to_file "$id" "$tmp"; then
        REPLY="$tmp"
        return 0
    fi

    remove_tmpfile "$tmp"
    REPLY=''
    return 1
}

mime_from_file() { file --mime-type -b -- "$1" 2>/dev/null; }
describe_file()  { file -b -- "$1" 2>/dev/null; }
mime_is_image()  { [[ ${1:-} == image/* ]]; }

generate_hash_file() {
    local line
    # Hash stdin so b2sum's filename escaping cannot prefix the digest with
    # a backslash when an XDG path contains a backslash or newline.
    line=$(b2sum <"$1" 2>/dev/null) || return 1
    line="${line%% *}"
    printf '%s' "${line:0:16}"
}

# Split an fzf line into type, ID and optional backend identity without a subshell.
# Wire format (5 fields): display\x1ftype\x1fid\x1fdb\x1fgen
# Also accepts 3-field synthetic rows.
# Contract: outputs are reset on entry so a failed parse never leaks prior values.
parse_item() {
    local rest
    P_TYPE=''
    P_ID=''
    P_DB=''
    P_GENERATION=''
    rest="${1#*"$SEP"}"
    [[ $rest == "$1" ]] && return 1            # no separator => not our item
    P_TYPE="${rest%%"$SEP"*}"
    P_ID="${rest#*"$SEP"}"
    P_DB="${P_ID#*"$SEP"}"
    [[ $P_DB != "$P_ID" ]] || P_DB=''
    if [[ $P_DB == *"$SEP"* ]]; then
        P_GENERATION="${P_DB#*"$SEP"}"
        P_DB="${P_DB%%"$SEP"*}"
        P_GENERATION="${P_GENERATION%%"$SEP"*}"
    fi
    P_ID="${P_ID%%"$SEP"*}"
    case $P_TYPE in
        empty|error) return 0 ;;
        pin) is_pin_hash "$P_ID" || { P_TYPE=''; P_ID=''; return 1; } ;;
        txt|img|bin) is_uint "$P_ID" || { P_TYPE=''; P_ID=''; return 1; } ;;
        *) P_TYPE=''; P_ID=''; return 1 ;;
    esac
    return 0
}

validate_item_backend() {
    case $P_TYPE in
        txt|img|bin)
            if [[ ( -n $P_DB && $P_DB != "$CLIPHIST_DB_PATH" ) ||
                  ( -n $P_GENERATION && $P_GENERATION != "$DB_GENERATION" ) ]]; then
                notify 'Clipboard history changed' 'Reload with Ctrl-R before using this selection.' critical
                return 1
            fi
            ;;
    esac
    return 0
}

cmd_decode() {
    parse_item "$SEP""bin$SEP$1$SEP${2:-}$SEP${3:-}" || return 1
    validate_item_backend || return 1
    cliphist_decode "$P_ID"
}

# Validate the whole batch before any copy, pin, or deletion can take place.
validate_file_backend() {
    local line
    while IFS= read -r line || [[ -n $line ]]; do
        parse_item "$line" || continue
        validate_item_backend || return 1
    done <"$1"
}

#==============================================================================
# GEOMETRY CAPTURE
#==============================================================================
write_preview_size() {
    [[ -n $SESSION_DIR && -d $SESSION_DIR ]] || return 0
    [[ ! -e $SESSION_DIR/geom_disarm ]] || return 0

    local pc="${FZF_PREVIEW_COLUMNS:-0}" tc="${FZF_COLUMNS:-0}"
    local pl="${FZF_PREVIEW_LINES:-0}" tl="${FZF_LINES:-0}"
    local sample existing='' tmp

    is_uint "$pc" && is_uint "$tc" &&
        is_uint "$pl" && is_uint "$tl" || return 0

    pc=$((10#$pc))
    tc=$((10#$tc))
    pl=$((10#$pl))
    tl=$((10#$tl))

    (( tc > 0 && tl > 0 && pc > 0 && pl > 0 )) || return 0

    sample="$pc $tc $pl $tl"

    # Zero-fork steady-state fast path: skip temp/ln/mv when geometry is unchanged.
    if [[ -f $SESSION_DIR/preview_size && -f $SESSION_DIR/preview_first ]] &&
       IFS= read -r existing <"$SESSION_DIR/preview_size" 2>/dev/null &&
       [[ $existing == "$sample" ]]; then
        return 0
    fi

    new_tmp "$SESSION_DIR" geometry || return 0
    tmp="$REPLY"

    if ! printf '%s\n' "$sample" >"$tmp"; then
        remove_tmpfile "$tmp"
        return 0
    fi

    if [[ -e $SESSION_DIR/geom_disarm ]]; then
        remove_tmpfile "$tmp"
        return 0
    fi

    # Publish the first complete sample only if no first sample exists.
    if [[ ! -e $SESSION_DIR/preview_first ]]; then
        ln -- "$tmp" "$SESSION_DIR/preview_first" 2>/dev/null || :
    fi

    # Publish the latest complete sample by atomic rename.
    if mv -f -- "$tmp" "$SESSION_DIR/preview_size" 2>/dev/null; then
        untrack_tmpfile "$tmp"
    else
        remove_tmpfile "$tmp"
    fi
    return 0
}

disarm_geometry() {
    [[ -n $SESSION_DIR && -d $SESSION_DIR ]] || return 0

    # Publish disarm first. A concurrent geometry writer may still finish,
    # but persist_drag_resize will ignore its samples.
    : >"$SESSION_DIR/geom_disarm" 2>/dev/null || return 0
    rm -f -- "$SESSION_DIR/preview_first" \
        "$SESSION_DIR/preview_size" 2>/dev/null
    return 0
}

#==============================================================================
# TEXT PREVIEW
#==============================================================================
safe_print_text_file() {
    # Perl's core Encode module provides UTF-8 decoding without Python startup.
    # Bound raw input before decoding, normalization, and regex processing.
    perl - "$1" "${2:-0}" <<'PERL'
use strict;
use warnings;
use Encode qw(decode FB_DEFAULT);
use Errno qw(EINTR);

my ($path, $limit_arg) = @ARGV;
defined($limit_arg) && $limit_arg =~ /\A[0-9]+\z/
    or die "Invalid preview limit\n";

my $limit = 0 + $limit_arg;

open my $fh, '<:raw', $path
    or die "Cannot read text preview: $!\n";

# A UTF-8 character occupies at most four bytes. CRLF normalization uses at
# most two bytes per resulting character. Read enough to detect truncation
# without ever reading an unbounded line.
my $remaining = $limit ? 4 * ($limit + 1) : undef;
my $bytes = '';

while (!defined($remaining) || $remaining > 0) {
    my $want = 65536;
    $want = $remaining
        if defined($remaining) && $remaining < $want;

    my $chunk = '';
    my $count = sysread($fh, $chunk, $want);

    if (!defined($count)) {
        next if $! == EINTR;
        die "Cannot read text preview: $!\n";
    }
    last if $count == 0;

    $bytes .= $chunk;
    $remaining -= $count if defined($remaining);
}

close $fh or die "Cannot close text preview: $!\n";

# Invalid UTF-8 is replaced for display only; copying retains original bytes.
my $text = decode('UTF-8', $bytes, FB_DEFAULT);
$text =~ s/\r\n?/\n/g;

my $truncated = $limit && length($text) > $limit;
$text = substr($text, 0, $limit) if $truncated;

$text =~ s/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)//g;
$text =~ s/\x1bP[^\x1b]*\x1b\\//g;
$text =~ s/\x1b\[[0-?]*[ -\/]*[@-~]//g;
$text =~ s/\x1b[ -~]//g;
$text =~ s/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/ /g;

$text .= "\n" unless $text =~ /\n\z/;

binmode STDOUT, ':encoding(UTF-8)'
    or die "Cannot configure preview output: $!\n";
print STDOUT $text or die "Cannot write text preview: $!\n";
close STDOUT or die "Cannot finish text preview: $!\n";

exit($truncated ? 10 : 0);
PERL
}

# Sniff syntax language from the first non-blank line within the leading 256
# bytes so bat is invoked only for structured formats. -> $REPLY
guess_language_file() {
    local path="$1" buf='' line='' first=''
    LC_ALL=C IFS= read -r -d '' -N 256 buf <"$path" 2>/dev/null || :
    while IFS= read -r line || [[ -n $line ]]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        if [[ -n $line ]]; then
            first="$line"
            break
        fi
    done <<<"$buf"

    case $first in
        '#!'*bash*|'#!'*/sh*|'#!'*zsh*|'#!'*dash*) REPLY=bash ;;
        '#!'*python*)                              REPLY=python ;;
        '{'*|'[{'*|'["'*)                         REPLY=json ;;
        '<?xml'*|'<!DOCTYPE'*|'<html'*|'<svg'*)    REPLY=xml ;;
        'diff --git'*|'--- '*|'+++ '*|'@@ '*)      REPLY='diff' ;;
        '---'|'---'[[:space:]]*)                   REPLY=yaml ;;
        '['*']')                                   REPLY=ini ;;
        'SELECT '*|'select '*|'INSERT '*)          REPLY=sql ;;
        *)                                         REPLY=txt ;;
    esac
    return 0
}

# Rely on fzf's native grapheme/word-aware wrap-word (with --preview-wrap-sign='')
# rather than pre-folding bytes with GNU fold. Stream plain text directly from
# Perl to stdout; pipe into bat only when syntax highlighting applies.
render_text_preview() {
    local path="$1" max="${2:-0}" language status=0
    local -a pipe_st=()

    guess_language_file "$path"
    language="$REPLY"

    if [[ $language != txt ]] && have bat; then
        safe_print_text_file "$path" "$max" 2>/dev/null |
            bat --no-config --style=plain --color=always --paging=never \
                --wrap=never --language="$language" - 2>/dev/null
        pipe_st=("${PIPESTATUS[@]}")
        status=${pipe_st[0]}
        if (( pipe_st[1] != 0 )) && (( status == 0 || status == 10 )); then
            safe_print_text_file "$path" "$max" 2>/dev/null
            status=$?
        fi
    else
        safe_print_text_file "$path" "$max" 2>/dev/null
        status=$?
    fi

    if (( status != 0 && status != 10 )); then
        return 1
    fi

    if (( status == 10 )); then
        printf '\n\e[2m[… truncated …]\e[0m\n'
    fi
    return 0
}

#==============================================================================
# IMAGE HANDLING
#==============================================================================
# Include the database path and observable file generation in the cache key.
# A bare cliphist ID is not globally unique: IDs can be reused after database
# recreation, and different databases can contain different payloads under the same ID.
image_cache_key() {
    local metadata line

    metadata=$(stat -L --printf='%d:%i:%s:%y:%z' \
        -- "$CLIPHIST_DB_PATH" 2>/dev/null) || return 1

    line=$(
        printf '%s\0%s\0' "$CLIPHIST_DB_PATH" "$metadata" |
            b2sum --length=256
    ) || return 1

    REPLY="${line%% *}"
    [[ $REPLY == +([[:xdigit:]]) && ${#REPLY} -eq 64 ]]
}

find_cached_image() {
    local path="$CACHE_DIR/img-$1-$2.img"
    if [[ -f $path && ! -L $path && -s $path ]]; then
        REPLY="$path"
        return 0
    fi
    REPLY=''
    return 1
}

# cache_image ID -> $REPLY
# If the database changes during decoding, return the valid temporary decode
# without publishing it under an obsolete cache key.
cache_image() {
    local id="$1" before='' after='' tmp mime path

    is_uint "$id" || return 1

    if image_cache_key; then
        before="$REPLY"
        find_cached_image "$before" "$id" && return 0
    fi

    decode_entry_to_tmp "$id" "$CACHE_DIR" img || return 1
    tmp="$REPLY"

    mime=$(mime_from_file "$tmp") || {
        remove_tmpfile "$tmp"
        REPLY=''
        return 1
    }
    mime_is_image "$mime" || {
        remove_tmpfile "$tmp"
        REPLY=''
        return 1
    }

    if [[ -n $before ]] && image_cache_key; then
        after="$REPLY"
        if [[ $before == "$after" ]]; then
            path="$CACHE_DIR/img-$before-$id.img"
            if mv -f -- "$tmp" "$path" 2>/dev/null; then
                untrack_tmpfile "$tmp"
                REPLY="$path"
                return 0
            fi
        fi
    fi

    # Still useful even when caching is unavailable. It remains tracked and
    # will be removed by this process's EXIT cleanup.
    REPLY="$tmp"
    return 0
}

#------------------------------------------------------------------------------
# display_image IMG
#------------------------------------------------------------------------------
# fzf captures preview stdout. Never probe /dev/tty: a renderer could consume
# keyboard input or terminal replies intended for fzf. Select the protocol from
# the environment/ancestor process, then use a static fallback chain.
# chafa requires an explicit format and --probe off; kitten --scale-up is a
# boolean flag, so omitting it keeps its default.
#------------------------------------------------------------------------------
display_image() {
    local img="$1"
    local cols="${FZF_PREVIEW_COLUMNS:-40}" rows="${FZF_PREVIEW_LINES:-20}"
    local top="${FZF_PREVIEW_TOP:-0}" left="${FZF_PREVIEW_LEFT:-0}"
    local want="${CLIPFZF_IMAGE_BACKEND:-auto}"
    local family='' proto pad off
    local -a chain=() cmd=()

    [[ -f $img && -s $img ]] || { printf '\e[31mImage not available\e[0m\n'; return 1; }

    # cmd_preview emits one description line and one blank line.
    off="${CLIPFZF_IMAGE_ROW_OFFSET:-2}"
    is_uint "$off"  || off=2
    is_uint "$top"  || top=0
    is_uint "$left" || left=0
    is_uint "$cols" || cols=40
    is_uint "$rows" || rows=20

    # Normalize before arithmetic; leading zeroes must not imply octal.
    off=$((10#$off))
    top=$((10#$top))
    left=$((10#$left))
    cols=$((10#$cols))
    rows=$((10#$rows))
    (( rows = rows - off - 2 ))            # 2 lines of bottom slack
    (( rows < 2 )) && rows=2
    (( cols = cols > 4 ? cols - 4 : 2 ))

    #--- 1. terminal family — environment markers & /proc, zero escape queries --
    if [[ $want == auto ]]; then
        detect_terminal_family
        family="$REPLY"

        case $family in
            kitty)                               want=icat   ;;  # kitten, absolute place
            ghostty)                             want=kitty  ;;  # kitty proto; no sixel/iterm
            wezterm)                             want=iterm  ;;  # iTerm2 inline images
            foot|konsole|contour|vscode|sixelterm)
                                                 want=sixels ;;
            alacritty|*)                         want=symbols ;; # Alacritty lacks sixel/kitty
        esac
    fi

    #--- 2. normalise the override vocabulary ---------------------------------
    case $want in
        icat|kitty-icat)              want=icat ;;
        placeholder|icat-placeholder) want=placeholder ;;
        kitty|kitty-chafa)            want=kitty ;;
        iterm|iterm2)                 want=iterm ;;
        sixel|sixels)                 want=sixels ;;
        symbols|ansi|blocks|chafa)    want=symbols ;;
        none|off|disabled)            want=none ;;
        *)                            want=symbols ;;
    esac

    # Absolute cell placement is meaningless inside a multiplexer pane, so route
    # icat through chafa's relative kitty output, which honours --passthrough.
    [[ -n ${TMUX:-}${STY:-} && ( $want == icat || $want == placeholder ) ]] && want=kitty

    #--- 3. static degradation chain ------------------------------------------
    case $want in
        icat)        chain=(icat kitty symbols) ;;
        placeholder) chain=(placeholder kitty symbols) ;;
        kitty)       chain=(kitty symbols) ;;
        iterm)       chain=(iterm symbols) ;;
        sixels)      chain=(sixels symbols) ;;
        symbols)     chain=(symbols) ;;
        none)        chain=() ;;
    esac

    printf -v pad '%*s' "$rows" ''
    pad="${pad// /$'\n'}"                   # exactly $rows newlines, fork-free

    for proto in "${chain[@]}"; do
        case $proto in
            icat|placeholder)
                have kitten || continue
                kitty_purge
                cmd=(kitten icat --clear --stdin=no --transfer-mode=memory)
                if [[ $proto == placeholder ]]; then
                    cmd+=(--unicode-placeholder --place="${cols}x${rows}@0x0")
                else
                    cmd+=(--place="${cols}x${rows}@${left}x$((top + off))")
                fi
                "${cmd[@]}" -- "$img" 2>/dev/null || continue
                [[ $proto == icat ]] && printf '%s' "$pad"
                return 0 ;;

            kitty|iterm|sixels|symbols)
                have chafa || continue
                cmd=(chafa --format "$proto" --size "${cols}x${rows}"
                     --animate off --polite on --probe off --relative off)
                if   [[ -n ${TMUX:-} ]]; then cmd+=(--passthrough tmux)
                elif [[ -n ${STY:-} ]];  then cmd+=(--passthrough screen)
                fi
                case $proto in
                    kitty)   kitty_purge ;;
                    sixels)  cmd+=(--dither=ordered --dither-grain=1x1) ;;
                    symbols) case ${COLORTERM:-} in
                                 truecolor|24bit) cmd+=(--colors full) ;;
                                 *)               cmd+=(--colors 256)  ;;
                             esac ;;
                esac
                "${cmd[@]}" -- "$img" 2>/dev/null || continue
                printf '\n'          # close the graphics block for fzf
                return 0 ;;
        esac
    done

    [[ $want == none ]] && return 0
    printf '\e[33mNo usable image backend (install chafa).\e[0m\n'
    printf '\e[2mDetected: %s · tried: %s\e[0m\n' "${family:-unknown}" "${chain[*]:-none}"
    printf '\e[2mOverride: CLIPFZF_IMAGE_BACKEND=icat|placeholder|kitty|iterm|sixels|symbols|none\e[0m\n'
    return 1
}

#==============================================================================
# COPY PATHS
#==============================================================================
# The ordinary clipboard is required. PRIMARY is best-effort because not every
# compositor/session supports that selection protocol.
wl_put() {
    local mime="$1" path="$2"

    wl_copy_without_lock --type "$mime" <"$path" || return 1

    if ! wl_copy_without_lock --primary --type "$mime" <"$path" 2>/dev/null; then
        notify 'Copied to clipboard' 'PRIMARY selection could not be updated.'
    fi
    return 0
}

wl_copy_without_lock() {
    # wl-copy forks a long-lived selection owner. It must not inherit the
    # switch lock; the parent still holds it until copying has completed.
    if [[ -n $_BACKEND_LOCK_FD ]]; then
        wl-copy "$@" {_BACKEND_LOCK_FD}>&-
    else
        wl-copy "$@"
    fi
}

copy_text_entry() {
    local tmp rc

    decode_entry_to_tmp "$1" "$CACHE_DIR" cp || return 1
    tmp="$REPLY"

    wl_put_text_file "$tmp"
    rc=$?
    remove_tmpfile "$tmp"
    return "$rc"
}

wl_put_text_file() {
    # Empty text entries / pins report inode/x-empty; charset=binary under file.
    if [[ ! -s $1 ]]; then
        wl_put 'text/plain;charset=utf-8' "$1"
        return $?
    fi
    local mime
    # The list is truncated: a binary marker may lie beyond its preview width.
    # Verify the actual payload before advertising it as UTF-8 text.
    mime=$(file --mime -b -- "$1" 2>/dev/null) || return 1
    if [[ $mime == *'charset=binary'* ]]; then
        wl_put "${mime%%;*}" "$1"
    else
        wl_put 'text/plain;charset=utf-8' "$1"
    fi
}

copy_binary_entry() {
    local tmp mime rc

    decode_entry_to_tmp "$1" "$CACHE_DIR" cp || return 1
    tmp="$REPLY"

    mime=$(mime_from_file "$tmp") || {
        remove_tmpfile "$tmp"
        return 1
    }

    wl_put "${mime:-application/octet-stream}" "$tmp"
    rc=$?
    remove_tmpfile "$tmp"
    return "$rc"
}

cmd_copy_single() {
    local path

    case $1 in
        pin)
            is_pin_hash "$2" || return 1
            path="$PINS_DIR/$2.pin"
            [[ -f $path && ! -L $path && -r $path ]] || return 1
            wl_put_text_file "$path"
            ;;
        img|bin)
            # The list's image classification is heuristic. Determine the MIME
            # type from the actual payload when copying either binary class.
            copy_binary_entry "$2"
            ;;
        txt)
            copy_text_entry "$2"
            ;;
        *)
            return 1
            ;;
    esac
}

cmd_batch_copy() {
    local item tmp='' part='' last_byte encoding rc=0
    local n_text=0 n_other=0 last_t='' last_i=''

    for item in "$@"; do
        parse_item "$item" || continue
        validate_item_backend || return 1
    done

    # The usual Enter action selects one item. Copy its original bytes directly
    # rather than decoding, concatenating and deleting multiple temporary files.
    if (( $# == 1 )); then
        parse_item "$1" || return 1
        case $P_TYPE in empty|error) return 0 ;; esac
        cmd_copy_single "$P_TYPE" "$P_ID" && return 0
        notify 'Copy failed' 'The clipboard could not be updated.' critical
        return 1
    fi

    new_tmp "$CACHE_DIR" batch || return 1
    tmp="$REPLY"

    for item in "$@"; do
        parse_item "$item" || continue

        case $P_TYPE in
            txt|pin)
                # Prepare each complete payload separately. A failed decode
                # must never leave partial bytes in the combined clipboard.
                if [[ $P_TYPE == txt ]]; then
                    if ! decode_entry_to_tmp "$P_ID" "$CACHE_DIR" part; then
                        rc=1
                        break
                    fi
                    part="$REPLY"
                else
                    if [[ ! -f $PINS_DIR/$P_ID.pin ||
                          -L $PINS_DIR/$P_ID.pin ||
                          ! -r $PINS_DIR/$P_ID.pin ]]; then
                        rc=1
                        break
                    fi

                    if ! new_tmp "$CACHE_DIR" part; then
                        rc=1
                        break
                    fi
                    part="$REPLY"

                    if ! cp -- "$PINS_DIR/$P_ID.pin" "$part"; then
                        rc=1
                        break
                    fi
                fi

                if [[ -s $part ]]; then
                    encoding=$(file --mime-encoding -b -- "$part" 2>/dev/null) || { rc=1; break; }
                    if [[ $encoding == binary ]]; then
                        last_t="$P_TYPE"
                        [[ $last_t != txt ]] || last_t=bin
                        last_i="$P_ID"
                        (( ++n_other ))
                        remove_tmpfile "$part"
                        part=''
                        continue
                    fi

                    if [[ -s $tmp ]]; then
                        last_byte=$(tail -c 1 -- "$tmp") || {
                            rc=1
                            break
                        }
                        if [[ -n $last_byte ]]; then
                            printf '\n' >>"$tmp" || {
                                rc=1
                                break
                            }
                        fi
                    fi

                    cat -- "$part" >>"$tmp" || {
                        rc=1
                        break
                    }
                fi

                remove_tmpfile "$part"
                part=''
                (( ++n_text ))
                ;;
            img|bin)
                last_t="$P_TYPE"
                last_i="$P_ID"
                (( ++n_other ))
                ;;
            *)
                continue
                ;;
        esac
    done

    [[ -z $part ]] || remove_tmpfile "$part"

    if (( rc != 0 )); then
        remove_tmpfile "$tmp"
        notify 'Copy failed' \
            'A selected entry could not be read completely; nothing was copied.' critical
        return 1
    fi

    if (( n_text > 0 )); then
        wl_put 'text/plain;charset=utf-8' "$tmp"
        rc=$?
        if (( rc == 0 && n_other > 0 )); then
            notify 'Mixed selection' \
                'Images/binaries skipped — copied concatenated text.'
        fi
    elif (( n_other > 0 )); then
        cmd_copy_single "$last_t" "$last_i"
        rc=$?
        if (( rc == 0 && n_other > 1 )); then
            notify 'Multiple binaries' \
                'Cannot merge — copied the last selected item.'
        fi
    fi

    remove_tmpfile "$tmp"

    if (( rc != 0 )); then
        notify 'Copy failed' 'The clipboard could not be updated.' critical
    fi
    return "$rc"
}

#==============================================================================
# LIST GENERATION  (5-field wire format: display\x1ftype\x1fid\x1fdb\x1fgen)
#==============================================================================
cmd_list() {
    local n=0 preview pins_tmp pins_rc pin hash content _mtime
    local -a st=()
    local -a pin_paths=("$PINS_DIR"/*.pin)

    # The reload event and wipe confirmation use this snapshot for the label and validation.
    if [[ -n $SESSION_DIR ]]; then
        local snapshot mode
        backend_mode_label
        mode="$REPLY"
        new_tmp "$SESSION_DIR" backend || return 1
        snapshot="$REPLY"
        printf '%s\n%s\n%s\n' "$CLIPHIST_DB_PATH" "$mode" "$DB_GENERATION" >"$snapshot" &&
            mv -f -- "$snapshot" "$SESSION_DIR/list_backend" || return 1
        untrack_tmpfile "$snapshot"
    fi

    # Empty pins directory: no interpreter, sorting, or temporary-file work.
    if (( ${#pin_paths[@]} )); then
        new_tmp "$CACHE_DIR" pinlist || {
            printf '  (cannot prepare clipboard list)%s%s%s%s%s\n' \
                "$SEP" error "$SEP" "$SEP" "$SEP"
            return 0
        }
        pins_tmp="$REPLY"

        # Bash performs bounded reads only. All content substitutions happen
        # in one gawk process.
        {
            while IFS="$TAB" read -r -d '' _mtime pin; do
                [[ -f $pin && ! -L $pin && -r $pin ]] || continue

                hash="${pin##*/}"
                hash="${hash%.pin}"
                is_pin_hash "$hash" || continue

                content=''
                {
                    IFS= read -r -d '' -N "$LIST_TRUNC" content <"$pin"
                } 2>/dev/null || :

                printf '%s%s%s\0' "$hash" "$SEP" "$content" || exit 1
            done < <(
                find "$PINS_DIR" -maxdepth 1 -type f -name '*.pin' \
                    -printf '%T@\t%p\0' 2>/dev/null |
                    sort -z -rn
            )
        } | LC_ALL=C.UTF-8 gawk \
            -v sep="$SEP" -v icon_pin="$ICON_PIN" '
            BEGIN { RS = "\000" }
            {
                p = index($0, sep)
                if (!p) next

                hash = substr($0, 1, p - 1)
                preview = substr($0, p + 1)

                gsub(/[[:cntrl:]]/, " ", preview)
                gsub(/ +/, " ", preview)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", preview)

                if (preview == "") preview = "[Whitespace]"

                printf "%s %s%s%s%s%s%s%s%s%s\n", \
                    icon_pin, preview, sep, "pin", sep, hash, sep, "", sep, ""
            }
        ' >"$pins_tmp"
        pins_rc=$?

        if (( pins_rc == 0 )); then
            while IFS= read -r preview; do
                printf '%s\n' "$preview"
                ((++n))
            done <"$pins_tmp"
        else
            printf '  (pinned entries unavailable)%s%s%s%s%s\n' \
                "$SEP" error "$SEP" "$SEP" "$SEP"
            ((++n))
        fi

        remove_tmpfile "$pins_tmp"
    fi

    cliphist list 2>/dev/null | LC_ALL=C.UTF-8 gawk \
        -v icon_img="$ICON_IMG" -v icon_bin="$ICON_BIN" \
        -v sep="$SEP" -v max_len="$LIST_TRUNC" '
        BEGIN {
            FS = "\t"
            n = 0
            db = ENVIRON["CLIPHIST_DB_PATH"]
            generation = ENVIRON["CLIPFZF_DB_GENERATION"]
            nk = split("png:PNG jpeg:JPG jpg:JPG gif:GIF webp:WebP bmp:BMP " \
                       "tiff:TIFF svg:SVG avif:AVIF heic:HEIF heif:HEIF " \
                       "jxl:JXL ico:ICO pnm:PNM ppm:PNM pgm:PNM pbm:PNM " \
                       "tga:TGA qoi:QOI", kv, " ")
            for (i = 1; i <= nk; i++) {
                p = index(kv[i], ":")
                img_fmt[substr(kv[i], 1, p - 1)] = substr(kv[i], p + 1)
            }
        }
        NF < 2 { next }
        $1 !~ /^[0-9]+$/ { next }
        {
            id = $1
            content = $0
            sub(/^[^\t]*\t/, "", content)
            ++n

            # cliphist can emit unrecognized binary payloads verbatim rather
            # than using its image-description marker. A NUL cannot occur in
            # ordinary text; retain the binary copy/preview path for it.
            if (index(content, "\000")) {
                printf "%s Binary%s%s%s%s%s%s%s%s\n", \
                    icon_bin, sep, "bin", sep, id, sep, db, sep, generation
                next
            }

            if (content ~ /^\[\[[[:space:]]*binary data/) {
                lc = tolower(content); dims = ""; fmt = ""
                if (match(content, /[0-9]+[xX][0-9]+/)) {
                    dims = substr(content, RSTART, RLENGTH)
                    gsub(/[xX]/, "×", dims)
                }
                nt = split(lc, toks, /[^a-z0-9]+/)
                for (i = 1; i <= nt; i++) {
                    if (toks[i] in img_fmt) {
                        fmt = img_fmt[toks[i]]
                        break
                    }
                }
                if (dims != "" || fmt != "") {
                    info = (dims != "" && fmt != "") \
                        ? dims " " fmt : (dims != "" ? dims : fmt)
                    printf "\033[36m%s %s\033[0m%s%s%s%s%s%s%s%s\n", \
                        icon_img, info, sep, "img", sep, id, sep, db, sep, generation
                    next
                }
                info = content
                sub(/^\[\[[[:space:]]*binary data[[:space:]]*/, "", info)
                sub(/[[:space:]]*\]\]$/, "", info)
                gsub(/[[:cntrl:]]/, " ", info)
                gsub(/  +/, " ", info)
                gsub(/^ +| +$/, "", info)
                if (info == "") info = "Binary"
                if (length(info) > max_len) info = substr(info, 1, max_len)
                printf "%s %s%s%s%s%s%s%s%s%s\n", \
                    icon_bin, info, sep, "bin", sep, id, sep, db, sep, generation
                next
            }

            gsub(/[[:cntrl:]]/, " ", content)
            gsub(/  +/, " ", content)
            gsub(/^ +| +$/, "", content)
            if (content == "") content = "[Whitespace]"
            if (length(content) > max_len) content = substr(content, 1, max_len)
            printf "%s%s%s%s%s%s%s%s%s\n", \
                content, sep, "txt", sep, id, sep, db, sep, generation
        }
        END { exit (n > 0 ? 0 : 20) }'
    st=("${PIPESTATUS[@]}")

    if (( st[0] != 0 )); then
        if [[ ! -e $CLIPHIST_DB_PATH && ! -L $CLIPHIST_DB_PATH ]] &&
            have cliphist; then
            (( n > 0 )) ||
                printf '  (clipboard empty)%s%s%s%s%s\n' \
                    "$SEP" empty "$SEP" "$SEP" "$SEP"
        else
            printf '  (clipboard backend unavailable)%s%s%s%s%s\n' \
                "$SEP" error "$SEP" "$SEP" "$SEP"
        fi
    elif (( st[1] != 0 && st[1] != 20 )); then
        printf '  (clipboard list processing failed)%s%s%s%s%s\n' \
            "$SEP" error "$SEP" "$SEP" "$SEP"
    elif (( st[1] == 20 && n == 0 )); then
        printf '  (clipboard empty)%s%s%s%s%s\n' \
            "$SEP" empty "$SEP" "$SEP" "$SEP"
    fi
    return 0
}

#==============================================================================
# LAYOUT MUTATION  (synchronous transform callbacks)
#==============================================================================
cmd_move_preview() {
    local dir="${1:-}" cur last base pct rest next

    case $dir in
        left|right|up|down|hidden) ;;
        *) return 0 ;;
    esac

    state_lock || {
        printf 'bell'
        return 0
    }
    state_load

    cur="${STATE[PREVIEW_LAYOUT]}"
    last="${STATE[PREVIEW_LAST]}"
    base="$cur"
    [[ $base == hidden ]] && base="$last"

    if [[ $base =~ $VISIBLE_LAYOUT_RE ]]; then
        pct="${BASH_REMATCH[2]}"
        rest="${BASH_REMATCH[3]}"
    else
        pct=45
        rest=',wrap-word'
    fi

    if [[ $dir == hidden ]]; then
        if [[ $cur == hidden ]]; then
            next="$last"
        else
            next=hidden
        fi
    else
        next="$dir,$pct%$rest"
    fi

    state_stage PREVIEW_LAYOUT "$next"
    [[ $next == hidden ]] || state_stage PREVIEW_LAST "$next"

    if ! state_flush; then
        state_unlock
        printf 'bell'
        return 0
    fi

    state_unlock
    disarm_geometry
    printf 'change-preview-window(%s)+refresh-preview' "$next"
}

cmd_resize_preview() {
    local dir="${1:-}" cur pct rest edge new next

    case $dir in
        left|right|up|down) ;;
        *) return 0 ;;
    esac

    state_lock || {
        printf 'bell'
        return 0
    }
    state_load
    cur="${STATE[PREVIEW_LAYOUT]}"

    if [[ $cur == hidden ]] || ! [[ $cur =~ $VISIBLE_LAYOUT_RE ]]; then
        state_unlock
        return 0
    fi

    edge="${BASH_REMATCH[1]}"
    pct="${BASH_REMATCH[2]}"
    rest="${BASH_REMATCH[3]}"
    new=$pct

    case "$edge:$dir" in
        right:left|left:right|up:down|down:up) (( new += 5 )) ;;
        right:right|left:left|up:up|down:down) (( new -= 5 )) ;;
        *)
            state_unlock
            return 0
            ;;
    esac

    (( new < 10 )) && new=10
    (( new > 90 )) && new=90

    if (( new == pct )); then
        state_unlock
        printf 'bell'
        return 0
    fi

    next="$edge,$new%$rest"
    state_stage PREVIEW_LAYOUT "$next" PREVIEW_LAST "$next"

    if ! state_flush; then
        state_unlock
        printf 'bell'
        return 0
    fi

    state_unlock
    disarm_geometry
    printf 'change-preview-window(%s)+refresh-preview' "$next"
}

#==============================================================================
# MODE TOGGLES — emitted as fzf action strings (transform)
#==============================================================================
# Single fzf process, single binding table. Only refresh the preview pane when
# the help overlay is visible so switching modes never redraws clipboard items.
emit_vim_actions() {
    local refresh=''
    [[ ${FZF_PREVIEW_LABEL-} == *Help* ]] && refresh='+refresh-preview'
    if [[ $1 == true ]]; then
        printf 'rebind(%s)+hide-input+change-prompt(%s)+change-header(%s)%s' \
            "$VIM_KEYS" "$PROMPT_VIM" "$PROMPT_VIM" "$refresh"
    else
        printf 'unbind(%s)+show-input+enable-search+change-header()+change-prompt(%s)%s' \
            "$VIM_KEYS" "$PROMPT_NORMAL" "$refresh"
    fi
}

cmd_vim_init() { state_load; emit_vim_actions "${STATE[VIM_MODE]}"; }

cmd_toggle_vim() {
    local next=true

    state_lock || {
        printf 'bell'
        return 0
    }
    state_load

    [[ ${STATE[VIM_MODE]} == true ]] && next=false
    state_stage VIM_MODE "$next"

    if ! state_flush; then
        state_unlock
        printf 'bell'
        return 0
    fi

    state_unlock
    emit_vim_actions "$next"
}

cmd_key_escape() {
    if [[ ${FZF_PROMPT-} == *"$MARK_SEARCH"* ]]; then
        emit_vim_actions true                       # search -> vim normal
    elif [[ ${FZF_INPUT_STATE-} == hidden || ${FZF_PROMPT-} == *"$MARK_VIM"* ]]; then
        printf 'ignore'                             # vim normal: Esc is a no-op
    else
        printf 'abort'
    fi
}

# Help overlay state lives in fzf itself (FZF_PREVIEW_LABEL), never in a
# sentinel file, so a crashed session cannot leave the next run stuck in help.
cmd_toggle_help() {
    if [[ ${FZF_PREVIEW_LABEL-} == *Help* ]]; then
        printf 'change-preview(%s --preview {2} {3} {4} {5})+change-preview-label(%s)' "$SELF_REF" "$LABEL_PREVIEW"
    else
        printf 'change-preview(%s --help-pane)+change-preview-label(%s)' "$SELF_REF" "$LABEL_HELP"
    fi
}

current_border_label() {
    local mode='' _db=''
    if [[ -n $SESSION_DIR && -f $SESSION_DIR/list_backend ]]; then
        { IFS= read -r _db; IFS= read -r mode; } <"$SESSION_DIR/list_backend" 2>/dev/null || mode=''
    fi
    if [[ $mode != RAM && $mode != DISK ]]; then
        backend_mode_label
        mode="$REPLY"
    fi
    local label="${CLIPFZF_BORDER_MAIN:-}"
    label="${label/\[RAM\]/[$mode]}"
    label="${label/\[DISK\]/[$mode]}"
    REPLY="$label"
}

# Two-stage arm/fire wipe confirmation with a self-clearing background timer.
cmd_confirm_wipe() {
    local f='' armed=0 now t label restore_cmd
    printf -v now '%(%s)T' -1
    if [[ -n $SESSION_DIR ]]; then
        f="$SESSION_DIR/wipe_armed"
        if [[ -f $f ]] && read -r t <"$f" 2>/dev/null && is_uint "$t" \
           && (( now >= t && now - t <= WIPE_ARM_SECONDS )); then
            armed=1
        fi
    fi
    if (( armed )); then
        rm -f -- "$f" 2>/dev/null
        current_border_label
        label="$REPLY"
        printf 'bg-cancel+execute-silent(%s --wipe)+reload-sync(%s --list)+clear-multi+change-border-label(%s)' \
               "$SELF_REF" "$SELF_REF" "$label"
    else
        [[ -n $SESSION_DIR ]] && printf '%s\n' "$now" >"$f" 2>/dev/null
        # shellcheck disable=SC2016
        printf -v restore_cmd \
            'sleep %d; [[ -n ${CLIPFZF_SESSION:-} ]] && rm -f -- "$CLIPFZF_SESSION/wipe_armed" 2>/dev/null; mode=""; [[ -n ${CLIPFZF_SESSION:-} && -f $CLIPFZF_SESSION/list_backend ]] && { IFS= read -r _db; IFS= read -r mode; } <"$CLIPFZF_SESSION/list_backend" 2>/dev/null || :; label=${CLIPFZF_BORDER_MAIN:-}; if [[ $mode == RAM || $mode == DISK ]]; then label=${label/\[RAM\]/[$mode]}; label=${label/\[DISK\]/[$mode]}; fi; printf "%%s" "$label"' \
            "$WIPE_ARM_SECONDS"
        printf 'change-border-label(%s)+bell+bg-cancel+bg-transform-border-label(%s)' \
               "$HEADER_WIPE" "$restore_cmd"
    fi
}

cmd_help_pane() {
    write_preview_size
    uses_kitty_graphics && kitty_purge
    state_load
    local k=$'\e[33m' c=$'\e[36m' r=$'\e[0m' mode=STANDARD
    [[ ${STATE[VIM_MODE]} == true ]] && mode=VIM
    printf '\e[1;36m━━━ 󰌵 KEYBINDINGS (%s) ━━━%s\n\n' "$mode" "$r"
    printf '  %sF1%s          : Toggle help pane\n' "$k" "$r"
    printf '  %sAlt-M%s       : Toggle Vim keys\n' "$k" "$r"
    printf '  %sAlt-R%s       : Toggle raw chronological context\n\n' "$k" "$r"
    if [[ $mode == VIM ]]; then
        printf '  %s[ MOVEMENT & SEARCH ]%s\n' "$c" "$r"
        printf '  %sj / k%s       : Down / Up\n' "$k" "$r"
        printf '  %sg / G%s       : Top / Bottom\n' "$k" "$r"
        printf '  %sCtrl-D/U%s    : Half page down / up\n' "$k" "$r"
        printf '  %s/%s           : Enter search mode\n' "$k" "$r"
        printf '  %sEsc%s         : Leave search mode\n\n' "$k" "$r"
        printf '  %s[ SELECTION ]%s\n' "$c" "$r"
        printf '  %sv / V%s       : Toggle selection\n' "$k" "$r"
        printf '  %sJ / K%s       : Toggle + move down / up\n' "$k" "$r"
        printf '  %sCtrl-A%s      : Select all\n\n' "$k" "$r"
    fi
    printf '  %s[ PREVIEW ]%s\n' "$c" "$r"
    printf '  %sAlt-H/J/K/L%s : Move pane\n' "$k" "$r"
    printf '  %sAlt-Arrows%s  : Resize pane\n' "$k" "$r"
    printf '  %sAlt-V%s       : Toggle pane\n' "$k" "$r"
    printf '  %sShift-Up/Dn%s : Scroll preview\n\n' "$k" "$r"
    printf '  %s[ FILTERS ]%s\n' "$c" "$r"
    printf '  %sAlt-T%s       : Filter text\n' "$k" "$r"
    printf '  %sAlt-I%s       : Filter images\n' "$k" "$r"
    printf '  %sAlt-P%s       : Filter pins\n' "$k" "$r"
    printf '  %sAlt-B%s       : Filter binaries\n' "$k" "$r"
    printf '  %sAlt-X%s       : Clear filter\n\n' "$k" "$r"
    printf '  %s[ ACTIONS ]%s\n' "$c" "$r"
    printf '  %sAlt-A%s       : Pin / unpin selection\n' "$k" "$r"
    printf '  %sAlt-D%s       : Delete selection\n' "$k" "$r"
    printf '  %sAlt-W%s       : Wipe history\n' "$k" "$r"
    printf '  %sCtrl-R%s      : Reload list\n' "$k" "$r"
    printf '  %sTab%s         : Multi-select\n' "$k" "$r"
    printf '  %sEnter%s       : Copy selection and exit\n' "$k" "$r"
    if [[ $mode == VIM ]]; then
        printf '  %sq / Ctrl-C%s  : Quit\n' "$k" "$r"
    else
        printf '  %sEsc / Ctrl-C%s: Quit\n' "$k" "$r"
    fi
    return 0
}

#==============================================================================
# PREVIEW RENDERER
#==============================================================================
cmd_preview() {
    local type="${1:-}" id="${2:-}" expected_db="${3:-}" expected_generation="${4:-}" pin_file img info tmp
    write_preview_size
    uses_kitty_graphics && kitty_purge

    [[ -n $type ]] || { printf '\e[2mNo selection.\e[0m\n'; return 0; }

    if [[ $type != pin && ( ( -n $expected_db && $expected_db != "$CLIPHIST_DB_PATH" ) ||
                           ( -n $expected_generation && $expected_generation != "$DB_GENERATION" ) ) ]]; then
        printf '\e[33mClipboard history changed. Reload with Ctrl-R.\e[0m\n'
        return 0
    fi

    case $type in
        empty)
            printf '\n\e[2mClipboard is empty.\nCopy something to get started.\e[0m\n' ;;
        error)
            printf '\n\e[31mClipboard backend unavailable.\e[0m\n'
            printf '\e[2mCheck: cliphist list | head\nCLIPHIST_DB_PATH=%s\e[0m\n' "${CLIPHIST_DB_PATH:-unset}" ;;
        pin)
            is_pin_hash "$id" || { printf '\e[31mInvalid pin id.\e[0m\n'; return 1; }
            pin_file="${PINS_DIR:?}/$id.pin"
            if [[ -f $pin_file && ! -L $pin_file ]]; then
                render_text_preview "$pin_file" "$PREVIEW_TEXT_LIMIT" ||
                    printf '\n\e[31mFailed to render pin.\e[0m\n'
            else
                printf '\e[31mPin file missing.\e[0m\n'
            fi ;;
        img)
            is_uint "$id" || { printf '\e[31mInvalid image id.\e[0m\n'; return 1; }
            if cache_image "$id"; then
                img="$REPLY"
                info=$(describe_file "$img")
                printf '\e[36m%s\e[0m\n\n' "${info:0:120}"
                display_image "$img"
            else
                printf '\n\e[31mFailed to decode image.\e[0m\n'
            fi ;;
        bin)
            is_uint "$id" || { printf '\e[31mInvalid binary id.\e[0m\n'; return 1; }
            decode_entry_to_tmp "$id" "$CACHE_DIR" bin || { printf '\e[31mDecode failed.\e[0m\n'; return 1; }
            tmp="$REPLY"
            info=$(describe_file "$tmp")
            printf '\e[36m%s\e[0m\n\n' "${info:0:120}"
            if mime_is_image "$(mime_from_file "$tmp")"; then
                display_image "$tmp"
            else
                printf '\e[2mNo visual preview for this type.\e[0m\n'
            fi
            remove_tmpfile "$tmp" ;;
        txt)
            is_uint "$id" || { printf '\e[31mInvalid text id.\e[0m\n'; return 1; }
            decode_entry_to_tmp "$id" "$CACHE_DIR" txt || { printf '\e[31mDecode failed.\e[0m\n'; return 1; }
            tmp="$REPLY"
            render_text_preview "$tmp" "$PREVIEW_TEXT_LIMIT" ||
                printf '\n\e[31mFailed to render text.\e[0m\n'
            remove_tmpfile "$tmp" ;;
        *)
            printf '\e[31mUnknown type: %q\e[0m\n' "$type"; return 1 ;;
    esac
    return 0
}

#==============================================================================
# BATCH ACTIONS
#==============================================================================
cmd_batch_pin() {
    local file="${1:-}" line tmp hash target encoding
    local pinned=0 unpinned=0 failed=0

    [[ -f $file && -r $file ]] || return 1
    validate_file_backend "$file" || return 1

    while IFS= read -r line || [[ -n $line ]]; do
        parse_item "$line" || continue

        case $P_TYPE in
            pin)
                target="$PINS_DIR/$P_ID.pin"
                [[ -e $target || -L $target ]] || continue
                if rm -f -- "$target" 2>/dev/null; then
                    (( ++unpinned ))
                else
                    (( ++failed ))
                fi
                ;;
            txt)
                if ! decode_entry_to_tmp "$P_ID" "$PINS_DIR" pin; then
                    (( ++failed ))
                    continue
                fi
                tmp="$REPLY"

                if [[ -s $tmp ]]; then
                    if ! encoding=$(file --mime-encoding -b -- "$tmp" 2>/dev/null) || [[ $encoding == binary ]]; then
                        remove_tmpfile "$tmp"
                        (( ++failed ))
                        continue
                    fi
                fi

                if ! hash=$(generate_hash_file "$tmp"); then
                    remove_tmpfile "$tmp"
                    (( ++failed ))
                    continue
                fi

                target="$PINS_DIR/$hash.pin"
                if mv -f -- "$tmp" "$target" 2>/dev/null; then
                    untrack_tmpfile "$tmp"
                    (( ++pinned ))
                else
                    remove_tmpfile "$tmp"
                    (( ++failed ))
                fi
                ;;
        esac
    done <"$file"

    if (( failed )); then
        notify 'Some pin operations failed' \
            "Pinned: $pinned; unpinned: $unpinned; failed: $failed." critical
        return 1
    fi

    return 0
}

cmd_batch_delete() {
    local file="${1:-}" line target
    local removed=0 failed=0 id path base
    local -A seen=() history=()
    local -a delete_ids=() cached=()

    [[ -f $file && -r $file ]] || return 1
    validate_file_backend "$file" || return 1

    while IFS= read -r line || [[ -n $line ]]; do
        parse_item "$line" || continue

        case $P_TYPE in
            pin)
                [[ ! -v seen[pin:$P_ID] ]] || continue
                seen["pin:$P_ID"]=1

                target="$PINS_DIR/$P_ID.pin"
                [[ -e $target || -L $target ]] || continue
                if rm -f -- "$target" 2>/dev/null; then
                    (( ++removed ))
                else
                    (( ++failed ))
                fi
                ;;
            txt|img|bin)
                [[ ! -v seen[hist:$P_ID] ]] || continue
                seen["hist:$P_ID"]=1

                delete_ids+=("$P_ID$TAB")
                history["$P_ID"]=1
                ;;
        esac
    done <"$file"

    # cliphist 0.7 accepts multiple ID lines in one transaction.
    if (( ${#delete_ids[@]} )); then
        if printf '%s\n' "${delete_ids[@]}" | cliphist delete 2>/dev/null; then
            (( removed += ${#delete_ids[@]} ))
            for path in "$CACHE_DIR"/*.img "$CACHE_DIR"/*.png; do
                base="${path##*/}"
                id="${base%.*}"
                id="${id##*-}"
                is_uint "$id" && [[ -v history[$id] ]] && cached+=("$path")
            done
            (( ${#cached[@]} == 0 )) || rm -f -- "${cached[@]}"
        else
            (( failed += ${#delete_ids[@]} ))
        fi
    fi

    if (( failed )); then
        notify 'Some deletions failed' \
            "Deleted: $removed; failed: $failed." critical
        return 1
    fi

    (( removed )) && notify 'Deleted' "$removed item(s)"
    return 0
}

cmd_wipe() {
    local status
    if [[ -n ${1:-} && $1 != "$CLIPHIST_DB_PATH" ]]; then
        notify 'Clipboard storage changed' 'Reload before wiping history.' critical
        return 1
    fi
    if [[ -n ${2:-} && $2 != "$DB_GENERATION" ]]; then
        notify 'Clipboard history changed' 'Reload before wiping history.' critical
        return 1
    fi
    if [[ -n $SESSION_DIR && -f $SESSION_DIR/list_backend ]]; then
        local listed_db _mode listed_generation
        { IFS= read -r listed_db; IFS= read -r _mode; IFS= read -r listed_generation; } <"$SESSION_DIR/list_backend" || return 1
        if [[ $listed_db != "$CLIPHIST_DB_PATH" || $listed_generation != "$DB_GENERATION" ]]; then
            notify 'Clipboard history changed' 'Reload with Ctrl-R before wiping history.' critical
            return 1
        fi
    fi

    cliphist wipe 2>/dev/null
    status=$?

    if (( status != 0 )); then
        notify 'Wipe failed' 'The history could not be cleared.' critical
        return "$status"
    fi

    # Unlink the regular DB file under the exclusive backend lock so the next
    # store/list recreates it with a fresh inode/birth timestamp, rotating
    # DB_GENERATION and invalidating stale selections from concurrent pickers.
    if [[ -f $CLIPHIST_DB_PATH && ! -L $CLIPHIST_DB_PATH ]]; then
        rm -f -- "$CLIPHIST_DB_PATH" 2>/dev/null || :
    fi

    # Do not delete .clipfzf-* files: another preview/copy/pin operation may
    # currently own one.
    rm -f -- "$CACHE_DIR"/*.img "$CACHE_DIR"/*.png 2>/dev/null ||
        log_err 'History cleared, but some cached images could not be removed'

    notify 'Clipboard wiped' 'History cleared (pins kept).'
    return 0
}

cmd_prune_cache() {
    local -A live=()
    local ids='' have_ids=0 id path base rest dir pid

    if ids=$(
        CLIPHIST_PREVIEW_WIDTH=1 cliphist list 2>/dev/null |
            gawk -F '\t' '$1 ~ /^[0-9]+$/ { print $1 }'
    ); then
        have_ids=1
        while IFS= read -r id; do
            is_uint "$id" && live["$id"]=1
        done <<<"$ids"
    fi

    # Only prune by live IDs when the database read actually succeeded.
    if (( have_ids )); then
        for path in "$CACHE_DIR"/*.img "$CACHE_DIR"/*.png; do
            [[ -L $path ]] && {
                rm -f -- "$path"
                continue
            }
            [[ -f $path ]] || continue

            base="${path##*/}"
            id="${base%.*}"
            id="${id##*-}"

            if ! is_uint "$id" || [[ ! -v live[$id] ]]; then
                rm -f -- "$path"
            fi
        done
    fi

    # Reap temporary files only when their creator no longer exists.
    # Temp filename format: .clipfzf-<tag>-<pid>-<rand> (parse from the right).
    for path in \
        "$CACHE_DIR/$TMP_PREFIX"-* \
        "$PINS_DIR/$TMP_PREFIX"-* \
        "$SETTINGS_DIR/$TMP_PREFIX"-*
    do
        [[ -f $path ]] || continue

        base="${path##*/}"
        rest="${base%-*}"
        pid="${rest##*-}"

        is_uint "$pid" && [[ -d /proc/$pid ]] && continue
        rm -f -- "$path"
    done

    # TTL applies to image-cache entries, never arbitrary files or active temps.
    find "$CACHE_DIR" -maxdepth 1 -type f \
        \( -name '*.img' -o -name '*.png' \) \
        -mmin "+$CACHE_TTL_MIN" -delete 2>/dev/null

    for dir in "$CACHE_DIR"/session.*; do
        [[ -d $dir && ! -L $dir ]] || continue

        base="${dir##*/}"
        pid="${base#session.}"
        pid="${pid%%.*}"

        is_uint "$pid" && [[ -d /proc/$pid ]] && continue
        rm -rf -- "$dir" 2>/dev/null
    done
    return 0
}

#==============================================================================
# DRAG-RESIZE PERSISTENCE
#==============================================================================
persist_drag_resize() {
    [[ -n $SESSION_DIR ]] || return 0
    [[ -e $SESSION_DIR/geom_disarm ]] && return 0
    local f0="$SESSION_DIR/preview_first" f1="$SESSION_DIR/preview_size"
    [[ -f $f0 && -f $f1 ]] || return 0

    local p0c t0c p0l t0l p1c t1c p1l t1l v
    read -r p0c t0c p0l t0l <"$f0" || return 0
    read -r p1c t1c p1l t1l <"$f1" || return 0
    rm -f -- "$f0" "$f1" 2>/dev/null

    for v in "$p0c" "$t0c" "$p0l" "$t0l" "$p1c" "$t1c" "$p1l" "$t1l"; do
        is_uint "$v" || return 0
    done
    (( t0c == t1c && t0l == t1l )) || return 0     # terminal resized: ambiguous

    state_lock || return 0
    state_load
    local layout="${STATE[PREVIEW_LAYOUT]}" edge old rest delta span new next
    if [[ $layout != hidden && $layout =~ $VISIBLE_LAYOUT_RE ]]; then
        edge="${BASH_REMATCH[1]}"; old="${BASH_REMATCH[2]}"; rest="${BASH_REMATCH[3]}"
        if [[ $edge == left || $edge == right ]]; then
            (( delta = p1c - p0c, span = t1c - 2 ))
        else
            (( delta = p1l - p0l, span = t1l - 2 ))
        fi
        # ±1 cell is rounding noise, not intent.
        if (( span > 0 && (delta >= 2 || delta <= -2) )); then
            (( new = old + (delta * 100 + (delta > 0 ? span / 2 : -(span / 2))) / span ))
            (( new < 10 )) && new=10
            (( new > 90 )) && new=90
            if (( new != old )); then
                next="$edge,$new%$rest"
                [[ $next =~ $LAYOUT_RE ]] && { state_stage PREVIEW_LAYOUT "$next" PREVIEW_LAST "$next"; state_flush; }
            fi
        fi
    fi
    state_unlock
    return 0
}

#==============================================================================
# INTERACTIVE MENU
#==============================================================================
spawn_terminal() {
    local pref="${TERMINAL:-}" cand list_file line resolved='' custom_xdg=0
    pref="${pref%% *}"
    pref="${pref##*/}"

    if [[ $pref == xdg-terminal-exec ]]; then
        for list_file in \
            "$XDG_CONFIG_HOME/Hyprland-xdg-terminals.list" \
            "$XDG_CONFIG_HOME/hyprland-xdg-terminals.list" \
            "$XDG_CONFIG_HOME/xdg-terminals.list" \
            /etc/xdg/xdg-terminals.list
        do
            [[ -f $list_file && -r $list_file ]] || continue
            while IFS= read -r line || [[ -n $line ]]; do
                line="${line#"${line%%[![:space:]]*}"}"
                [[ -z $line || $line == '#'* ]] && continue
                case ${line,,} in
                    *kitty*)     resolved=kitty ;;
                    *foot*)      resolved=foot ;;
                    *ghostty*)   resolved=ghostty ;;
                    *wezterm*)   resolved=wezterm ;;
                    *alacritty*) resolved=alacritty ;;
                    *)           custom_xdg=1 ;;
                esac
                break
            done < "$list_file"
            [[ -n $resolved || $custom_xdg -eq 1 ]] && break
        done

        if (( custom_xdg )) && have xdg-terminal-exec; then
            exec xdg-terminal-exec --app-id=terminal_clipboard.sh --title=Clipboard -- \
                env CLIPBOARD_FZF_EPHEMERAL=1 "$SELF"
        fi
    fi

    local -a candidates=() cmd=()
    [[ -n $resolved ]] && candidates+=("$resolved")
    [[ -n $pref && $pref != xdg-terminal-exec ]] && candidates+=("$pref")
    candidates+=(kitty foot ghostty wezterm alacritty)

    for cand in "${candidates[@]}"; do
        have "$cand" || continue
        case $cand in
            kitty)     cmd=(kitty --class=terminal_clipboard.sh --title=Clipboard -o confirm_os_window_close=0 -e) ;;
            foot)      cmd=(foot --app-id=terminal_clipboard.sh --title=Clipboard --window-size-chars=110x28) ;;
            ghostty)   cmd=(ghostty --class=terminal_clipboard.sh --title=Clipboard -e) ;;
            wezterm)   cmd=(wezterm start --class=terminal_clipboard.sh --) ;;
            alacritty) cmd=(alacritty --class=terminal_clipboard.sh --title=Clipboard \
                            -o 'window.dimensions.columns=110' -o 'window.dimensions.lines=28' -e) ;;
            *) continue ;;
        esac
        exec "${cmd[@]}" env CLIPBOARD_FZF_EPHEMERAL=1 "$SELF"
    done

    if have xdg-terminal-exec; then
        exec xdg-terminal-exec --app-id=terminal_clipboard.sh --title=Clipboard -- \
            env CLIPBOARD_FZF_EPHEMERAL=1 "$SELF"
    fi

    die 'No terminal emulator found' 'Install kitty, foot, ghostty, wezterm, alacritty, or xdg-terminal-exec.'
}

hex_to_ansi() {
    local hex="${1#\#}" bold="${2:-0}"
    if [[ $hex =~ ^[0-9A-Fa-f]{6}$ ]]; then
        local r g b b_str=''
        (( bold )) && b_str='1;'
        printf -v r '%d' "0x${hex:0:2}"
        printf -v g '%d' "0x${hex:2:2}"
        printf -v b '%d' "0x${hex:4:2}"
        REPLY=$'\e['"${b_str}38;2;${r};${g};${b}m"
    else
        (( bold )) && REPLY=$'\e[1;33m' || REPLY=$'\e[0m'
    fi
}

load_matugen_fzf_theme() {
    local theme_file="$XDG_CONFIG_HOME/matugen/generated/dusky_tui.json"

    MATUGEN_BG="#1d100a"
    MATUGEN_FG="#f8ddd2"
    MATUGEN_ACCENT="#ffb694"
    MATUGEN_ERROR="#ffb4ab"
    MATUGEN_WARNING="#efbc94"
    MATUGEN_SUCCESS="#f0be79"
    MATUGEN_MUTED="#55433b"

    # Pure-Bash JSON key extraction (handles both pretty-printed and minified
    # flat theme objects without spawning jq on every menu launch).
    if [[ -f $theme_file && -r $theme_file ]]; then
        local json=''
        local pat='"((bg|fg|accent|error|warning|success|muted))"[[:space:]]*:[[:space:]]*"(#[0-9A-Fa-f]{6})"'
        IFS= read -r -d '' -N 8192 json <"$theme_file" 2>/dev/null || :
        while [[ $json =~ $pat ]]; do
            case ${BASH_REMATCH[1]} in
                bg)      MATUGEN_BG="${BASH_REMATCH[3]}" ;;
                fg)      MATUGEN_FG="${BASH_REMATCH[3]}" ;;
                accent)  MATUGEN_ACCENT="${BASH_REMATCH[3]}" ;;
                error)   MATUGEN_ERROR="${BASH_REMATCH[3]}" ;;
                warning) MATUGEN_WARNING="${BASH_REMATCH[3]}" ;;
                success) MATUGEN_SUCCESS="${BASH_REMATCH[3]}" ;;
                muted)   MATUGEN_MUTED="${BASH_REMATCH[3]}" ;;
            esac
            json="${json#*"${BASH_REMATCH[0]}"}"
        done
    fi

    export DUSKY_FZF_COLORS="bg+:${MATUGEN_MUTED},bg:${MATUGEN_BG},spinner:${MATUGEN_ACCENT},fg:${MATUGEN_FG},fg+:${MATUGEN_FG},header:${MATUGEN_ACCENT},info:${MATUGEN_WARNING},pointer:${MATUGEN_SUCCESS},marker:${MATUGEN_SUCCESS},prompt:${MATUGEN_ACCENT},hl:${MATUGEN_ERROR},hl+:${MATUGEN_ERROR},border:${MATUGEN_MUTED},label:${MATUGEN_ACCENT}"

    unset FZF_DEFAULT_OPTS_FILE
    export FZF_DEFAULT_OPTS="--color=$DUSKY_FZF_COLORS"
}

show_menu() {
    [[ -t 0 && -t 1 ]] || spawn_terminal

    load_matugen_fzf_theme
    state_load

    SESSION_DIR=$(mktemp -d -- "$CACHE_DIR/session.$SCRIPT_PID.XXXXXXXX") ||
        die 'Cannot create session directory' "$CACHE_DIR"
    SESSION_OWNED=1
    export CLIPFZF_SESSION="$SESSION_DIR"

    local mode_label
    backend_mode_label
    mode_label="$REPLY"

    local c_key c_desc c_sep c_mode c_rst=$'\e[0m'
    hex_to_ansi "$MATUGEN_ACCENT" 1; c_key="$REPLY"
    hex_to_ansi "$MATUGEN_FG" 0;     c_desc="$REPLY"
    hex_to_ansi "$MATUGEN_MUTED" 0;  c_sep="$REPLY"
    hex_to_ansi "$MATUGEN_WARNING" 1; c_mode="$REPLY"

    local border_main=" ${c_mode}[$mode_label]${c_rst} ${c_key}F1${c_rst} ${c_desc}help${c_rst} ${c_sep}·${c_rst} ${c_key}Alt-M${c_rst} ${c_desc}vim${c_rst} ${c_sep}·${c_rst} ${c_key}Alt-V${c_rst} ${c_desc}view${c_rst} ${c_sep}·${c_rst} ${c_key}Alt-A${c_rst} ${c_desc}pin${c_rst} ${c_sep}·${c_rst} ${c_key}Alt-D${c_rst} ${c_desc}del${c_rst} ${c_sep}·${c_rst} ${c_key}Alt-W${c_rst} ${c_desc}wipe${c_rst} "
    export CLIPFZF_BORDER_MAIN="$border_main"

    # Disarm any pending wipe timer and refresh the RAM/DISK indicator on every load.
    # shellcheck disable=SC2016
    local label_action='transform:rm -f -- "$CLIPFZF_SESSION/wipe_armed" 2>/dev/null
    if { IFS= read -r _db; IFS= read -r mode; } < "$CLIPFZF_SESSION/list_backend"; then
        label=$CLIPFZF_BORDER_MAIN
        label=${label/\[RAM\]/[$mode]}
        label=${label/\[DISK\]/[$mode]}
        printf "bg-cancel+change-border-label(%s)" "$label"
    else
        printf "bg-cancel"
    fi'
    # Temporarily expose the query for a preset, then restore normal mode.
    # fzf executes the complete chain before drawing, so this does not flicker.
    # shellcheck disable=SC2016
    local filter_mode_action='transform:if [[ $FZF_PROMPT == *q:quit* ]]; then printf hide-input; else printf ignore; fi'

    # Every command string below is pure ASCII and free of fzf's action-argument
    # metacharacters; the script path travels in $CLIPFZF_SELF instead.
    local -a args=(
        --multi --ansi --exact --cycle --layout=reverse --scheme=history
        --with-shell='bash -c'
        --margin=0 --padding=0 --highlight-line --ellipsis=''
        --scrollbar='│┃' --gutter-raw='▎'
        --border=rounded --border-label="$border_main" --border-label-pos=3:bottom
        --info=inline-right
        --pointer='▌' --marker='┃'
        --delimiter="$SEP" --with-nth=1 --nth=1
        '--id-nth=2,3,4,5'
        --preview="$SELF_REF --preview {2} {3} {4} {5}"
        --preview-window="${STATE[PREVIEW_LAYOUT]}"
        --preview-wrap-sign=''
        --preview-label="$LABEL_PREVIEW" --preview-label-pos=3
        --color="label:bold,preview-scrollbar:${MATUGEN_ACCENT},nomatch:dim:strip"

        --bind="alt-m:transform:$SELF_REF --toggle-vim"
        --bind="alt-r:track-current+toggle-raw"
        --bind="f1:transform:$SELF_REF --toggle-help"
        --bind="esc:transform:$SELF_REF --key-escape"
        --bind="alt-w:transform:$SELF_REF --confirm-wipe"
        --bind="load:$label_action"

        # The preview process records the geometry itself, so `resize` needs no extra fork.
        --bind='resize:refresh-preview'

        --bind="alt-h:transform:$SELF_REF --move-preview left"
        --bind="alt-j:transform:$SELF_REF --move-preview down"
        --bind="alt-k:transform:$SELF_REF --move-preview up"
        --bind="alt-l:transform:$SELF_REF --move-preview right"
        --bind="alt-v:transform:$SELF_REF --move-preview hidden"
        --bind="alt-left:transform:$SELF_REF --resize-preview left"
        --bind="alt-right:transform:$SELF_REF --resize-preview right"
        --bind="alt-up:transform:$SELF_REF --resize-preview up"
        --bind="alt-down:transform:$SELF_REF --resize-preview down"

        # Prefix-anchored filters target Field 1 only (never row numbers or icons mid-text).
        --bind="alt-t:untrack-current+first+show-input+change-query(!^$ICON_IMG !^$ICON_PIN !^$ICON_BIN )+search(!^$ICON_IMG !^$ICON_PIN !^$ICON_BIN )+$filter_mode_action"
        --bind="alt-i:untrack-current+first+show-input+change-query(^$ICON_IMG )+search(^$ICON_IMG )+$filter_mode_action"
        --bind="alt-p:untrack-current+first+show-input+change-query(^$ICON_PIN )+search(^$ICON_PIN )+$filter_mode_action"
        --bind="alt-b:untrack-current+first+show-input+change-query(^$ICON_BIN )+search(^$ICON_BIN )+$filter_mode_action"
        --bind="alt-x:untrack-current+first+show-input+clear-query+search()+$filter_mode_action"

        --bind="alt-a:execute-silent($SELF_REF --batch-pin {+f})+reload-sync($SELF_REF --list)+clear-multi"
        --bind="alt-d:execute-silent($SELF_REF --batch-delete {+f})+reload-sync($SELF_REF --list)+clear-multi"
        --bind="ctrl-r:track-current+reload-sync($SELF_REF --list)"
        --bind='result-final:untrack-current'
        --bind='change:untrack-current+first'

        # Vim keys are declared once; standard mode unbinds them internally on start.
        --bind='j:down' --bind='k:up' --bind='g:first' --bind='G:last'
        --bind='J:toggle+down' --bind='K:toggle+up'
        --bind='v:toggle' --bind='V:toggle'
        --bind="ctrl-a:transform:if [[ \$FZF_INPUT_STATE == hidden ]]; then printf select-all; else printf beginning-of-line; fi"
        --bind="ctrl-d:transform:if [[ \$FZF_INPUT_STATE == hidden ]]; then printf half-page-down; else printf delete-char/eof; fi"
        --bind="ctrl-u:transform:if [[ \$FZF_INPUT_STATE == hidden ]]; then printf half-page-up; else printf unix-line-discard; fi"
        --bind='q:abort'
        --bind="/:show-input+change-header()+change-prompt($PROMPT_SEARCH)+enable-search+unbind($VIM_KEYS)"
    )

    # Zero-fork mode bootstrap: configure the persisted mode directly in fzf.
    if [[ ${STATE[VIM_MODE]} == true ]]; then
        args+=(--no-input --prompt="$PROMPT_VIM" --header="$PROMPT_VIM")
    else
        args+=(--prompt="$PROMPT_NORMAL" --bind="start:unbind($VIM_KEYS)")
    fi

    local output status=0

    # Run the list function in the pipeline's existing subshell, without
    # starting and reparsing another copy of the script.
    output=$(
        (
            _TMPFILES=()
            producer_tmp=''

            trap '
                for producer_tmp in "${_TMPFILES[@]}"; do
                    [[ -n $producer_tmp ]] &&
                        rm -f -- "$producer_tmp" 2>/dev/null
                done
                :
            ' EXIT
            trap 'exit 130' INT
            trap 'exit 143' TERM

            backend_command cmd_list
        ) | fzf "${args[@]}"

        exit "${PIPESTATUS[1]}"
    ) || status=$?

    persist_drag_resize

    case $status in
        0) ;;
        1|130)
            return 0
            ;;
        *)
            log_err "fzf exited with status $status"
            return "$status"
            ;;
    esac

    [[ -n $output ]] || return 0

    local -a lines=()
    readarray -t lines <<<"$output"
    (( ${#lines[@]} )) || return 0

    backend_command cmd_batch_copy "${lines[@]}"
}

#==============================================================================
# ENTRY POINT
#==============================================================================
require_stack() {
    (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 3) )) ||
        die 'Bash 5.3+ required' "found $BASH_VERSION"
    local tool
    for tool in \
        fzf cliphist wl-copy gawk perl file flock b2sum find sort \
        stat mktemp realpath mkdir rm mv ln cp cat tail
    do
        have "$tool" || die "$tool not found" 'see --doctor'
    done
    [[ -n ${WAYLAND_DISPLAY:-} ]] || log_err 'WAYLAND_DISPLAY unset — wl-clipboard may fail'
    return 0
}

cmd_doctor() {
    local tool v ok
    printf '\e[1m%s %s\e[0m\n' "$SCRIPT_NAME" "$VERSION"
    printf '  bash            : %s\n' "$BASH_VERSION"
    v=$(fzf --version 2>/dev/null) || v='(missing)'
    printf '  fzf             : %s\n' "$v"
    for tool in cliphist wl-copy wl-paste gawk perl file flock b2sum \
        sort stat mktemp bat chafa kitten notify-send; do
        if have "$tool"; then ok='✔'; else ok='✘'; fi
        printf '  %-15s : %s %s\n' "$tool" "$ok" "$(command -v -- "$tool" 2>/dev/null)"
    done
    printf '  WAYLAND_DISPLAY : %s\n' "${WAYLAND_DISPLAY:-<unset>}"
    printf '  HYPRLAND_SIG    : %s\n' "${HYPRLAND_INSTANCE_SIGNATURE:-<unset>}"
    printf '  CLIPHIST_DB_PATH: %s\n' "${CLIPHIST_DB_PATH:-<unset>}"
    printf '  cache dir       : %s\n' "$CACHE_DIR"
    printf '  pins dir        : %s\n' "$PINS_DIR"
    printf '  settings        : %s\n' "$USER_STATE_FILE"
    state_load
    for tool in "${!STATE_DEFAULTS[@]}"; do
        printf '  state[%-16s]: %s\n' "$tool" "${STATE[$tool]}"
    done
    printf '  history items   : %s\n' "$(cliphist list 2>/dev/null | wc -l)"
    printf '  pinned items    : %s\n' "$(find "$PINS_DIR" -maxdepth 1 -type f -name '*.pin' 2>/dev/null | wc -l)"
    return 0
}

main() {
    init_backend_env

    case "${1:-}" in
        --list)            setup_dirs && backend_command cmd_list ;;
        --backend)         backend_command cmd_backend_path ;;
        --preview)         (( $# >= 2 )) || exit 1; backend_command cmd_preview "${2:-}" "${3:-}" "${4:-}" "${5:-}" ;;
        --copy)            (( $# >= 3 )) || exit 1; setup_dirs && backend_command cmd_batch_copy "$SEP$2$SEP$3$SEP${4:-}$SEP${5:-}" ;;
        --decode)          (( $# >= 2 )) || exit 1; backend_command cmd_decode "$2" "${3:-}" "${4:-}" ;;
        --help-pane)       cmd_help_pane ;;
        --toggle-help)     cmd_toggle_help ;;
        --toggle-vim)      cmd_toggle_vim ;;
        --vim-init)        cmd_vim_init ;;
        --key-escape)      cmd_key_escape ;;
        --confirm-wipe)    cmd_confirm_wipe ;;
        --capture-size)    write_preview_size ;;
        --move-preview)    (( $# >= 2 )) || exit 1; cmd_move_preview "$2" ;;
        --resize-preview)  (( $# >= 2 )) || exit 1; cmd_resize_preview "$2" ;;
        --batch-pin)       setup_dirs && backend_command cmd_batch_pin "${2:-}" ;;
        --batch-delete)    setup_dirs && backend_command cmd_batch_delete "${2:-}" ;;
        --wipe)            setup_dirs && backend_command cmd_wipe "${2:-}" "${3:-}" ;;
        --prune-cache)     setup_dirs && backend_command cmd_prune_cache ;;
        --doctor)          cmd_doctor ;;
        --version)         printf '%s %s\n' "$SCRIPT_NAME" "$VERSION" ;;
        --help|-h)
            printf 'Usage: %s [--list|--prune-cache|--wipe|--doctor|--version]\n' "$SCRIPT_NAME"
            printf 'Run with no arguments to open the clipboard menu.\n' ;;
        '')
            require_stack
            seed_state_file ||
                die 'Cannot initialize clipboard settings' "$USER_STATE_FILE"
            setup_dirs || die 'Failed to create required directories'
            show_menu ;;
        *)
            log_err "Unknown argument: $1"
            exit 1 ;;
    esac
}

main "$@"
