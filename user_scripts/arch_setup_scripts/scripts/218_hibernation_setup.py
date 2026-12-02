#!/usr/bin/env python3
"""
Production-grade Btrfs hibernation configurator for Arch Linux.

Target Environment:
    Arch Linux (rolling), Linux 7.3+, systemd 262+, Python 3.15+, Bash 5.3+,
    Wayland/Hyprland, Btrfs root with dedicated swap subvolume,
    layered swap hierarchy (zram + pri=0 Btrfs swapfile),
    native systemd and udev mkinitcpio initramfs modes,
    dual bootloader support (systemd-boot & Limine).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import errno
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile

# ---------------------------------------------------------------------------
# Constants & System Paths
# ---------------------------------------------------------------------------

SWAP_SUBVOL = Path("/swap")
SWAPFILE_PATH = SWAP_SUBVOL / "swapfile"
FSTAB_PATH = Path("/etc/fstab")
FSTAB_COMMENT = "# Btrfs swapfile for system hibernation"
FSTAB_ENTRY = f"{SWAPFILE_PATH} none swap defaults,pri=0 0 0"

MKINITCPIO_CONF = Path("/etc/mkinitcpio.conf")
MKINITCPIO_DROPIN_DIR = Path("/etc/mkinitcpio.conf.d")
MKINITCPIO_HIBERNATION_CONF = MKINITCPIO_DROPIN_DIR / "15-hibernation.conf"
MKINITCPIO_OMARCHY_CONF = MKINITCPIO_DROPIN_DIR / "omarchy_resume.conf"

LIMINE_DROPIN_DIR = Path("/etc/limine-entry-tool.d")
LIMINE_RESUME_CONF = LIMINE_DROPIN_DIR / "resume.conf"
LIMINE_RTC_CONF = LIMINE_DROPIN_DIR / "rtc-alarm.conf"

SLEEP_HOOK_DIR = Path("/etc/systemd/system-sleep")
SLEEP_HOOK_KBD = SLEEP_HOOK_DIR / "keyboard-backlight"
SLEEP_HOOK_FPRINTD = SLEEP_HOOK_DIR / "fprintd-resume"

LEGACY_SLEEP_HOOK_DIR = Path("/usr/lib/systemd/system-sleep")
LEGACY_SLEEP_HOOK_KBD = LEGACY_SLEEP_HOOK_DIR / "keyboard-backlight"
LEGACY_SLEEP_HOOK_FPRINTD = LEGACY_SLEEP_HOOK_DIR / "fprintd-resume"

DUSKY_REBUILD_MARKER = Path("/var/lib/dusky/hibernation-resume-rebuild")
OMARCHY_REBUILD_MARKER = Path("/var/lib/omarchy/hibernation-resume-rebuild")

SYS_POWER_STATE = Path("/sys/power/state")
SYS_POWER_IMAGE_SIZE = Path("/sys/power/image_size")
SYS_POWER_MEM_SLEEP = Path("/sys/power/mem_sleep")
SYS_KERNEL_LOCKDOWN = Path("/sys/kernel/security/lockdown")
PROC_SWAPS = Path("/proc/swaps")
PROC_MEMINFO = Path("/proc/meminfo")
PROC_MOUNTINFO = Path("/proc/self/mountinfo")
PROC_CMDLINE = Path("/proc/cmdline")
SYSTEMD_RUNTIME_DIR = Path("/run/systemd/system")

HIBERNATION_TOKEN_PREFIXES = (
    "resume=",
    "resume_offset=",
    "rtc_cmos.use_acpi_alarm=",
)

SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGTP]?)(?:i?B)?\s*$", re.IGNORECASE)
MOUNTINFO_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
BLS_LINUX_RE = re.compile(r"^\s*linux\s+\S+")
BLS_OPTIONS_RE = re.compile(r"^(\s*options)(?:\s+(.*))?$")

UNIT_MULTIPLIERS: dict[str, int] = {
    "": 1,
    "K": 1024,
    "M": 1024**2,
    "G": 1024**3,
    "T": 1024**4,
    "P": 1024**5,
}

NON_POSIX_CHMOD_ERRNOS = frozenset({errno.EPERM, errno.EOPNOTSUPP, errno.EINVAL})
NON_POSIX_FSYNC_DIR_ERRNOS = frozenset({errno.EINVAL, errno.EOPNOTSUPP})

KBD_BACKLIGHT_HOOK_CONTENT = """#!/usr/bin/env bash
# Preserve and restore keyboard backlight brightness across hibernation/sleep.
set -euo pipefail
shopt -s nullglob

STATE_DIR="/run/dusky-kbd-backlight"
ACTION="${1:-}"

case "$ACTION" in
    pre)
        mkdir -p "$STATE_DIR"
        for led in /sys/class/leds/*kbd_backlight*; do
            [[ -r "$led/brightness" ]] || continue
            name="${led##*/}"
            cat "$led/brightness" > "$STATE_DIR/$name" 2>/dev/null || true
        done
        ;;
    post)
        for led in /sys/class/leds/*kbd_backlight*; do
            [[ -w "$led/brightness" ]] || continue
            name="${led##*/}"
            if [[ -r "$STATE_DIR/$name" ]]; then
                cat "$STATE_DIR/$name" > "$led/brightness" 2>/dev/null || true
            fi
        done
        ;;
esac
"""

FPRINTD_RESUME_HOOK_CONTENT = """#!/usr/bin/env bash
# Reset fprintd after hibernation so USB/SPI fingerprint sensors recover cleanly.
set -euo pipefail

ACTION="${1:-}"
MODE="${2:-}"

if [[ "$ACTION" == "post" ]]; then
    case "$MODE" in
        hibernate|hybrid-sleep|suspend-then-hibernate)
            if command -v systemctl >/dev/null 2>&1; then
                systemctl --no-block try-restart fprintd.service 2>/dev/null || true
            fi
            ;;
    esac
fi
"""

MKINITCPIO_EVAL_SCRIPT = r"""
set +e
shopt -s nullglob
exec 3>&1
exec 1>/dev/null
HOOKS=()
if [[ -r /etc/mkinitcpio.conf ]]; then
    source /etc/mkinitcpio.conf
fi
for f in /etc/mkinitcpio.conf.d/*.conf; do
    base="${f##*/}"
    if [[ "${1:-0}" == "1" ]] && [[ "$base" == "15-hibernation.conf" || "$base" == "omarchy_resume.conf" ]]; then
        continue
    fi
    [[ -r "$f" ]] && source "$f"
done
if [[ "$(declare -p HOOKS 2>/dev/null)" == "declare -a"* ]]; then
    printf '%s\n' "${HOOKS[@]}" >&3
else
    for h in $HOOKS; do
        printf '%s\n' "$h" >&3
    done
fi
"""


# ---------------------------------------------------------------------------
# Zero-Dependency ANSI Formatting (NO_COLOR & TTY Aware)
# ---------------------------------------------------------------------------


class Style:
    """Zero-dependency terminal styling honoring NO_COLOR and TTY detection."""

    def __init__(self) -> None:
        use_color = (
            sys.stdout.isatty()
            and os.environ.get("NO_COLOR") is None
            and os.environ.get("TERM", "").lower() != "dumb"
        )
        self.reset = "\033[0m" if use_color else ""
        self.bold = "\033[1m" if use_color else ""
        self.dim = "\033[2m" if use_color else ""
        self.red = "\033[31m" if use_color else ""
        self.green = "\033[32m" if use_color else ""
        self.yellow = "\033[33m" if use_color else ""
        self.blue = "\033[34m" if use_color else ""
        self.cyan = "\033[36m" if use_color else ""

    def header(self, text: str) -> None:
        print(f"\n{self.bold}{self.cyan}==> {text}{self.reset}")

    def info(self, text: str) -> None:
        print(f"  {self.blue}[INFO]{self.reset} {text}")

    def ok(self, text: str) -> None:
        print(f"  {self.green}[ OK ]{self.reset} {text}")

    def warn(self, text: str) -> None:
        print(f"  {self.yellow}[WARN]{self.reset} {text}")

    def err(self, text: str) -> None:
        print(f"  {self.red}[FAIL]{self.reset} {text}", file=sys.stderr)

    def dry(self, text: str) -> None:
        print(f"  {self.dim}[DRY ]{self.reset} {text}")


ui = Style()


class HibernationError(RuntimeError):
    """Domain-specific fatal error during hibernation setup or teardown."""


class InsufficientSpaceError(HibernationError):
    """Raised when disk space is insufficient for the target swapfile."""


# ---------------------------------------------------------------------------
# Durable Atomic I/O & Subprocess Primitives
# ---------------------------------------------------------------------------


def _fsync_dir(directory: Path) -> None:
    """Durable fsync on a parent directory, tolerating non-POSIX filesystems."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(directory, flags)
    try:
        try:
            os.fsync(dir_fd)
        except OSError as exc:
            if exc.errno not in NON_POSIX_FSYNC_DIR_ERRNOS:
                raise
    finally:
        os.close(dir_fd)


