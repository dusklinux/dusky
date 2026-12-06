#!/usr/bin/env bash
#d: Install the Bibata cursor theme

set -Eeuo pipefail
shopt -s inherit_errexit
umask 022

# Configuration
readonly THEME_NAME="Bibata-Modern-Classic"
readonly DEFAULT_CURSOR_SIZE=20
readonly REPO_URL="https://github.com/ful1e5/Bibata_Cursor"
readonly LOCK_TIMEOUT_S=30

: "${HOME:?HOME must be set}"
if [[ ${XDG_DATA_HOME-} != /* ]]; then
    XDG_DATA_HOME="${HOME}/.local/share"
fi
if [[ ${XDG_CONFIG_HOME-} != /* ]]; then
    XDG_CONFIG_HOME="${HOME}/.config"
fi
if [[ ${XDG_CACHE_HOME-} != /* ]]; then
    XDG_CACHE_HOME="${HOME}/.cache"
fi
if [[ ${XDG_RUNTIME_DIR-} == /* ]]; then
    LOCK_DIR="${XDG_RUNTIME_DIR}"
else
    LOCK_DIR="${XDG_CACHE_HOME}"
fi
readonly XDG_DATA_HOME
readonly XDG_CONFIG_HOME
readonly XDG_CACHE_HOME
readonly LOCK_DIR
readonly ICON_DIR="${XDG_DATA_HOME}/icons"
readonly THEME_PATH="${ICON_DIR}/${THEME_NAME}"
readonly CURSOR_CONF="${XDG_CONFIG_HOME}/dusky/settings/cursor.conf"
readonly LOCK_FILE="${LOCK_DIR}/dusky-cursor.lock"

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
readonly SCRIPT_DIR

# Network settings (split: tiny version probe vs multi-MB download)
readonly CURL_CONNECT_TIMEOUT=10
readonly CURL_VERSION_TIMEOUT=15
readonly CURL_DOWNLOAD_TIMEOUT=120
readonly CURL_RETRIES=3
readonly CURL_RETRY_DELAY=2
readonly -a CURL_COMMON=(
    --location
    --proto '=https'
    --proto-redir '=https'
    --tlsv1.2
    --max-redirs 5
    --connect-timeout "${CURL_CONNECT_TIMEOUT}"
    --retry "${CURL_RETRIES}"
    --retry-all-errors
    --retry-delay "${CURL_RETRY_DELAY}"
    --retry-max-time 60
)

# Colors
if [[ -z ${NO_COLOR-} ]] && [[ -n ${TERM-} ]] && [[ -t 1 ]] && command -v tput &>/dev/null && [[ $(tput colors 2>/dev/null || echo -1) -ge 8 ]]; then
    BLUE=$(tput setaf 4 2>/dev/null || true)
    GREEN=$(tput setaf 2 2>/dev/null || true)
    YELLOW=$(tput setaf 3 2>/dev/null || true)
    RED=$(tput setaf 1 2>/dev/null || true)
    RESET=$(tput sgr0 2>/dev/null || true)
else
    BLUE='' GREEN='' YELLOW='' RED='' RESET=''
fi

# Logging
log_info()    { printf -- "%s[INFO]%s %s\n" "${BLUE}" "${RESET}" "$*"; }
log_success() { printf -- "%s[OK]%s %s\n" "${GREEN}" "${RESET}" "$*"; }
log_warn()    { printf -- "%s[WARN]%s %s\n" "${YELLOW}" "${RESET}" "$*" >&2; }
log_error()   { printf -- "%s[ERROR]%s %s\n" "${RED}" "${RESET}" "$*" >&2; }

die() { log_error "$*"; exit 1; }

trap 'log_error "Unexpected failure (exit $?) at line ${LINENO}: ${BASH_COMMAND}"' ERR

usage() {
    printf -- 'Usage: %s [-h|--help]\n' "${0##*/}"
    printf -- 'Install the Bibata cursor theme (%s) to %s.\n' "${THEME_NAME}" "${ICON_DIR}"
}

check_dependencies() {
    local cmd
    for cmd in curl tar xz flock mktemp mkdir mv rm chmod; do
        command -v "$cmd" &>/dev/null || die "Missing dependency: $cmd"
    done
}

read_configured_size() {
    local val=""
    if [[ -r "${CURSOR_CONF}" ]]; then
        while IFS='=' read -r k v || [[ -n ${k:-} || -n ${v:-} ]]; do
            k="${k//[[:space:]]/}"
            if [[ $k == "SIZE" ]]; then
                v="${v//[[:space:]\"\']/}"
                if [[ $v =~ ^[0-9]+$ ]] && (( v >= 1 && v <= 256 )); then
                    val="$v"
                fi
            fi
        done < "${CURSOR_CONF}"
    fi
    printf -- '%s' "${val:-${DEFAULT_CURSOR_SIZE}}"
}

