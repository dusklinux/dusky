#!/usr/bin/env bash
# This script installs ALL PACKAGES from the Offline Repository. Inspect it manually to remove/add anything you want.
# It installs packages only. It does not enable systemd services automatically.
# ------------------------------------------------------------------------------
# Arch Linux / Hyprland / UWSM - Elite System Installer (v5.0 - Golden Offline)
# ------------------------------------------------------------------------------

# --- 1. CONFIGURATION ---

# Group 0: Dusky ISO packages
declare -ar pkgs_offline=(
  "mkinitcpio" "glaze" "python-cssselect" "base" "base-devel" "python-lxml" "python-certifi" "python-charset-normalizer" "python-idna" "python-requests" "python-urllib3" "deno" "yt-dlp" "yt-dlp-ejs" "hunspell" "xf86-input-libinput" "xorg-xauth" "boost-libs" "plymouth"
 )

# Group 1: Graphics & Drivers
declare -ar pkgs_graphics=(
  "intel-media-driver" "vpl-gpu-rt" "mesa" "vulkan-intel" "mesa-utils" "intel-gpu-tools" "libva" "libva-utils" "vulkan-icd-loader" "vulkan-tools" "sof-firmware" "linux-firmware" "linux-headers" "acpi_call" "kernel-modules-hook"
)

# Group 2: Hyprland Core
declare -ar pkgs_hyprland=(
  "hyprland" "xorg-xwayland" "xdg-desktop-portal-hyprland" "xdg-desktop-portal-gtk" "localsearch" "polkit" "dbus" "xdg-utils" "archlinux-xdg-menu" "socat" "inotify-tools" "libnotify" "mako" "file" "waybar"
)

# Group 3: GUI, Toolkits & Fonts
declare -ar pkgs_appearance=(
  "qt5-wayland" "qt6-wayland" "gtk3" "gtk4" "glib2" "dconf" "gsettings-desktop-schemas" "nwg-look" "qt5ct" "qt6ct" "qt6-svg" "qt6-multimedia-ffmpeg" "adw-gtk-theme" "upower" "plocate" "matugen" "otf-font-awesome" "ttf-jetbrains-mono-nerd" "otf-atkinsonhyperlegiblemono-nerd" "ttf-atkinson-hyperlegible" "otf-atkinson-hyperlegible" "ttf-dejavu" "noto-fonts-emoji" "ttf-liberation" "sassc" "python-packaging" "python" "python-gobject" "python-cairo" "python-opengl" "gtk-layer-shell" "python-evdev" "python-pyudev" "fontconfig" "papirus-icon-theme" "breeze-icons" "python-pyquery" "python-textual" "python-rich" "python-regex" "python-pillow"
)

# Group 4: Desktop Experience
declare -ar pkgs_desktop=(
  "awww" "hyprlock" "hypridle" "hyprsunset" "hyprpicker" "rofi" "libdbusmenu-qt5" "libdbusmenu-glib" "brightnessctl" "hyprshutdown"
)

# Group 5: Audio & Bluetooth
declare -ar pkgs_audio=(
  "pipewire" "rtkit" "pipewire-alsa" "alsa-utils" "wireplumber" "pipewire-pulse" "pamixer" "playerctl" "bluez" "bluez-utils" "bluez-hid2hci" "bluez-libs" "bluez-obex" "pavucontrol" "gst-plugins-base" "gst-libav" "gst-plugins-bad" "gst-plugins-good" "gst-plugins-ugly" "gst-plugin-pipewire" "libcanberra" "songrec" "sox" "rnnoise"
)

# Group 6: Filesystem & Archives
declare -ar pkgs_filesystem=(

  "btrfs-progs" "compsize" "zram-generator" "udisks2" "udiskie" "dosfstools" "xdg-user-dirs" "usbutils" "gnome-disk-utility" "unzip" "zip" "tar" "unrar" "7zip" "cpio" "file-roller" "rsync" "nfs-utils" "nilfs-utils" "smartmontools" "dmraid" "hdparm" "hwdetect" "lsscsi" "sg3_utils" "cpupower" "dust" "dkms"
  # luciole
  "luciole" "poppler" "glib-networking" "xdg-terminal-exec" "xdg-desktop-portal"
  "ffmpegthumbnailer" "webp-pixbuf-loader" "poppler-glib" "libgsf" "libgepub" "libopenraw" "resvg" "gvfs" "gvfs-mtp" "gvfs-nfs" "gvfs-smb" "gvfs-afc" "gvfs-dnssd" "catfish" "gnome-keyring" "meld" "xreader" "imagemagick" "kio-admin"
  # thunar
  # "thunar" "thunar-archive-plugin" "thunar-volman" "thunar-media-tags-plugin" "thunar-shares-plugin" "thunar-vcs-plugin" "tumbler"

# nemo
#  "nemo" "nemo-fileroller" "file-roller" "gvfs" "gvfs-smb" "gvfs-mtp" "gvfs-gphoto2" "gvfs-nfs" "gvfs-afc" "gvfs-dnssd" "ffmpegthumbnailer" "webp-pixbuf-loader" "poppler-glib" "libgsf" "gnome-epub-thumbnailer" "resvg" "nemo-terminal" "nemo-python" "nemo-compare" "meld" "nemo-media-columns" "nemo-audio-tab" "nemo-image-converter" "nemo-emblems" "nemo-repairer" "nemo-share" "python-gobject" "dconf-editor" "xreader" "nemo-pastebin"
)