def atomic_write(
    path: Path,
    content: str | bytes,
    mode: int | None = 0o644,
    *,
    dry_run: bool = False,
) -> bool:
    """
    Durable atomic file write:
    compare existing bytes -> mkstemp -> fchmod (non-POSIX tolerant) ->
    write -> fsync(fd) -> close -> os.replace -> fsync(parent).

    Returns True if file content changed (or would change under dry-run),
    and False if an existing regular file already contains identical bytes.
    """
    data = content.encode("utf-8") if isinstance(content, str) else content

    try:
        st = path.lstat()
    except FileNotFoundError:
        st = None
    except PermissionError:
        if dry_run:
            mode_desc = oct(mode) if mode is not None else "default"
            ui.dry(f"Would atomically write {path} (mode={mode_desc}; unreadable as non-root)")
            return True
        raise

    if st is not None and stat.S_ISREG(st.st_mode):
        try:
            if path.read_bytes() == data:
                if mode is not None and not dry_run and stat.S_IMODE(st.st_mode) != mode:
                    try:
                        os.chmod(path, mode)
                    except OSError as exc:
                        if exc.errno not in NON_POSIX_CHMOD_ERRNOS:
                            raise
                return False
        except PermissionError:
            if dry_run:
                mode_desc = oct(mode) if mode is not None else "default"
                ui.dry(f"Would atomically write {path} (mode={mode_desc}; unreadable as non-root)")
                return True
            raise

    if dry_run:
        mode_desc = oct(mode) if mode is not None else "default"
        ui.dry(f"Would atomically write {path} (mode={mode_desc})")
        return True

    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        dir=parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        if mode is not None:
            try:
                os.fchmod(fd, mode)
            except OSError as exc:
                if exc.errno not in NON_POSIX_CHMOD_ERRNOS:
                    raise
        view = memoryview(data)
        total_written = 0
        while total_written < len(view):
            written = os.write(fd, view[total_written:])
            if written <= 0:
                raise OSError(errno.EIO, f"Short write to temporary file {tmp_path}")
            total_written += written
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
        _fsync_dir(parent)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


