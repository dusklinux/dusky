#!/usr/bin/env python3
"""
Comprehensive standalone stress-test & verification suite for
218_hibernation_setup.py on Arch Linux test VMs.

Usage:
    sudo python3 test_218_hibernation.py
    sudo python3 test_218_hibernation.py --script /path/to/218_hibernation_setup.py
    sudo python3 test_218_hibernation.py --verbose --keep-backups
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

# ---------------------------------------------------------------------------
# System & Target Paths
# ---------------------------------------------------------------------------

SCRIPT_FILENAME = "218_hibernation_setup.py"
DEFAULT_SCRIPT_CANDIDATES: tuple[Path, ...] = (
    Path(__file__).resolve().parent.parent / "scripts" / SCRIPT_FILENAME,
    Path(__file__).resolve().parent / SCRIPT_FILENAME,
    Path.cwd() / SCRIPT_FILENAME,
)

SWAP_SUBVOL = Path("/swap")
SWAPFILE_PATH = SWAP_SUBVOL / "swapfile"
FSTAB_PATH = Path("/etc/fstab")
FSTAB_COMMENT = "# Btrfs swapfile for system hibernation"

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

PROC_SWAPS = Path("/proc/swaps")
PROC_MOUNTINFO = Path("/proc/self/mountinfo")
SYS_POWER_STATE = Path("/sys/power/state")
SYS_POWER_MEM_SLEEP = Path("/sys/power/mem_sleep")
SYS_KERNEL_LOCKDOWN = Path("/sys/kernel/security/lockdown")

HIBERNATION_TOKEN_PREFIXES = (
    "resume=",
    "resume_offset=",
    "rtc_cmos.use_acpi_alarm=",
)

MOUNTINFO_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
BLS_LINUX_RE = re.compile(r"^\s*linux\s+\S+")
BLS_OPTIONS_RE = re.compile(r"^(\s*options)(?:\s+(.*))?$")

SYNTHETIC_NONLINUX_NAME = "zzz-dusky-hiber-test-nonlinux.conf"
SYNTHETIC_MULTILINE_NAME = "zzz-dusky-hiber-test-multiline.conf"

SYNTHETIC_NONLINUX_CONTENT = (
    "title   Dusky Synthetic Non-Linux Entry\n"
    "efi     /EFI/Microsoft/Boot/bootmgfw.efi\n"
    "options should-remain-untouched=1\n"
)

SYNTHETIC_MULTILINE_CONTENT = (
    "title   Dusky Synthetic Multi-Line Linux Entry\n"
    "linux   /vmlinuz-linux\n"
    "initrd  /initramfs-linux.img\n"
    "options root=UUID=00000000-0000-0000-0000-000000000000 rw\n"
    "options quiet loglevel=3\n"
)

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
    if [[ "${1:-0}" == "1" ]] && [[ "$base" == "15-hibernation.conf" \vert{}\vert{} "$base" == "omarchy_resume.conf" ]]; then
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

GIB = 1024**3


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

    def banner(self, text: str) -> None:
        line = "=" * 72
        print(f"\n{self.bold}{self.cyan}{line}\n  {text}\n{line}{self.reset}")

    def phase(self, number: int, title: str) -> None:
        print(f"\n{self.bold}{self.cyan}[PHASE {number}] {title}{self.reset}")

    def info(self, text: str) -> None:
        print(f"  {self.blue}[INFO]{self.reset} {text}")

    def pass_msg(self, text: str) -> None:
        print(f"  {self.green}[PASS]{self.reset} {text}")

    def warn(self, text: str) -> None:
        print(f"  {self.yellow}[WARN]{self.reset} {text}")

    def fail(self, text: str) -> None:
        print(f"  {self.red}[FAIL]{self.reset} {text}", file=sys.stderr)


ui = Style()


class TestFailure(AssertionError):
    """Raised when a test verification assertion fails."""


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise TestFailure(message)


# ---------------------------------------------------------------------------
# Mountinfo, Bootloader, Initramfs & Swap Inspection Utilities
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MountInfoEntry:
    mount_point: str
    fstype: str


def _unescape_mountinfo(raw: str) -> str:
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
    """Authoritative mountpoint check via /proc/self/mountinfo."""
    try:
        path.stat()
    except OSError:
        return False
    resolved = os.path.normpath(os.path.realpath(path))
    return any(entry.mount_point == resolved for entry in read_mountinfo())


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_dir_tree(directory: Path) -> dict[str, tuple[int, str]]:
    """Return {name: (mode, sha256_or_meta)} for direct entries in `directory`."""
    state: dict[str, tuple[int, str]] = {}
    if not directory.is_dir():
        return state
    for entry in sorted(directory.iterdir()):
        try:
            st = entry.lstat()
        except OSError:
            continue
        mode = stat.S_IMODE(st.st_mode)
        if stat.S_ISREG(st.st_mode):
            if st.st_size > 16 * 1024**2:
                digest = f"largefile:size={st.st_size}:ino={st.st_ino}:mtime_ns={st.st_mtime_ns}"
            else:
                digest = sha256_file(entry)
        elif stat.S_ISLNK(st.st_mode):
            digest = f"symlink:{os.readlink(entry)}"
        else:
            digest = f"dir:ino={st.st_ino}"
        state[entry.name] = (mode, digest)
    return state


def discover_systemd_boot_entry_dirs() -> list[Path]:
    """Runtime-discover systemd-boot entry dirs via bootctl with standard fallbacks."""
    candidates: list[Path] = []
    if bootctl := shutil.which("bootctl"):
        for flag in ("--print-boot-path", "--print-esp-path"):
            res = subprocess.run(
                [bootctl, flag],
                check=False,
                text=True,
                capture_output=True,
            )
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
    """Return sorted systemd-boot .conf files across all discovered entry dirs."""
    entries: list[Path] = []
    for entry_dir in discover_systemd_boot_entry_dirs():
        entries.extend(sorted(p for p in entry_dir.glob("*.conf") if p.is_file()))
    return entries


def is_linux_boot_entry(lines: Sequence[str]) -> bool:
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if BLS_LINUX_RE.match(line):
            return True
    return False


def extract_entry_option_tokens(lines: Sequence[str]) -> list[str]:
    """Return flattened kernel command-line tokens across all `options` lines."""
    tokens: list[str] = []
    for line in lines:
        if match := BLS_OPTIONS_RE.match(line):
            rest = match.group(2) or ""
            tokens.extend(rest.split())
    return tokens


def limine_entry_tool_detected() -> bool:
    return (
        LIMINE_DROPIN_DIR.is_dir()
        or shutil.which("limine-entry-tool") is not None
        or shutil.which("limine-mkinitcpio") is not None
        or shutil.which("limine-update") is not None
    )


def detect_mkinitcpio_hooks(*, exclude_managed: bool = True) -> tuple[str, list[str]]:
    """Evaluate effective mkinitcpio HOOKS in the C locale using Bash."""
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
    res = subprocess.run(
        [bash, "-c", MKINITCPIO_EVAL_SCRIPT, "_", flag],
        check=False,
        text=True,
        capture_output=True,
        env=os.environ | {"LC_ALL": "C"},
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


def needs_managed_mkinitcpio_dropin(base_mode: str, base_hooks: Sequence[str]) -> bool:
    """Return True if 218_hibernation_setup.py should manage 15-hibernation.conf."""
    return base_mode in {"udev", "other"} and "resume" not in base_hooks


def read_proc_swaps() -> dict[str, dict[str, int | str]]:
    swaps: dict[str, dict[str, int | str]] = {}
    if not PROC_SWAPS.exists():
        return swaps
    for line in PROC_SWAPS.read_text(encoding="utf-8").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 5:
            swaps[os.path.normpath(parts[0])] = {
                "type": parts[1],
                "size_kib": int(parts[2]),
                "used_kib": int(parts[3]),
                "priority": int(parts[4]),
            }
    return swaps


def parse_swaps_config(swaps_text: str) -> dict[str, tuple[str, int, int]]:
    """Parse /proc/swaps into {filename: (type, size_kib, priority)}, ignoring used_kib."""
    res: dict[str, tuple[str, int, int]] = {}
    for line in swaps_text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 5:
            res[os.path.normpath(parts[0])] = (parts[1], int(parts[2]), int(parts[4]))
    return res


def capture_non_swapfile_swaps() -> dict[str, tuple[str, int, int]]:
    """Dynamically capture all active non-swapfile swap devices and their priorities."""
    target = os.path.normpath(str(SWAPFILE_PATH))
    all_swaps = parse_swaps_config(
        PROC_SWAPS.read_text(encoding="utf-8") if PROC_SWAPS.exists() else ""
    )
    return {name: cfg for name, cfg in all_swaps.items() if name != target}


def extract_preserved_fstab_lines(text: str) -> list[str]:
    """
    Extract all non-hibernation lines from /etc/fstab (matching 218's preservation
    contract so we can assert byte-for-byte retention of all unrelated mounts).
    """
    target = os.path.normpath(str(SWAPFILE_PATH))
    cleaned: list[str] = []
    for line in text.splitlines():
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


def detect_s2idle_active() -> bool:
    try:
        return "[s2idle]" in SYS_POWER_MEM_SLEEP.read_text(encoding="utf-8")
    except OSError:
        return False


def resolve_expected_uuid() -> str:
    res = subprocess.run(
        ["findmnt", "-n", "-o", "UUID", "-T", str(SWAPFILE_PATH)],
        check=True,
        text=True,
        capture_output=True,
    )
    uuid = res.stdout.strip().splitlines()[0].strip() if res.stdout.strip() else ""
    expect(bool(uuid), "Failed to resolve expected UUID via findmnt.")
    return uuid


def resolve_expected_offset() -> str:
    """Compute physical Btrfs resume_offset exclusively via btrfs map-swapfile -r."""
    btrfs_bin = shutil.which("btrfs")
    expect(btrfs_bin is not None, "'btrfs' binary not found in PATH.")
    assert btrfs_bin is not None
    res = subprocess.run(
        [btrfs_bin, "inspect-internal", "map-swapfile", "-r", str(SWAPFILE_PATH)],
        check=False,
        text=True,
        capture_output=True,
    )
    expect(
        res.returncode == 0,
        f"btrfs inspect-internal map-swapfile -r failed: {(res.stderr or res.stdout).strip()}",
    )
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    expect(
        bool(lines) and lines[-1].isdigit() and int(lines[-1]) > 0,
        f"Unexpected map-swapfile output: {res.stdout!r}",
    )
    return lines[-1]


def list_fstab_backups() -> tuple[str, ...]:
    return tuple(sorted(p.name for p in Path("/etc").glob("fstab.bak.*")))


# ---------------------------------------------------------------------------
# Full System Snapshot & Diffing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SystemSnapshot:
    fstab_hash: str | None
    fstab_backups: tuple[str, ...]
    boot_entries: dict[str, dict[str, tuple[int, str]]]
    limine_dropins: dict[str, tuple[int, str]]
    mkinitcpio_dropins: dict[str, tuple[int, str]]
    swap_exists: bool
    swap_mounted: bool
    swap_contents: dict[str, tuple[int, str]]
    sleep_hooks: dict[str, tuple[int, str] | None]
    markers: dict[str, str | None]
    proc_swaps: str


def capture_snapshot() -> SystemSnapshot:
    boot_entries: dict[str, dict[str, tuple[int, str]]] = {}
    for entry_dir in discover_systemd_boot_entry_dirs():
        boot_entries[str(entry_dir)] = snapshot_dir_tree(entry_dir)

    sleep_hooks: dict[str, tuple[int, str] | None] = {}
    for hook in (
        SLEEP_HOOK_KBD,
        SLEEP_HOOK_FPRINTD,
        LEGACY_SLEEP_HOOK_KBD,
        LEGACY_SLEEP_HOOK_FPRINTD,
    ):
        if hook.exists():
            sleep_hooks[str(hook)] = (
                stat.S_IMODE(hook.stat().st_mode),
                sha256_file(hook),
            )
        else:
            sleep_hooks[str(hook)] = None

    markers: dict[str, str | None] = {}
    for marker in (DUSKY_REBUILD_MARKER, OMARCHY_REBUILD_MARKER):
        markers[str(marker)] = sha256_file(marker) if marker.exists() else None

    proc_swaps_text = PROC_SWAPS.read_text(encoding="utf-8") if PROC_SWAPS.exists() else ""

    return SystemSnapshot(
        fstab_hash=sha256_file(FSTAB_PATH) if FSTAB_PATH.exists() else None,
        fstab_backups=list_fstab_backups(),
        boot_entries=boot_entries,
        limine_dropins=snapshot_dir_tree(LIMINE_DROPIN_DIR),
        mkinitcpio_dropins=snapshot_dir_tree(MKINITCPIO_DROPIN_DIR),
        swap_exists=SWAP_SUBVOL.exists(),
        swap_mounted=is_mountpoint(SWAP_SUBVOL),
        swap_contents=snapshot_dir_tree(SWAP_SUBVOL),
        sleep_hooks=sleep_hooks,
        markers=markers,
        proc_swaps=proc_swaps_text,
    )


def diff_snapshots(before: SystemSnapshot, after: SystemSnapshot) -> list[str]:
    diffs: list[str] = []
    if before.fstab_hash != after.fstab_hash:
        diffs.append("/etc/fstab content changed")
    if before.fstab_backups != after.fstab_backups:
        diffs.append(
            f"/etc/fstab.bak.* changed: {before.fstab_backups} -> {after.fstab_backups}"
        )
    if before.boot_entries != after.boot_entries:
        diffs.append("systemd-boot loader/entries changed")
    if before.limine_dropins != after.limine_dropins:
        diffs.append("/etc/limine-entry-tool.d/ changed")
    if before.mkinitcpio_dropins != after.mkinitcpio_dropins:
        diffs.append("/etc/mkinitcpio.conf.d/ changed")
    if before.swap_exists != after.swap_exists:
        diffs.append(f"/swap existence changed: {before.swap_exists} -> {after.swap_exists}")
    if before.swap_mounted != after.swap_mounted:
        diffs.append(f"/swap mount state changed: {before.swap_mounted} -> {after.swap_mounted}")
    if before.swap_contents != after.swap_contents:
        diffs.append("/swap directory contents changed")
    if before.sleep_hooks != after.sleep_hooks:
        diffs.append("systemd system-sleep hooks changed")
    if before.markers != after.markers:
        diffs.append("pending rebuild markers changed")
    if parse_swaps_config(before.proc_swaps) != parse_swaps_config(after.proc_swaps):
        diffs.append(
            f"/proc/swaps configuration changed: "
            f"{parse_swaps_config(before.proc_swaps)} -> {parse_swaps_config(after.proc_swaps)}"
        )
    return diffs


# ---------------------------------------------------------------------------
# Subprocess Execution Helper
# ---------------------------------------------------------------------------


def run_target(
    script_path: Path,
    cli_args: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    verbose: bool = False,
    expect_error: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(script_path), *cli_args]
    run_env = os.environ.copy()
    run_env["NO_COLOR"] = "1"
    if env:
        run_env.update(env)

    ui.info(f"Running: {' '.join(cmd)}")
    proc = subprocess.run(
        cmd,
        check=False,
        text=True,
        capture_output=True,
        env=run_env,
    )
    if verbose or (proc.returncode != 0 and not expect_error):
        if proc.stdout.strip():
            for line in proc.stdout.splitlines():
                print(f"    {ui.dim}| {line}{ui.reset}")
        if proc.stderr.strip():
            for line in proc.stderr.splitlines():
                print(f"    {ui.red}! {line}{ui.reset}", file=sys.stderr)
    return proc


# ---------------------------------------------------------------------------
# Test Context & Shared Verification Helpers
# ---------------------------------------------------------------------------


@dataclass
class TestContext:
    script_path: Path
    verbose: bool
    swap_is_mountpoint: bool
    baseline_swaps: dict[str, tuple[str, int, int]]
    baseline_preserved_fstab: list[str]
    base_hook_mode: str
    base_hooks: list[str]
    needs_mkinitcpio_dropin: bool
    limine_managed: bool
    phase2_offset: str = ""
    phase2_uuid: str = ""
    mutated_state: bool = False
    synthetic_nonlinux_entry: Path | None = None
    synthetic_multiline_entry: Path | None = None
    seeded_files: list[Path] = field(default_factory=list)
    seeded_empty_dirs: list[Path] = field(default_factory=list)


def verify_baseline_swaps_preserved(baseline_swaps: dict[str, tuple[str, int, int]]) -> None:
    """Assert every pre-existing non-swapfile swap device kept its exact type, size, and pri."""
    current = capture_non_swapfile_swaps()
    for dev, expected_cfg in baseline_swaps.items():
        expect(dev in current, f"Baseline swap device disappeared from /proc/swaps: {dev}")
        expect(
            current[dev] == expected_cfg,
            f"Baseline swap {dev} changed: expected {expected_cfg}, got {current[dev]}",
        )


def verify_preserved_fstab(baseline_preserved: list[str]) -> None:
    """Assert all non-hibernation lines in /etc/fstab remain byte-for-byte identical."""
    expect(FSTAB_PATH.exists(), f"{FSTAB_PATH} disappeared.")
    current_preserved = extract_preserved_fstab_lines(FSTAB_PATH.read_text(encoding="utf-8"))
    expect(
        current_preserved == baseline_preserved,
        "Unrelated /etc/fstab entries (e.g. /swap subvolume mount) were altered!",
    )


def verify_enabled_state(
    ctx: TestContext,
    *,
    expected_size_bytes: int,
    expect_pending_marker: bool,
) -> tuple[str, str]:
    """Verify full enabled hibernation state and return (uuid, offset)."""
    # 1. Swap subvolume & swapfile existence, permissions, size
    expect(SWAP_SUBVOL.is_dir(), f"{SWAP_SUBVOL} does not exist.")
    subvol_mode = stat.S_IMODE(SWAP_SUBVOL.stat().st_mode)
    expect(
        subvol_mode == 0o755,
        f"Expected {SWAP_SUBVOL} mode 0o755, got {oct(subvol_mode)}.",
    )

    expect(SWAPFILE_PATH.is_file() and not SWAPFILE_PATH.is_symlink(), f"{SWAPFILE_PATH} missing.")
    st = SWAPFILE_PATH.stat()
    mode = stat.S_IMODE(st.st_mode)
    expect(mode == 0o600, f"Expected {SWAPFILE_PATH} mode 0o600, got {oct(mode)}.")
    size_delta = abs(st.st_size - expected_size_bytes)
    expect(
        size_delta <= 16 * 1024**2,
        f"Expected swapfile size ~{expected_size_bytes} B, got {st.st_size} B.",
    )
    ui.pass_msg(
        f"Swapfile verified: /swap=0o755, swapfile=0o600, size={st.st_size / GIB:.2f} GiB"
    )

    # 2. Active /proc/swaps priority hierarchy & baseline swap preservation
    swaps = read_proc_swaps()
    swap_key = os.path.normpath(str(SWAPFILE_PATH))
    expect(swap_key in swaps, f"{SWAPFILE_PATH} is not active in /proc/swaps.")
    swap_info = swaps[swap_key]
    expect(
        swap_info["priority"] == 0,
        f"Expected {SWAPFILE_PATH} priority 0, got {swap_info['priority']}.",
    )
    active_bytes = int(swap_info["size_kib"]) * 1024
    expect(
        abs(active_bytes - expected_size_bytes) <= 16 * 1024**2,
        f"/proc/swaps size mismatch: {active_bytes} B vs expected ~{expected_size_bytes} B.",
    )
    verify_baseline_swaps_preserved(ctx.baseline_swaps)
    ui.pass_msg(
        f"Swap hierarchy verified: /swap/swapfile (pri=0) + "
        f"{len(ctx.baseline_swaps)} baseline swap(s) intact"
    )

    # 3. /etc/fstab single clean entry + exact preservation of all other lines
    verify_preserved_fstab(ctx.baseline_preserved_fstab)
    fstab_lines = FSTAB_PATH.read_text(encoding="utf-8").splitlines()
    swapfile_lines = [
        ln
        for ln in fstab_lines
        if ln.strip()
        and not ln.strip().startswith("#")
        and os.path.normpath(ln.strip().split()[0]) == swap_key
    ]
    comment_lines = [ln for ln in fstab_lines if ln.strip() == FSTAB_COMMENT]
    expect(
        len(swapfile_lines) == 1,
        f"Expected exactly 1 {SWAPFILE_PATH} entry in /etc/fstab, found {len(swapfile_lines)}.",
    )
    expect(
        len(comment_lines) == 1,
        f"Expected exactly 1 hibernation comment in /etc/fstab, found {len(comment_lines)}.",
    )
    fields = swapfile_lines[0].split()
    expect(
        len(fields) >= 4 and fields[2] == "swap" and "pri=0" in fields[3].split(","),
        f"Unexpected fstab swap entry format: '{swapfile_lines[0]}'",
    )
    ui.pass_msg("/etc/fstab verified: single pri=0 entry and all non-swapfile lines preserved")

    # 4. mkinitcpio drop-in aligned with active hook mode
    expect(
        not MKINITCPIO_OMARCHY_CONF.exists(),
        f"Legacy omarchy drop-in still present: {MKINITCPIO_OMARCHY_CONF}",
    )
    if ctx.needs_mkinitcpio_dropin:
        expect(
            MKINITCPIO_HIBERNATION_CONF.exists(),
            f"Missing initramfs drop-in for {ctx.base_hook_mode} mode: {MKINITCPIO_HIBERNATION_CONF}",
        )
        mk_lines = [
            ln.strip()
            for ln in MKINITCPIO_HIBERNATION_CONF.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        expect(
            mk_lines == ["HOOKS+=(resume)"],
            f"Expected HOOKS+=(resume) in {MKINITCPIO_HIBERNATION_CONF}, got {mk_lines}.",
        )
        ui.pass_msg(f"Initramfs hook verified ({ctx.base_hook_mode}): {MKINITCPIO_HIBERNATION_CONF}")
    else:
        expect(
            not MKINITCPIO_HIBERNATION_CONF.exists(),
            f"Unexpected busybox resume drop-in on {ctx.base_hook_mode} initramfs: "
            f"{MKINITCPIO_HIBERNATION_CONF}",
        )
        ui.pass_msg(
            f"Initramfs hook verified ({ctx.base_hook_mode} native/existing): no redundant drop-in"
        )

    # 5. Bootloader kernel parameters (UUID + physical resume_offset + s2idle)
    expected_uuid = resolve_expected_uuid()
    expected_offset = resolve_expected_offset()
    s2idle = detect_s2idle_active()
    checked_any_bootloader = False

    sd_entries = systemd_boot_entries()
    linux_entries_checked = 0
    if sd_entries:
        for entry in sd_entries:
            lines = entry.read_text(encoding="utf-8").splitlines()
            if not is_linux_boot_entry(lines):
                continue
            checked_any_bootloader = True
            linux_entries_checked += 1
            tokens = extract_entry_option_tokens(lines)
            resume_toks = [t for t in tokens if t.startswith("resume=")]
            offset_toks = [t for t in tokens if t.startswith("resume_offset=")]
            rtc_toks = [t for t in tokens if t.startswith("rtc_cmos.use_acpi_alarm=")]
            expect(
                resume_toks == [f"resume=UUID={expected_uuid}"],
                f"{entry}: expected single resume=UUID={expected_uuid}, got {resume_toks}",
            )
            expect(
                offset_toks == [f"resume_offset={expected_offset}"],
                f"{entry}: expected single resume_offset={expected_offset}, got {offset_toks}",
            )
            if s2idle:
                expect(
                    rtc_toks == ["rtc_cmos.use_acpi_alarm=1"],
                    f"{entry}: s2idle active, expected rtc_cmos.use_acpi_alarm=1, got {rtc_toks}",
                )
        if linux_entries_checked:
            ui.pass_msg(
                f"systemd-boot verified ({linux_entries_checked} Linux entries): "
                f"resume=UUID={expected_uuid} resume_offset={expected_offset}"
            )

    if ctx.synthetic_nonlinux_entry and ctx.synthetic_nonlinux_entry.exists():
        expect(
            ctx.synthetic_nonlinux_entry.read_text(encoding="utf-8")
            == SYNTHETIC_NONLINUX_CONTENT,
            "Non-Linux systemd-boot entry was unexpectedly modified!",
        )
        ui.pass_msg("Synthetic non-Linux systemd-boot entry preserved byte-for-byte")

    if ctx.synthetic_multiline_entry and ctx.synthetic_multiline_entry.exists():
        ml_tokens = extract_entry_option_tokens(
            ctx.synthetic_multiline_entry.read_text(encoding="utf-8").splitlines()
        )
        for preserved_tok in ("rw", "quiet", "loglevel=3"):
            expect(
                preserved_tok in ml_tokens,
                f"Multi-line systemd-boot entry lost token '{preserved_tok}': {ml_tokens}",
            )
        ui.pass_msg("Synthetic multi-line systemd-boot entry updated without token duplication")

    if ctx.limine_managed:
        checked_any_bootloader = True
        expect(LIMINE_RESUME_CONF.exists(), f"Missing Limine drop-in: {LIMINE_RESUME_CONF}")
        limine_text = LIMINE_RESUME_CONF.read_text(encoding="utf-8")
        expect(
            f"resume=UUID={expected_uuid}" in limine_text
            and f"resume_offset={expected_offset}" in limine_text,
            f"Limine drop-in missing expected UUID/offset:\n{limine_text}",
        )
        if s2idle:
            expect(LIMINE_RTC_CONF.exists(), f"Missing Limine s2idle drop-in: {LIMINE_RTC_CONF}")
            expect(
                "rtc_cmos.use_acpi_alarm=1" in LIMINE_RTC_CONF.read_text(encoding="utf-8"),
                "Limine rtc-alarm drop-in missing rtc_cmos.use_acpi_alarm=1",
            )
        ui.pass_msg("Limine drop-ins verified")

    if not checked_any_bootloader:
        ui.warn("Neither systemd-boot Linux entries nor limine-entry-tool detected on this VM.")

    # 6. Admin-space sleep hooks & legacy hook cleanup
    for hook in (SLEEP_HOOK_KBD, SLEEP_HOOK_FPRINTD):
        expect(hook.exists(), f"Missing sleep hook: {hook}")
        hmode = stat.S_IMODE(hook.stat().st_mode)
        expect(hmode == 0o755, f"Expected sleep hook {hook} mode 0o755, got {oct(hmode)}.")
    for legacy_hook in (LEGACY_SLEEP_HOOK_KBD, LEGACY_SLEEP_HOOK_FPRINTD):
        expect(not legacy_hook.exists(), f"Legacy sleep hook not cleaned: {legacy_hook}")
    ui.pass_msg("Systemd sleep hooks verified in /etc/systemd/system-sleep (0o755)")

    # 7. Rebuild marker
    if expect_pending_marker:
        expect(
            DUSKY_REBUILD_MARKER.exists(),
            f"Expected pending rebuild marker {DUSKY_REBUILD_MARKER} to exist.",
        )
        ui.pass_msg(f"Pending rebuild marker verified: {DUSKY_REBUILD_MARKER}")
    else:
        expect(
            not DUSKY_REBUILD_MARKER.exists(),
            f"Expected pending rebuild marker {DUSKY_REBUILD_MARKER} to be absent.",
        )
        ui.pass_msg("Pending rebuild marker confirmed absent")

    return expected_uuid, expected_offset


def verify_disabled_state(ctx: TestContext) -> None:
    """Verify full clean teardown of all hibernation artifacts."""
    # 1. Swap off & unlinked, baseline swaps preserved
    swaps = read_proc_swaps()
    swap_key = os.path.normpath(str(SWAPFILE_PATH))
    expect(swap_key not in swaps, f"{SWAPFILE_PATH} is still active in /proc/swaps.")
    expect(not SWAPFILE_PATH.exists(), f"{SWAPFILE_PATH} still exists after disable.")
    verify_baseline_swaps_preserved(ctx.baseline_swaps)
    ui.pass_msg("Swapfile deactivated/unlinked and baseline swaps preserved")

    # 2. Mounted /swap subvolume preservation
    if ctx.swap_is_mountpoint:
        expect(SWAP_SUBVOL.exists(), "/swap mountpoint directory disappeared!")
        expect(is_mountpoint(SWAP_SUBVOL), "/swap is no longer mounted!")
        ui.pass_msg("Mounted /swap subvolume preserved intact")
    else:
        ui.pass_msg("Unmounted /swap subvolume handled cleanly")

    # 3. /etc/fstab cleaned & non-swapfile lines preserved
    verify_preserved_fstab(ctx.baseline_preserved_fstab)
    fstab_text = FSTAB_PATH.read_text(encoding="utf-8")
    for line in fstab_text.splitlines():
        stripped = line.strip()
        expect(
            stripped != FSTAB_COMMENT,
            f"Stale hibernation comment remains in /etc/fstab: '{line}'",
        )
        if stripped and not stripped.startswith("#"):
            fields = stripped.split()
            expect(
                not (fields and os.path.normpath(fields[0]) == swap_key),
                f"Stale swapfile entry remains in /etc/fstab: '{line}'",
            )
    ui.pass_msg("/etc/fstab cleaned of hibernation entries; unrelated lines intact")

    # 4. mkinitcpio drop-ins removed
    for dropin in (MKINITCPIO_HIBERNATION_CONF, MKINITCPIO_OMARCHY_CONF):
        expect(not dropin.exists(), f"Initramfs drop-in still exists: {dropin}")
    ui.pass_msg("Initramfs drop-ins removed")

    # 5. Bootloader params cleaned (and non-Linux entries untouched)
    for entry in systemd_boot_entries():
        lines = entry.read_text(encoding="utf-8").splitlines()
        if not is_linux_boot_entry(lines):
            continue
        tokens = extract_entry_option_tokens(lines)
        leftovers = [t for t in tokens if t.startswith(HIBERNATION_TOKEN_PREFIXES)]
        expect(
            not leftovers,
            f"Stale hibernation kernel params remain in {entry}: {leftovers}",
        )
    if ctx.synthetic_nonlinux_entry and ctx.synthetic_nonlinux_entry.exists():
        expect(
            ctx.synthetic_nonlinux_entry.read_text(encoding="utf-8")
            == SYNTHETIC_NONLINUX_CONTENT,
            "Non-Linux systemd-boot entry was altered during disable!",
        )
    for dropin in (LIMINE_RESUME_CONF, LIMINE_RTC_CONF):
        expect(not dropin.exists(), f"Limine drop-in still exists: {dropin}")
    ui.pass_msg("Bootloader resume parameters cleaned")

    # 6. Current & legacy sleep hooks removed
    for hook in (
        SLEEP_HOOK_KBD,
        SLEEP_HOOK_FPRINTD,
        LEGACY_SLEEP_HOOK_KBD,
        LEGACY_SLEEP_HOOK_FPRINTD,
    ):
        expect(not hook.exists(), f"Sleep hook still exists: {hook}")
    ui.pass_msg("Current and legacy sleep hooks removed")

    # 7. Rebuild markers removed
    for marker in (DUSKY_REBUILD_MARKER, OMARCHY_REBUILD_MARKER):
        expect(not marker.exists(), f"Rebuild marker still exists: {marker}")
    ui.pass_msg("Pending rebuild markers cleaned")


def cleanup_synthetic_boot_entries(ctx: TestContext) -> None:
    """Remove temporary synthetic systemd-boot entries if created."""
    for attr in ("synthetic_nonlinux_entry", "synthetic_multiline_entry"):
        path: Path | None = getattr(ctx, attr)
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            setattr(ctx, attr, None)


def cleanup_seeded_artifacts(ctx: TestContext) -> None:
    """Remove any transiently seeded legacy files and empty directories."""
    for path in reversed(ctx.seeded_files):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    ctx.seeded_files.clear()

    for directory in reversed(ctx.seeded_empty_dirs):
        try:
            directory.rmdir()
        except OSError:
            pass
    ctx.seeded_empty_dirs.clear()


# ---------------------------------------------------------------------------
# 7 Verification Phases
# ---------------------------------------------------------------------------


def phase_1_invariance(ctx: TestContext) -> None:
    """Phase 1: Read-Only / Dry-Run Invariance & Invalid Input Rejection."""
    before = capture_snapshot()

    for flag_set in (
        ["--check"],
        ["--status"],
        ["--enable", "--dry-run", "--no-rebuild", "--size", "1G"],
        ["--enable", "-n", "--size", "1G"],
        ["--disable", "--dry-run", "--no-rebuild"],
    ):
        proc = run_target(ctx.script_path, flag_set, verbose=ctx.verbose)
        expect(
            proc.returncode == 0,
            f"Command {' '.join(flag_set)} failed with exit code {proc.returncode}.",
        )
        after = capture_snapshot()
        diffs = diff_snapshots(before, after)
        expect(
            not diffs,
            f"State mutated during read-only/dry-run {' '.join(flag_set)}: {'; '.join(diffs)}",
        )
        ui.pass_msg(f"Zero mutations verified for: {' '.join(flag_set)}")

    for bad_size in ("not-a-size", "128M"):
        flag_set = ["--enable", "--dry-run", "--size", bad_size]
        proc = run_target(
            ctx.script_path,
            flag_set,
            verbose=ctx.verbose,
            expect_error=True,
        )
        expect(
            proc.returncode != 0,
            f"Invalid --size '{bad_size}' unexpectedly succeeded (exit 0).",
        )
        expect(
            "Traceback" not in proc.stderr,
            f"Unhandled traceback for invalid --size '{bad_size}':\n{proc.stderr}",
        )
        after = capture_snapshot()
        diffs = diff_snapshots(before, after)
        expect(
            not diffs,
            f"State mutated on invalid --size '{bad_size}': {'; '.join(diffs)}",
        )
        ui.pass_msg(f"Invalid --size '{bad_size}' cleanly rejected with zero mutations")


def phase_2_first_enable(ctx: TestContext) -> None:
    """Phase 2: First-Time Enable & Provisioning (--enable --no-rebuild --size 1G)."""
    # Normalize to clean state if VM already had pre-existing hibernation artifacts
    if any(
        p.exists()
        for p in (
            SWAPFILE_PATH,
            MKINITCPIO_HIBERNATION_CONF,
            SLEEP_HOOK_KBD,
            LEGACY_SLEEP_HOOK_KBD,
            LIMINE_RESUME_CONF,
        )
    ):
        ui.warn("Pre-existing hibernation artifacts detected; normalizing via --disable --no-rebuild first.")
        pre_clean = run_target(ctx.script_path, ["--disable", "--no-rebuild"], verbose=ctx.verbose)
        expect(pre_clean.returncode == 0, "Pre-test normalization (--disable) failed.")
        ctx.baseline_preserved_fstab = extract_preserved_fstab_lines(
            FSTAB_PATH.read_text(encoding="utf-8") if FSTAB_PATH.exists() else ""
        )

    # Create temporary synthetic non-Linux and multi-line systemd-boot entries when present
    entry_dirs = discover_systemd_boot_entry_dirs()
    if entry_dirs:
        target_dir = entry_dirs[0]
        nonlinux = target_dir / SYNTHETIC_NONLINUX_NAME
        multiline = target_dir / SYNTHETIC_MULTILINE_NAME
        nonlinux.write_text(SYNTHETIC_NONLINUX_CONTENT, encoding="utf-8")
        multiline.write_text(SYNTHETIC_MULTILINE_CONTENT, encoding="utf-8")
        ctx.synthetic_nonlinux_entry = nonlinux
        ctx.synthetic_multiline_entry = multiline
        ui.info(f"Created synthetic systemd-boot test entries in {target_dir}")

    ctx.mutated_state = True
    proc = run_target(
        ctx.script_path,
        ["--enable", "--no-rebuild", "--size", "1G"],
        verbose=ctx.verbose,
    )
    expect(proc.returncode == 0, f"--enable --no-rebuild --size 1G exited {proc.returncode}.")

    uuid, offset = verify_enabled_state(
        ctx,
        expected_size_bytes=1 * GIB,
        expect_pending_marker=ctx.needs_mkinitcpio_dropin,
    )
    ctx.phase2_uuid = uuid
    ctx.phase2_offset = offset

    # Verify --check accuracy in enabled state
    chk = run_target(ctx.script_path, ["--check"], verbose=ctx.verbose)
    expect(chk.returncode == 0, f"--check exited {chk.returncode} in enabled state.")
    expect(
        "Active swapfile priority verified: pri=0" in chk.stdout
        and f"resume=UUID={uuid} resume_offset={offset}" in chk.stdout,
        f"--check output did not confirm enabled swapfile and coordinates:\n{chk.stdout}",
    )
    ui.pass_msg("--check accurately reported enabled hibernation state")


def phase_3_idempotency(ctx: TestContext) -> None:
    """Phase 3: Idempotency Under Duplication (second --enable --no-rebuild --size 1G)."""
    before_fstab = FSTAB_PATH.read_text(encoding="utf-8")
    before_mk = (
        MKINITCPIO_HIBERNATION_CONF.read_text(encoding="utf-8")
        if MKINITCPIO_HIBERNATION_CONF.exists()
        else None
    )
    before_ino = SWAPFILE_PATH.stat().st_ino
    before_boot = {
        str(entry): sha256_file(entry) for entry in systemd_boot_entries()
    }

    proc = run_target(
        ctx.script_path,
        ["--enable", "--no-rebuild", "--size", "1G"],
        verbose=ctx.verbose,
    )
    expect(proc.returncode == 0, f"Second --enable exited {proc.returncode}.")

    uuid, offset = verify_enabled_state(
        ctx,
        expected_size_bytes=1 * GIB,
        expect_pending_marker=ctx.needs_mkinitcpio_dropin,
    )
    expect(
        FSTAB_PATH.read_text(encoding="utf-8") == before_fstab,
        "/etc/fstab changed on idempotent re-run.",
    )
    after_mk = (
        MKINITCPIO_HIBERNATION_CONF.read_text(encoding="utf-8")
        if MKINITCPIO_HIBERNATION_CONF.exists()
        else None
    )
    expect(after_mk == before_mk, "mkinitcpio drop-in state changed on idempotent re-run.")
    expect(
        SWAPFILE_PATH.stat().st_ino == before_ino,
        "Swapfile was unnecessarily recreated (inode changed) on identical size re-run.",
    )
    after_boot = {
        str(entry): sha256_file(entry) for entry in systemd_boot_entries()
    }
    expect(after_boot == before_boot, "systemd-boot entries changed on idempotent re-run.")
    expect(
        uuid == ctx.phase2_uuid and offset == ctx.phase2_offset,
        "UUID/offset drifted on idempotent re-run.",
    )
    ui.pass_msg("Idempotency verified: zero duplicate lines, swapfile preserved in-place")


def phase_4_dynamic_resize(ctx: TestContext) -> None:
    """Phase 4: Dynamic Resizing (--enable --no-rebuild --size 2G)."""
    prev_ino = SWAPFILE_PATH.stat().st_ino
    prev_size = SWAPFILE_PATH.stat().st_size

    proc = run_target(
        ctx.script_path,
        ["--enable", "--no-rebuild", "--size", "2G"],
        verbose=ctx.verbose,
    )
    expect(proc.returncode == 0, f"Resize to 2G exited {proc.returncode}.")

    new_uuid, new_offset = verify_enabled_state(
        ctx,
        expected_size_bytes=2 * GIB,
        expect_pending_marker=ctx.needs_mkinitcpio_dropin,
    )
    new_size = SWAPFILE_PATH.stat().st_size
    expect(
        new_size > prev_size + (512 * 1024**2),
        f"Swapfile did not grow as expected: {prev_size} -> {new_size}.",
    )
    ui.info(
        f"Resize transition: inode {prev_ino} -> {SWAPFILE_PATH.stat().st_ino}, "
        f"offset {ctx.phase2_offset} -> {new_offset}, UUID={new_uuid}"
    )
    ui.pass_msg("Dynamic resize to 2 GiB and bootloader offset refresh verified")


def phase_5_disable_teardown(ctx: TestContext) -> None:
    """Phase 5: Disable & Teardown (--disable --no-rebuild) with legacy artifact cleanup."""
    # Seed transient legacy omarchy artifacts and legacy /usr/lib sleep hooks
    for target_file, payload, mode in (
        (OMARCHY_REBUILD_MARKER, "pending=1\n", 0o644),
        (MKINITCPIO_OMARCHY_CONF, "HOOKS+=(resume)\n", 0o644),
        (LEGACY_SLEEP_HOOK_KBD, "#!/usr/bin/env bash\nexit 0\n", 0o755),
        (LEGACY_SLEEP_HOOK_FPRINTD, "#!/usr/bin/env bash\nexit 0\n", 0o755),
    ):
        if not target_file.parent.exists():
            target_file.parent.mkdir(parents=True, exist_ok=True)
            ctx.seeded_empty_dirs.append(target_file.parent)
        target_file.write_text(payload, encoding="utf-8")
        os.chmod(target_file, mode)
        ctx.seeded_files.append(target_file)

    try:
        proc = run_target(ctx.script_path, ["--disable", "--no-rebuild"], verbose=ctx.verbose)
        expect(proc.returncode == 0, f"--disable --no-rebuild exited {proc.returncode}.")
        verify_disabled_state(ctx)
        ctx.mutated_state = False
    finally:
        cleanup_seeded_artifacts(ctx)
        cleanup_synthetic_boot_entries(ctx)

    # Verify --check accuracy in disabled state
    chk = run_target(ctx.script_path, ["--check"], verbose=ctx.verbose)
    expect(chk.returncode == 0, f"--check exited {chk.returncode} in disabled state.")
    expect(
        "Swapfile is not active" in chk.stdout and "configuration gap" in chk.stdout,
        f"--check output did not report disabled state accurately:\n{chk.stdout}",
    )
    ui.pass_msg("--check accurately reported disabled hibernation state")


def phase_6_teardown_idempotency(ctx: TestContext) -> None:
    """Phase 6: Teardown Idempotency (second --disable --no-rebuild on clean system)."""
    before = capture_snapshot()
    proc = run_target(ctx.script_path, ["--disable", "--no-rebuild"], verbose=ctx.verbose)
    expect(proc.returncode == 0, f"Second --disable exited {proc.returncode}.")
    expect("Traceback" not in proc.stderr, f"Unhandled traceback in stderr:\n{proc.stderr}")

    verify_disabled_state(ctx)
    after = capture_snapshot()
    diffs = diff_snapshots(before, after)
    expect(
        not diffs,
        f"Clean system mutated on idempotent --disable: {'; '.join(diffs)}",
    )
    ui.pass_msg("Teardown idempotency verified: exit 0, zero errors, zero mutations")


def phase_7_rebuild_simulation(ctx: TestContext) -> None:
    """
    Phase 7: Standalone Rebuild Simulation (Shimmed PATH).
    Validates deferred-rebuild flag aliases and live rebuild invocation order
    across both systemd-hook and udev-hook initramfs modes without ever
    touching real /boot initramfs images.
    """
    # 7a. Dry-run CLI flag parity across --no-rebuild aliases vs default mode
    proc_default_dry = run_target(
        ctx.script_path, ["--enable", "--dry-run", "--size", "1G"], verbose=ctx.verbose
    )
    expect(proc_default_dry.returncode == 0, "Dry-run default rebuild failed.")
    if ctx.needs_mkinitcpio_dropin:
        expect(
            (
                "mkinitcpio" in proc_default_dry.stdout
                or "limine-mkinitcpio" in proc_default_dry.stdout
            )
            and "--no-rebuild" not in proc_default_dry.stdout,
            f"Default dry-run did not plan initramfs rebuild:\n{proc_default_dry.stdout}",
        )
        ui.pass_msg("Dry-run default mode correctly plans initramfs rebuild (udev mode)")
    elif ctx.limine_managed:
        expect(
            "limine-update" in proc_default_dry.stdout
            or "limine-mkinitcpio" in proc_default_dry.stdout,
            f"Default dry-run did not plan Limine refresh:\n{proc_default_dry.stdout}",
        )
        ui.pass_msg("Dry-run default mode correctly plans Limine refresh (systemd mode)")
    else:
        expect(
            "no rebuild required" in proc_default_dry.stdout,
            f"Default dry-run unexpectedly planned rebuild on native systemd hook:\n"
            f"{proc_default_dry.stdout}",
        )
        ui.pass_msg("Dry-run default mode skips redundant initramfs rebuild (systemd mode)")

    for alias in ("--no-rebuild", "--no-initramfs", "--no-init-gen"):
        proc_alias = run_target(
            ctx.script_path,
            ["--enable", "--dry-run", alias, "--size", "1G"],
            verbose=ctx.verbose,
        )
        expect(proc_alias.returncode == 0, f"Dry-run with {alias} failed.")
        expect(
            "Skipped initramfs rebuild" in proc_alias.stdout,
            f"Dry-run with {alias} did not skip rebuild:\n{proc_alias.stdout}",
        )
        if ctx.needs_mkinitcpio_dropin:
            expect(
                str(DUSKY_REBUILD_MARKER) in proc_alias.stdout,
                f"Dry-run with {alias} did not plan pending marker:\n{proc_alias.stdout}",
            )
        else:
            expect(
                "no rebuild marker is required" in proc_alias.stdout,
                f"Dry-run with {alias} unexpectedly planned marker on {ctx.base_hook_mode} mode:\n"
                f"{proc_alias.stdout}",
            )
        ui.pass_msg(f"Alias {alias} verified for {ctx.base_hook_mode} mode")

    # 7b. Live execution with temporary PATH shims for initramfs/Limine tools
    has_limine_mk = shutil.which("limine-mkinitcpio") is not None
    has_mkinitcpio = shutil.which("mkinitcpio") is not None
    has_limine_upd = shutil.which("limine-update") is not None
    expect(
        has_limine_mk or has_mkinitcpio,
        "Host has neither mkinitcpio nor limine-mkinitcpio installed.",
    )

    expected_initramfs_cmd = (
        "limine-mkinitcpio"
        if (ctx.limine_managed and has_limine_mk)
        else ("mkinitcpio -P" if has_mkinitcpio else "limine-mkinitcpio")
    )

    with tempfile.TemporaryDirectory(prefix="dusky-hiber-shim-") as tmp_dir:
        shim_dir = Path(tmp_dir)
        log_file = shim_dir / "invocations.log"
        log_file.write_text("", encoding="utf-8")

        def create_shim(tool_name: str) -> None:
            shim_path = shim_dir / tool_name
            shim_path.write_text(
                f"#!/usr/bin/env bash\n"
                f'echo "{tool_name} $*" >> "{log_file}"\n'
                f"exit 0\n",
                encoding="utf-8",
            )
            os.chmod(shim_path, 0o755)

        if has_limine_mk:
            create_shim("limine-mkinitcpio")
        if has_mkinitcpio:
            create_shim("mkinitcpio")
        if has_limine_upd:
            create_shim("limine-update")

        shimmed_env = {"PATH": f"{shim_dir}:{os.environ.get('PATH', '')}"}

        def read_invocations() -> list[str]:
            return [
                ln.strip()
                for ln in log_file.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]

        ctx.mutated_state = True
        try:
            # Step 1: Deferred enable (--no-initramfs) -> 0 shim calls
            proc_no_reb = run_target(
                ctx.script_path,
                ["--enable", "--no-initramfs", "--size", "1G"],
                env=shimmed_env,
                verbose=ctx.verbose,
            )
            expect(proc_no_reb.returncode == 0, "Shimmed --enable --no-initramfs failed.")
            expect(
                not read_invocations(),
                f"Rebuild tool unexpectedly invoked under --no-initramfs: {read_invocations()}",
            )

            if ctx.needs_mkinitcpio_dropin:
                expect(
                    DUSKY_REBUILD_MARKER.exists(),
                    "Pending marker not created under --no-initramfs (udev mode).",
                )
                ui.pass_msg("Deferred enable: 0 rebuild calls, pending marker created")

                # Step 2: Standalone enable -> shimmed rebuild called, marker cleared
                proc_reb = run_target(
                    ctx.script_path,
                    ["--enable", "--size", "1G"],
                    env=shimmed_env,
                    verbose=ctx.verbose,
                )
                expect(proc_reb.returncode == 0, "Shimmed standalone --enable failed.")
                invocations = read_invocations()
                expect(
                    any(expected_initramfs_cmd in line for line in invocations),
                    f"Expected '{expected_initramfs_cmd}' on standalone enable, got: {invocations}",
                )
                expect(
                    not DUSKY_REBUILD_MARKER.exists(),
                    "Pending rebuild marker was not cleared after standalone rebuild.",
                )
                ui.pass_msg(
                    f"Standalone enable triggered '{invocations[0]}' and cleared pending marker"
                )

                # Step 3: Idempotent standalone enable -> 0 shim calls
                log_file.write_text("", encoding="utf-8")
                proc_idem = run_target(
                    ctx.script_path,
                    ["--enable", "--size", "1G"],
                    env=shimmed_env,
                    verbose=ctx.verbose,
                )
                expect(proc_idem.returncode == 0, "Shimmed idempotent --enable failed.")
                expect(
                    not read_invocations(),
                    f"Idempotent standalone --enable triggered redundant rebuild: "
                    f"{read_invocations()}",
                )
                ui.pass_msg("Idempotent standalone enable skipped redundant rebuild (0 calls)")

                # Step 4: Standalone disable -> shimmed rebuild called, system cleaned
                log_file.write_text("", encoding="utf-8")
                proc_dis = run_target(
                    ctx.script_path,
                    ["--disable"],
                    env=shimmed_env,
                    verbose=ctx.verbose,
                )
                expect(proc_dis.returncode == 0, "Shimmed standalone --disable failed.")
                dis_invocations = read_invocations()
                expect(
                    any(expected_initramfs_cmd in line for line in dis_invocations),
                    f"Expected '{expected_initramfs_cmd}' on standalone disable, "
                    f"got: {dis_invocations}",
                )
                verify_disabled_state(ctx)
                ctx.mutated_state = False
                ui.pass_msg(
                    f"Standalone disable triggered '{dis_invocations[0]}' and left system clean"
                )
            else:
                expect(
                    not DUSKY_REBUILD_MARKER.exists(),
                    "Pending marker unexpectedly created when no mkinitcpio drop-in changed.",
                )
                ui.pass_msg(
                    f"Deferred enable ({ctx.base_hook_mode}): 0 rebuild calls, no unnecessary marker"
                )

                # Step 2: Standalone enable on already-configured native systemd system -> 0 calls
                proc_noop = run_target(
                    ctx.script_path,
                    ["--enable", "--size", "1G"],
                    env=shimmed_env,
                    verbose=ctx.verbose,
                )
                expect(proc_noop.returncode == 0, "Shimmed standalone --enable failed.")
                expect(
                    not read_invocations(),
                    f"Native {ctx.base_hook_mode} standalone enable unexpectedly ran rebuild: "
                    f"{read_invocations()}",
                )
                ui.pass_msg(
                    f"Standalone enable ({ctx.base_hook_mode}) skipped redundant initramfs rebuild"
                )

                # Step 3: Seed stale drop-in + pending marker -> verify recovery triggers shim
                MKINITCPIO_DROPIN_DIR.mkdir(parents=True, exist_ok=True)
                MKINITCPIO_HIBERNATION_CONF.write_text("HOOKS+=(resume)\n", encoding="utf-8")
                DUSKY_REBUILD_MARKER.parent.mkdir(parents=True, exist_ok=True)
                DUSKY_REBUILD_MARKER.write_text("pending=1\n", encoding="utf-8")

                proc_recover = run_target(
                    ctx.script_path,
                    ["--enable", "--size", "1G"],
                    env=shimmed_env,
                    verbose=ctx.verbose,
                )
                expect(proc_recover.returncode == 0, "Shimmed stale-dropin recovery failed.")
                rec_invocations = read_invocations()
                expect(
                    any(expected_initramfs_cmd in line for line in rec_invocations),
                    f"Expected '{expected_initramfs_cmd}' on stale drop-in cleanup, "
                    f"got: {rec_invocations}",
                )
                expect(
                    not MKINITCPIO_HIBERNATION_CONF.exists(),
                    "Stale busybox resume drop-in was not removed during recovery.",
                )
                expect(
                    not DUSKY_REBUILD_MARKER.exists(),
                    "Seeded pending marker was not cleared during recovery.",
                )
                ui.pass_msg(
                    f"Stale drop-in recovery triggered '{rec_invocations[0]}' and cleaned artifacts"
                )

                # Step 4: Standalone disable -> Limine refresh only if Limine managed, else 0 calls
                log_file.write_text("", encoding="utf-8")
                proc_dis = run_target(
                    ctx.script_path,
                    ["--disable"],
                    env=shimmed_env,
                    verbose=ctx.verbose,
                )
                expect(proc_dis.returncode == 0, "Shimmed standalone --disable failed.")
                dis_invocations = read_invocations()
                if ctx.limine_managed and (has_limine_upd or has_limine_mk):
                    expected_limine = "limine-update" if has_limine_upd else "limine-mkinitcpio"
                    expect(
                        any(expected_limine in line for line in dis_invocations),
                        f"Expected '{expected_limine}' on Limine disable, got: {dis_invocations}",
                    )
                    ui.pass_msg(
                        f"Standalone disable refreshed Limine via '{dis_invocations[0]}'"
                    )
                else:
                    expect(
                        not dis_invocations,
                        f"Native {ctx.base_hook_mode} disable unexpectedly rebuilt initramfs: "
                        f"{dis_invocations}",
                    )
                    ui.pass_msg(
                        f"Standalone disable ({ctx.base_hook_mode}) left system clean (0 rebuilds)"
                    )
                verify_disabled_state(ctx)
                ctx.mutated_state = False
        finally:
            if (
                SWAPFILE_PATH.exists()
                or MKINITCPIO_HIBERNATION_CONF.exists()
                or DUSKY_REBUILD_MARKER.exists()
            ):
                run_target(ctx.script_path, ["--disable", "--no-rebuild"], verbose=False)
                ctx.mutated_state = False


# ---------------------------------------------------------------------------
# Suite Orchestration & Reporting
# ---------------------------------------------------------------------------


@dataclass
class PhaseRecord:
    number: int
    name: str
    passed: bool
    duration_s: float
    error: str = ""


def resolve_target_script(explicit_path: Path | None) -> Path:
    """Resolve 218_hibernation_setup.py honoring explicit --script without silent fallback."""
    if explicit_path is not None:
        resolved = explicit_path.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Explicit target script not found: {resolved}")
        return resolved

    for candidate in DEFAULT_SCRIPT_CANDIDATES:
        if candidate.is_file():
            return candidate.resolve()

    tried = ", ".join(str(p) for p in DEFAULT_SCRIPT_CANDIDATES)
    raise FileNotFoundError(f"Could not locate {SCRIPT_FILENAME} (tried: {tried})")


def print_vm_diagnostics(script_path: Path) -> TestContext:
    ui.banner("VM Environment Preflight Diagnostics")
    ui.info(f"Target script : {script_path}")
    ui.info(f"Python        : {sys.version.split()[0]}")
    ui.info(f"Kernel        : {os.uname().release}")

    power_state = (
        SYS_POWER_STATE.read_text(encoding="utf-8").strip()
        if SYS_POWER_STATE.exists()
        else "N/A"
    )
    lockdown = (
        SYS_KERNEL_LOCKDOWN.read_text(encoding="utf-8").strip()
        if SYS_KERNEL_LOCKDOWN.exists()
        else "none"
    )
    swap_mounted = is_mountpoint(SWAP_SUBVOL)
    baseline_swaps = capture_non_swapfile_swaps()
    baseline_preserved_fstab = extract_preserved_fstab_lines(
        FSTAB_PATH.read_text(encoding="utf-8") if FSTAB_PATH.exists() else ""
    )
    base_hook_mode, base_hooks = detect_mkinitcpio_hooks(exclude_managed=True)
    needs_dropin = needs_managed_mkinitcpio_dropin(base_hook_mode, base_hooks)
    limine_managed = limine_entry_tool_detected()
    entry_dirs = discover_systemd_boot_entry_dirs()

    swap_summary = (
        ", ".join(f"{dev}(pri={cfg[2]})" for dev, cfg in baseline_swaps.items())
        if baseline_swaps
        else "none"
    )

    ui.info(f"/sys/power/state   : {power_state}")
    ui.info(f"Kernel lockdown    : {lockdown}")
    ui.info(f"Modern standby     : {'s2idle active' if detect_s2idle_active() else 'inactive'}")
    ui.info(f"/swap mountpoint   : {'yes (mounted subvolume)' if swap_mounted else 'no'}")
    ui.info(f"Baseline swaps     : {swap_summary}")
    ui.info(
        f"mkinitcpio mode    : {base_hook_mode} "
        f"(managed drop-in={'yes' if needs_dropin else 'no'})"
    )
    ui.info(
        f"systemd-boot dirs  : {', '.join(str(d) for d in entry_dirs) if entry_dirs else 'none'} "
        f"({len(systemd_boot_entries())} entries)"
    )
    ui.info(f"limine-entry-tool  : {'yes' if limine_managed else 'no'}")

    return TestContext(
        script_path=script_path,
        verbose=False,
        swap_is_mountpoint=swap_mounted,
        baseline_swaps=baseline_swaps,
        baseline_preserved_fstab=baseline_preserved_fstab,
        base_hook_mode=base_hook_mode,
        base_hooks=base_hooks,
        needs_mkinitcpio_dropin=needs_dropin,
        limine_managed=limine_managed,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="test_218_hibernation.py",
        description="Stress-test & verification suite for 218_hibernation_setup.py.",
    )
    parser.add_argument(
        "--script",
        type=Path,
        default=None,
        help=(
            "Explicit path to 218_hibernation_setup.py "
            f"(default: auto-discover ../scripts/{SCRIPT_FILENAME})."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Stream full stdout/stderr from 218_hibernation_setup.py on every invocation.",
    )
    parser.add_argument(
        "--keep-backups",
        action="store_true",
        help="Retain /etc/fstab.bak.* files created during the test run.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if os.geteuid() != 0:
        ui.fail(
            "This test suite must be executed with root privileges: "
            "sudo python3 test_218_hibernation.py"
        )
        return 1

    try:
        script_path = resolve_target_script(args.script)
    except FileNotFoundError as exc:
        ui.fail(str(exc))
        return 1

    initial_backups = set(list_fstab_backups())
    ctx = print_vm_diagnostics(script_path)
    ctx.verbose = args.verbose

    phases: list[tuple[int, str, Callable[[TestContext], None]]] = [
        (1, "Read-Only / Dry-Run Invariance & Validation", phase_1_invariance),
        (2, "First-Time Enable & Provisioning (1G)", phase_2_first_enable),
        (3, "Idempotency Under Duplication (1G)", phase_3_idempotency),
        (4, "Dynamic Resizing (1G -> 2G)", phase_4_dynamic_resize),
        (5, "Disable & Teardown", phase_5_disable_teardown),
        (6, "Teardown Idempotency", phase_6_teardown_idempotency),
        (7, "Standalone Rebuild Simulation", phase_7_rebuild_simulation),
    ]

    records: list[PhaseRecord] = []
    suite_start = time.monotonic()

    try:
        for num, name, fn in phases:
            ui.phase(num, name)
            t0 = time.monotonic()
            try:
                fn(ctx)
                records.append(PhaseRecord(num, name, True, time.monotonic() - t0))
            except Exception as exc:
                elapsed = time.monotonic() - t0
                ui.fail(f"Phase {num} failed: {exc}")
                records.append(PhaseRecord(num, name, False, elapsed, str(exc)))
                if num == 2:
                    ui.warn(
                        "Aborting dependent phases 3-5 because Phase 2 (initial enable) failed."
                    )
                    break
    finally:
        cleanup_seeded_artifacts(ctx)
        cleanup_synthetic_boot_entries(ctx)

        if ctx.mutated_state:
            ui.warn("Cleaning up residual test hibernation state after abnormal suite exit...")
            run_target(ctx.script_path, ["--disable", "--no-rebuild"], verbose=False)
            ctx.mutated_state = False

        if not args.keep_backups:
            created_backups = set(list_fstab_backups()) - initial_backups
            for bak_name in sorted(created_backups):
                bak_path = Path("/etc") / bak_name
                try:
                    bak_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if created_backups:
                ui.info(
                    f"Cleaned up {len(created_backups)} test-generated /etc/fstab.bak.* file(s)."
                )

    total_time = time.monotonic() - suite_start
    passed_count = sum(1 for r in records if r.passed)
    failed_count = len(records) - passed_count

    ui.banner("Test Suite Summary")
    for rec in records:
        status = f"{ui.green}PASS{ui.reset}" if rec.passed else f"{ui.red}FAIL{ui.reset}"
        print(f"  Phase {rec.number}: [{status}] {rec.name:<46} ({rec.duration_s:.2f}s)")
        if rec.error:
            print(f"           {ui.red}-> {rec.error}{ui.reset}")

    print(
        f"\n  Total: {passed_count}/{len(records)} passed, "
        f"{failed_count} failed in {total_time:.2f}s."
    )
    return 0 if failed_count == 0 and len(records) == len(phases) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nTest suite interrupted by user.", file=sys.stderr)
        raise SystemExit(130)