# Group 7: Network & Internet
declare -ar pkgs_network=(
  "networkmanager" "wireless-regdb" "iwd" "nm-connection-editor" "inetutils" "wget" "curl" "openssh" "ufw" "wayvnc" "vsftpd" "reflector" "bmon" "ethtool" "httrack" "wavemon" "firefox" "nss-mdns" "dnsmasq" "modemmanager" "usb_modeswitch"
)

# Group 8: Terminal & Shell
declare -ar pkgs_terminal=(
  "kitty" "foot" "zsh" "zsh-syntax-highlighting" "starship" "fastfetch" "bat" "eza" "fd" "yazi" "gum" "tree" "fzf" "less" "ripgrep" "expac" "zsh-autosuggestions" "iperf3" "pkgstats" "libqalculate" "moreutils" "zoxide" "man-db" "tldr" "lsof"
)

# Group 9: Development
declare -ar pkgs_dev=(
  "rust"
  "neovim" "git" "git-delta" "lazygit" "meson" "cmake" "clang" "uv" "rq" "jq" "pv" "bc" "viu" "chafa" "ueberzugpp" "ccache" "mold" "shellcheck" "fd" "ripgrep" "fzf" "shfmt" "stylua" "prettier" "npm" "tree-sitter-cli" "nano" "lua51" "luarocks"
)

# Group 10: Multimedia
declare -ar pkgs_multimedia=(
  "ffmpeg" "mpv" "mpv-mpris" "vapoursynth" "vapoursynth-plugin-mvtools" "ncnn" "swayimg" "resvg" "imagemagick" "libheif" "ffmpegthumbnailer" "grim" "slurp" "wl-clipboard" "wl-clip-persist" "cliphist" "tesseract-data-eng" "gpu-screen-recorder-ui" "ddcutil"
)

# Group 11: Sys Admin
declare -ar pkgs_sysadmin=(
  "btop" "htop" "dgop" "nvtop" "inxi" "sysstat" "sysbench" "logrotate" "acpid" "tlp" "tlp-rdw" "thermald" "powertop" "gdu" "iotop" "iftop" "lshw" "hwinfo" "dmidecode" "strace" "wev" "pacman-contrib" "gnome-keyring" "libsecret" "seahorse" "greetd-agreety" "greetd" "greetd-tuigreet" "yad" "dysk" "fwupd" "perl" "accountsservice" "smartmontools" "pkgfile" "rebuild-detector" "accountsservice"
)

# Group 12: Gnome Utilities
declare -ar pkgs_gnome=(

  #"gnome-text-editor"

  "snapshot" "cameractrls" "loupe" "mousepad"
)

# Group 13: Productivity
declare -ar pkgs_productivity=(
  "zathura" "zathura-pdf-mupdf" "cava"
)

# Group 14: snapshot
declare -ar pkgs_btrfs_snapshot=(
"snapper"
)

declare -ar GROUP_LABELS=(
  "Dusky ISO packages"
  "Graphics & Drivers"
  "Hyprland Core"
  "GUI Appearance"
  "Desktop Experience"
  "Audio & Bluetooth"
  "Filesystem Tools"
  "Networking"
  "Terminal & CLI"
  "Development"
  "Multimedia"
  "System Admin"
  "Gnome Utilities"
  "Productivity"
  "Boot Loader & Snapshot"
)

declare -ar GROUP_ARRAYS=(
  pkgs_offline
  pkgs_graphics
  pkgs_hyprland
  pkgs_appearance
  pkgs_desktop
  pkgs_audio
  pkgs_filesystem
  pkgs_network
  pkgs_terminal
  pkgs_dev
  pkgs_multimedia
  pkgs_sysadmin
  pkgs_gnome
  pkgs_productivity
  pkgs_btrfs_snapshot
)