def durable_unlink(path: Path, *, dry_run: bool = False) -> bool:
    """Remove a file or symlink if present and fsync its parent directory."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except PermissionError:
        if dry_run:
            ui.dry(f"Would remove {path} (if present; parent unreadable as non-root)")
            return False
        raise

    if dry_run:
        ui.dry(f"Would remove {path}")
        return True

    path.unlink()
    _fsync_dir(path.parent)
    return True


def run_cmd(
    cmd: Sequence[str],
    *,
    check: bool = True,
    capture: bool = True,
    dry_run: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a system command cleanly with optional dry-run interception."""
    if dry_run:
        ui.dry(f"Would execute: {' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    run_env = None
    if env is not None:
        run_env = os.environ.copy()
        run_env.update(env)

    result = subprocess.run(
        cmd,
        check=False,
        text=True,
        capture_output=capture,
        env=run_env,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise HibernationError(
            f"Command failed (exit {result.returncode}): {' '.join(cmd)}"
            + (f"\n  {detail}" if detail else "")
        )
    return result


# ---------------------------------------------------------------------------
# Privilege Escalation
# ---------------------------------------------------------------------------


def ensure_root(argv: Sequence[str]) -> None:
    """Self-escalate via sudo or pkexec while preserving all CLI arguments."""
    if os.geteuid() == 0:
        return

    script_path = str(Path(__file__).resolve())
    exec_cmd = [sys.executable, script_path, *argv]

    if sudo := shutil.which("sudo"):
        ui.info("Root privileges required; escalating via sudo...")
        os.execvp(sudo, [sudo, "--", *exec_cmd])
    if pkexec := shutil.which("pkexec"):
        ui.info("Root privileges required; escalating via pkexec...")
        os.execvp(pkexec, [pkexec, *exec_cmd])

    raise HibernationError(
        "Root privileges are required, but neither 'sudo' nor 'pkexec' was found."
    )


# ---------------------------------------------------------------------------
# Mount Table, Hardware, Kernel & Filesystem Discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MountInfoEntry:
    mount_point: str
    fstype: str


@dataclass(frozen=True)
class KernelPreflight:
    is_apple_silicon: bool
    lockdown_mode: str
    disk_sleep_supported: bool
    image_size_bytes: int | None
    s2idle_active: bool
    mem_total_bytes: int
    root_fstype: str


def _unescape_mountinfo(raw: str) -> str:
    """Decode octal escape sequences in /proc/self/mountinfo fields."""
    return MOUNTINFO_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def read_mountinfo() -> list[MountInfoEntry]:
    """Parse /proc/self/mountinfo into ordered mountpoint and fstype records."""
    entries: list[MountInfoEntry] = []
    try:
        lines = PROC_MOUNTINFO.read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries

    for line in lines:
        before_sep, sep, after_sep = line.partition(" - ")
        if not sep:
            continue
        left = before_sep.split(" ")
        right = after_sep.split(" ")
        if len(left) < 5 or not right:
            continue
        mp = os.path.normpath(_unescape_mountinfo(left[4]))
        fstype = right[0].lower()
        entries.append(MountInfoEntry(mount_point=mp, fstype=fstype))
    return entries


def is_mountpoint(path: Path) -> bool:
    """
    Authoritatively determine whether `path` is an independent mountpoint
    via /proc/self/mountinfo (avoiding the Btrfs synthetic st_dev false positive
    inherent to os.path.ismount on unmounted local subvolumes).
    """
    try:
        path.stat()
    except OSError:
        return False

    resolved = os.path.normpath(os.path.realpath(path))
    return any(entry.mount_point == resolved for entry in read_mountinfo())


def detect_mount_fstype(target: Path) -> str:
    """
    Determine the active filesystem type for `target` via /proc/self/mountinfo
    using longest-prefix matching with last-entry tie-breaking for stacked mounts.
    """
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    resolved = os.path.normpath(os.path.realpath(probe))

    best_len = -1
    best_fs = "unknown"
    for entry in read_mountinfo():
        mp = entry.mount_point
        if mp == "/" or resolved == mp or resolved.startswith(mp + "/"):
            if len(mp) >= best_len:
                best_len = len(mp)
                best_fs = entry.fstype
    return best_fs


def detect_apple_silicon() -> bool:
    """Detect Apple Silicon / Asahi Linux platforms where hibernation is unsupported."""
    if "asahi" in platform.release().lower():
        return True
    for compat_path in (
        Path("/proc/device-tree/compatible"),
        Path("/sys/firmware/devicetree/base/compatible"),
    ):
        try:
            if b"apple," in compat_path.read_bytes().lower():
                return True
        except OSError:
            continue
    return False


def detect_kernel_lockdown() -> str:
    """Return active kernel lockdown mode ('none', 'integrity', 'confidentiality', or 'unknown')."""
    try:
        raw = SYS_KERNEL_LOCKDOWN.read_text(encoding="utf-8").strip()
    except OSError:
        return "none"
    match = re.search(r"\[([^\]]+)\]", raw)
    return match.group(1).lower() if match else "unknown"


def detect_disk_sleep_supported() -> bool:
    """Check whether 'disk' hibernation state is exposed in /sys/power/state."""
    try:
        content = SYS_POWER_STATE.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return "disk" in content.split()


def read_image_size() -> int | None:
    """Read /sys/power/image_size in bytes if accessible."""
    try:
        return int(SYS_POWER_IMAGE_SIZE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def detect_s2idle_active() -> bool:
    """Return True if modern standby ([s2idle]) is the active mem_sleep mode."""
    try:
        content = SYS_POWER_MEM_SLEEP.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return "[s2idle]" in content


def read_mem_total_bytes() -> int:
    """Parse MemTotal from /proc/meminfo in bytes."""
    try:
        for line in PROC_MEMINFO.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError) as exc:
        raise HibernationError(f"Unable to read MemTotal from {PROC_MEMINFO}: {exc}") from exc
    raise HibernationError(f"MemTotal not found in {PROC_MEMINFO}")


def run_preflight() -> KernelPreflight:
    """Gather all kernel, hardware, and filesystem telemetry."""
    return KernelPreflight(
        is_apple_silicon=detect_apple_silicon(),
        lockdown_mode=detect_kernel_lockdown(),
        disk_sleep_supported=detect_disk_sleep_supported(),
        image_size_bytes=read_image_size(),
        s2idle_active=detect_s2idle_active(),
        mem_total_bytes=read_mem_total_bytes(),
        root_fstype=detect_mount_fstype(Path("/")),
    )


def validate_preflight_for_enable(pf: KernelPreflight) -> None:
    """Enforce mandatory kernel and filesystem requirements before enabling."""
    if pf.is_apple_silicon:
        raise HibernationError(
            "Apple Silicon / Asahi Linux detected: S4 disk hibernation is not supported."
        )
    if pf.lockdown_mode in {"integrity", "confidentiality"}:
        raise HibernationError(
            f"Kernel lockdown is active ([{pf.lockdown_mode}]): "
            "unsigned swap hibernation images are blocked by the kernel."
        )
    if not pf.disk_sleep_supported:
        raise HibernationError(
            f"'disk' state not advertised in {SYS_POWER_STATE}: "
            "kernel or firmware does not support hibernation."
        )
    if pf.image_size_bytes is None:
        ui.warn(f"Could not read {SYS_POWER_IMAGE_SIZE}; continuing with kernel default.")
    if pf.root_fstype != "btrfs":
        raise HibernationError(
            f"Root filesystem is '{pf.root_fstype}', expected 'btrfs'."
        )


# ---------------------------------------------------------------------------
# Size Parsing & Swap Hierarchy Inspection
# ---------------------------------------------------------------------------


def parse_size_bytes(spec: str) -> int:
    """Parse human-readable size strings like '32G', '16GiB', '8192M' into 4 KiB-aligned bytes."""
    match = SIZE_RE.match(spec)
    if not match:
        raise HibernationError(f"Invalid size specification: '{spec}'")
    value = float(match.group(1))
    unit = match.group(2).upper()
    size_bytes = int(value * UNIT_MULTIPLIERS[unit])
    if size_bytes < 512 * 1024**2:
        raise HibernationError("Swapfile size must be at least 512M.")
    return (size_bytes // 4096) * 4096


def compute_recommended_swap_bytes(mem_total_bytes: int) -> int:
    """Compute recommended hibernation swapfile size (100% of system RAM, page-aligned)."""
    try:
        page_size = max(4096, os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError):
        page_size = 4096
    return ((mem_total_bytes + page_size - 1) // page_size) * page_size


def format_gib(size_bytes: int) -> str:
    return f"{size_bytes / (1024**3):.2f} GiB"


def read_active_swaps() -> list[dict[str, str]]:
    """Parse /proc/swaps into structured entries."""
    swaps: list[dict[str, str]] = []
    try:
        lines = PROC_SWAPS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return swaps
    for line in lines[1:]:
        parts = line.split()
        if len(parts) >= 5:
            swaps.append(
                {
                    "filename": parts[0],
                    "type": parts[1],
                    "size_kib": parts[2],
                    "used_kib": parts[3],
                    "priority": parts[4],
                }
            )
    return swaps


def find_active_swap(path: Path) -> dict[str, str] | None:
    target = os.path.normpath(str(path))
    for entry in read_active_swaps():
        if os.path.normpath(entry["filename"]) == target:
            return entry
    return None


# ---------------------------------------------------------------------------
# Btrfs Subvolume, Swapfile Provisioning, Teardown & Offset Computation
# ---------------------------------------------------------------------------


def is_btrfs_subvolume(path: Path) -> bool:
    """Return True if path is an existing Btrfs subvolume (inode 256 on btrfs)."""
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_ino == 256 and detect_mount_fstype(path) == "btrfs":
        return True
    if btrfs_bin := shutil.which("btrfs"):
        res = run_cmd([btrfs_bin, "subvolume", "show", str(path)], check=False)
        return res.returncode == 0
    return False


def ensure_swap_subvolume(*, dry_run: bool) -> None:
    """Ensure dedicated /swap Btrfs subvolume exists (mounted or local) with NOCOW + 0755."""
    if is_mountpoint(SWAP_SUBVOL):
        fstype = detect_mount_fstype(SWAP_SUBVOL)
        if fstype != "btrfs":
            raise HibernationError(
                f"{SWAP_SUBVOL} is mounted as '{fstype}', expected 'btrfs'."
            )
        ui.ok(f"Dedicated mounted Btrfs subvolume detected: {SWAP_SUBVOL}")
    elif is_btrfs_subvolume(SWAP_SUBVOL):
        ui.ok(f"Dedicated local Btrfs subvolume already exists: {SWAP_SUBVOL}")
    elif SWAP_SUBVOL.exists() or SWAP_SUBVOL.is_symlink():
        st = SWAP_SUBVOL.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise HibernationError(f"{SWAP_SUBVOL} exists and is not a directory.")
        try:
            has_entries = any(SWAP_SUBVOL.iterdir())
        except PermissionError as exc:
            raise HibernationError(f"Cannot inspect {SWAP_SUBVOL}: {exc}") from exc
        if has_entries:
            raise HibernationError(
                f"{SWAP_SUBVOL} is a non-empty regular directory; "
                "cannot convert safely to a Btrfs subvolume."
            )
        ui.info(f"Replacing empty regular directory {SWAP_SUBVOL} with Btrfs subvolume.")
        if not dry_run:
            SWAP_SUBVOL.rmdir()
        run_cmd(["btrfs", "subvolume", "create", str(SWAP_SUBVOL)], dry_run=dry_run)
        ui.ok(f"Created Btrfs subvolume: {SWAP_SUBVOL}")
    else:
        run_cmd(["btrfs", "subvolume", "create", str(SWAP_SUBVOL)], dry_run=dry_run)
        ui.ok(f"Created Btrfs subvolume: {SWAP_SUBVOL}")

    if dry_run:
        ui.dry(f"Would ensure permissions 0755 and NOCOW (+C) on {SWAP_SUBVOL}")
        return

    if stat.S_IMODE(SWAP_SUBVOL.stat().st_mode) != 0o755:
        os.chmod(SWAP_SUBVOL, 0o755)
    if chattr := shutil.which("chattr"):
        run_cmd([chattr, "+C", str(SWAP_SUBVOL)], check=False)


def _map_btrfs_swapfile_offset(path: Path) -> str | None:
    """Return physical resume_offset via `btrfs inspect-internal map-swapfile -r`, or None."""
    btrfs_bin = shutil.which("btrfs")
    if not btrfs_bin:
        return None
    res = run_cmd(
        [btrfs_bin, "inspect-internal", "map-swapfile", "-r", str(path)],
        check=False,
    )
    if res.returncode != 0:
        return None
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if not lines:
        return None
    offset = lines[-1]
    return offset if offset.isdigit() and int(offset) > 0 else None


def provision_btrfs_swapfile(
    size_bytes: int,
    *,
    explicit_size: bool = False,
    dry_run: bool,
) -> bool:
    """
    Allocate and format /swap/swapfile exclusively via `btrfs filesystem mkswapfile`,
    then activate at priority 0.

    Returns True if the swapfile was created or reprovisioned (or would be under
    dry-run), and False if an existing valid swapfile was preserved in place.
    """
    active = find_active_swap(SWAPFILE_PATH)
    existing_size = 0
    existing_present = False

    try:
        lst = SWAPFILE_PATH.lstat()
        existing_present = True
        if not stat.S_ISREG(lst.st_mode):
            raise HibernationError(
                f"{SWAPFILE_PATH} exists and is not a regular file."
            )
        existing_size = lst.st_size
    except FileNotFoundError:
        lst = None
    except PermissionError:
        if dry_run:
            ui.warn(
                f"Cannot stat {SWAPFILE_PATH} as non-root; simulating fresh swapfile provisioning."
            )
            lst = None
        else:
            raise

    if existing_present and lst is not None:
        size_acceptable = (
            abs(existing_size - size_bytes) < 16 * 1024**2
            if explicit_size
            else existing_size >= int(size_bytes * 0.95)
        )
        if size_acceptable:
            # Validate swap header, NOCOW, compression, and physical extent mapping in one call.
            valid_swapfile = True
            if not (dry_run and os.geteuid() != 0):
                valid_swapfile = _map_btrfs_swapfile_offset(SWAPFILE_PATH) is not None

            if valid_swapfile:
                ui.ok(
                    f"Existing swapfile matches target size ({format_gib(existing_size)}): "
                    f"{SWAPFILE_PATH}"
                )
                if not dry_run and stat.S_IMODE(lst.st_mode) != 0o600:
                    os.chmod(SWAPFILE_PATH, 0o600)
                if active and active["priority"] == "0":
                    ui.ok(f"Swapfile already active at priority 0: {SWAPFILE_PATH}")
                    return False
                if active:
                    run_cmd(["swapoff", str(SWAPFILE_PATH)], dry_run=dry_run)
                run_cmd(["swapon", "-p", "0", str(SWAPFILE_PATH)], dry_run=dry_run)
                ui.ok(f"Activated swapfile with priority 0: {SWAPFILE_PATH}")
                return False

            ui.warn(
                f"Existing swapfile failed Btrfs swapfile validation; reprovisioning {SWAPFILE_PATH}."
            )
        else:
            ui.info(
                f"Re-provisioning swapfile ({format_gib(existing_size)} -> {format_gib(size_bytes)})."
            )

    # Validate available space BEFORE unlinking any working swapfile.
    stat_target = SWAP_SUBVOL if SWAP_SUBVOL.exists() else Path("/")
    free_bytes = shutil.disk_usage(stat_target).free
    reclaimable_bytes = existing_size if existing_present else 0
    safety_margin = 2 * 1024**3
    if free_bytes + reclaimable_bytes < size_bytes + safety_margin:
        raise InsufficientSpaceError(
            f"Insufficient free space on {stat_target}: "
            f"need {format_gib(size_bytes + safety_margin)}, "
            f"have {format_gib(free_bytes + reclaimable_bytes)} (including reclaimable swapfile)."
        )

    btrfs_bin = shutil.which("btrfs")
    if not btrfs_bin and not dry_run:
        raise HibernationError(
            "'btrfs' (btrfs-progs) is required to provision a Btrfs swapfile."
        )

    if existing_present:
        if active:
            run_cmd(["swapoff", str(SWAPFILE_PATH)], dry_run=dry_run)
        durable_unlink(SWAPFILE_PATH, dry_run=dry_run)
        if not dry_run and btrfs_bin:
            run_cmd([btrfs_bin, "filesystem", "sync", str(SWAP_SUBVOL)], check=False)

    size_kib = size_bytes // 1024
    size_arg = f"{size_kib}k"

    ui.info(f"Provisioning Btrfs swapfile ({format_gib(size_bytes)}) at {SWAPFILE_PATH}...")
    if dry_run:
        ui.dry(
            f"Would run: btrfs filesystem mkswapfile --size {size_arg} --uuid clear {SWAPFILE_PATH}"
        )
        ui.dry(f"Would run: swapon -p 0 {SWAPFILE_PATH}")
        return True

    assert btrfs_bin is not None
    try:
        run_cmd(
            [
                btrfs_bin,
                "filesystem",
                "mkswapfile",
                "--size",
                size_arg,
                "--uuid",
                "clear",
                str(SWAPFILE_PATH),
            ],
            check=True,
        )
    except BaseException:
        try:
            SWAPFILE_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    os.chmod(SWAPFILE_PATH, 0o600)
    run_cmd(["swapon", "-p", "0", str(SWAPFILE_PATH)], check=True)
    ui.ok(f"Provisioned and activated swapfile (pri=0): {SWAPFILE_PATH}")
    return True


def teardown_btrfs_swap(*, dry_run: bool) -> None:
    """
    Safely deactivate and remove /swap/swapfile.
    If /swap is an independent mountpoint (e.g. subvol=/@swap in /etc/fstab),
    preserve the mountpoint and never run `btrfs subvolume delete /swap`.
    """
    if find_active_swap(SWAPFILE_PATH):
        run_cmd(["swapoff", str(SWAPFILE_PATH)], dry_run=dry_run)
        ui.ok(f"Deactivated swapfile: {SWAPFILE_PATH}")
    else:
        ui.info(f"Swapfile is not currently active: {SWAPFILE_PATH}")

    try:
        lst = SWAPFILE_PATH.lstat()
        if stat.S_ISDIR(lst.st_mode):
            raise HibernationError(f"{SWAPFILE_PATH} is a directory; refusing to unlink.")
    except FileNotFoundError:
        pass
    except PermissionError:
        if not dry_run:
            raise

    if durable_unlink(SWAPFILE_PATH, dry_run=dry_run):
        ui.ok(f"Deleted swapfile: {SWAPFILE_PATH}")

    if not SWAP_SUBVOL.exists():
        return

    # Critical guard: never attempt subvolume deletion on an active mountpoint.
    if is_mountpoint(SWAP_SUBVOL):
        ui.info(
            f"{SWAP_SUBVOL} is an independent mountpoint; "
            "preserving mountpoint and skipping subvolume deletion."
        )
        return

    try:
        remaining = [p for p in SWAP_SUBVOL.iterdir() if p != SWAPFILE_PATH]
    except PermissionError:
        ui.warn(f"Cannot list {SWAP_SUBVOL}; skipping subvolume/directory removal.")
        return

    if remaining:
        ui.warn(f"{SWAP_SUBVOL} is not empty; skipping subvolume/directory removal.")
        return

    if is_btrfs_subvolume(SWAP_SUBVOL):
        if dry_run:
            ui.dry(f"Would attempt: btrfs subvolume delete {SWAP_SUBVOL}")
            return
        res = run_cmd(["btrfs", "subvolume", "delete", str(SWAP_SUBVOL)], check=False)
        if res.returncode == 0:
            ui.ok(f"Deleted empty local Btrfs subvolume: {SWAP_SUBVOL}")
        else:
            detail = (res.stderr or res.stdout or "").strip()
            ui.warn(
                f"Could not delete {SWAP_SUBVOL} (ignored safely)"
                + (f": {detail}" if detail else ".")
            )
    elif SWAP_SUBVOL.is_dir() and not SWAP_SUBVOL.is_symlink():
        if dry_run:
            ui.dry(f"Would remove empty directory {SWAP_SUBVOL}")
            return
        try:
            SWAP_SUBVOL.rmdir()
            ui.ok(f"Removed empty directory: {SWAP_SUBVOL}")
        except OSError as exc:
            ui.warn(f"Could not remove directory {SWAP_SUBVOL} (ignored safely): {exc}")


def resolve_swapfile_uuid() -> str:
    """Resolve the Btrfs filesystem UUID hosting /swap/swapfile."""
    target = Path("/")
    for candidate in (SWAPFILE_PATH, SWAP_SUBVOL):
        try:
            if candidate.exists():
                target = candidate
                break
        except PermissionError:
            continue

    res = run_cmd(["findmnt", "-n", "-o", "UUID", "-T", str(target)], check=True)
    uuid = res.stdout.strip().splitlines()[0].strip() if res.stdout.strip() else ""
    if not uuid:
        raise HibernationError(f"Unable to determine filesystem UUID for {target}.")
    return uuid


def resolve_resume_offset(*, dry_run: bool = False, reprovisioned: bool = False) -> str:
    """
    Compute the physical resume_offset for /swap/swapfile exclusively via
    `btrfs inspect-internal map-swapfile -r /swap/swapfile`.
    """
    if dry_run and reprovisioned:
        return "<SIMULATED_OFFSET>"

    try:
        exists = SWAPFILE_PATH.exists()
    except PermissionError:
        if dry_run:
            return "<SIMULATED_OFFSET>"
        raise

    if not exists:
        if dry_run:
            return "<SIMULATED_OFFSET>"
        raise HibernationError(f"Swapfile does not exist: {SWAPFILE_PATH}")

    btrfs_bin = shutil.which("btrfs")
    if not btrfs_bin:
        raise HibernationError(
            "'btrfs' (btrfs-progs) is required to compute Btrfs resume_offset."
        )

    res = run_cmd(
        [btrfs_bin, "inspect-internal", "map-swapfile", "-r", str(SWAPFILE_PATH)],
        check=False,
    )
    if res.returncode == 0:
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        if lines and lines[-1].isdigit() and int(lines[-1]) > 0:
            return lines[-1]

    if dry_run and os.geteuid() != 0:
        return "<SIMULATED_OFFSET>"

    detail = (res.stderr or res.stdout or "").strip()
    raise HibernationError(
        f"Failed to resolve physical resume_offset for {SWAPFILE_PATH} via "
        f"`btrfs inspect-internal map-swapfile -r`"
        + (f": {detail}" if detail else ".")
    )


# ---------------------------------------------------------------------------
# /etc/fstab Management & Systemd Sync
# ---------------------------------------------------------------------------


def _backup_fstab(*, dry_run: bool) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_path = Path(f"/etc/fstab.bak.{stamp}")
    if dry_run:
        ui.dry(f"Would back up {FSTAB_PATH} -> {backup_path}")
        return backup_path
    content = FSTAB_PATH.read_bytes()
    mode = stat.S_IMODE(FSTAB_PATH.stat().st_mode)
    atomic_write(backup_path, content, mode=mode)
    ui.info(f"Created fstab backup: {backup_path}")
    return backup_path


def _clean_fstab_lines(lines: list[str]) -> list[str]:
    """
    Remove ONLY the hibernation comment and active `/swap/swapfile` swap entries.
    Dedicated Btrfs subvolume mounts (e.g. `UUID=... /swap btrfs subvol=/@swap`)
    and unrelated comments are strictly preserved.
    """
    target = os.path.normpath(str(SWAPFILE_PATH))
    cleaned: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped == FSTAB_COMMENT:
            continue
        if stripped and not stripped.startswith("#"):
            fields = stripped.split()
            if fields and os.path.normpath(fields[0]) == target:
                continue
        cleaned.append(line)
    while cleaned and cleaned[-1].strip() == "":
        cleaned.pop()
    return cleaned


def _reload_systemd_daemon(*, dry_run: bool) -> None:
    """Notify systemd of /etc/fstab changes when running on a live systemd host."""
    if not SYSTEMD_RUNTIME_DIR.is_dir():
        return
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return
    res = run_cmd([systemctl, "daemon-reload"], check=False, dry_run=dry_run)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        ui.warn(
            "systemctl daemon-reload returned non-zero (ignored)"
            + (f": {detail}" if detail else ".")
        )


def update_fstab_enable(*, dry_run: bool) -> bool:
    """Atomically ensure /etc/fstab contains the pri=0 Btrfs swapfile entry."""
    existed = FSTAB_PATH.exists()
    original = FSTAB_PATH.read_text(encoding="utf-8") if existed else ""
    cleaned = _clean_fstab_lines(original.splitlines())
    new_lines = ([*cleaned, ""] if cleaned else []) + [FSTAB_COMMENT, FSTAB_ENTRY]
    new_content = "\n".join(new_lines) + "\n"

    if existed and new_content == original:
        ui.ok(f"{FSTAB_PATH} already contains the hibernation swapfile entry.")
        return False

    if existed:
        _backup_fstab(dry_run=dry_run)
        mode = stat.S_IMODE(FSTAB_PATH.stat().st_mode)
    else:
        mode = 0o644

    changed = atomic_write(FSTAB_PATH, new_content, mode=mode, dry_run=dry_run)
    if changed:
        ui.ok(f"Updated {FSTAB_PATH} with pri=0 hibernation swapfile entry.")
        _reload_systemd_daemon(dry_run=dry_run)
    return changed


def update_fstab_disable(*, dry_run: bool) -> bool:
    """Atomically strip hibernation swapfile entries from /etc/fstab."""
    if not FSTAB_PATH.exists():
        return False
    original = FSTAB_PATH.read_text(encoding="utf-8")
    cleaned = _clean_fstab_lines(original.splitlines())
    new_content = ("\n".join(cleaned) + "\n") if cleaned else ""

    if new_content == original:
        ui.ok(f"{FSTAB_PATH} has no hibernation swapfile entry to remove.")
        return False

    _backup_fstab(dry_run=dry_run)
    mode = stat.S_IMODE(FSTAB_PATH.stat().st_mode)
    changed = atomic_write(FSTAB_PATH, new_content, mode=mode, dry_run=dry_run)
    if changed:
        ui.ok(f"Removed hibernation swapfile entry from {FSTAB_PATH}.")
        _reload_systemd_daemon(dry_run=dry_run)
    return changed


def find_fstab_swapfile_entries(text: str) -> list[list[str]]:
    """Return parsed fields for all active (uncommented) /swap/swapfile lines in fstab."""
    target = os.path.normpath(str(SWAPFILE_PATH))
    matches: list[list[str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split()
        if fields and os.path.normpath(fields[0]) == target:
            matches.append(fields)
    return matches


# ---------------------------------------------------------------------------
# Initramfs Hook Mode Detection, Configuration & Rebuild Intelligence
# ---------------------------------------------------------------------------


def detect_mkinitcpio_hooks(*, exclude_managed: bool = True) -> tuple[str, list[str]]:
    """
    Evaluate effective mkinitcpio HOOKS using Bash in the C locale.
    Returns (mode, hooks) where mode is one of: 'systemd', 'udev', 'other', 'unknown'.
    """
    if (
        not MKINITCPIO_CONF.exists()
        and not MKINITCPIO_DROPIN_DIR.is_dir()
        and shutil.which("mkinitcpio") is None
    ):
        return ("unknown", [])

    bash = shutil.which("bash")
    if not bash:
        return ("unknown", [])

    flag = "1" if exclude_managed else "0"
    res = run_cmd(
        [bash, "-c", MKINITCPIO_EVAL_SCRIPT, "_", flag],
        check=False,
        env={"LC_ALL": "C"},
    )
    if res.returncode != 0:
        return ("unknown", [])

    hooks = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if "systemd" in hooks:
        return ("systemd", hooks)
    if "udev" in hooks:
        return ("udev", hooks)
    if hooks:
        return ("other", hooks)
    return ("unknown", [])


def configure_mkinitcpio_enable(*, dry_run: bool) -> bool:
    """
    Configure mkinitcpio resume support according to active initramfs hook mode:
    - systemd hook: resume is handled natively by systemd-hibernate-resume-generator;
      remove any stale/conflicting busybox resume drop-ins.
    - udev/other hook: ensure `resume` is active via 15-hibernation.conf unless
      already present in base HOOKS; remove legacy omarchy_resume.conf.

    Returns True if any mkinitcpio drop-in was created, updated, or removed.
    """
    mode, base_hooks = detect_mkinitcpio_hooks(exclude_managed=True)
    if mode == "unknown":
        ui.warn(
            "Could not detect mkinitcpio HOOKS configuration; skipping initramfs drop-in."
        )
        return False

    changed = False
    if durable_unlink(MKINITCPIO_OMARCHY_CONF, dry_run=dry_run):
        ui.ok(f"Removed legacy initramfs drop-in: {MKINITCPIO_OMARCHY_CONF}")
        changed = True

    if mode == "systemd":
        if durable_unlink(MKINITCPIO_HIBERNATION_CONF, dry_run=dry_run):
            ui.ok(
                f"Removed incompatible busybox resume drop-in for systemd initramfs: "
                f"{MKINITCPIO_HIBERNATION_CONF}"
            )
            changed = True
        ui.ok(
            "Native systemd initramfs hook detected; hibernation resume is handled automatically."
        )
        return changed

    if "resume" in base_hooks:
        if durable_unlink(MKINITCPIO_HIBERNATION_CONF, dry_run=dry_run):
            ui.ok(
                f"Removed redundant drop-in (resume already in base HOOKS): "
                f"{MKINITCPIO_HIBERNATION_CONF}"
            )
            changed = True
        ui.ok("Initramfs HOOKS already includes 'resume'.")
        return changed

    content = (
        "# Managed by 218_hibernation_setup.py\n"
        "HOOKS+=(resume)\n"
    )
    wrote = atomic_write(MKINITCPIO_HIBERNATION_CONF, content, mode=0o644, dry_run=dry_run)
    if wrote:
        ui.ok(f"Configured initramfs hook: {MKINITCPIO_HIBERNATION_CONF}")
        changed = True
    else:
        ui.ok(f"Initramfs drop-in already configured: {MKINITCPIO_HIBERNATION_CONF}")

    if not dry_run:
        _, final_hooks = detect_mkinitcpio_hooks(exclude_managed=False)
        if "resume" not in final_hooks:
            ui.warn(
                f"Effective mkinitcpio HOOKS still lacks 'resume'; a higher-numbered "
                f"drop-in in {MKINITCPIO_DROPIN_DIR} may be overwriting HOOKS."
            )

    return changed


def configure_mkinitcpio_disable(*, dry_run: bool) -> bool:
    """Remove 15-hibernation.conf and legacy omarchy_resume.conf drop-ins."""
    changed = False
    for dropin in (MKINITCPIO_HIBERNATION_CONF, MKINITCPIO_OMARCHY_CONF):
        if durable_unlink(dropin, dry_run=dry_run):
            ui.ok(f"Removed initramfs drop-in: {dropin}")
            changed = True
    return changed


def handle_initramfs_rebuild(
    *,
    action: str,
    initramfs_changed: bool,
    limine_changed: bool,
    no_rebuild: bool,
    dry_run: bool,
) -> None:
    """
    Decoupled initramfs rebuild and Limine refresh orchestration:
    - Under `--no-rebuild`: manage pending rebuild markers strictly when initramfs
      configuration changed.
    - Standalone: rebuild initramfs only when drop-ins changed or a pending marker
      exists, and refresh Limine independently whenever Limine drop-ins changed.
    """
    has_pending_marker = DUSKY_REBUILD_MARKER.exists() or OMARCHY_REBUILD_MARKER.exists()
    needs_initramfs = initramfs_changed or has_pending_marker
    limine_managed = limine_entry_tool_detected()

    if no_rebuild:
        if action == "enable":
            if initramfs_changed:
                marker_payload = (
                    "pending=1\n"
                    f"timestamp={datetime.now().isoformat(timespec='seconds')}\n"
                )
                atomic_write(
                    DUSKY_REBUILD_MARKER, marker_payload, mode=0o644, dry_run=dry_run
                )
                ui.info(
                    f"Skipped initramfs rebuild (--no-rebuild); "
                    f"created pending marker: {DUSKY_REBUILD_MARKER}"
                )
            else:
                ui.info(
                    "Skipped initramfs rebuild (--no-rebuild); "
                    "no initramfs drop-in changed, so no rebuild marker is required."
                )
            if limine_changed:
                ui.info("Deferred Limine boot entry refresh (--no-rebuild).")
        else:
            for marker in (DUSKY_REBUILD_MARKER, OMARCHY_REBUILD_MARKER):
                if durable_unlink(marker, dry_run=dry_run):
                    ui.info(f"Removed pending rebuild marker: {marker}")
            ui.info("Skipped initramfs rebuild (--no-rebuild).")
        return

    limine_mk = shutil.which("limine-mkinitcpio")
    mkinitcpio = shutil.which("mkinitcpio")
    limine_upd = shutil.which("limine-update")

    if needs_initramfs:
        if limine_managed and limine_mk:
            ui.info("Rebuilding initramfs and Limine entries via limine-mkinitcpio...")
            run_cmd([limine_mk], capture=False, dry_run=dry_run)
            ui.ok("Completed limine-mkinitcpio rebuild.")
        elif mkinitcpio:
            ui.info("Rebuilding all initramfs presets via mkinitcpio -P...")
            run_cmd([mkinitcpio, "-P"], capture=False, dry_run=dry_run)
            ui.ok("Completed mkinitcpio -P rebuild.")
            if (limine_changed or limine_managed) and limine_upd:
                ui.info("Refreshing Limine boot entries via limine-update...")
                run_cmd([limine_upd], capture=False, dry_run=dry_run)
                ui.ok("Completed limine-update.")
        elif limine_mk:
            ui.info("Rebuilding initramfs via limine-mkinitcpio...")
            run_cmd([limine_mk], capture=False, dry_run=dry_run)
            ui.ok("Completed limine-mkinitcpio rebuild.")
        else:
            raise HibernationError(
                "Neither 'mkinitcpio' nor 'limine-mkinitcpio' was found."
            )
    elif limine_changed:
        if limine_upd:
            ui.info("Refreshing Limine boot entries via limine-update...")
            run_cmd([limine_upd], capture=False, dry_run=dry_run)
            ui.ok("Completed limine-update.")
        elif limine_mk:
            ui.info("Refreshing Limine boot entries via limine-mkinitcpio...")
            run_cmd([limine_mk], capture=False, dry_run=dry_run)
            ui.ok("Completed limine-mkinitcpio refresh.")
        else:
            ui.warn(
                "Limine drop-ins changed, but neither 'limine-update' nor "
                "'limine-mkinitcpio' was found."
            )
    else:
        ui.ok("Initramfs and bootloader entries are already up to date; no rebuild required.")

    for marker in (DUSKY_REBUILD_MARKER, OMARCHY_REBUILD_MARKER):
        if durable_unlink(marker, dry_run=dry_run):
            ui.ok(f"Cleared pending rebuild marker: {marker}")


# ---------------------------------------------------------------------------
# Bootloader Integration (systemd-boot & Limine)
# ---------------------------------------------------------------------------


def _strip_hibernation_tokens(tokens: list[str]) -> list[str]:
    """Remove resume=, resume_offset=, and rtc_cmos.use_acpi_alarm= kernel parameters."""
    return [tok for tok in tokens if not tok.startswith(HIBERNATION_TOKEN_PREFIXES)]


def discover_systemd_boot_entry_dirs() -> list[Path]:
    """
    Runtime-discover systemd-boot Type 1 loader/entries directories via `bootctl`
    with standard-mount fallbacks, deduplicated by resolved realpath.
    """
    candidates: list[Path] = []
    if bootctl := shutil.which("bootctl"):
        for flag in ("--print-boot-path", "--print-esp-path"):
            res = run_cmd([bootctl, flag], check=False)
            if res.returncode == 0 and res.stdout.strip():
                base = Path(res.stdout.strip().splitlines()[0].strip())
                candidates.append(base / "loader" / "entries")

    candidates.extend(
        [
            Path("/boot/loader/entries"),
            Path("/efi/loader/entries"),
            Path("/boot/efi/loader/entries"),
        ]
    )

    discovered: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            if not candidate.is_dir():
                continue
        except PermissionError:
            continue
        key = os.path.realpath(candidate)
        if key not in seen:
            seen.add(key)
            discovered.append(candidate)
    return discovered


def systemd_boot_entries() -> list[Path]:
    """Return sorted list of systemd-boot .conf files across all discovered entry dirs."""
    entries: list[Path] = []
    for entry_dir in discover_systemd_boot_entry_dirs():
        try:
            entries.extend(sorted(p for p in entry_dir.glob("*.conf") if p.is_file()))
        except PermissionError:
            ui.warn(f"Permission denied listing {entry_dir}")
    return entries


def _is_linux_boot_entry(lines: Sequence[str]) -> bool:
    """Return True if a Boot Loader Specification entry defines a Linux kernel."""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if BLS_LINUX_RE.match(line):
            return True
    return False


def _extract_entry_option_tokens(lines: Sequence[str]) -> list[str]:
    """Collect all flattened kernel command-line tokens across all `options` lines."""
    tokens: list[str] = []
    for line in lines:
        if match := BLS_OPTIONS_RE.match(line):
            rest = match.group(2) or ""
            tokens.extend(rest.split())
    return tokens


def update_systemd_boot(
    *,
    enable: bool,
    uuid: str = "",
    offset: str = "",
    s2idle_active: bool = False,
    dry_run: bool = False,
) -> int:
    """
    Inject or strip hibernation kernel parameters across all discovered Linux
    systemd-boot Type 1 entries while leaving non-Linux entries untouched and
    avoiding token duplication across multi-line `options` blocks.

    Returns the count of Linux entries discovered.
    """
    entries = systemd_boot_entries()
    if not entries:
        return 0

    linux_count = 0
    modified_count = 0
    added_tokens: list[str] = []
    if enable:
        added_tokens = [f"resume=UUID={uuid}", f"resume_offset={offset}"]
        if s2idle_active:
            added_tokens.append("rtc_cmos.use_acpi_alarm=1")

    for entry_path in entries:
        try:
            original = entry_path.read_text(encoding="utf-8")
        except PermissionError:
            if dry_run:
                ui.warn(f"Permission denied reading {entry_path} during dry-run; skipping.")
                continue
            raise

        lines = original.splitlines()
        if not _is_linux_boot_entry(lines):
            continue
        linux_count += 1

        option_indices = [
            idx for idx, line in enumerate(lines) if BLS_OPTIONS_RE.match(line)
        ]
        last_option_idx = option_indices[-1] if option_indices else -1

        new_lines: list[str] = []
        for idx, line in enumerate(lines):
            match = BLS_OPTIONS_RE.match(line)
            if not match:
                new_lines.append(line)
                continue

            prefix = match.group(1)
            raw_tokens = (match.group(2) or "").split()
            cleaned_tokens = _strip_hibernation_tokens(raw_tokens)
            had_hibernation_tokens = len(cleaned_tokens) != len(raw_tokens)

            if enable and idx == last_option_idx:
                final_tokens = [*cleaned_tokens, *added_tokens]
                if final_tokens == raw_tokens:
                    new_lines.append(line)
                else:
                    new_lines.append(f"{prefix} {' '.join(final_tokens)}")
            elif had_hibernation_tokens:
                if cleaned_tokens:
                    new_lines.append(f"{prefix} {' '.join(cleaned_tokens)}")
                # Drop now-empty `options` line cleanly on disable or non-final lines.
            else:
                new_lines.append(line)

        if enable and last_option_idx == -1:
            new_lines.append(f"options {' '.join(added_tokens)}")

        new_content = ("\n".join(new_lines) + "\n") if new_lines else ""
        if new_content != original:
            mode = stat.S_IMODE(entry_path.stat().st_mode)
            if atomic_write(entry_path, new_content, mode=mode, dry_run=dry_run):
                modified_count += 1
                verb = "Updated" if enable else "Cleaned"
                ui.ok(f"{verb} systemd-boot entry: {entry_path}")

    if linux_count > 0 and modified_count == 0:
        state_msg = "already configured" if enable else "already clean"
        ui.ok(f"systemd-boot Linux entries ({linux_count}) {state_msg}.")
    return linux_count


def limine_entry_tool_detected() -> bool:
    """Detect whether Limine is managed via limine-entry-tool / limine-mkinitcpio-hook."""
    return (
        LIMINE_DROPIN_DIR.is_dir()
        or shutil.which("limine-entry-tool") is not None
        or shutil.which("limine-mkinitcpio") is not None
        or shutil.which("limine-update") is not None
    )


def raw_limine_detected() -> bool:
    """Detect standalone Limine installations without limine-entry-tool."""
    return any(
        p.exists()
        for p in (
            Path("/boot/limine.conf"),
            Path("/boot/limine/limine.conf"),
            Path("/boot/EFI/limine"),
            Path("/efi/limine.conf"),
            Path("/efi/limine/limine.conf"),
            Path("/efi/EFI/limine"),
        )
    )


def update_limine(
    *,
    enable: bool,
    uuid: str = "",
    offset: str = "",
    s2idle_active: bool = False,
    dry_run: bool = False,
) -> tuple[bool, bool]:
    """
    Manage /etc/limine-entry-tool.d/resume.conf and rtc-alarm.conf.
    Returns (managed_detected, changed).
    """
    managed = limine_entry_tool_detected()

    if enable:
        if not managed:
            if raw_limine_detected():
                ui.warn(
                    "Raw Limine installation detected without limine-entry-tool; "
                    f"manually add resume=UUID={uuid} resume_offset={offset} to limine.conf."
                )
            return (False, False)

        changed = False
        resume_content = (
            "# Managed by 218_hibernation_setup.py\n"
            f'KERNEL_CMDLINE[default]+=" resume=UUID={uuid} resume_offset={offset}"\n'
        )
        if atomic_write(LIMINE_RESUME_CONF, resume_content, mode=0o644, dry_run=dry_run):
            ui.ok(f"Configured Limine drop-in: {LIMINE_RESUME_CONF}")
            changed = True
        else:
            ui.ok(f"Limine drop-in already configured: {LIMINE_RESUME_CONF}")

        if s2idle_active:
            rtc_content = (
                "# Managed by 218_hibernation_setup.py (s2idle modern standby fix)\n"
                'KERNEL_CMDLINE[default]+=" rtc_cmos.use_acpi_alarm=1"\n'
            )
            if atomic_write(LIMINE_RTC_CONF, rtc_content, mode=0o644, dry_run=dry_run):
                ui.ok(f"Configured Limine s2idle drop-in: {LIMINE_RTC_CONF}")
                changed = True
            else:
                ui.ok(f"Limine s2idle drop-in already configured: {LIMINE_RTC_CONF}")
        elif durable_unlink(LIMINE_RTC_CONF, dry_run=dry_run):
            ui.info(f"Removed unused Limine drop-in: {LIMINE_RTC_CONF}")
            changed = True

        return (True, changed)

    # On disable, always attempt cleanup even if limine-entry-tool was uninstalled.
    changed = False
    for dropin in (LIMINE_RESUME_CONF, LIMINE_RTC_CONF):
        if durable_unlink(dropin, dry_run=dry_run):
            ui.ok(f"Removed Limine drop-in: {dropin}")
            changed = True
    return (managed, changed)


# ---------------------------------------------------------------------------
# Systemd Sleep Hooks
# ---------------------------------------------------------------------------


def install_sleep_hooks(*, dry_run: bool) -> None:
    """
    Install executable keyboard-backlight and fprintd-resume sleep hooks in
    /etc/systemd/system-sleep and clean up any legacy /usr/lib copies.
    """
    hooks = (
        (SLEEP_HOOK_KBD, KBD_BACKLIGHT_HOOK_CONTENT),
        (SLEEP_HOOK_FPRINTD, FPRINTD_RESUME_HOOK_CONTENT),
    )
    for hook_path, content in hooks:
        wrote = atomic_write(hook_path, content, mode=0o755, dry_run=dry_run)
        if wrote:
            ui.ok(f"Installed sleep hook: {hook_path}")
        else:
            ui.ok(f"Sleep hook already installed: {hook_path}")

    for legacy_hook in (LEGACY_SLEEP_HOOK_KBD, LEGACY_SLEEP_HOOK_FPRINTD):
        if durable_unlink(legacy_hook, dry_run=dry_run):
            ui.ok(f"Removed legacy sleep hook: {legacy_hook}")


def remove_sleep_hooks(*, dry_run: bool) -> None:
    """Remove installed and legacy systemd sleep hooks."""
    for hook_path in (
        SLEEP_HOOK_KBD,
        SLEEP_HOOK_FPRINTD,
        LEGACY_SLEEP_HOOK_KBD,
        LEGACY_SLEEP_HOOK_FPRINTD,
    ):
        if durable_unlink(hook_path, dry_run=dry_run):
            ui.ok(f"Removed sleep hook: {hook_path}")


# ---------------------------------------------------------------------------
# Core Engines: setup_hibernation, remove_hibernation, check_hibernation
# ---------------------------------------------------------------------------


def setup_hibernation(args: argparse.Namespace) -> int:
    """Enable and configure Btrfs swapfile hibernation end-to-end."""
    ui.header("Hibernation Enable Engine" + (" (DRY RUN)" if args.dry_run else ""))

    custom_size_bytes = parse_size_bytes(args.size) if args.size else None

    pf = run_preflight()
    try:
        validate_preflight_for_enable(pf)
    except HibernationError as exc:
        if args.no_rebuild:
            ui.warn(f"{exc} Skipping hibernation setup.")
            return 0
        raise

    ui.ok(
        f"Preflight passed: Btrfs root, disk sleep supported, "
        f"lockdown={pf.lockdown_mode}, RAM={format_gib(pf.mem_total_bytes)}"
    )
    if pf.s2idle_active:
        ui.info("Modern standby [s2idle] detected; will append rtc_cmos.use_acpi_alarm=1.")

    target_bytes = (
        custom_size_bytes
        if custom_size_bytes is not None
        else compute_recommended_swap_bytes(pf.mem_total_bytes)
    )
    ui.info(f"Target hibernation swapfile size: {format_gib(target_bytes)}")

    ui.header("1. Btrfs Swap Subvolume & Swapfile")
    ensure_swap_subvolume(dry_run=args.dry_run)
    try:
        reprovisioned = provision_btrfs_swapfile(
            target_bytes,
            explicit_size=(custom_size_bytes is not None),
            dry_run=args.dry_run,
        )
    except InsufficientSpaceError as exc:
        if args.no_rebuild and custom_size_bytes is None:
            ui.warn(f"{exc} Skipping hibernation setup.")
            return 0
        raise

    ui.header("2. /etc/fstab Persistence")
    update_fstab_enable(dry_run=args.dry_run)

    ui.header("3. Initramfs Resume Configuration")
    initramfs_changed = configure_mkinitcpio_enable(dry_run=args.dry_run)

    ui.header("4. Bootloader Kernel Parameters")
    uuid = resolve_swapfile_uuid()
    offset = resolve_resume_offset(dry_run=args.dry_run, reprovisioned=reprovisioned)
    ui.info(f"Resolved resume=UUID={uuid} resume_offset={offset}")

    sd_count = update_systemd_boot(
        enable=True,
        uuid=uuid,
        offset=offset,
        s2idle_active=pf.s2idle_active,
        dry_run=args.dry_run,
    )
    limine_managed, limine_changed = update_limine(
        enable=True,
        uuid=uuid,
        offset=offset,
        s2idle_active=pf.s2idle_active,
        dry_run=args.dry_run,
    )
    if sd_count == 0 and not limine_managed and not raw_limine_detected():
        ui.warn(
            "Neither systemd-boot Linux entries nor limine-entry-tool were detected "
            "(system may use UKIs or another bootloader). "
            f"Ensure kernel cmdline includes: resume=UUID={uuid} resume_offset={offset}"
        )

    ui.header("5. Systemd Sleep Hooks")
    install_sleep_hooks(dry_run=args.dry_run)

    ui.header("6. Initramfs & Bootloader Sync")
    handle_initramfs_rebuild(
        action="enable",
        initramfs_changed=initramfs_changed,
        limine_changed=limine_changed,
        no_rebuild=args.no_rebuild,
        dry_run=args.dry_run,
    )

    ui.header("Hibernation Setup Complete")
    if args.no_rebuild and (initramfs_changed or limine_changed):
        ui.info(
            "Boot image sync deferred (--no-rebuild); rebuild initramfs / refresh "
            "bootloader entries before rebooting."
        )
    elif not args.dry_run:
        ui.ok(
            "System is configured for hibernation. Reboot once so updated kernel "
            "parameters take effect."
        )
    return 0


def remove_hibernation(args: argparse.Namespace) -> int:
    """Disable hibernation and cleanly tear down swapfile, hooks, and bootloader params."""
    ui.header("Hibernation Disable Engine" + (" (DRY RUN)" if args.dry_run else ""))

    ui.header("1. Swap Deactivation & Btrfs Teardown")
    teardown_btrfs_swap(dry_run=args.dry_run)

    ui.header("2. /etc/fstab Cleanup")
    update_fstab_disable(dry_run=args.dry_run)

    ui.header("3. Initramfs Drop-Ins & Sleep Hooks Cleanup")
    initramfs_changed = configure_mkinitcpio_disable(dry_run=args.dry_run)
    remove_sleep_hooks(dry_run=args.dry_run)

    ui.header("4. Bootloader Parameters Cleanup")
    update_systemd_boot(enable=False, dry_run=args.dry_run)
    _, limine_changed = update_limine(enable=False, dry_run=args.dry_run)

    ui.header("5. Initramfs & Pending Markers Sync")
    handle_initramfs_rebuild(
        action="disable",
        initramfs_changed=initramfs_changed,
        limine_changed=limine_changed,
        no_rebuild=args.no_rebuild,
        dry_run=args.dry_run,
    )

    ui.header("Hibernation Teardown Complete")
    return 0


def check_hibernation(_args: argparse.Namespace) -> int:
    """Perform a comprehensive, read-only audit of hibernation readiness and configuration."""
    ui.header("Hibernation Configuration Audit (Read-Only)")

    issues = 0
    pf = run_preflight()
    ui.info(f"Root filesystem: {pf.root_fstype}")
    ui.info(f"Total RAM: {format_gib(pf.mem_total_bytes)}")
    ui.info(f"Apple Silicon / Asahi: {'yes (unsupported)' if pf.is_apple_silicon else 'no'}")
    ui.info(f"Kernel lockdown: {pf.lockdown_mode}")
    ui.info(
        f"Disk sleep (/sys/power/state): "
        f"{'supported' if pf.disk_sleep_supported else 'unsupported'}"
    )
    ui.info(
        f"Image size (/sys/power/image_size): "
        f"{format_gib(pf.image_size_bytes) if pf.image_size_bytes is not None else 'unreadable'}"
    )
    ui.info(f"Modern standby (s2idle): {'active' if pf.s2idle_active else 'inactive'}")

    swap_status = (
        "mounted subvolume"
        if is_mountpoint(SWAP_SUBVOL)
        else ("local subvolume" if is_btrfs_subvolume(SWAP_SUBVOL) else "not a subvolume")
    )
    ui.info(f"{SWAP_SUBVOL} mount status: {swap_status}")

    if (
        pf.is_apple_silicon
        or pf.lockdown_mode in {"integrity", "confidentiality"}
        or not pf.disk_sleep_supported
        or pf.root_fstype != "btrfs"
    ):
        issues += 1

    ui.header("Swap Hierarchy")
    swaps = read_active_swaps()
    if not swaps:
        ui.warn("No active swap devices found.")
    for entry in swaps:
        size_mib = int(entry["size_kib"]) / 1024
        ui.info(
            f"{entry['filename']} (type={entry['type']}, "
            f"size={size_mib:.0f} MiB, pri={entry['priority']})"
        )

    active_swapfile = find_active_swap(SWAPFILE_PATH)
    if active_swapfile:
        if active_swapfile["priority"] == "0":
            ui.ok(f"Active swapfile priority verified: pri=0 ({SWAPFILE_PATH})")
        else:
            ui.warn(
                f"Active swapfile priority is {active_swapfile['priority']}, expected 0."
            )
            issues += 1
    else:
        ui.warn(f"Swapfile is not active in {PROC_SWAPS}: {SWAPFILE_PATH}")
        issues += 1

    live_uuid: str | None = None
    live_offset: str | None = None
    try:
        swap_exists = SWAPFILE_PATH.exists()
    except PermissionError:
        swap_exists = False
        ui.warn(f"Permission denied inspecting {SWAPFILE_PATH} (run as root for full check).")
        issues += 1

    if swap_exists:
        st = SWAPFILE_PATH.stat()
        mode = stat.S_IMODE(st.st_mode)
        ui.ok(
            f"Swapfile present: {SWAPFILE_PATH} "
            f"({format_gib(st.st_size)}, mode={oct(mode)})"
        )
        if mode != 0o600:
            ui.warn(f"Swapfile mode is {oct(mode)}, expected 0o600.")
            issues += 1
        if st.st_size < pf.mem_total_bytes:
            ui.warn(
                f"Swapfile ({format_gib(st.st_size)}) is smaller than RAM "
                f"({format_gib(pf.mem_total_bytes)}); hibernation may fail under high memory load."
            )
        try:
            live_uuid = resolve_swapfile_uuid()
            live_offset = resolve_resume_offset()
            ui.ok(f"Resume coordinates: resume=UUID={live_uuid} resume_offset={live_offset}")
        except HibernationError as exc:
            ui.warn(f"Could not inspect swapfile offset (root may be required): {exc}")
            issues += 1
    elif not active_swapfile:
        ui.warn(f"Swapfile not found: {SWAPFILE_PATH}")

    ui.header("Configuration Artifacts")
    if FSTAB_PATH.exists():
        fstab_matches = find_fstab_swapfile_entries(FSTAB_PATH.read_text(encoding="utf-8"))
        if len(fstab_matches) == 1:
            fields = fstab_matches[0]
            if len(fields) >= 4 and fields[2] == "swap" and "pri=0" in fields[3].split(","):
                ui.ok(f"{FSTAB_PATH}: active pri=0 hibernation swapfile entry present")
            else:
                ui.warn(f"{FSTAB_PATH}: swapfile entry has unexpected options: {' '.join(fields)}")
                issues += 1
        elif len(fstab_matches) > 1:
            ui.warn(f"{FSTAB_PATH}: {len(fstab_matches)} duplicate swapfile entries found")
            issues += 1
        else:
            ui.warn(f"{FSTAB_PATH}: hibernation swapfile entry absent")
            issues += 1
    else:
        ui.warn(f"{FSTAB_PATH}: file absent")
        issues += 1

    hook_mode, final_hooks = detect_mkinitcpio_hooks(exclude_managed=False)
    if hook_mode == "systemd":
        if MKINITCPIO_HIBERNATION_CONF.exists() or MKINITCPIO_OMARCHY_CONF.exists():
            ui.warn(
                "Initramfs uses native systemd hook, but stale busybox resume drop-in is present."
            )
            issues += 1
        else:
            ui.ok("Initramfs resume readiness: native systemd hook active (drop-in not required)")
    elif "resume" in final_hooks:
        ui.ok(f"Initramfs resume readiness: 'resume' hook active (mode={hook_mode})")
    else:
        ui.warn(f"Initramfs resume hook absent from effective HOOKS (mode={hook_mode})")
        issues += 1

    sd_entries = systemd_boot_entries()
    if sd_entries:
        linux_entries = 0
        non_linux_entries = 0
        matched_entries = 0
        for entry in sd_entries:
            try:
                lines = entry.read_text(encoding="utf-8").splitlines()
            except PermissionError:
                ui.warn(f"Permission denied reading {entry}")
                issues += 1
                continue
            if not _is_linux_boot_entry(lines):
                non_linux_entries += 1
                continue
            linux_entries += 1
            tokens = _extract_entry_option_tokens(lines)
            resume_toks = [t for t in tokens if t.startswith("resume=")]
            offset_toks = [t for t in tokens if t.startswith("resume_offset=")]
            rtc_toks = [t for t in tokens if t.startswith("rtc_cmos.use_acpi_alarm=")]
            if live_uuid and live_offset:
                coords_ok = (
                    resume_toks == [f"resume=UUID={live_uuid}"]
                    and offset_toks == [f"resume_offset={live_offset}"]
                )
            else:
                coords_ok = len(resume_toks) == 1 and len(offset_toks) == 1
            s2idle_ok = (not pf.s2idle_active) or (rtc_toks == ["rtc_cmos.use_acpi_alarm=1"])
            if coords_ok and s2idle_ok:
                matched_entries += 1
        detail = f" ({non_linux_entries} non-Linux ignored)" if non_linux_entries else ""
        if linux_entries > 0 and matched_entries == linux_entries:
            ui.ok(
                f"systemd-boot Linux entries verified: {matched_entries}/{linux_entries}{detail}"
            )
        else:
            ui.warn(
                f"systemd-boot Linux entries matching live config: "
                f"{matched_entries}/{linux_entries}{detail}"
            )
            issues += 1

    if limine_entry_tool_detected():
        if LIMINE_RESUME_CONF.exists():
            limine_text = LIMINE_RESUME_CONF.read_text(encoding="utf-8")
            if live_uuid and live_offset:
                if (
                    f"resume=UUID={live_uuid}" in limine_text
                    and f"resume_offset={live_offset}" in limine_text
                ):
                    ui.ok(f"Limine resume drop-in matches live coordinates: {LIMINE_RESUME_CONF}")
                else:
                    ui.warn(
                        f"Limine resume drop-in does not match live coordinates: {LIMINE_RESUME_CONF}"
                    )
                    issues += 1
            else:
                ui.info(f"Limine resume drop-in: present ({LIMINE_RESUME_CONF})")
        else:
            ui.warn(f"Limine resume drop-in: absent ({LIMINE_RESUME_CONF})")
            issues += 1

        if pf.s2idle_active:
            if (
                LIMINE_RTC_CONF.exists()
                and "rtc_cmos.use_acpi_alarm=1" in LIMINE_RTC_CONF.read_text(encoding="utf-8")
            ):
                ui.ok(f"Limine s2idle drop-in verified: {LIMINE_RTC_CONF}")
            else:
                ui.warn(f"Limine s2idle drop-in missing or incomplete: {LIMINE_RTC_CONF}")
                issues += 1
    elif raw_limine_detected():
        ui.warn("Raw Limine detected without limine-entry-tool; verify limine.conf manually.")

    for hook in (SLEEP_HOOK_KBD, SLEEP_HOOK_FPRINTD):
        if hook.exists() and stat.S_IMODE(hook.stat().st_mode) == 0o755:
            ui.ok(f"Sleep hook {hook.name}: present ({hook})")
        else:
            ui.warn(f"Sleep hook {hook.name}: absent or non-executable ({hook})")
            issues += 1

    for legacy_hook in (LEGACY_SLEEP_HOOK_KBD, LEGACY_SLEEP_HOOK_FPRINTD):
        if legacy_hook.exists():
            ui.warn(f"Legacy sleep hook still present: {legacy_hook}")

    for marker in (DUSKY_REBUILD_MARKER, OMARCHY_REBUILD_MARKER):
        if marker.exists():
            ui.warn(f"Pending initramfs rebuild marker present: {marker}")
            issues += 1

    try:
        cmdline_tokens = PROC_CMDLINE.read_text(encoding="utf-8").split()
        cmd_resume = [t for t in cmdline_tokens if t.startswith("resume=")]
        cmd_offset = [t for t in cmdline_tokens if t.startswith("resume_offset=")]
        if live_uuid and live_offset:
            if (
                cmd_resume == [f"resume=UUID={live_uuid}"]
                and cmd_offset == [f"resume_offset={live_offset}"]
            ):
                ui.ok("Active kernel command line matches live swapfile resume coordinates.")
            elif cmd_resume or cmd_offset:
                ui.warn(
                    "Active kernel command line resume parameters differ from live swapfile "
                    "(reboot required)."
                )
            else:
                ui.warn(
                    "Active kernel command line does not yet include resume parameters "
                    "(reboot required after enable)."
                )
        elif cmd_resume and cmd_offset:
            ui.ok("Active kernel command line includes resume= and resume_offset=.")
        else:
            ui.warn("Active kernel command line does not yet include resume parameters.")
    except OSError:
        pass

    ui.header("Audit Result")
    if issues == 0:
        ui.ok("Hibernation configuration is complete and consistent.")
    else:
        ui.warn(f"Hibernation audit found {issues} configuration gap(s) or warning(s).")
    return 0


# ---------------------------------------------------------------------------
# CLI Argument Parser & Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="218_hibernation_setup.py",
        description="Configure, audit, or remove Btrfs swapfile hibernation on Arch Linux.",
    )
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "--enable",
        "--setup",
        dest="action",
        action="store_const",
        const="enable",
        help="Enable and configure Btrfs hibernation (default action).",
    )
    action_group.add_argument(
        "--disable",
        "--remove",
        dest="action",
        action="store_const",
        const="disable",
        help="Disable hibernation and cleanly tear down swapfile, hooks, and bootloader params.",
    )
    action_group.add_argument(
        "--check",
        "--status",
        dest="action",
        action="store_const",
        const="check",
        help="Run a read-only audit of hibernation readiness and configuration.",
    )
    parser.add_argument(
        "-s",
        "--size",
        type=str,
        default=None,
        help="Custom swapfile size (e.g., 32G, 16G, 24576M). Defaults to system RAM.",
    )
    parser.add_argument(
        "--no-rebuild",
        "--no-initramfs",
        "--no-init-gen",
        dest="no_rebuild",
        action="store_true",
        help="Skip mkinitcpio/limine-mkinitcpio rebuild and manage pending rebuild markers.",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Simulate operations without modifying disk or system configuration.",
    )
    parser.set_defaults(action="enable")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(raw_argv)

    if args.action in {"enable", "disable"} and not args.dry_run:
        ensure_root(raw_argv)

    if args.action == "enable":
        return setup_hibernation(args)
    if args.action == "disable":
        return remove_hibernation(args)
    if args.action == "check":
        return check_hibernation(args)

    parser.error(f"Unknown action: {args.action}")
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
        raise SystemExit(130)
    except HibernationError as exc:
        ui.err(str(exc))
        raise SystemExit(1)