dusky_is_configured_or_installed() {
    if [[ -d "${ICON_DIR}/Dusky-A/cursors" ]] \
        || [[ -d "${ICON_DIR}/Dusky-B/cursors" ]]; then
        return 0
    fi
    if [[ -r "${CURSOR_CONF}" ]]; then
        local k v
        while IFS='=' read -r k v || [[ -n ${k:-} || -n ${v:-} ]]; do
            k="${k//[[:space:]]/}"
            if [[ $k == "THEME" ]]; then
                v="${v//[[:space:]\"\']/}"
                if [[ $v == "Dusky" || $v == "Dusky-A" || $v == "Dusky-B" ]]; then
                    return 0
                fi
            fi
        done < "${CURSOR_CONF}"
    fi
    return 1
}

get_latest_version() {
    local url
    url=$(curl -q -sS "${CURL_COMMON[@]}" --fail \
        --max-time "${CURL_VERSION_TIMEOUT}" \
        -o /dev/null -w '%{url_effective}' \
        "${REPO_URL}/releases/latest") || return 1

    url="${url%%\?*}"
    url="${url%%\#*}"
    url="${url%/}"

    [[ $url == "${REPO_URL}/releases/tag/"* ]] || return 1
    local version="${url#"${REPO_URL}/releases/tag/"}"
    if [[ ! $version =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then
        return 1
    fi
    printf -- '%s' "$version"
}

update_default_index() {
    local default_dir="${ICON_DIR}/default"
    mkdir -p -- "$default_dir" || die "Cannot create ${default_dir}"
    INDEX_TEMP=$(mktemp -- "${default_dir}/.index.theme.XXXXXX") || die "Cannot create temp index.theme"
    printf -- '[Icon Theme]\nName=Default\nComment=Default Cursor Theme\nInherits=%s\n' \
        "${THEME_NAME}" > "$INDEX_TEMP" || die "Cannot write index.theme"
    chmod 0644 -- "$INDEX_TEMP" || die "Cannot chmod index.theme"
    mv -fT --no-copy -- "$INDEX_TEMP" "${default_dir}/index.theme" || die "Cannot install index.theme"
    INDEX_TEMP=""
    log_info "Updated default index.theme fallback."
}

swap_theme_dir() {
    local staged_theme="$1"
    if [[ -e ${THEME_PATH} || -L ${THEME_PATH} ]]; then
        if ! mv -T --exchange --no-copy -- "$staged_theme" "${THEME_PATH}" 2>/dev/null; then
            # Fallback for overlayfs/ISO filesystems lacking RENAME_EXCHANGE.
            BACKUP_DIR="${ICON_DIR}/.${THEME_NAME}.old.$$"
            rm -rf -- "${BACKUP_DIR}"
            mv -T --no-copy -- "${THEME_PATH}" "${BACKUP_DIR}" \
                || die "Could not move existing theme aside (existing theme untouched)."
            if ! mv -T --no-copy -- "$staged_theme" "${THEME_PATH}"; then
                mv -T --no-copy -- "${BACKUP_DIR}" "${THEME_PATH}" 2>/dev/null || true
                BACKUP_DIR=""
                die "Install swap failed; restored previous theme."
            fi
            rm -rf -- "${BACKUP_DIR}" || log_warn "Could not remove backup dir: ${BACKUP_DIR}"
            BACKUP_DIR=""
        fi
    else
        mv -T --no-copy --update=none-fail -- "$staged_theme" "${THEME_PATH}" \
            || die "Atomic install failed."
    fi
}

# Temporary paths and lock FD (cleaned on exit).
STAGING_DIR=""
BACKUP_DIR=""
INDEX_TEMP=""
LOCK_FD=""
cleanup_staging() {
    if [[ -n ${LOCK_FD:-} ]]; then
        flock -u "$LOCK_FD" 2>/dev/null || true
        exec {LOCK_FD}>&- 2>/dev/null || true
        LOCK_FD=""
    fi
    if [[ -n ${INDEX_TEMP:-} ]]; then
        rm -f -- "$INDEX_TEMP" || log_warn "Could not remove temporary index.theme: ${INDEX_TEMP}"
    fi
    if [[ -n "${BACKUP_DIR:-}" && -e "${BACKUP_DIR}" && -d "${THEME_PATH}" ]]; then
        rm -rf -- "${BACKUP_DIR}" || log_warn "Could not remove backup directory: ${BACKUP_DIR}"
    fi
    BACKUP_DIR=""
    if [[ -n "${STAGING_DIR:-}" && -d "${STAGING_DIR}" ]]; then
        rm -rf -- "${STAGING_DIR}" || log_warn "Could not remove staging directory: ${STAGING_DIR}"
    fi
    STAGING_DIR=""
}
trap cleanup_staging EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Main execution
main() {
    (( $# <= 1 )) || die "Expected at most one argument (see --help)."
    case "${1-}" in
        -h|--help) usage; return 0 ;;
        '') ;;
        *) die "Unknown option: $1 (see --help)" ;;
    esac

    log_info "Starting Bibata Cursor setup..."
    check_dependencies

    local cursor_size
    cursor_size=$(read_configured_size)

    # --- Version Detection ---
    log_info "Resolving latest version..."
    local latest_ver
    latest_ver=$(get_latest_version) || die "Could not detect latest version from GitHub."

    log_info "Target: ${THEME_NAME} (${latest_ver}) @ ${cursor_size}px"

    # --- Preparation ---
    local dl_url="${REPO_URL}/releases/download/${latest_ver}/${THEME_NAME}.tar.xz"
    mkdir -p -- "${ICON_DIR}" || die "Cannot create ${ICON_DIR}"

    STAGING_DIR=$(mktemp -d -- "${ICON_DIR}/.bibata-staging.XXXXXX") || die "Cannot create staging dir"
    local tmpfile="${STAGING_DIR}/dl.tar.xz"

    # --- Atomic download to file ---
    log_info "Downloading..."
    if ! curl -q -fS "${CURL_COMMON[@]}" \
            --speed-limit 1024 --speed-time 30 \
            --max-time "${CURL_DOWNLOAD_TIMEOUT}" \
            --remove-on-error \
            -o "$tmpfile" "$dl_url"; then
        die "Download failed (existing theme untouched)."
    fi

    # --- Extract into staging, never into the live dir ---
    log_info "Extracting..."
    if ! tar -xJ --no-same-owner --no-same-permissions --no-acls --no-selinux --no-xattrs -f "$tmpfile" -C "${STAGING_DIR}"; then
        die "Extraction failed (existing theme untouched)."
    fi
    local staged_theme="${STAGING_DIR}/${THEME_NAME}"
    [[ -f "${staged_theme}/index.theme" && -s "${staged_theme}/cursors/left_ptr" ]] \
        || die "Archive has unexpected layout (missing index.theme or usable cursors/left_ptr)."

    # Guard the directory swap with the shared cursor lock, then release before
    # invoking dusky_cursor.py (which acquires the same lock).
    mkdir -p -- "${LOCK_DIR}" || die "Cannot create lock dir ${LOCK_DIR}"
    exec {LOCK_FD}>>"${LOCK_FILE}"
    flock -w "${LOCK_TIMEOUT_S}" "$LOCK_FD" \
        || die "Could not acquire cursor lock ${LOCK_FILE} within ${LOCK_TIMEOUT_S}s."
    swap_theme_dir "$staged_theme"
    flock -u "$LOCK_FD" 2>/dev/null || true
    exec {LOCK_FD}>&-
    LOCK_FD=""

    [[ -d "${THEME_PATH}" ]] || die "Install verification failed."
    log_success "Installed to ${THEME_PATH}"

    # --- Configuration ---
    # When Dusky is installed or configured, delegate reconciliation so a rerun
    # rebuilds the active Dusky A/B slot from the refreshed Bibata bitmaps.
    local dusky_script="${SCRIPT_DIR}/../../cursor/color/dusky_cursor.py"
    [[ -f "${dusky_script}" ]] || dusky_script="${HOME}/user_scripts/cursor/color/dusky_cursor.py"
    if [[ -f "${dusky_script}" ]] && dusky_is_configured_or_installed; then
        command -v python3 &>/dev/null || die "Bibata installed; python3 is required to reconcile Dusky."
        log_info "Dusky cursor setup detected; reconciling via dusky_cursor.py..."
        if python3 "${dusky_script}" --apply --quiet; then
            log_success "Cursor settings reconciled via Dusky."
            return 0
        else
            die "Bibata installed, but Dusky reconciliation failed; standalone overrides skipped."
        fi
    fi

    # Standalone Bibata path (no Dusky configured/installed).
    update_default_index

    if command -v hyprctl &>/dev/null && [[ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]]; then
        log_info "Applying to Hyprland..."
        local response
        if response=$(hyprctl setcursor "${THEME_NAME}" "${cursor_size}") && [[ $response == "ok" ]]; then
            log_success "Cursor active (${THEME_NAME} @ ${cursor_size}px)."
        else
            log_warn "hyprctl setcursor failed at ${cursor_size}px: ${response:-no response}"
        fi
    else
        log_warn "Hyprland not running/detected. Cursor installed but not active."
    fi
}

main "$@"