# The generator reads the same package list used by installation, without
# requiring root or performing any installation work.
list_package_targets() {
  local grp_array pkg
  local -A seen=()
  for grp_array in "${GROUP_ARRAYS[@]}"; do
    local -n packages="$grp_array"
    for pkg in "${packages[@]}"; do
      [[ -n $pkg && -z ${seen[$pkg]+present} ]] || continue
      seen[$pkg]=1
      printf '%s\n' "$pkg"
    done
  done
}

if [[ $# == 1 && $1 == --list-packages ]]; then
  list_package_targets
  exit 0
fi

# --- 2. EARLY ROOT CHECK ---

if (( EUID != 0 )); then
  sudo_bin=$(command -v sudo) || {
    printf 'sudo is required to elevate privileges.\n' >&2
    exit 1
  }

  realpath_bin=$(command -v realpath) || {
    printf 'realpath is required to resolve the script path.\n' >&2
    exit 1
  }

  script_source=${BASH_SOURCE[0]-}
  if [[ -z $script_source || ! -r $script_source ]]; then
    printf 'Unable to resolve the script path. Run this script from a regular file.\n' >&2
    exit 1
  fi

  script_path=$("$realpath_bin" -- "$script_source") || {
    printf 'Unable to resolve the script path.\n' >&2
    exit 1
  }

  printf 'Elevating privileges...\n'
  exec "$sudo_bin" --preserve-env=TERM,NO_COLOR -- bash -- "$script_path" "$@"
fi

# --- 3. SAFETY & ARGUMENT PARSING ---

set -Eeuo pipefail
shopt -s inherit_errexit

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --arch) shift ;; # Ignored for backward compatibility
      *)      shift ;; # Safely ignore --auto or other unknown flags
    esac
  done
}

# --- 4. UI ---

BOLD=''
GREEN=''
YELLOW=''
RED=''
CYAN=''
RESET=''

if [[ -z ${NO_COLOR-} ]] && [[ -n ${TERM-} ]] && [[ -t 1 ]] && command -v tput >/dev/null 2>&1 && colors=$(tput colors 2>/dev/null) && (( colors >= 8 )); then
  BOLD=$(tput bold 2>/dev/null || true)
  GREEN=$(tput setaf 2 2>/dev/null || true)
  YELLOW=$(tput setaf 3 2>/dev/null || true)
  RED=$(tput setaf 1 2>/dev/null || true)
  CYAN=$(tput setaf 6 2>/dev/null || true)
  RESET=$(tput sgr0 2>/dev/null || true)
fi

readonly BOLD GREEN YELLOW RED CYAN RESET

HAS_TTY=0
if [[ -t 0 && -t 1 ]]; then
  HAS_TTY=1
fi
readonly HAS_TTY

readonly PACMAN_LOCK_TIMEOUT=300
readonly SCRIPT_LOCK_FILE='/run/lock/elite-system-installer.lock'

declare -gi SCRIPT_LOCK_FD=-1
declare -ga FAILED_GROUPS=()
declare -ga FAILED_PACKAGES=()

print_info() {
  local msg="$*"
  printf '\n%s:: %s%s\n' "${BOLD}${CYAN}" "$msg" "$RESET"
}

print_ok() {
  local msg="$*"
  printf '%s[OK] %s%s\n' "$GREEN" "$msg" "$RESET"
}

print_warn() {
  local msg="$*"
  printf '%s[!] %s%s\n' "$YELLOW" "$msg" "$RESET"
}

print_error() {
  local msg="$*"
  printf '%s[X] %s%s\n' "$RED" "$msg" "$RESET" >&2
}

die() {
  print_error "$*"
  exit 1
}

on_err() {
  local rc=$?
  local line="${1:-?}"
  local cmd="${2:-?}"
  print_error "Unexpected error at line ${line}: ${cmd}"
  exit "$rc"
}

trap 'on_err "$LINENO" "$BASH_COMMAND"' ERR

# --- 5. CORE HELPERS ---

ensure_arch_environment() {
  [[ -r /etc/arch-release ]] || die "This script is for Arch Linux only."
  command -v pacman >/dev/null 2>&1 || die "pacman is required."
  command -v pacman-key >/dev/null 2>&1 || die "pacman-key is required."
  command -v flock >/dev/null 2>&1 || die "flock is required."
  command -v mktemp >/dev/null 2>&1 || die "mktemp is required."
  command -v mkfifo >/dev/null 2>&1 || die "mkfifo is required."
  command -v tee >/dev/null 2>&1 || die "tee is required."
}

