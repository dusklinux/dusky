#!/usr/bin/env bash
# =============================================================================
#  phonon_installer.sh - Dusky Phonon TTS installer
#  Target: Arch Linux (rolling), Wayland/Hyprland, Bash 5.3.20+,
#          standard-GIL CPython 3.14+/3.15+ managed by uv, systemd user session
#
#  What it does
#    1. scans GPUs via sysfs + nvidia-smi and validates system/ISA prerequisites
#    2. builds an isolated, locked uv environment in
#       $HOME/contained_apps/uv/dusky_phonon (ptts >= 0.7.1, numpy >= 2.3)
#       - unattended (--auto / -y / --yes / non-TTY): strictly CPU q8, 31M EN,
#         Zoey + 12 US English voices cached offline, zero prompts
#       - interactive TTY: model selection (31M Apache 2.0 default vs gated 40M
#         CC BY-NC 4.0) and optional NVIDIA CUDA ptts-pyo3 wheel build
#    3. pre-caches checkpoint files and English voices locally with structural
#       validation (JSON, GGUF magic, safetensors headers, filtered voices.jsonl)
#    4. writes config.toml, portable systemd socket + service units, installs
#       trigger.sh / TUI editors, symlinks ~/.local/bin/dusky_phonon{,_tui}
#    5. runs an end-to-end doctor --synth self-test (load, TTFA, RTF, pacing)
# =============================================================================
set -Eeuo pipefail
shopt -s inherit_errexit

INSTALLER_VERSION="1.0.0"
PTTS_MIN="0.7.1"
PTTS_BUILD_TAG="${DUSKY_PHONON_PTTS_TAG:-v0.8.0}"
XN_PTTS_REPO="https://github.com/gradium-ai/xn-ptts.git"
HF_BASE="https://huggingface.co"
VOICES_REPO="gradium/phonon-voices"

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)

DUSKY_HOME="${DUSKY_PHONON_HOME:-$HOME/contained_apps/uv/dusky_phonon}"
TRIGGER_DIR="${DUSKY_PHONON_TRIGGER_DIR:-$HOME/user_scripts/tts_stt/dusky_phonon}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DUSKY_TUI_ROOT="${DUSKY_TUI_ROOT:-$HOME/user_scripts/dusky_tui}"

# Copy link mode avoids cross-device hardlink failures and cache-prune breakage.
export UV_LINK_MODE="${UV_LINK_MODE:-copy}"

MODEL=""              # 31m-en | 40m-en
HW=""                 # cpu | nvidia
PTTS_WHEEL=""         # optional custom prebuilt ptts wheel path
ALL_EN_VOICES=0       # 0 = 12 US English voices (~3.1 MB); 1 = all 37 English voices (~9.5 MB)
ASSUME_YES=0
VERBOSE=0
INSTALL_LOG=""
CURRENT_STEP="startup"
NO_SYSTEMD=0
SKIP_MODELS=0
SKIP_SELFTEST=0
INSTALL_SYSTEM_DEPS=0
OFFLINE=0
UPGRADE=0
UNINSTALL=0

GPU_NVIDIA=0
GPU_AMD=0
GPU_INTEL=0
NVIDIA_COMPUTE_CAP=""
NVIDIA_CUDA_OK=0
HF_AUTH_TOKEN=""
ACTIVE_PTTS_WHEEL=""
REBUILT_PTTS_WHEEL=0
USE_GUM=0

# --- output helpers -----------------------------------------------------------
if [[ -t 1 ]]; then
    C_INFO=$'\e[1;34m'; C_OK=$'\e[1;32m'; C_WARN=$'\e[1;33m'; C_ERR=$'\e[1;31m'; C_END=$'\e[0m'
else
    C_INFO=""; C_OK=""; C_WARN=""; C_ERR=""; C_END=""
fi
info() { printf '%s::%s %s\n' "$C_INFO" "$C_END" "$*"; }
ok()   { printf '%s [ok]%s %s\n' "$C_OK" "$C_END" "$*"; }
warn() { printf '%s [!!]%s %s\n' "$C_WARN" "$C_END" "$*" >&2; }
die()  { printf '%s [xx]%s %s\n' "$C_ERR" "$C_END" "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

ensure_model_dirs() {
    mkdir -p "$DUSKY_HOME" "$MODEL_DIR" "$VOICE_CATALOG_DIR" "$CUSTOM_VOICES_DIR"
}

ensure_gum() {
    USE_GUM=0
    if (( ASSUME_YES || OFFLINE )) || [[ ! -t 0 || ! -t 1 ]]; then
        return 0
    fi
    if have gum; then
        USE_GUM=1
        return 0
    fi
    if have pacman; then
        local ans=""
        if read -r -p "  Install 'gum' via pacman for interactive menus? [Y/n] " ans && [[ -z "$ans" || "$ans" == [yY]* ]]; then
            info "installing gum via pacman"
            if sudo pacman -S --needed gum; then
                if have gum; then
                    USE_GUM=1
                fi
            else
                warn "could not install gum; falling back to standard terminal prompts"
            fi
        fi
    fi
}

ui_banner() {
    local title="$1" subtitle="${2:-}"
    if (( USE_GUM )); then
        if [[ -n "$subtitle" ]]; then
            gum style --border rounded --border-foreground 39 --padding "0 2" --margin "1 0" \
                "$title" "$subtitle"
        else
            gum style --border rounded --border-foreground 39 --padding "0 2" --margin "1 0" \
                "$title"
        fi
    else
        printf '\n%s%s%s\n' "$C_INFO" "$title" "$C_END"
        if [[ -n "$subtitle" ]]; then
            printf '  %s\n' "$subtitle"
        fi
    fi
}

ui_confirm() {  # prompt [default: y|n]
    local prompt="$1" default="${2:-n}"
    if (( USE_GUM )); then
        local -a gargs=()
        if [[ "$default" == "y" ]]; then
            gargs+=(--default=true)
        else
            gargs+=(--default=false)
        fi
        if gum confirm "${gargs[@]}" "$prompt"; then
            return 0
        fi
        return 1
    fi
    local hint="[y/N]" answer=""
    if [[ "$default" == "y" ]]; then
        hint="[Y/n]"
    fi
    read -r -p "  $prompt$hint " answer || return 1
    if [[ -z "$answer" ]]; then
        [[ "$default" == "y" ]]
        return $?
    fi
    [[ "$answer" == [yY]* ]]
}

ui_choose() {  # header option1 option2 ... -> prints chosen option to stdout
    local header="$1"
    shift
    local -a options=("$@")
    if (( USE_GUM )); then
        local picked=""
        picked=$(gum choose --header "  $header" \
            --header.foreground 39 \
            --cursor.foreground 39 \
            --selected.foreground 39 \
            "${options[@]}") || return 1
        printf '%s\n' "$picked"
        return 0
    fi
    printf '\n  %s%s%s\n' "$C_INFO" "$header" "$C_END" >&2
    local i=1 opt
    for opt in "${options[@]}"; do
        printf '  %d  %s\n' "$i" "$opt" >&2
        i=$((i + 1))
    done
    printf '\n' >&2
    local answer=""
    read -r -e -p "  Choose [1]: " answer || return 1
    if [[ -z "$answer" ]]; then
        answer="1"
    fi
    if [[ ! "$answer" =~ ^[0-9]+$ ]] || (( answer < 1 || answer > ${#options[@]} )); then
        warn "invalid choice: $answer"
        return 2
    fi
    printf '%s\n' "${options[answer - 1]}"
}

ui_input() {  # prompt placeholder [password: 0|1] -> prints value to stdout
    local prompt="$1" placeholder="${2:-}" password="${3:-0}" val=""
    if (( USE_GUM )); then
        local -a gargs=(--prompt "  $prompt: " --placeholder "$placeholder" --width 64)
        if (( password )); then
            gargs+=(--password)
        fi
        val=$(gum input "${gargs[@]}") || return 1
        printf '%s\n' "$val"
        return 0
    fi
    if (( password )); then
        read -r -s -p "  $prompt: " val || return 1
        printf '\n' >&2
    else
        read -r -e -p "  $prompt: " val || return 1
    fi
    printf '%s\n' "$val"
}

installer_error() {
    local status="$1" line="$2"
    if [[ -n "$INSTALL_LOG" && -f "$INSTALL_LOG" ]]; then
        (( VERBOSE )) || tail -n 25 "$INSTALL_LOG" >&2
        printf '\n' >&2
        die "$CURRENT_STEP failed (exit $status). Log: $INSTALL_LOG"
    fi
    die "installer failed at line $line (exit $status)"
}
trap 'installer_error "$?" "$LINENO"' ERR

run_step() {
    CURRENT_STEP="$1"
    shift
    if (( VERBOSE )); then
        info "$CURRENT_STEP"
        (trap - ERR; "$@") 2>&1 | tee -a "$INSTALL_LOG"
        return "${PIPESTATUS[0]}"
    elif [[ -t 1 ]]; then
        local pid rc=0 elapsed=0 last_line=""
        local -a spin=('⠋' '⠙' '⠹' '⠸' '⠼' '⠴' '⠦' '⠧' '⠇' '⠏')
        local i=0
        (trap - ERR; "$@") >>"$INSTALL_LOG" 2>&1 &
        pid=$!
        while kill -0 "$pid" 2>/dev/null; do
            last_line=$(tail -n 1 "$INSTALL_LOG" 2>/dev/null | tr -d '\r' | sed 's/^[[:space:]]*//' | cut -c1-48 || true)
            if [[ -n "$last_line" ]]; then
                printf '\r\033[K%s%s%s %s (%ds) — %s' "$C_INFO" "${spin[i]}" "$C_END" "$CURRENT_STEP" "$elapsed" "$last_line"
            else
                printf '\r\033[K%s%s%s %s (%ds)' "$C_INFO" "${spin[i]}" "$C_END" "$CURRENT_STEP" "$elapsed"
            fi
            sleep 0.2
            i=$(( (i + 1) % ${#spin[@]} ))
            if (( i % 5 == 0 )); then
                elapsed=$((elapsed + 1))
            fi
        done
        wait "$pid" || rc=$?
        printf '\r\033[K'
        if (( rc == 0 )); then
            ok "$CURRENT_STEP (${elapsed}s)"
        else
            info "$CURRENT_STEP"
        fi
        return "$rc"
    else
        info "$CURRENT_STEP"
        (trap - ERR; "$@") >>"$INSTALL_LOG" 2>&1
    fi
}

show_help() {
    cat <<'HELP'
Dusky Phonon · speech setup (Gradium Phonon, English)

  Usage  phonon_installer.sh [OPTIONS]
  Quick  phonon_installer.sh --auto

Setup
  --auto, -y, --yes     Unattended CPU q8 install (31M English, Zoey, zero prompts)
  --model NAME          31m-en (Apache 2.0, default) | 40m-en (CC BY-NC 4.0, gated)
  --hw BACKEND          cpu (recommended default) | nvidia (CUDA q8 wheel build)
  --all-en-voices       Cache all 37 English voices (US + UK + Character; default: 12 US)
  --offline             Use cached packages, models, and voices only
  --upgrade             Refresh dependencies (online)
  --install-system-deps Install missing Arch packages via sudo pacman

Locations & builds
  --home DIR            Isolated uv venv & models (default: $HOME/contained_apps/uv/dusky_phonon)
  --trigger-dir DIR     Desktop hook & TUI dir (default: $HOME/user_scripts/tts_stt/dusky_phonon)
  --ptts-wheel PATH     Use a prebuilt ptts wheel (skips Rust/CUDA source build)

Other
  --no-systemd          Skip systemd user socket/service setup
  --skip-models         Keep existing cached models and voices
  --skip-selftest       Skip doctor --synth verification
  --verbose             Stream full installation logs to terminal
  --uninstall           Remove units, symlinks, and optionally venv/models (keeps config & WAVs)
  -h, --help            Show this help
HELP
}

# --- argument parsing ---------------------------------------------------------
while (( $# > 0 )); do
    case "$1" in
        -h|--help)             show_help; exit 0 ;;
        --auto|-y|--yes)       ASSUME_YES=1 ;;
        --model)               (( $# >= 2 )) || die "--model needs an argument"; MODEL="$2"; shift ;;
        --hw)                  (( $# >= 2 )) || die "--hw needs an argument"; HW="$2"; shift ;;
        --ptts-wheel)          (( $# >= 2 )) || die "--ptts-wheel needs a path"; PTTS_WHEEL=$(realpath -e -- "$2"); shift ;;
        --home)                (( $# >= 2 )) || die "--home needs an argument"; DUSKY_HOME="$2"; shift ;;
        --trigger-dir)         (( $# >= 2 )) || die "--trigger-dir needs an argument"; TRIGGER_DIR="$2"; shift ;;
        --all-en-voices)       ALL_EN_VOICES=1 ;;
        --verbose)             VERBOSE=1 ;;
        --no-systemd)          NO_SYSTEMD=1 ;;
        --skip-models)         SKIP_MODELS=1 ;;
        --skip-selftest)       SKIP_SELFTEST=1 ;;
        --install-system-deps) INSTALL_SYSTEM_DEPS=1 ;;
        --offline)             OFFLINE=1; export UV_OFFLINE=1 ;;
        --upgrade)             UPGRADE=1 ;;
        --uninstall)           UNINSTALL=1 ;;
        *)                     die "unknown option: $1 (see --help)" ;;
    esac
    shift
done

case "$MODEL" in ""|31m-en|40m-en) ;; *) die "--model must be 31m-en or 40m-en" ;; esac
case "$HW" in ""|cpu|nvidia) ;; *) die "--hw must be cpu or nvidia" ;; esac
(( OFFLINE && UPGRADE )) && die "--upgrade cannot be combined with --offline"

