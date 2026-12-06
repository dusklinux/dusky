#!/usr/bin/env bash
#d: Configure global CDN + fresh score-sorted HTTPS pacman mirrors

set -euo pipefail

readonly TARGET_FILE='/etc/pacman.d/mirrorlist'
readonly REFLECTOR_CONF='/etc/xdg/reflector/reflector.conf'
readonly LOCK_TIMEOUT_RC=75
readonly PACMAN_LOCK_WAIT=60
readonly REFLECTOR_TIMEOUT=20
readonly REFLECTOR_KILL_AFTER=5

# Single source of truth for direct reflector runs and reflector.conf.
# Zero benchmarking: fetch only mirrorstatus.json (~300 KiB) and take the top 20
# score-sorted HTTPS backups behind the global Anycast/GeoDNS CDNs.
readonly -a REFLECTOR_ARGS=(
    --protocol https
    --age 12
    --score 20
    --connection-timeout 5
)

declare -A ACTIVE_TMPS=()

register_tmp() { ACTIVE_TMPS[$1]=1; }

release_tmp() {
    local path=$1
    [[ -n $path ]] || return 0
    rm -f -- "$path" || true
    unset 'ACTIVE_TMPS[$path]'
}

untrack_tmp() {
    local path=$1
    [[ -n $path ]] || return 0
    unset 'ACTIVE_TMPS[$path]'
}

cleanup() {
    local path
    for path in "${!ACTIVE_TMPS[@]}"; do
        rm -f -- "$path" || true
    done
    ACTIVE_TMPS=()
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -t 1 ]]; then
    readonly C_G=$'\e[32m' C_Y=$'\e[33m' C_B=$'\e[34m' C_NC=$'\e[0m'
else
    readonly C_G='' C_Y='' C_B='' C_NC=''
fi

if [[ -t 2 ]]; then
    readonly E_R=$'\e[31m' E_NC=$'\e[0m'
else
    readonly E_R='' E_NC=''
fi

log_info()    { printf '%s:: %s%s\n' "$C_B" "$1" "$C_NC"; }
log_ok()      { printf '%s:: %s%s\n' "$C_G" "$1" "$C_NC"; }
log_warn()    { printf '%s:: %s%s\n' "$C_Y" "$1" "$C_NC"; }
log_err()     { printf '%s!! %s%s\n' "$E_R" "$1" "$E_NC" >&2; }
log_offline() { log_warn 'No internet connection detected. Please connect to the internet and re-run to sync mirrors.'; }

PACMAN_LAST_NET_ERR=0

# Uses libcurl (same transport stack as pacman) so VPNs, IPv6-only links, and
# http(s)_proxy/all_proxy work without routing-table false negatives.
has_internet() {
    command -v curl &>/dev/null || return 0
    curl -fsSI --connect-timeout 3 --max-time 5 https://fastly.mirror.pkgbuild.com/ -o /dev/null 2>/dev/null ||
        curl -fsSI --connect-timeout 3 --max-time 5 https://archlinux.org/ -o /dev/null 2>/dev/null
}

discover_pacman_lock() {
    local db_path='/var/lib/pacman' detected=''
    if command -v pacman-conf &>/dev/null; then
        detected=$(pacman-conf DBPath 2>/dev/null) || detected=''
        if [[ -n $detected ]]; then
            while [[ $detected == */ && $detected != / ]]; do
                detected=${detected%/}
            done
            [[ $detected == / ]] && detected=''
            db_path=$detected
        fi
    fi
    printf '%s/db.lck\n' "$db_path"
}