validate_group_configuration() {
  local labels_count arrays_count array_name

  labels_count=${#GROUP_LABELS[@]}
  arrays_count=${#GROUP_ARRAYS[@]}

  (( labels_count == arrays_count )) || die "GROUP_LABELS and GROUP_ARRAYS must have the same number of entries."

  for array_name in "${GROUP_ARRAYS[@]}"; do
    declare -p "$array_name" >/dev/null 2>&1 || die "Package array not found: ${array_name}"
  done
}

acquire_script_lock() {
  mkdir -p -- /run/lock
  exec {SCRIPT_LOCK_FD}>"$SCRIPT_LOCK_FILE"
  flock -n "$SCRIPT_LOCK_FD" || die "Another instance of this script is already running."
}

run_pacman_silent() {
  local start_time=$SECONDS
  local rc=0
  local temp_dir=''
  local stderr_file=''

  while :; do
    temp_dir=$(mktemp -d) || return 1
    stderr_file="${temp_dir}/stderr.log"

    if command env LC_ALL=C pacman --noprogressbar "$@" >/dev/null 2>"$stderr_file"; then
      rc=0
    else
      rc=$?
    fi

    case "$rc" in
      0)
        rm -rf -- "$temp_dir"
        return 0
        ;;
      130|143)
        rm -rf -- "$temp_dir"
        print_error "Pacman operation interrupted."
        exit "$rc"
        ;;
    esac

    if grep -Fqs 'unable to lock database' -- "$stderr_file"; then
      rm -rf -- "$temp_dir"
      if (( SECONDS - start_time >= PACMAN_LOCK_TIMEOUT )); then
        print_error "Timed out waiting for the pacman database lock."
        exit "$rc"
      fi
      sleep 2
      continue
    fi

    rm -rf -- "$temp_dir"
    return "$rc"
  done
}

run_pacman() {
  local start_time=$SECONDS
  local rc=0
  local tee_pid=0
  local temp_dir=''
  local stderr_file=''
  local stderr_pipe=''

  while :; do
    temp_dir=$(mktemp -d) || die "Failed to create a temporary directory."
    stderr_file="${temp_dir}/stderr.log"
    stderr_pipe="${temp_dir}/stderr.pipe"

    mkfifo -- "$stderr_pipe" || {
      rm -rf -- "$temp_dir"
      die "Failed to create a temporary pipe."
    }

    tee -- "$stderr_file" <"$stderr_pipe" >&2 &
    tee_pid=$!

    # Run pacman directly without 'script' to avoid block-buffering issues in pipes.
    if command env LC_ALL=C pacman "$@" 2>"$stderr_pipe"; then
      rc=0
    else
      rc=$?
    fi

    rm -f -- "$stderr_pipe"
    wait "$tee_pid" || true

    case "$rc" in
      0)
        rm -rf -- "$temp_dir"
        return 0
        ;;
      130|143)
        rm -rf -- "$temp_dir"
        print_error "Pacman operation interrupted by user."
        exit "$rc"
        ;;
    esac

    if grep -Fqs 'unable to lock database' -- "$stderr_file"; then
      rm -rf -- "$temp_dir"

      if (( SECONDS - start_time >= PACMAN_LOCK_TIMEOUT )); then
        print_error "Timed out waiting for the pacman database lock."
        exit "$rc"
      fi
      print_warn "Pacman database is locked; waiting for the active transaction..."
      sleep 2
      continue
    fi

    rm -rf -- "$temp_dir"
    return "$rc"
  done
}

determine_os_state() {
  TARGET_OS="arch"
}

ensure_keyring() {
  local keyring_dir='/etc/pacman.d/gnupg'

  print_info "Checking pacman keyring"

  if [[ -s ${keyring_dir}/trustdb.gpg ]] && { [[ -s ${keyring_dir}/pubring.kbx ]] || [[ -s ${keyring_dir}/pubring.gpg ]]; }; then
    print_ok "Pacman keyring already initialized."
    return 0
  fi

  print_warn "Pacman keyring is not initialized. Initializing now..."
  pacman-key --init

  print_info "Populating standard Arch Linux keyring..."
  pacman-key --populate archlinux

  print_ok "Keyring populated."
}