CONFIG_DIR="$CONFIG_HOME/dusky_phonon"
CONFIG_FILE="${DUSKY_PHONON_CONFIG:-$CONFIG_DIR/config.toml}"
export DUSKY_PHONON_CONFIG="$CONFIG_FILE"
DUSKY_HOME=$(realpath -m -- "$DUSKY_HOME")
TRIGGER_DIR=$(realpath -m -- "$TRIGGER_DIR")
UNIT_DIR="$CONFIG_HOME/systemd/user"
MODEL_DIR="$DUSKY_HOME/models"
VOICE_CATALOG_DIR="$MODEL_DIR/voices"
CUSTOM_VOICES_DIR="$MODEL_DIR/custom_voices"
WHEELS_DIR="$DUSKY_HOME/wheels"
VENV_PY="$DUSKY_HOME/.venv/bin/python"
MAIN_PY="$DUSKY_HOME/dusky_main.py"

model_subdir() {
    case "$1" in
        31m-en) printf 'phonon_31m_en' ;;
        40m-en) printf 'phonon_40m_en' ;;
        *)      return 1 ;;
    esac
}

model_repo() {
    case "$1" in
        31m-en) printf 'gradium/phonon-31m-en' ;;
        40m-en) printf 'gradium/phonon-40m-en' ;;
        *)      return 1 ;;
    esac
}

# --- uninstall ----------------------------------------------------------------
if (( UNINSTALL )); then
    if ! (( ASSUME_YES || OFFLINE )) && [[ -t 0 && -t 1 ]] && have gum; then
        USE_GUM=1
    fi
    info "uninstalling Dusky Phonon"
    if have systemctl; then
        systemctl --user disable --now dusky_phonon.socket >/dev/null 2>&1 || true
        systemctl --user stop dusky_phonon.service dusky_phonon_adhoc.service >/dev/null 2>&1 || true
        rm -f "$UNIT_DIR/dusky_phonon.socket" "$UNIT_DIR/dusky_phonon.service"
        systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi
    rm -f "$HOME/.local/bin/dusky_phonon" "$HOME/.local/bin/dusky_phonon_tui" "$CONFIG_DIR/install-path"
    if (( ASSUME_YES )) || { [[ -t 0 ]] && ui_confirm "Remove $DUSKY_HOME (venv + models)?" "n"; }; then
        rm -rf "$DUSKY_HOME"
        ok "removed $DUSKY_HOME"
    fi
    info "kept $CONFIG_FILE and ${XDG_CACHE_HOME:-$HOME/.cache}/dusky_phonon (remove manually if desired)"
    exit 0
fi