discover_fallback_arch() {
    local -a arches=()
    local arch=''
    if command -v pacman-conf &>/dev/null; then
        mapfile -t arches < <(pacman-conf Architecture 2>/dev/null || true)
    fi
    if (( ${#arches[@]} == 0 )); then
        arches=("$(uname -m)")
    fi

    for arch in "${arches[@]}"; do
        if [[ $arch == auto ]]; then
            arch=$(uname -m)
        fi
        # Official Arch mirrors serve x86_64 packages even on x86_64_v3/v4 systems.
        if [[ $arch == x86_64 || $arch == x86_64_v* ]]; then
            printf 'x86_64\n'
            return 0
        fi
    done

    # Preserve pacman's literal $arch placeholder on non-x86_64 architectures.
    # shellcheck disable=SC2016
    printf '$arch\n'
}

is_cancel_rc() { (( $1 == 130 || $1 == 143 )); }

PACMAN_LOCK=$(discover_pacman_lock)
readonly PACMAN_LOCK

FALLBACK_ARCH=$(discover_fallback_arch)
readonly FALLBACK_ARCH

# Fastly Anycast CDN first, GeoDNS second, matching Arch Linux's upstream priority.
# Keep pacman's $repo placeholder literal.
readonly FALLBACK_MIRRORS="## Global CDN mirrors
Server = https://fastly.mirror.pkgbuild.com/\$repo/os/${FALLBACK_ARCH}
Server = https://geo.mirror.pkgbuild.com/\$repo/os/${FALLBACK_ARCH}"

has_active_systemd() {
    [[ -d /run/systemd/system ]] || return 1
    # arch-chroot bind-mounts /run from the live host, so check chroot status too.
    if command -v systemd-detect-virt &>/dev/null && systemd-detect-virt --chroot --quiet; then
        return 1
    fi
    return 0
}

ensure_root() {
    (( EUID == 0 )) && return 0

    local self=$0
    if command -v realpath &>/dev/null; then
        self=$(realpath -e -- "$0" 2>/dev/null || printf '%s' "$0")
    fi

    if command -v sudo &>/dev/null; then
        log_info 'Elevated privileges required.'
        exec sudo -- "$self" "$@"
    elif has_active_systemd && command -v run0 &>/dev/null; then
        log_info 'Elevated privileges required.'
        exec run0 --background= -- "$self" "$@"
    else
        log_err 'Root privileges are required, but neither sudo nor active run0 is available.'
        return 1
    fi
}

write_text_file_atomic() {
    local target=$1 content=$2 tmp rc=0
    mkdir -p -- "${target%/*}" || return
    tmp=$(mktemp "${target}.tmp.XXXXXX") || return
    register_tmp "$tmp"

    if printf '%s\n' "$content" > "$tmp" &&
       chmod 0644 "$tmp" &&
       mv -fT -- "$tmp" "$target"; then
        untrack_tmp "$tmp"
        return 0
    else
        rc=$?
    fi

    release_tmp "$tmp"
    return "$rc"
}

apply_arch_fallback_mirrorlist() {
    log_warn 'Applying global CDN fallback mirrors.'
    write_text_file_atomic "$TARGET_FILE" "$FALLBACK_MIRRORS"
}

has_local_file_mirrors() {
    local file=$1 line
    [[ -r $file ]] || return 1
    while IFS= read -r line || [[ -n $line ]]; do
        line=${line%$'\r'}
        if [[ $line =~ ^[[:space:]]*Server[[:space:]]*=[[:space:]]*file://[^[:space:]]+ ]]; then
            return 0
        fi
    done < "$file"
    return 1
}

has_active_network_mirrors() {
    local file=$1 line
    [[ -r $file ]] || return 1
    while IFS= read -r line || [[ -n $line ]]; do
        line=${line%$'\r'}
        if [[ $line =~ ^[[:space:]]*Server[[:space:]]*=[[:space:]]*https?://[^[:space:]]+ ]]; then
            return 0
        fi
    done < "$file"
    return 1
}

# Prefix all internal locals with __ihm_ to avoid Bash nameref scope collisions.
inspect_https_mirrors() {
    local __ihm_file=$1
    local -n __ihm_out_count=$2
    local __ihm_has_host=0
    if (( $# >= 3 )); then
        local -n __ihm_out_host=$3
        __ihm_out_host=''
        __ihm_has_host=1
    fi
    local __ihm_line __ihm_count=0 __ihm_top_host=''

    __ihm_out_count=0
    [[ -r $__ihm_file ]] || return 1

    while IFS= read -r __ihm_line || [[ -n $__ihm_line ]]; do
        __ihm_line=${__ihm_line%$'\r'}
        if [[ $__ihm_line =~ ^[[:space:]]*Server[[:space:]]*=[[:space:]]*https://(\[[^]]+\]|[^/:[:space:]]+) ]]; then
            (( ++__ihm_count ))
            if [[ -z $__ihm_top_host ]]; then
                __ihm_top_host=${BASH_REMATCH[1]}
            fi
        fi
    done < "$__ihm_file"

    __ihm_out_count=$__ihm_count
    if (( __ihm_has_host )); then
        __ihm_out_host=$__ihm_top_host
    fi
    (( __ihm_count > 0 ))
}

# Prepend global CDNs and deduplicate any Fastly/GeoDNS lines returned by reflector.
# Prefix all internal locals with __mcr_ to avoid Bash nameref scope collisions.
merge_cdn_and_reflector_mirrors() {
    local __mcr_src=$1 __mcr_dst=$2
    local -n __mcr_out_backups=$3
    local -n __mcr_out_top=$4
    local __mcr_line __mcr_lower __mcr_backups=0 __mcr_top=''

    __mcr_out_backups=0
    __mcr_out_top=''

    {
        printf '%s\n\n' "$FALLBACK_MIRRORS"
        while IFS= read -r __mcr_line || [[ -n $__mcr_line ]]; do
            __mcr_line=${__mcr_line%$'\r'} __mcr_lower=${__mcr_line,,}
            if [[ $__mcr_lower =~ ^[[:space:]]*server[[:space:]]*=[[:space:]]*https?://(fastly|geo)\.mirror\.pkgbuild\.com([/:[:space:]]|$) ]]; then
                continue
            fi
            if [[ $__mcr_line =~ ^[[:space:]]*Server[[:space:]]*=[[:space:]]*https://(\[[^]]+\]|[^/:[:space:]]+) ]]; then
                (( ++__mcr_backups ))
                if [[ -z $__mcr_top ]]; then
                    __mcr_top=${BASH_REMATCH[1]}
                fi
            fi
            printf '%s\n' "$__mcr_line"
        done < "$__mcr_src"
    } > "$__mcr_dst"

    __mcr_out_backups=$__mcr_backups
    __mcr_out_top=$__mcr_top
}

is_cachyos() {
    [[ -r /etc/os-release ]] || return 1
    # Evaluate in a subshell so unrelated os-release keys do not leak globally.
    (
        ID=''
        ID_LIKE=''
        # shellcheck source=/dev/null
        . /etc/os-release
        [[ $ID == cachyos || " $ID_LIKE " == *' cachyos '* ]]
    )
}

# Never remove pacman's lock: descriptor inspection cannot prove it is stale.
# Share one monotonic wait budget across pre-check waits and lock-acquisition races.
run_pacman() {
    local deadline=$(( BASH_MONOSECONDS + PACMAN_LOCK_WAIT ))
    local announced=0 rc=0 err_tmp
    PACMAN_LAST_NET_ERR=0
    err_tmp=$(mktemp) || return
    register_tmp "$err_tmp"

    while :; do
        if [[ -e $PACMAN_LOCK ]]; then
            if (( BASH_MONOSECONDS >= deadline )); then
                log_err "Pacman lock remains after ${PACMAN_LOCK_WAIT}s: $PACMAN_LOCK"
                release_tmp "$err_tmp"
                return "$LOCK_TIMEOUT_RC"
            fi
            if (( ! announced )); then
                log_warn 'Waiting for the pacman database lock to clear...'
                announced=1
            fi
            sleep 2 || { rc=$?; release_tmp "$err_tmp"; return "$rc"; }
            continue
        fi

        if LC_ALL=C pacman "$@" 2>"$err_tmp"; then
            # Preserve warnings from successful transactions too.
            if [[ -s $err_tmp ]]; then
                cat -- "$err_tmp" >&2
            fi
            release_tmp "$err_tmp"
            return 0
        else
            rc=$?
        fi

        if grep -qE 'unable to lock database|could not lock database' "$err_tmp"; then
            if (( BASH_MONOSECONDS < deadline )); then
                if (( ! announced )); then
                    log_warn 'Waiting for the pacman database lock to clear...'
                    announced=1
                fi
                sleep 2 || { rc=$?; release_tmp "$err_tmp"; return "$rc"; }
                continue
            fi
            if [[ -s $err_tmp ]]; then
                cat -- "$err_tmp" >&2
            fi
            log_err "Pacman lock remains after ${PACMAN_LOCK_WAIT}s: $PACMAN_LOCK"
            release_tmp "$err_tmp"
            return "$LOCK_TIMEOUT_RC"
        fi

        if [[ -s $err_tmp ]]; then
            if grep -qiE 'could not resolve host|could( not|n'\''t) connect to server|failed to connect to|network is unreachable|no route to host|resolving timed out|connection timed out|operation too slow|download library error' "$err_tmp"; then
                PACMAN_LAST_NET_ERR=1
            fi
            cat -- "$err_tmp" >&2
        fi
        release_tmp "$err_tmp"
        return "$rc"
    done
}

build_reflector_conf() {
    local -a lines=(
        '# Generated by 055_pacman_reflector.sh'
        "--save ${TARGET_FILE}"
    )
    local i=0 argc=${#REFLECTOR_ARGS[@]}
    while (( i < argc )); do
        if (( i + 1 < argc )) && [[ ${REFLECTOR_ARGS[i + 1]} != -* ]]; then
            lines+=("${REFLECTOR_ARGS[i]} ${REFLECTOR_ARGS[i + 1]}")
            (( i += 2 ))
        else
            lines+=("${REFLECTOR_ARGS[i]}")
            (( i += 1 ))
        fi
    done
    printf '%s\n' "${lines[@]}"
}

configure_arch_timer() {
    local config
    if command -v reflector &>/dev/null; then
        config=$(build_reflector_conf)
        if ! write_text_file_atomic "$REFLECTOR_CONF" "$config"; then
            log_warn 'Could not write reflector.conf.'
        fi
    fi

    if [[ ! -f /usr/lib/systemd/system/reflector.timer &&
          ! -f /etc/systemd/system/reflector.timer &&
          ! -f /usr/local/lib/systemd/system/reflector.timer ]]; then
        return 0
    fi

    if ! command -v systemctl &>/dev/null; then
        return 0
    fi

    # Disable stock reflector.timer so weekly runs do not overwrite the global CDN
    # entries at the top of mirrorlist.
    if has_active_systemd; then
        if systemctl is-enabled --quiet reflector.timer 2>/dev/null ||
           systemctl is-active --quiet reflector.timer 2>/dev/null; then
            if systemctl disable --now reflector.timer; then
                log_info 'Disabled reflector.timer to preserve global CDN mirror priority.'
            else
                log_warn 'Could not disable reflector.timer; weekly runs may overwrite CDN priority.'
            fi
        fi
    else
        if systemctl is-enabled --quiet reflector.timer 2>/dev/null; then
            if systemctl disable reflector.timer; then
                log_info 'Disabled reflector.timer for next boot to preserve global CDN mirror priority.'
            else
                log_warn 'Could not disable reflector.timer in offline/chroot environment.'
            fi
        fi
    fi
}

sync_arch() {
    local cdn_primary=0 reflector_updated=0 skip_sync=0 sync_ok=0 rc=0

    if ! has_internet; then
        log_offline
        return 0
    fi

    if ! has_active_network_mirrors "$TARGET_FILE"; then
        if apply_arch_fallback_mirrorlist; then
            cdn_primary=1
        else
            log_warn "Could not write fallback mirrorlist to $TARGET_FILE; continuing."
        fi
    fi

    if ! command -v reflector &>/dev/null; then
        log_info 'Installing reflector with a full system upgrade...'
        if run_pacman -Syu --needed --noconfirm reflector; then
            :
        else
            rc=$?
            is_cancel_rc "$rc" && return "$rc"
            if (( rc == LOCK_TIMEOUT_RC )); then
                log_warn "Pacman lock timed out (status $rc); continuing with current mirrorlist."
                return 0
            fi
            if ! has_internet || (( cdn_primary && PACMAN_LAST_NET_ERR )); then
                log_offline
                return 0
            fi
            if (( ! cdn_primary )); then
                if apply_arch_fallback_mirrorlist; then
                    cdn_primary=1
                    if run_pacman -Syu --needed --noconfirm reflector; then
                        :
                    else
                        rc=$?
                        is_cancel_rc "$rc" && return "$rc"
                        if (( rc == LOCK_TIMEOUT_RC )); then
                            log_warn "Pacman lock timed out (status $rc); continuing with CDN fallback mirrors."
                            return 0
                        fi
                        if (( PACMAN_LAST_NET_ERR )) || ! has_internet; then
                            log_offline
                            return 0
                        fi
                        log_warn "Reflector installation failed (status $rc); keeping CDN fallback mirrors."
                        skip_sync=1
                    fi
                else
                    log_warn "Could not write fallback mirrorlist to $TARGET_FILE; skipping reflector install retry."
                    skip_sync=1
                fi
            else
                log_warn "Reflector installation failed with CDN mirrors (status $rc); skipping redundant sync."
                skip_sync=1
            fi
        fi
    fi

    if command -v reflector &>/dev/null; then
        log_info 'Fetching up to 20 fresh score-sorted HTTPS backup mirrors...'
        local reflector_tmp='' merged_tmp='' mirror_count=0 backup_count=0 top_backup=''
        local -a reflector_cmd=(reflector "${REFLECTOR_ARGS[@]}")

        if reflector_tmp=$(mktemp); then
            register_tmp "$reflector_tmp"
            reflector_cmd+=(--save "$reflector_tmp")

            # Prevent sudo-preserved HOME/XDG_CACHE_HOME from leaving root-owned cache in user $HOME.
            if (( EUID == 0 )); then
                reflector_cmd=(env HOME=/root XDG_CACHE_HOME=/root/.cache "${reflector_cmd[@]}")
            fi

            if command -v timeout &>/dev/null; then
                reflector_cmd=(timeout -k "$REFLECTOR_KILL_AFTER" "$REFLECTOR_TIMEOUT" "${reflector_cmd[@]}")
            fi

            if "${reflector_cmd[@]}"; then
                rc=0
            else
                rc=$?
            fi

            if (( rc == 0 )) && inspect_https_mirrors "$reflector_tmp" mirror_count; then
                if mkdir -p -- "${TARGET_FILE%/*}" &&
                   merged_tmp=$(mktemp "${TARGET_FILE}.tmp.XXXXXX"); then
                    register_tmp "$merged_tmp"
                    if merge_cdn_and_reflector_mirrors "$reflector_tmp" "$merged_tmp" backup_count top_backup &&
                       chmod 0644 "$merged_tmp" &&
                       mv -fT -- "$merged_tmp" "$TARGET_FILE"; then
                        untrack_tmp "$merged_tmp"
                        release_tmp "$reflector_tmp"
                        cdn_primary=1
                        reflector_updated=1
                        if (( backup_count > 0 )); then
                            log_ok "Installed global CDN mirrors + ${backup_count} score-sorted HTTPS backups (top backup: ${top_backup})."
                        else
                            log_ok "Installed global CDN mirrors (${mirror_count} reflector entries matched CDN)."
                        fi
                    else
                        release_tmp "$merged_tmp"
                        release_tmp "$reflector_tmp"
                        log_warn "Could not install updated mirrorlist to $TARGET_FILE; keeping current mirrorlist."
                    fi
                else
                    release_tmp "$reflector_tmp"
                    log_warn "Could not stage updated mirrorlist in ${TARGET_FILE%/*}; keeping current mirrorlist."
                fi
            else
                release_tmp "$reflector_tmp"
                is_cancel_rc "$rc" && return "$rc"
                if ! has_internet; then
                    log_offline
                    return 0
                fi
                if (( rc == 124 || rc == 137 )); then
                    log_warn "Reflector timed out after ${REFLECTOR_TIMEOUT}s; keeping current mirrorlist."
                elif (( rc != 0 )); then
                    log_warn "Reflector failed (status $rc); keeping current mirrorlist."
                else
                    log_warn 'Reflector returned 0 active HTTPS mirrors; keeping current mirrorlist.'
                fi
            fi
        else
            log_warn 'Could not create temporary file for reflector; keeping current mirrorlist.'
        fi
    fi

    if (( skip_sync )); then
        log_warn 'Mirror setup incomplete; continuing with CDN fallback mirrors.'
        return 0
    fi

    log_info 'Synchronizing pacman databases...'
    if run_pacman -Sy; then
        sync_ok=1
    else
        rc=$?
        is_cancel_rc "$rc" && return "$rc"
        if (( rc == LOCK_TIMEOUT_RC )); then
            log_warn "Pacman lock timed out (status $rc); mirrorlist updated without database refresh."
        elif ! has_internet || (( cdn_primary && PACMAN_LAST_NET_ERR )); then
            if (( reflector_updated || cdn_primary )); then
                configure_arch_timer
            fi
            log_offline
            return 0
        elif (( cdn_primary )); then
            # Global CDNs are already primary; force-refresh without clobbering backup mirrors.
            log_warn 'Database sync failed with global CDN primary; forcing full refresh...'
            if run_pacman -Syy; then
                sync_ok=1
            else
                rc=$?
                is_cancel_rc "$rc" && return "$rc"
                if (( PACMAN_LAST_NET_ERR )) || ! has_internet; then
                    configure_arch_timer
                    log_offline
                    return 0
                fi
                log_warn "Database synchronization failed even on forced refresh (status $rc)."
            fi
        else
            if apply_arch_fallback_mirrorlist; then
                cdn_primary=1
                # Force refresh only during recovery from a failed synchronization.
                if run_pacman -Syy; then
                    sync_ok=1
                else
                    rc=$?
                    is_cancel_rc "$rc" && return "$rc"
                    if (( PACMAN_LAST_NET_ERR )) || ! has_internet; then
                        configure_arch_timer
                        log_offline
                        return 0
                    fi
                    log_warn "Database synchronization failed even with fallback mirrors (status $rc)."
                fi
            else
                log_warn "Could not write fallback mirrorlist to $TARGET_FILE; skipping forced refresh."
            fi
        fi
    fi

    if (( reflector_updated || cdn_primary )); then
        configure_arch_timer
    fi

    if (( sync_ok )); then
        log_ok 'Mirror setup complete.'
        if [[ -t 1 ]]; then
            log_info 'Note: run "sudo pacman -Syu" before manually installing new packages.'
        fi
    else
        log_warn 'Mirror setup finished without a fresh database sync; a valid mirrorlist is active.'
    fi
}

main() {
    ensure_root "$@"

    local rc=0
    if has_local_file_mirrors "$TARGET_FILE"; then
        log_info 'Local file repository mirrors detected; preserving mirrorlist.'
        if run_pacman -Sy; then
            log_ok 'Local repository databases synchronized.'
        else
            rc=$?
            is_cancel_rc "$rc" && return "$rc"
            log_warn "Local database refresh incomplete (status $rc); preserving local mirrorlist."
        fi
        return 0
    fi

    if is_cachyos; then
        log_info 'CachyOS detected; preserving its mirrors and skipping reflector.'
        if ! has_internet; then
            log_offline
            return 0
        fi
        if run_pacman -Sy; then
            log_ok 'Mirror setup complete.'
            if [[ -t 1 ]]; then
                log_info 'Note: run "sudo pacman -Syu" before manually installing new packages.'
            fi
        else
            rc=$?
            is_cancel_rc "$rc" && return "$rc"
            if (( PACMAN_LAST_NET_ERR )) || ! has_internet; then
                log_offline
            else
                log_warn "Database refresh incomplete (status $rc); preserving CachyOS mirrors."
            fi
        fi
        return 0
    fi

    sync_arch
}

main "$@"