install_group() {
  local group_name="$1"
  local array_name="$2"
  local -n pkgs_ref="$array_name"

  local -a pkgs=()
  local -A seen=()
  local pkg
  local fail_count=0

  for pkg in "${pkgs_ref[@]}"; do
    [[ -n $pkg ]] || continue

    if [[ -n ${seen[$pkg]+_} ]]; then
      continue
    fi

    seen[$pkg]=1
    pkgs+=("$pkg")
  done

  (( ${#pkgs[@]} > 0 )) || return 0

  printf '\n%s:: Processing Group: %s%s\n' "${BOLD}${CYAN}" "$group_name" "$RESET"

  if run_pacman --sync --needed --noconfirm -- "${pkgs[@]}"; then
    print_ok "Batch installation successful."
    return 0
  fi

  print_warn "Batch transaction failed. Retrying individually..."

  for pkg in "${pkgs[@]}"; do
    if pacman -Qq -- "$pkg" >/dev/null 2>&1; then
      printf '  %s[=] Already installed:%s %s\n' "$CYAN" "$RESET" "$pkg"
      continue
    fi

    if (( HAS_TTY )); then
      if run_pacman_silent --sync --needed --noconfirm -- "$pkg"; then
        printf '  %s[+] Installed:%s %s\n' "$GREEN" "$RESET" "$pkg"
        continue
      fi

      printf '  %s[?] Intervention needed:%s %s\n' "$YELLOW" "$RESET" "$pkg"
      if run_pacman --sync --needed -- "$pkg"; then
        printf '  %s[+] Installed (manual resolution):%s %s\n' "$GREEN" "$RESET" "$pkg"
        continue
      fi
    else
      if run_pacman --sync --needed --noconfirm -- "$pkg"; then
        printf '  %s[+] Installed:%s %s\n' "$GREEN" "$RESET" "$pkg"
        continue
      fi
      printf '  %s[?] No TTY available for interactive retry:%s %s\n' "$YELLOW" "$RESET" "$pkg"
    fi

    printf '  %s[-] Skipped/Failed:%s %s (Moving on to next package...)\n' "$RED" "$RESET" "$pkg" >&2
    FAILED_PACKAGES+=("${group_name} :: ${pkg}")
    (( ++fail_count ))
  done

  if (( fail_count > 0 )); then
    FAILED_GROUPS+=("$group_name")
    print_warn "Group completed with ${fail_count} skipped/failed package(s)."
  else
    print_ok "Recovery successful. All packages installed."
  fi
}

print_summary() {
  local group item

  if (( ${#FAILED_PACKAGES[@]} == 0 )); then
    printf '\n%s%s:: INSTALLATION COMPLETE ::%s\n' "$BOLD" "$GREEN" "$RESET"
    printf 'Reboot is recommended to load newly installed drivers.\n'
    printf 'This script installs packages only; it does not enable services automatically.\n'
    return 0
  fi

  printf '\n%s%s:: INSTALLATION COMPLETED (SOME PACKAGES SKIPPED/FAILED) ::%s\n' "$BOLD" "$YELLOW" "$RESET"
  printf 'Failed/Skipped groups: %d\n' "${#FAILED_GROUPS[@]}"
  printf 'Failed/Skipped packages: %d\n' "${#FAILED_PACKAGES[@]}"

  if (( ${#FAILED_GROUPS[@]} > 0 )); then
    printf '\n%sGroups with failures/skips:%s\n' "$BOLD" "$RESET"
    for group in "${FAILED_GROUPS[@]}"; do
      printf '  %s\n' "$group"
    done
  fi

  printf '\n%sFailed/Skipped packages:%s\n' "$BOLD" "$RESET"
  for item in "${FAILED_PACKAGES[@]}"; do
    printf '  %s\n' "$item"
  done

  return 0
}

main() {
  parse_args "$@"
  local i

  ensure_arch_environment
  validate_group_configuration
  acquire_script_lock
  
  ensure_keyring

  local -a all_pkgs=()
  mapfile -t all_pkgs < <(list_package_targets)

  print_info "Attempting consolidated single-pass batch installation (${#all_pkgs[@]} packages)..."
  if run_pacman --sync --needed --noconfirm -- "${all_pkgs[@]}"; then
    print_ok "Consolidated batch installation completed successfully in a single pass!"
  else
    print_warn "Consolidated batch encountered issues. Falling back to group-by-group installation..."
    for i in "${!GROUP_LABELS[@]}"; do
      install_group "${GROUP_LABELS[i]}" "${GROUP_ARRAYS[i]}"
    done
  fi

  print_summary
  # Individual package failures are reported above; continue the installation.
  exit 0
}

main "$@"