# --- preflight ----------------------------------------------------------------
preflight() {
    local lowest_bash
    lowest_bash=$(printf '%s\n' 5.3 "$BASH_VERSION" | sort -V | head -n 1)
    [[ "$lowest_bash" == 5.3 ]] || die "Bash >= 5.3 is required (found $BASH_VERSION)"
    [[ -f /etc/arch-release ]] || warn "not an Arch Linux system - continuing, pacman hints may not apply"
    [[ -f "$SCRIPT_DIR/dusky_main.py" ]] || die "dusky_main.py must sit next to this installer ($SCRIPT_DIR)"
    [[ -f "$SCRIPT_DIR/trigger.sh" ]] || die "missing $SCRIPT_DIR/trigger.sh; update the complete dusky_phonon directory"
    if ! (( NO_SYSTEMD )); then
        [[ -f "$SCRIPT_DIR/dusky_phonon.socket" && -f "$SCRIPT_DIR/dusky_phonon.service" ]] || \
            die "missing dusky_phonon.{socket,service} next to this installer ($SCRIPT_DIR)"
    fi

    local -a missing=()
    have curl        || missing+=(curl)
    have mpv         || missing+=(mpv)
    have notify-send || missing+=(libnotify)
    have wl-paste    || missing+=(wl-clipboard)
    have pdftotext   || missing+=(poppler)
    have uv          || missing+=(uv)
    if (( ${#missing[@]} > 0 )); then
        if (( INSTALL_SYSTEM_DEPS )) && have pacman; then
            (( OFFLINE )) && die "offline mode needs system packages preinstalled on the ISO: ${missing[*]}"
            info "installing missing system packages via pacman: ${missing[*]}"
            sudo pacman -S --needed --noconfirm "${missing[@]}"
        else
            die "missing system packages: ${missing[*]} (preinstall on ISO, or pass --install-system-deps online)"
        fi
    fi

    have python3 || die "Python >= 3.14 is required"
    python3 -c 'import sys; assert sys.version_info >= (3, 14)' || die "Python >= 3.14 is required"

    if [[ -r /proc/cpuinfo ]]; then
        local cpu_flags missing_isa=""
        cpu_flags=$(awk -F: '/^flags[[:space:]]*:/ { print $2; exit }' /proc/cpuinfo || true)
        local flag
        for flag in avx2 fma f16c; do
            grep -qw "$flag" <<< "$cpu_flags" || missing_isa+="$flag "
        done
        if [[ -n "$missing_isa" ]]; then
            warn "CPU lacks x86-64-v3 flag(s): ${missing_isa% } (prebuilt ptts Linux wheels target x86-64-v3)"
        fi
    fi
}

# --- hardware scan ------------------------------------------------------------
scan_gpus() {
    local entry dev cur vendor class
    local -a candidates=()
    for entry in /sys/class/drm/card[0-9]*/device /sys/bus/pci/devices/*; do
        [[ -e "$entry" ]] || continue
        candidates+=("$entry")
    done
    for dev in "${candidates[@]}"; do
        cur=$(readlink -f "$dev" 2>/dev/null || printf '%s' "$dev")
        for _ in 0 1 2 3; do
            [[ -r "$cur/vendor" && -r "$cur/class" ]] && break
            [[ "$cur" == "/" ]] && break
            cur="${cur%/*}"
            [[ -z "$cur" ]] && cur="/"
        done
        [[ -r "$cur/vendor" && -r "$cur/class" ]] || continue
        vendor=$(<"$cur/vendor")
        class=$(<"$cur/class")
        vendor="${vendor,,}"
        class="${class,,}"
        case "$class" in 0x0300*|0x0302*|0x0380*) ;; *) continue ;; esac
        case "$vendor" in
            0x10de) GPU_NVIDIA=1 ;;
            0x1002) GPU_AMD=1 ;;
            0x8086) GPU_INTEL=1 ;;
        esac
    done
    local -a detected=()
    (( GPU_NVIDIA )) && detected+=(NVIDIA)
    (( GPU_AMD )) && detected+=(AMD)
    (( GPU_INTEL )) && detected+=(Intel)
    info "Detected: ${detected[*]:-CPU only}"
}

probe_nvidia_cuda() {
    NVIDIA_COMPUTE_CAP=""
    NVIDIA_CUDA_OK=0
    if [[ ! -r /proc/driver/nvidia/version ]] || ! have nvidia-smi; then
        return 0
    fi
    local caps
    caps=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n 1 | tr -d '[:space:]' || true)
    if [[ -n "$caps" ]]; then
        NVIDIA_COMPUTE_CAP="$caps"
        if awk -v c="$caps" 'BEGIN { exit !((c + 0) >= 7.5) }'; then
            NVIDIA_CUDA_OK=1
        else
            warn "NVIDIA GPU compute capability $caps < 7.5 (CUDA 13 requires Turing or newer; CPU mode required)"
        fi
    fi
}

# --- Hugging Face auth & gated 40M probe --------------------------------------
resolve_hf_token() {
    HF_AUTH_TOKEN=""
    if [[ -n "${HF_TOKEN:-}" ]]; then
        HF_AUTH_TOKEN="$HF_TOKEN"
    else
        local token_file="${HF_HOME:-${XDG_CACHE_HOME:-$HOME/.cache}/huggingface}/token"
        if [[ -r "$token_file" ]]; then
            IFS= read -r HF_AUTH_TOKEN < "$token_file" || true
        fi
    fi
    HF_AUTH_TOKEN="${HF_AUTH_TOKEN#"${HF_AUTH_TOKEN%%[![:space:]]*}"}"
    HF_AUTH_TOKEN="${HF_AUTH_TOKEN%"${HF_AUTH_TOKEN##*[![:space:]]}"}"
}

local_checkpoint_ready() {
    local dir="$1"
    [[ -f "$dir/config.json" && -f "$dir/tokenizer.json" && -f "$dir/model.q8.gguf" && -f "$dir/default-voice.safetensors" ]]
}

missing_checkpoint_files() {
    local dir="$1" f
    local -a missing=()
    for f in config.json tokenizer.json default-voice.safetensors model.q8.gguf; do
        if [[ ! -f "$dir/$f" ]]; then
            missing+=("$f")
        fi
    done
    printf '%s' "${missing[*]}"
}

print_40m_instructions() {
    local target_dir="$MODEL_DIR/phonon_40m_en"
    ensure_model_dirs
    mkdir -p "$target_dir"

    if (( USE_GUM )); then
        gum style --border rounded --border-foreground 214 --padding "0 2" --margin "1 0" >&2 \
            "Gradium Phonon 40M English (gradium/phonon-40m-en) — Gated CC BY-NC 4.0" \
            "" \
            "Option A — Authenticate with Hugging Face:" \
            "  1. Accept license terms at https://huggingface.co/gradium/phonon-40m-en" \
            "  2. Enter your hf_... token below, run 'hf auth login', or 'export HF_TOKEN=\"hf_...\"'" \
            "" \
            "Option B — Local checkpoint (directory created for you):" \
            "  Place config.json, tokenizer.json, default-voice.safetensors, and model.q8.gguf in:" \
            "  $target_dir"
    else
        cat >&2 <<EOF

  Gradium Phonon 40M English (gradium/phonon-40m-en) is a gated CC BY-NC 4.0 repo.
  To use it, complete ONE of the following:

  Option A - Authenticate with Hugging Face:
    1. Open https://huggingface.co/gradium/phonon-40m-en and accept the license terms
       (approval is automatic).
    2. Authenticate with either:
         hf auth login
       or export a read token (note 'export'):
         export HF_TOKEN="hf_..."

  Option B - Use an already-downloaded local checkpoint (directory created):
    Place config.json, tokenizer.json, default-voice.safetensors, and model.q8.gguf in:
      $target_dir

EOF
    fi
}

check_40m_access() {
    local show_instructions="${1:-1}"
    local target_dir="$MODEL_DIR/phonon_40m_en"
    ensure_model_dirs
    mkdir -p "$target_dir"

    if local_checkpoint_ready "$target_dir"; then
        ok "found local 40M checkpoint at $target_dir"
        return 0
    fi
    if (( OFFLINE )); then
        warn "offline mode: local 40M checkpoint missing at $target_dir"
        if (( show_instructions )); then
            print_40m_instructions
        fi
        return 1
    fi

    resolve_hf_token
    if [[ -z "$HF_AUTH_TOKEN" ]]; then
        warn "no Hugging Face token found (HF_TOKEN not exported and no cached HF token)"
        if (( show_instructions )); then
            print_40m_instructions
        fi
        return 1
    fi

    local status
    status=$(curl -sS -o /dev/null -w '%{http_code}' -I \
        --connect-timeout 15 --max-time 30 \
        -K <(printf 'header = "Authorization: Bearer %s"\n' "$HF_AUTH_TOKEN") \
        "$HF_BASE/gradium/phonon-40m-en/resolve/main/config.json" 2>/dev/null || printf '000')
    case "$status" in
        200|302|307)
            ok "Hugging Face access verified for gradium/phonon-40m-en"
            return 0
            ;;
        401|403)
            warn "Hugging Face denied access to gradium/phonon-40m-en (HTTP $status)"
            if (( show_instructions )); then
                print_40m_instructions
            fi
            return 1
            ;;
        *)
            warn "could not verify access to gradium/phonon-40m-en (HTTP $status)"
            if (( show_instructions )); then
                print_40m_instructions
            fi
            return 1
            ;;
    esac
}

resolve_40m_interactive() {
    local target_dir="$MODEL_DIR/phonon_40m_en"
    ensure_model_dirs
    mkdir -p "$target_dir"

    local opt_tok="Enter Hugging Face token (hf_...)"
    local opt_imp="Import from a local checkpoint directory"
    local opt_rec="Re-check $target_dir"
    local opt_fb="Fall back to Phonon 31M English (Apache 2.0)"
    local opt_ab="Abort installation"

    local -a opts=()
    if ! (( OFFLINE )); then
        opts+=("$opt_tok")
    fi
    opts+=("$opt_imp" "$opt_rec" "$opt_fb" "$opt_ab")

    local choice="" rc=0
    while true; do
        rc=0
        choice=$(ui_choose "Phonon 40M English — choose how to proceed" "${opts[@]}") || rc=$?
        if (( rc == 2 )); then
            continue
        elif (( rc != 0 )); then
            die "installation cancelled"
        fi

        case "$choice" in
            "$opt_tok")
                local token=""
                token=$(ui_input "Hugging Face token" "hf_..." 1) || continue
                token="${token#"${token%%[![:space:]]*}"}"
                token="${token%"${token##*[![:space:]]}"}"
                if [[ -z "$token" ]]; then
                    warn "no token entered"
                    continue
                fi
                export HF_TOKEN="$token"
                if check_40m_access 0; then
                    local hf_dir token_file existing_tok=""
                    hf_dir="${HF_HOME:-${XDG_CACHE_HOME:-$HOME/.cache}/huggingface}"
                    token_file="$hf_dir/token"
                    if [[ -r "$token_file" ]]; then
                        IFS= read -r existing_tok < "$token_file" || true
                        existing_tok="${existing_tok#"${existing_tok%%[![:space:]]*}"}"
                        existing_tok="${existing_tok%"${existing_tok##*[![:space:]]}"}"
                    fi
                    if [[ "$existing_tok" != "$token" ]]; then
                        if ui_confirm "Save token to $token_file (0600) for future runs?" "n"; then
                            install -dm700 "$hf_dir"
                            (umask 077 && printf '%s\n' "$token" > "$token_file")
                            chmod 600 "$token_file"
                            ok "saved Hugging Face token to $token_file"
                        fi
                    fi
                    return 0
                fi
                ;;
            "$opt_imp")
                local src_dir="" missing_list="" f=""
                src_dir=$(ui_input "Local 40M checkpoint directory" "/path/to/phonon_40m_en" 0) || continue
                src_dir="${src_dir#"${src_dir%%[![:space:]]*}"}"
                src_dir="${src_dir%"${src_dir##*[![:space:]]}"}"
                if (( ${#src_dir} >= 2 )) && { [[ "$src_dir" == \"*\" ]] || [[ "$src_dir" == \'*\' ]]; }; then
                    src_dir="${src_dir:1:${#src_dir}-2}"
                fi
                src_dir="${src_dir/#\~/$HOME}"
                if [[ -z "$src_dir" || ! -d "$src_dir" ]]; then
                    warn "directory not found: ${src_dir:-<empty>}"
                    continue
                fi
                if ! local_checkpoint_ready "$src_dir"; then
                    missing_list=$(missing_checkpoint_files "$src_dir")
                    warn "incomplete 40M checkpoint in $src_dir (missing: $missing_list)"
                    continue
                fi
                mkdir -p "$target_dir"
                for f in config.json tokenizer.json default-voice.safetensors model.q8.gguf; do
                    if [[ ! "$src_dir/$f" -ef "$target_dir/$f" ]]; then
                        cp -f -- "$src_dir/$f" "$target_dir/$f"
                    fi
                done
                ok "imported 40M checkpoint files into $target_dir"
                if check_40m_access 0; then
                    return 0
                fi
                ;;
            "$opt_rec")
                if check_40m_access 0; then
                    return 0
                fi
                local missing_list
                missing_list=$(missing_checkpoint_files "$target_dir")
                if [[ -n "$missing_list" ]]; then
                    warn "still missing in $target_dir: $missing_list"
                fi
                ;;
            "$opt_fb")
                MODEL="31m-en"
                info "switching to Phonon 31M English (31m-en)"
                return 0
                ;;
            "$opt_ab")
                die "installation aborted by user"
                ;;
        esac
    done
}

# --- interactive / unattended choices -----------------------------------------
choose_model() {
    ensure_model_dirs
    if (( ASSUME_YES )) || [[ ! -t 0 ]]; then
        MODEL="${MODEL:-31m-en}"
    elif [[ -z "$MODEL" ]]; then
        local opt_31="Phonon 31M English  · 64.5 MB · Apache 2.0 · zero-auth  [default]"
        local opt_40="Phonon 40M English  · 74.6 MB · CC BY-NC 4.0 · gated HF repo"
        local choice="" rc=0
        while true; do
            rc=0
            choice=$(ui_choose "Model (English, q8 quantized)" "$opt_31" "$opt_40") || rc=$?
            if (( rc == 2 )); then
                continue
            elif (( rc != 0 )); then
                die "installation cancelled"
            fi
            case "$choice" in
                "$opt_31") MODEL="31m-en"; break ;;
                "$opt_40") MODEL="40m-en"; break ;;
            esac
        done
    fi

    if [[ "$MODEL" == "40m-en" ]] && ! (( SKIP_MODELS )); then
        mkdir -p "$MODEL_DIR/phonon_40m_en"
        if ! check_40m_access 1; then
            if ! (( ASSUME_YES )) && [[ -t 0 ]]; then
                resolve_40m_interactive
            else
                die "cannot access gradium/phonon-40m-en without valid auth or local checkpoint"
            fi
        fi
    fi
}

choose_hw() {
    if (( ASSUME_YES )) || [[ ! -t 0 ]]; then
        HW="${HW:-cpu}"
        return 0
    fi
    if [[ -n "$HW" ]]; then
        return 0
    fi
    if (( ! GPU_NVIDIA )); then
        HW="cpu"
        return 0
    fi
    probe_nvidia_cuda
    if (( ! NVIDIA_CUDA_OK )); then
        HW="cpu"
        return 0
    fi

    if (( USE_GUM )); then
        gum style --border rounded --border-foreground 39 --padding "0 2" --margin "1 0 0 0" \
            "NVIDIA GPU detected (compute capability $NVIDIA_COMPUTE_CAP)" \
            "CUDA acceleration will be built/cached in wheels/ for fast GPU synthesis." \
            "(CPU mode remains available for 0 W laptop dGPU D3cold sleep.)"
    else
        printf '\n  Compute Backend (NVIDIA GPU detected, compute capability %s)\n' "$NVIDIA_COMPUTE_CAP"
        printf '  Note: CUDA acceleration is recommended when an NVIDIA GPU is present.\n'
        printf '        CPU mode remains available for 0 W laptop dGPU D3cold sleep.\n'
    fi

    local opt_nv="NVIDIA CUDA (q8 GPU acceleration)   · recommended [default]"
    local opt_cpu="CPU (q8 prebuilt wheel)             · lightweight, 0 W dGPU sleep"
    local choice="" rc=0
    while true; do
        rc=0
        choice=$(ui_choose "Compute Backend" "$opt_nv" "$opt_cpu") || rc=$?
        if (( rc == 2 )); then
            continue
        elif (( rc != 0 )); then
            die "installation cancelled"
        fi
        case "$choice" in
            "$opt_cpu") HW="cpu"; break ;;
            "$opt_nv")  HW="nvidia"; break ;;
        esac
    done
}

check_hw_prereqs() {
    if [[ "$HW" != "nvidia" ]]; then
        return 0
    fi
    [[ -r /proc/driver/nvidia/version ]] || die "NVIDIA kernel driver not loaded (install nvidia-open nvidia-utils and reboot)"
    (( NVIDIA_CUDA_OK )) || probe_nvidia_cuda
    (( NVIDIA_CUDA_OK )) || die "NVIDIA GPU with compute capability >= 7.5 is required for CUDA"
    if [[ -n "$PTTS_WHEEL" ]]; then
        return 0
    fi
    if compgen -G "$WHEELS_DIR/ptts-*.whl" >/dev/null 2>&1 && ! (( UPGRADE )); then
        return 0
    fi
    (( OFFLINE )) && die "offline CUDA install needs --ptts-wheel PATH or a cached wheel in $WHEELS_DIR"
    local -a need=()
    have git   || need+=(git)
    have cargo || need+=(rust)
    have rustc || need+=(rust)
    [[ -x /opt/cuda/bin/nvcc ]] || have nvcc || need+=(cuda)
    if (( ${#need[@]} > 0 )); then
        die "CUDA source build requires: ${need[*]} (install via pacman, supply --ptts-wheel, or choose --hw cpu)"
    fi
}

# --- standard-GIL Python discovery --------------------------------------------
find_standard_python() {
    local series found=""
    for series in 3.15 3.14; do
        if found=$(cd / && env -u VIRTUAL_ENV UV_PYTHON_DOWNLOADS=never uv python find --no-project --managed-python "$series" 2>/dev/null) && \
           [[ "$found" != "$DUSKY_HOME/.venv/"* ]] && \
           "$found" -c 'import sys; assert sys.version_info >= (3, 14) and sys._is_gil_enabled()' >/dev/null 2>&1; then
            printf '%s\n' "$found"
            return 0
        fi
    done
    if ! (( OFFLINE )); then
        info "installing uv-managed standard-GIL CPython 3.15" >&2
        if (cd / && env -u VIRTUAL_ENV uv python install 3.15) >&2 && \
           found=$(cd / && env -u VIRTUAL_ENV UV_PYTHON_DOWNLOADS=never uv python find --no-project --managed-python 3.15 2>/dev/null) && \
           [[ "$found" != "$DUSKY_HOME/.venv/"* ]] && \
           "$found" -c 'import sys; assert sys.version_info >= (3, 14) and sys._is_gil_enabled()' >/dev/null 2>&1; then
            printf '%s\n' "$found"
            return 0
        fi
        warn "uv-managed Python install unavailable; falling back to system python3" >&2
    fi
    if python3 -c 'import sys; assert sys.version_info >= (3, 14) and sys._is_gil_enabled()' >/dev/null 2>&1; then
        command -v python3
        return 0
    fi
    die "a standard-GIL Python >= 3.14 is required (free-threaded 3.14t/3.15t cannot load abi3 wheels)"
}

cuda_ld_library_path() {
    local ld_path="${LD_LIBRARY_PATH:-}" dir
    for dir in /opt/cuda/lib64 /opt/cuda/targets/x86_64-linux/lib; do
        if [[ -d "$dir" && ":$ld_path:" != *":$dir:"* ]]; then
            ld_path="${ld_path:+$ld_path:}$dir"
        fi
    done
    printf '%s' "$ld_path"
}

# --- optional NVIDIA CUDA ptts-pyo3 wheel build -------------------------------
configure_cuda_toolchain() {
    local user_nvcc_ccbin="${NVCC_CCBIN:-}"
    local user_cudahostcxx="${CUDAHOSTCXX:-}"
    local defined_append_path=0
    if [[ -r /etc/profile.d/cuda.sh ]]; then
        if ! declare -F append_path >/dev/null 2>&1; then
            append_path() {
                case ":$PATH:" in
                    *:"$1":*) ;;
                    *) PATH="${PATH:+$PATH:}$1" ;;
                esac
            }
            defined_append_path=1
        fi
        set +u
        # shellcheck disable=SC1091
        source /etc/profile.d/cuda.sh
        set -u
        if (( defined_append_path )); then
            unset -f append_path
        fi
    fi
    [[ -n "$user_nvcc_ccbin" ]] && export NVCC_CCBIN="$user_nvcc_ccbin"
    [[ -n "$user_cudahostcxx" ]] && export CUDAHOSTCXX="$user_cudahostcxx"

    export CUDA_PATH="${CUDA_PATH:-/opt/cuda}"
    export CUDA_ROOT="${CUDA_ROOT:-$CUDA_PATH}"
    export CUDA_TOOLKIT_ROOT_DIR="${CUDA_TOOLKIT_ROOT_DIR:-$CUDA_PATH}"
    if [[ -d "$CUDA_PATH/bin" && ":$PATH:" != *":$CUDA_PATH/bin:"* ]]; then
        export PATH="$CUDA_PATH/bin:$PATH"
    fi
    have nvcc || die "nvcc not found in PATH or $CUDA_PATH/bin"

    local smoke_dir smoke_cu smoke_out
    smoke_dir=$(mktemp -d)
    smoke_cu="$smoke_dir/smoke.cu"
    smoke_out="$smoke_dir/smoke.o"
    printf '__global__ void k() {}\nint main() { return 0; }\n' > "$smoke_cu"

    local -a ccbin_candidates=()
    local cand
    add_ccbin_candidate() {
        local c="$1" e
        if [[ -n "$c" && ! -x "$c" ]]; then
            return 0
        fi
        for e in "${ccbin_candidates[@]}"; do
            [[ "$e" == "$c" ]] && return 0
        done
        ccbin_candidates+=("$c")
    }
    [[ -n "${CUDAHOSTCXX:-}" ]] && add_ccbin_candidate "$CUDAHOSTCXX"
    [[ -n "${NVCC_CCBIN:-}" ]] && add_ccbin_candidate "$NVCC_CCBIN"
    add_ccbin_candidate ""
    for cand in /usr/bin/g++-16 /usr/bin/g++-15 /usr/bin/g++-14 /usr/bin/g++-13; do
        add_ccbin_candidate "$cand"
    done
    unset -f add_ccbin_candidate

    local working_ccbin="__none__"
    for cand in "${ccbin_candidates[@]}"; do
        if [[ -z "$cand" ]]; then
            if env -u NVCC_CCBIN -u CUDAHOSTCXX nvcc -c "$smoke_cu" -o "$smoke_out" >/dev/null 2>&1; then
                working_ccbin=""
                break
            fi
        else
            if nvcc -ccbin "$cand" -c "$smoke_cu" -o "$smoke_out" >/dev/null 2>&1; then
                working_ccbin="$cand"
                break
            fi
        fi
    done

    if [[ "$working_ccbin" == "__none__" ]]; then
        rm -rf -- "$smoke_dir"
        die "nvcc failed host-compiler smoke test (Arch GCC may be newer than nvcc supports; install a compatible gcc14/gcc13 package or use --hw cpu)"
    fi
    if [[ -n "$working_ccbin" ]]; then
        export NVCC_CCBIN="$working_ccbin"
        export CUDAHOSTCXX="$working_ccbin"
        if ! nvcc -c "$smoke_cu" -o "$smoke_out" >/dev/null 2>&1; then
            if [[ " ${NVCC_PREPEND_FLAGS:-} " != *" -ccbin"* ]]; then
                export NVCC_PREPEND_FLAGS="${NVCC_PREPEND_FLAGS:+$NVCC_PREPEND_FLAGS }-ccbin=$working_ccbin"
            fi
        fi
        info "nvcc host compiler verified: $working_ccbin"
    else
        unset NVCC_CCBIN CUDAHOSTCXX
        info "nvcc default host compiler verified"
    fi
    rm -rf -- "$smoke_dir"

    if [[ -n "${CUDARC_CUDA_VERSION:-}" ]]; then
        export CUDARC_CUDA_VERSION
        info "using user CUDARC_CUDA_VERSION=$CUDARC_CUDA_VERSION"
    else
        local nvcc_ver cuda_maj="" cuda_min=""
        nvcc_ver=$(nvcc --version 2>/dev/null || true)
        if [[ "$nvcc_ver" =~ release[[:space:]]+([0-9]+)\.([0-9]+) ]]; then
            cuda_maj="${BASH_REMATCH[1]}"
            cuda_min="${BASH_REMATCH[2]}"
            if (( 10#$cuda_maj > 13 || (10#$cuda_maj == 13 && 10#$cuda_min > 3) )); then
                export CUDARC_CUDA_VERSION="13030"
                warn "CUDA toolkit ${cuda_maj}.${cuda_min} exceeds cudarc 0.19 max (13.3); clamping CUDARC_CUDA_VERSION=13030"
                local cudart_found="" dir
                for dir in "$CUDA_PATH/lib64" "$CUDA_PATH/targets/x86_64-linux/lib" /opt/cuda/lib64 /opt/cuda/targets/x86_64-linux/lib; do
                    if [[ -e "$dir/libcudart.so.13" ]]; then
                        cudart_found="$dir/libcudart.so.13"
                        break
                    fi
                done
                if [[ -n "$cudart_found" ]]; then
                    info "verified CUDA 13 runtime library: $cudart_found"
                else
                    warn "libcudart.so.13 not found under $CUDA_PATH (CUDA ${cuda_maj}.${cuda_min} may be ABI-incompatible with CUDARC_CUDA_VERSION=13030)"
                fi
            else
                info "CUDA toolkit version: ${cuda_maj}.${cuda_min}"
            fi
        fi
    fi

    if [[ -n "${CUDA_COMPUTE_CAP:-}" ]]; then
        export CUDA_COMPUTE_CAP="${CUDA_COMPUTE_CAP/./}"
        info "using user CUDA_COMPUTE_CAP=$CUDA_COMPUTE_CAP"
    else
        local raw_cap cap_num supported_caps chosen_cap="" max_cap="" cap
        raw_cap="${NVIDIA_COMPUTE_CAP:-$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n 1 | tr -d '[:space:]' || true)}"
        cap_num="${raw_cap/./}"
        [[ "$cap_num" =~ ^[0-9]+$ ]] || die "could not determine numeric NVIDIA compute capability (got: '${raw_cap:-empty}')"
        supported_caps=$(nvcc --list-gpu-code 2>/dev/null | sed -n 's/^sm_\([0-9][0-9]*\)$/\1/p' | sort -n | uniq || true)
        if [[ -n "$supported_caps" ]]; then
            while IFS= read -r cap; do
                [[ -n "$cap" ]] || continue
                max_cap="$cap"
                if (( cap <= cap_num )); then
                    chosen_cap="$cap"
                fi
            done <<< "$supported_caps"
            if [[ -z "$chosen_cap" ]]; then
                chosen_cap="$max_cap"
            fi
            if [[ "$chosen_cap" != "$cap_num" ]]; then
                warn "nvcc does not list sm_$cap_num; clamping CUDA_COMPUTE_CAP to sm_$chosen_cap"
            fi
        else
            chosen_cap="$cap_num"
        fi
        export CUDA_COMPUTE_CAP="$chosen_cap"
        info "CUDA_COMPUTE_CAP=$CUDA_COMPUTE_CAP"
    fi
}

build_cuda_wheel() {
    mkdir -p "$WHEELS_DIR"
    REBUILT_PTTS_WHEEL=0
    if [[ -n "$PTTS_WHEEL" ]]; then
        local base
        base=$(basename -- "$PTTS_WHEEL")
        if [[ ! "$PTTS_WHEEL" -ef "$WHEELS_DIR/$base" ]]; then
            cp -f -- "$PTTS_WHEEL" "$WHEELS_DIR/$base"
        fi
        ACTIVE_PTTS_WHEEL="$WHEELS_DIR/$base"
        REBUILT_PTTS_WHEEL=1
        ok "using supplied ptts wheel: $base"
        return 0
    fi

    local existing=""
    existing=$(find "$WHEELS_DIR" -maxdepth 1 -type f -name 'ptts-*.whl' | sort -V | tail -n 1 || true)
    if [[ -n "$existing" ]] && ! (( UPGRADE )); then
        ACTIVE_PTTS_WHEEL="$existing"
        ok "reusing cached CUDA wheel: $(basename -- "$existing")"
        return 0
    fi

    configure_cuda_toolchain
    local build_dir built_wheel=""
    build_dir=$(mktemp -d "${TMPDIR:-/tmp}/dusky_phonon_build.XXXXXX")
    (
        trap 'rm -rf -- "$build_dir"' EXIT
        mkdir -p "$build_dir/out"
        info "cloning xn-ptts ($PTTS_BUILD_TAG) for CUDA wheel build"
        git clone --depth 1 --branch "$PTTS_BUILD_TAG" "$XN_PTTS_REPO" "$build_dir/xn-ptts"

        info "building ptts-pyo3 CUDA wheel via uvx maturin (this may take a few minutes)"
        cd "$build_dir"
        LD_LIBRARY_PATH="$(cuda_ld_library_path)" \
        PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1 \
        PYO3_PYTHON="$VENV_PY" \
        env -u VIRTUAL_ENV uvx --from maturin maturin build --release \
            --manifest-path "$build_dir/xn-ptts/ptts-pyo3/Cargo.toml" \
            --features cuda \
            --interpreter "$VENV_PY" \
            --out "$build_dir/out"

        built_wheel=$(find "$build_dir/out" -maxdepth 1 -type f -name 'ptts-*.whl' | sort -V | tail -n 1 || true)
        [[ -n "$built_wheel" ]] || die "maturin build completed but no ptts-*.whl was produced"
        rm -f "$WHEELS_DIR"/ptts-*.whl
        mv -f -- "$built_wheel" "$WHEELS_DIR/"
    )

    ACTIVE_PTTS_WHEEL=$(find "$WHEELS_DIR" -maxdepth 1 -type f -name 'ptts-*.whl' | sort -V | tail -n 1 || true)
    [[ -n "$ACTIVE_PTTS_WHEEL" ]] || die "maturin build completed but no ptts-*.whl was found in $WHEELS_DIR"
    REBUILT_PTTS_WHEEL=1
    ok "built CUDA wheel: $(basename -- "$ACTIVE_PTTS_WHEEL")"
}

# --- Python uv environment ----------------------------------------------------
write_pyproject() {
    local source_block=""
    if [[ -n "$ACTIVE_PTTS_WHEEL" ]]; then
        local rel_wheel
        rel_wheel="wheels/$(basename -- "$ACTIVE_PTTS_WHEEL")"
        source_block=$(python3 - "$rel_wheel" <<'PYSOURCE'
import json, sys
print('\n[tool.uv.sources]\nptts = { path = ' + json.dumps(sys.argv[1]) + ' }')
PYSOURCE
)
    fi

    cat > "$DUSKY_HOME/pyproject.toml" <<EOF
# Generated by phonon_installer.sh $INSTALLER_VERSION - backend: $HW, model: $MODEL
# Re-run phonon_installer.sh to change backends; "uv sync --locked" reconciles the venv.
[project]
name = "dusky_phonon"
version = "$INSTALLER_VERSION"
description = "Dusky Phonon TTS daemon environment ($HW)"
requires-python = ">=3.14"
dependencies = [
    "ptts>=$PTTS_MIN",
    "numpy>=2.3",
]

[tool.uv]
package = false
$source_block
EOF
    ok "wrote $DUSKY_HOME/pyproject.toml"
}

setup_env() {
    mkdir -p "$DUSKY_HOME" "$MODEL_DIR" "$VOICE_CATALOG_DIR" "$CUSTOM_VOICES_DIR"
    cd "$DUSKY_HOME" || return 1

    local python_request need_venv=0
    python_request=$(find_standard_python)
    info "using standard-GIL Python: $python_request"

    if [[ ! -x "$VENV_PY" ]]; then
        need_venv=1
    elif ! "$VENV_PY" -c 'import sys; assert sys.version_info >= (3, 14) and sys._is_gil_enabled()' >/dev/null 2>&1; then
        warn "existing .venv interpreter is broken or incompatible; recreating"
        need_venv=1
    else
        local req_ver cur_ver
        req_ver=$("$python_request" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
        cur_ver=$("$VENV_PY" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
        if [[ "$req_ver" != "$cur_ver" ]]; then
            info "recreating .venv for Python $req_ver (was $cur_ver)"
            need_venv=1
        fi
    fi
    if (( need_venv )); then
        uv venv --clear --python "$python_request"
    fi
    if [[ -f .venv/pyvenv.cfg ]]; then
        sed -i 's/^include-system-site-packages = true/include-system-site-packages = false/' .venv/pyvenv.cfg
    fi
    printf '%s\n' "$python_request" > .python-version

    local prev_local_wheel=0 curr_local_wheel=0
    [[ -f "$DUSKY_HOME/pyproject.toml" ]] && grep -q '^\[tool\.uv\.sources\]' "$DUSKY_HOME/pyproject.toml" && prev_local_wheel=1

    if [[ "$HW" == "nvidia" || -n "$PTTS_WHEEL" ]]; then
        build_cuda_wheel
    else
        ACTIVE_PTTS_WHEEL=""
        REBUILT_PTTS_WHEEL=0
    fi
    [[ -n "$ACTIVE_PTTS_WHEEL" ]] && curr_local_wheel=1

    write_pyproject
    info "resolving (uv lock) and syncing environment (UV_LINK_MODE=$UV_LINK_MODE)"
    if (( UPGRADE )); then
        uv lock --upgrade
    elif (( OFFLINE )); then
        [[ -f uv.lock ]] || uv lock --offline
    else
        uv lock
    fi
    local -a sync_args=(--locked --python "$python_request")
    if (( REBUILT_PTTS_WHEEL || prev_local_wheel != curr_local_wheel )); then
        sync_args+=(--reinstall-package ptts)
    fi
    uv sync "${sync_args[@]}"

    if [[ ! "$SCRIPT_DIR/dusky_main.py" -ef "$MAIN_PY" ]]; then
        install -m 644 "$SCRIPT_DIR/dusky_main.py" "$MAIN_PY"
    fi
    local venv_ver
    venv_ver=$("$VENV_PY" --version)
    ok "environment ready: $VENV_PY ($venv_ver)"
}

verify_runtime() {
    local ld_path
    ld_path=$(cuda_ld_library_path)

    local ptts_info
    ptts_info=$(LD_LIBRARY_PATH="$ld_path" "$VENV_PY" - <<'PYCHECK'
import importlib.metadata
import pathlib
import sys
import numpy
import ptts

assert sys._is_gil_enabled(), "free-threaded Python is unsupported for abi3 ptts wheels"
ver = importlib.metadata.version("ptts")
pkg_dir = pathlib.Path(ptts.__file__).resolve().parent
so_list = [str(p) for p in pkg_dir.glob("*.so")]
print(f"ptts={ver} numpy={numpy.__version__} so={so_list[0] if so_list else 'none'}")
PYCHECK
)
    info "runtime verified: $ptts_info"

    if [[ "$HW" == "nvidia" ]]; then
        local so_path="${ptts_info##*so=}"
        if [[ -f "$so_path" ]] && have ldd; then
            if LD_LIBRARY_PATH="$ld_path" ldd "$so_path" | grep -qE 'libcu|libnv'; then
                ok "CUDA runtime linkage confirmed in $(basename -- "$so_path")"
            else
                die "ptts wheel at $so_path does not link CUDA libraries (rebuild with --hw nvidia or pass a CUDA --ptts-wheel)"
            fi
        fi
    fi
}

# --- structural artifact validation & atomic downloads -----------------------
validate_artifact() {  # file kind
    "$VENV_PY" - "$1" "$2" <<'PYVALID'
import json
import struct
import sys
from pathlib import Path

path = Path(sys.argv[1])
kind = sys.argv[2]

if not path.is_file() or path.stat().st_size == 0:
    raise SystemExit(f"empty or missing file: {path}")

if kind == "json":
    json.loads(path.read_text(encoding="utf-8"))
elif kind == "jsonl":
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        raise SystemExit(f"empty JSONL: {path}")
    for ln in lines:
        obj = json.loads(ln)
        if not isinstance(obj, dict):
            raise SystemExit(f"invalid JSONL row in {path}")
elif kind == "gguf":
    size = path.stat().st_size
    if size < 40_000_000:
        raise SystemExit(f"GGUF file too small ({size} bytes): {path}")
    with path.open("rb") as fh:
        hdr = fh.read(24)
    if len(hdr) != 24:
        raise SystemExit(f"truncated GGUF header: {path}")
    magic, version, tensor_count, kv_count = struct.unpack("<4sIQQ", hdr)
    if magic != b"GGUF":
        raise SystemExit(f"invalid GGUF magic {magic!r}: {path}")
    if not (2 <= version <= 10) or tensor_count == 0 or tensor_count > 100_000 or kv_count > 100_000:
        raise SystemExit(f"invalid GGUF header (v={version}, tensors={tensor_count}, kv={kv_count}): {path}")
elif kind == "voice_safetensors":
    size = path.stat().st_size
    if size < 1024:
        raise SystemExit(f"safetensors file too small ({size} bytes): {path}")
    with path.open("rb") as fh:
        raw_len = fh.read(8)
        if len(raw_len) != 8:
            raise SystemExit(f"truncated safetensors header: {path}")
        (hdr_len,) = struct.unpack("<Q", raw_len)
        if hdr_len == 0 or hdr_len > 1_048_576 or hdr_len + 8 > size:
            raise SystemExit(f"invalid safetensors header length {hdr_len}: {path}")
        hdr = json.loads(fh.read(hdr_len).decode("utf-8"))
    if "speaker_wavs" not in hdr:
        raise SystemExit(f"voice safetensors missing speaker_wavs tensor: {path}")
    max_end = 0
    for key, meta in hdr.items():
        if key == "__metadata__":
            continue
        offsets = meta.get("data_offsets") if isinstance(meta, dict) else None
        if (
            not isinstance(offsets, list)
            or len(offsets) != 2
            or not all(isinstance(v, int) for v in offsets)
            or offsets[0] < 0
            or offsets[1] < offsets[0]
        ):
            raise SystemExit(f"invalid safetensors offsets for {key!r}: {path}")
        if offsets[1] > max_end:
            max_end = offsets[1]
    if 8 + hdr_len + max_end != size:
        raise SystemExit(f"safetensors byte length mismatch (expected {8 + hdr_len + max_end}, got {size}): {path}")
else:
    raise SystemExit(f"unknown validation kind: {kind}")
PYVALID
}

download_artifact() {  # url dest kind [use_auth]
    local url="$1" dest="$2" kind="$3" use_auth="${4:-0}"
    local tmp="$dest.part"
    mkdir -p "$(dirname -- "$dest")"

    if [[ -f "$dest" ]]; then
        if validate_artifact "$dest" "$kind" >/dev/null 2>&1; then
            return 0
        fi
        (( OFFLINE )) && die "offline mode: cached file failed validation: $dest"
        warn "cached file failed validation, re-downloading: $(basename -- "$dest")"
    fi

    (( OFFLINE )) && die "offline mode requires valid cached file at $dest"

    if [[ "$kind" == json || "$kind" == jsonl ]]; then
        rm -f -- "$tmp"
    fi

    local -a curl_cmd=(
        curl --fail --location --retry 5 --retry-all-errors --retry-delay 2
        --connect-timeout 20 --speed-limit 10240 --speed-time 30
        --continue-at - --silent --show-error --output "$tmp"
    )
    if (( VERBOSE )) && [[ -t 2 ]]; then
        curl_cmd=(
            curl --fail --location --retry 5 --retry-all-errors --retry-delay 2
            --connect-timeout 20 --speed-limit 10240 --speed-time 30
            --continue-at - --progress-bar --output "$tmp"
        )
    fi

    local had_part=0
    [[ -s "$tmp" ]] && had_part=1

    _run_curl() {
        if (( use_auth )) && [[ -n "$HF_AUTH_TOKEN" ]]; then
            "${curl_cmd[@]}" -K <(printf 'header = "Authorization: Bearer %s"\n' "$HF_AUTH_TOKEN") "$url"
        else
            "${curl_cmd[@]}" "$url"
        fi
    }

    if ! _run_curl; then
        if (( had_part )); then
            warn "resume failed for $(basename -- "$dest"); restarting download cleanly"
            rm -f -- "$tmp"
            _run_curl
        else
            return 1
        fi
    fi

    if ! validate_artifact "$tmp" "$kind"; then
        rm -f -- "$tmp"
        die "downloaded file failed validation: $(basename -- "$dest")"
    fi
    mv -f -- "$tmp" "$dest"
}

fetch_checkpoint() {
    local subdir repo target_dir use_auth=0
    subdir=$(model_subdir "$MODEL")
    repo=$(model_repo "$MODEL")
    target_dir="$MODEL_DIR/$subdir"
    [[ "$MODEL" == "40m-en" ]] && use_auth=1
    if (( use_auth )); then
        resolve_hf_token
    fi

    info "caching Phonon checkpoint: $repo (q8) -> $target_dir"
    download_artifact "$HF_BASE/$repo/resolve/main/config.json" "$target_dir/config.json" json "$use_auth"
    download_artifact "$HF_BASE/$repo/resolve/main/tokenizer.json" "$target_dir/tokenizer.json" json "$use_auth"
    download_artifact "$HF_BASE/$repo/resolve/main/default-voice.safetensors" "$target_dir/default-voice.safetensors" voice_safetensors "$use_auth"
    download_artifact "$HF_BASE/$repo/resolve/main/model.q8.gguf" "$target_dir/model.q8.gguf" gguf "$use_auth"
    ok "checkpoint ready: $target_dir (model.q8.gguf)"
}

fetch_english_voices() {
    local filtered_jsonl="$VOICE_CATALOG_DIR/voices.jsonl"
    rm -f -- "$VOICE_CATALOG_DIR/.voices_upstream.jsonl"

    if (( ! ALL_EN_VOICES )) && [[ -f "$filtered_jsonl" ]]; then
        local existing_count=0
        existing_count=$("$VENV_PY" - "$filtered_jsonl" <<'PYCOUNT' 2>/dev/null || printf '0'
import json, sys
from pathlib import Path
n = 0
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line:
        json.loads(line)
        n += 1
print(n)
PYCOUNT
)
        if (( existing_count > 12 )); then
            ALL_EN_VOICES=1
            info "preserving existing full English voice catalog ($existing_count voices)"
        fi
    fi

    if (( OFFLINE )) && [[ -f "$filtered_jsonl" ]]; then
        validate_artifact "$filtered_jsonl" jsonl
        local rel_file
        while IFS= read -r rel_file; do
            [[ -n "$rel_file" ]] || continue
            validate_artifact "$VOICE_CATALOG_DIR/$rel_file" voice_safetensors
        done < <("$VENV_PY" - "$filtered_jsonl" <<'PYOFFV'
import json, sys
from pathlib import Path
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line:
        obj = json.loads(line)
        fn = obj.get("file") or obj.get("filename") or obj.get("path")
        if fn:
            print(fn)
PYOFFV
)
        ok "verified offline English voice catalog ($filtered_jsonl)"
        return 0
    fi

    local tmp_dir upstream_jsonl filtered_tmp
    tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/dusky_phonon_voices.XXXXXX")
    upstream_jsonl="$tmp_dir/voices.jsonl"
    filtered_tmp="$filtered_jsonl.tmp"
    download_artifact "$HF_BASE/$VOICES_REPO/resolve/main/voices.jsonl" "$upstream_jsonl" jsonl 0
    local -a voice_files=()
    mapfile -t voice_files < <("$VENV_PY" - "$upstream_jsonl" "$filtered_tmp" "$ALL_EN_VOICES" <<'PYFILTER'
import json
import sys
from pathlib import Path

US_NAMES = {
    "zoey", "juniper", "everly", "harper", "hadley", "delia",
    "easton", "micah", "trevor", "russell", "preston", "miles",
}

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
all_en = sys.argv[3] == "1"

selected_lines = []
selected_files = []
for raw in src.read_text(encoding="utf-8").splitlines():
    raw = raw.strip()
    if not raw:
        continue
    obj = json.loads(raw)
    name = str(obj.get("name") or "").strip()
    lang = str(obj.get("language") or "").lower()
    locale = str(obj.get("locale") or "").lower()
    filename = str(obj.get("file") or obj.get("filename") or obj.get("path") or "").strip()
    if not name or not filename:
        continue
    if all_en:
        keep = lang.startswith("en") or locale.startswith("en")
    else:
        keep = locale == "en-us" or name.lower() in US_NAMES
    if keep:
        selected_lines.append(json.dumps(obj, ensure_ascii=False))
        selected_files.append(filename)

if not selected_lines:
    raise SystemExit("no English voices matched in upstream voices.jsonl")

dst.write_text("\n".join(selected_lines) + "\n", encoding="utf-8")
for fn in selected_files:
    print(fn)
PYFILTER
)

    rm -rf -- "$tmp_dir"

    info "caching ${#voice_files[@]} English voice embeddings into $VOICE_CATALOG_DIR"
    local rel
    for rel in "${voice_files[@]}"; do
        download_artifact "$HF_BASE/$VOICES_REPO/resolve/main/$rel" "$VOICE_CATALOG_DIR/$rel" voice_safetensors 0
    done
    validate_artifact "$filtered_tmp" jsonl
    mv -f -- "$filtered_tmp" "$filtered_jsonl"
    ok "cached ${#voice_files[@]} English voices offline (default: Zoey)"
}

fetch_models() {
    (( SKIP_MODELS )) && { info "skipping model & voice downloads (--skip-models)"; return 0; }
    fetch_checkpoint
    fetch_english_voices
}

# --- configuration, systemd units, commands -----------------------------------
write_config() {
    mkdir -p "$CONFIG_DIR"
    local device="cpu" created=0
    [[ "$HW" == "nvidia" ]] && device="cuda"

    if [[ -f "$CONFIG_FILE" ]]; then
        "$VENV_PY" "$MAIN_PY" config >/dev/null
    else
        "$VENV_PY" "$MAIN_PY" config --write "$CONFIG_FILE" >/dev/null
        created=1
    fi

    local changed
    changed=$("$VENV_PY" - "$CONFIG_FILE" "$MODEL" "$device" <<'PYPATCH'
import os, re, sys, tempfile, tomllib
from pathlib import Path

cfg_path = Path(sys.argv[1])
target_model, target_device = sys.argv[2], sys.argv[3]
raw = cfg_path.read_text(encoding="utf-8")
parsed = tomllib.loads(raw)
eng = parsed.get("engine", {})
updates = {}
if eng.get("model", "31m-en") != target_model:
    updates["model"] = f'"{target_model}"'
if eng.get("device", "cpu") != target_device:
    updates["device"] = f'"{target_device}"'
if not updates:
    print("0")
    raise SystemExit(0)

lines = raw.splitlines(keepends=True)
out = []
in_engine = False
seen_engine = False
applied = set()

def flush_missing():
    for k, v in updates.items():
        if k not in applied:
            out.append(f"{k} = {v}\n")
            applied.add(k)

for line in lines:
    m_sec = re.match(r"^\s*\[([^\]]+)\]", line)
    if m_sec:
        if in_engine:
            flush_missing()
            in_engine = False
        if m_sec.group(1).strip() == "engine":
            in_engine = True
            seen_engine = True
        out.append(line)
        continue
    if in_engine:
        m_kv = re.match(r"^(\s*)([A-Za-z0-9_]+)(\s*=\s*)(.*?)(\r?\n?)$", line)
        if m_kv and m_kv.group(2) in updates and m_kv.group(2) not in applied:
            key = m_kv.group(2)
            rest = m_kv.group(4)
            comment = ""
            in_q, qch, esc = False, "", False
            for idx, ch in enumerate(rest):
                if esc:
                    esc = False
                    continue
                if in_q and qch == '"' and ch == "\\":
                    esc = True
                    continue
                if not in_q and ch in ('"', "'"):
                    in_q, qch = True, ch
                    continue
                if in_q and ch == qch:
                    in_q, qch = False, ""
                    continue
                if not in_q and ch == "#":
                    comment = "  " + rest[idx:]
                    break
            nl = m_kv.group(5) or "\n"
            out.append(f"{m_kv.group(1)}{key}{m_kv.group(3)}{updates[key]}{comment}{nl}")
            applied.add(key)
            continue
    out.append(line)

if in_engine:
    flush_missing()
elif not seen_engine:
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    out.append("\n[engine]\n")
    flush_missing()

new_text = "".join(out)
tomllib.loads(new_text)
fd, tmp = tempfile.mkstemp(prefix=".config.toml.", dir=cfg_path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(new_text)
    os.chmod(tmp, cfg_path.stat().st_mode & 0o777)
    os.replace(tmp, cfg_path)
except BaseException:
    Path(tmp).unlink(missing_ok=True)
    raise
print("1")
PYPATCH
)
    if (( created )); then
        ok "wrote $CONFIG_FILE (model = $MODEL, device = $device, quant = q8, voice = Zoey)"
    elif [[ "$changed" == "1" ]]; then
        ok "updated $CONFIG_FILE in-place (model = $MODEL, device = $device)"
    else
        info "kept existing $CONFIG_FILE"
    fi
}

write_units() {
    (( NO_SYSTEMD )) && { info "skipping systemd units (--no-systemd)"; return 0; }
    mkdir -p "$UNIT_DIR"

    local socket_path sock_state
    socket_path=$("$VENV_PY" - "$MAIN_PY" "$CONFIG_FILE" <<'PYSOCKET'
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("dusky_phonon", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
p = Path(sys.argv[2])
print(m.resolve_paths(m.load_config(p), p).socket)
PYSOCKET
)

    python3 - \
        "$SCRIPT_DIR/dusky_phonon.socket" "$UNIT_DIR/dusky_phonon.socket" \
        "$SCRIPT_DIR/dusky_phonon.service" "$UNIT_DIR/dusky_phonon.service" \
        "$DUSKY_HOME" "$VENV_PY" "$MAIN_PY" "$CONFIG_FILE" "$socket_path" <<'PYUNIT'
import os
import re
import sys
from pathlib import Path

src_sock, dst_sock, src_svc, dst_svc, dhome, vpy, mpy, cfg, sock = sys.argv[1:]
home = os.path.expanduser("~")
config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"

def spec_path(path: str, kind: str, quote_exec: bool = False) -> str:
    if kind == "runtime" and path.startswith(runtime + "/"):
        out = "%t/" + path[len(runtime) + 1:].replace("%", "%%")
    elif kind == "config" and path.startswith(config_home + "/"):
        out = "%E/" + path[len(config_home) + 1:].replace("%", "%%")
    elif path.startswith(home + "/"):
        out = "%h/" + path[len(home) + 1:].replace("%", "%%")
    else:
        out = path.replace("%", "%%")
    if quote_exec:
        out = out.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
        return f'"{out}"'
    return out

unit_home = spec_path(dhome, "home")
unit_py = spec_path(vpy, "home", quote_exec=True)
unit_main = spec_path(mpy, "home", quote_exec=True)
unit_cfg_arg = spec_path(cfg, "config", quote_exec=True)
unit_sock = spec_path(sock, "runtime")
unit_sock_arg = spec_path(sock, "runtime", quote_exec=True)
unit_cfg_env = spec_path(cfg, "config").replace("\\", "\\\\").replace('"', '\\"')

sock_text = Path(src_sock).read_text(encoding="utf-8")
sock_text, n_sock = re.subn(
    r"(?m)^ListenStream=.*$",
    lambda _: f"ListenStream={unit_sock}",
    sock_text,
    count=1,
)
if n_sock != 1:
    raise SystemExit(f"expected ListenStream= in {src_sock}")
Path(dst_sock).write_text(sock_text, encoding="utf-8")

svc_text = Path(src_svc).read_text(encoding="utf-8")
replacements = (
    (r"(?m)^ExecStart=.*$", f"ExecStart={unit_py} -X utf8 -u {unit_main} --config {unit_cfg_arg} --socket {unit_sock_arg} daemon"),
    (r"(?m)^WorkingDirectory=.*$", f"WorkingDirectory={unit_home}"),
    (r'(?m)^Environment="DUSKY_PHONON_CONFIG=.*"$', f'Environment="DUSKY_PHONON_CONFIG={unit_cfg_env}"'),
)
for pattern, repl in replacements:
    svc_text, count = re.subn(pattern, lambda _, r=repl: r, svc_text, count=1)
    if count != 1:
        raise SystemExit(f"expected directive matching {pattern} in {src_svc}")
Path(dst_svc).write_text(svc_text, encoding="utf-8")
PYUNIT

    if have systemctl && systemctl --user show-environment >/dev/null 2>&1; then
        systemctl --user daemon-reload
        systemctl --user stop dusky_phonon.service dusky_phonon_adhoc.service >/dev/null 2>&1 || true
        systemctl --user reset-failed dusky_phonon.service dusky_phonon_adhoc.service >/dev/null 2>&1 || true
        systemctl --user stop dusky_phonon.socket >/dev/null 2>&1 || true
        systemctl --user enable --now dusky_phonon.socket
        sock_state=$(systemctl --user is-active dusky_phonon.socket)
        ok "systemd: dusky_phonon.socket enabled ($sock_state)"
    else
        mkdir -p "$UNIT_DIR/sockets.target.wants"
        ln -sfn "../dusky_phonon.socket" "$UNIT_DIR/sockets.target.wants/dusky_phonon.socket"
        ok "systemd: installed units and enabled dusky_phonon.socket for next login (no active user bus)"
    fi
}

install_trigger() {
    mkdir -p "$TRIGGER_DIR" "$HOME/.local/bin" "$CONFIG_DIR"

    if [[ "$SCRIPT_DIR/trigger.sh" -ef "$TRIGGER_DIR/trigger.sh" ]]; then
        chmod 755 "$TRIGGER_DIR/trigger.sh"
        ok "trigger.sh already in place ($TRIGGER_DIR/trigger.sh)"
    else
        install -Dm755 "$SCRIPT_DIR/trigger.sh" "$TRIGGER_DIR/trigger.sh"
        ok "installed $TRIGGER_DIR/trigger.sh"
    fi

    if [[ -f "$SCRIPT_DIR/voices_guide.md" && ! "$SCRIPT_DIR/voices_guide.md" -ef "$TRIGGER_DIR/voices_guide.md" ]]; then
        install -Dm644 "$SCRIPT_DIR/voices_guide.md" "$TRIGGER_DIR/voices_guide.md"
    fi

    printf '%s\n' "$DUSKY_HOME" > "$CONFIG_DIR/install-path"
    ln -sfn "$TRIGGER_DIR/trigger.sh" "$HOME/.local/bin/dusky_phonon"
    ok "symlinked ~/.local/bin/dusky_phonon"

    if [[ -f "$SCRIPT_DIR/tui_phonon.py" ]]; then
        if [[ ! "$SCRIPT_DIR/tui_phonon.py" -ef "$TRIGGER_DIR/tui_phonon.py" ]]; then
            install -Dm755 "$SCRIPT_DIR/tui_phonon.py" "$TRIGGER_DIR/tui_phonon.py"
        else
            chmod 755 "$TRIGGER_DIR/tui_phonon.py"
        fi
    fi

    if [[ -f "$TRIGGER_DIR/tui_phonon.py" && -f "$DUSKY_TUI_ROOT/python/main/main.py" ]]; then
        ln -sfn "$TRIGGER_DIR/tui_phonon.py" "$HOME/.local/bin/dusky_phonon_tui"
        ok "symlinked ~/.local/bin/dusky_phonon_tui -> tui_phonon.py"
    elif [[ -L "$HOME/.local/bin/dusky_phonon_tui" ]]; then
        rm -f "$HOME/.local/bin/dusky_phonon_tui"
    fi
}

self_test() {
    (( SKIP_SELFTEST )) && { info "skipping self test (--skip-selftest)"; return 0; }
    local ld_path device="cpu"
    [[ "$HW" == "nvidia" ]] && device="cuda"
    ld_path=$(cuda_ld_library_path)
    if (( SKIP_MODELS )); then
        info "self test: running doctor diagnostics (synthesis skipped due to --skip-models)"
        LD_LIBRARY_PATH="$ld_path" \
            DUSKY_PHONON_MODEL="$MODEL" DUSKY_PHONON_DEVICE="$device" \
            "$VENV_PY" "$MAIN_PY" doctor
        return 0
    fi
    info "self test: doctor + offline synthesis benchmark (model=$MODEL, device=$device)"
    if LD_LIBRARY_PATH="$ld_path" \
        DUSKY_PHONON_MODEL="$MODEL" DUSKY_PHONON_DEVICE="$device" \
        "$VENV_PY" "$MAIN_PY" doctor --synth; then
        ok "self test passed"
    else
        die "self test failed; inspect the diagnostic above"
    fi
}

backend_label() {
    if [[ "$HW" == "nvidia" ]]; then
        printf 'NVIDIA CUDA (q8)'
    else
        printf 'CPU (q8)'
    fi
}

summary() {
    local blabel
    blabel=$(backend_label)
    printf '\n%sReady%s · %s · %s · Voice: Zoey\n\n' "$C_OK" "$C_END" "$blabel" "$MODEL"
    printf '  Read     %q --text "Hello from Dusky Phonon."\n' "$HOME/.local/bin/dusky_phonon"
    [[ ! -e "$HOME/.local/bin/dusky_phonon_tui" ]] || printf '  Settings %q\n' "$HOME/.local/bin/dusky_phonon_tui"
    printf '  Config   %s\n  Log      %s\n' "$CONFIG_FILE" "$INSTALL_LOG"
}

# --- main ---------------------------------------------------------------------
preflight
ensure_gum
if (( USE_GUM )); then
    ui_banner "Dusky Phonon TTS Installer v$INSTALLER_VERSION" "Gradium Phonon · English · 24 kHz streaming"
else
    info "Dusky Phonon installer $INSTALLER_VERSION"
fi
scan_gpus
choose_model
choose_hw
check_hw_prereqs
ensure_model_dirs
INSTALL_LOG="$DUSKY_HOME/install.log"
: > "$INSTALL_LOG"
printf '\n'
info "Selection: model=$MODEL backend=$(backend_label)"
run_step "Preparing Python environment" setup_env
run_step "Verifying runtime" verify_runtime
run_step "Preparing models & English voices" fetch_models
run_step "Writing configuration" write_config
(( NO_SYSTEMD )) || run_step "Enabling on-demand service" write_units
run_step "Installing commands" install_trigger
run_step "Testing installation" self_test
summary
