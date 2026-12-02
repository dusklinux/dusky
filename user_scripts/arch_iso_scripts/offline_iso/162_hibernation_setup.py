#!/usr/bin/env python3
"""Dusky Universal Hibernation Setup & Validator (Btrfs-Dedicated).

Strictly targets Btrfs topologies as engineered by Dusky and Omarchy.
Supports:
  1. Live ISO installer environment (targeting /mnt outside chroot)
  2. Installation chroot environment (Phase 2)
  3. Live user space environment (running installed system)
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console(highlight=False)

# Standard Btrfs and system paths (relative to target root)
SWAP_SUBVOLUME_REL = "swap"
SWAP_FILE_REL = "swap/swapfile"
MKINITCPIO_DROPIN_REL = "etc/mkinitcpio.conf.d/15-hibernation.conf"
OMARCHY_MKINITCPIO_DROPIN_REL = "etc/mkinitcpio.conf.d/omarchy_resume.conf"
REBUILD_MARKER_REL = "var/lib/dusky/hibernation-resume-rebuild"
KBD_BACKLIGHT_HOOK_REL = "usr/lib/systemd/system-sleep/keyboard-backlight"
FPRINTD_RESUME_HOOK_REL = "usr/lib/systemd/system-sleep/fprintd-resume"
LIMINE_DROPIN_DIR_REL = "etc/limine-entry-tool.d"

# Require headroom above the swapfile so Btrfs metadata/DUP reserves and
# subsequent initramfs generation do not hit ENOSPC on compact partitions or VMs.
DISK_HEADROOM_BYTES = 2 * 1024**3
MIN_SWAP_KB = 64
BTRFS_SUBVOLUME_INODE = 256


def run_cmd(
    *cmd: str | Path,
    check: bool = True,
    capture: bool = True,
    timeout: float = 300,
    text: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a command safely with LC_ALL=C."""
    argv = [os.fspath(c) for c in cmd]
    try:
        return subprocess.run(
            argv,
            check=check,
            capture_output=capture,
            timeout=timeout,
            text=text,
            env=os.environ | {"LC_ALL": "C"},
        )
    except subprocess.CalledProcessError as e:
        if check:
            console.print(f"[bold red]Command failed:[/bold red] {' '.join(argv)}")
            detail = (e.stderr or e.stdout or "").strip()
            if detail:
                console.print(f"[dim red]{detail}[/dim red]")
        raise


def atomic_write(path: Path, content: str, mode: int = 0o644) -> bool:
    """Write a file atomically via a same-directory temp file.

    Returns True if content or permissions changed, False if already identical.
    """
    if path.is_file() and not path.is_symlink():
        try:
            existing_mode = path.stat().st_mode & 0o7777
            if path.read_text(encoding="utf-8") == content and existing_mode == mode:
                return False
        except OSError:
            pass

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path_str = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_path_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        tmp_path.chmod(mode)
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return True


def align_kb_to_page(kb: int) -> int:
    """Round a KiB size upward to a multiple of the host page size."""
    try:
        page_kb = max(4, os.sysconf("SC_PAGE_SIZE") // 1024)
    except (OSError, ValueError):
        page_kb = 4
    return ((kb + page_kb - 1) // page_kb) * page_kb


def get_mem_total_kb() -> int:
    """Return total system memory in page-aligned KiB from /proc/meminfo."""
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        for line in meminfo.splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                return align_kb_to_page(int(parts[1]))
    except Exception as e:
        console.print(f"[yellow]Warning: Could not read /proc/meminfo: {e}[/yellow]")
    return 16 * 1024 * 1024  # 16 GiB fallback in KiB


def format_bytes_human(num_bytes: int) -> str:
    """Format bytes into a human-readable GiB/MiB string."""
    gib = num_bytes / (1024**3)
    if gib >= 1.0:
        return f"{gib:.1f} GiB"
    mib = num_bytes / (1024**2)
    return f"{mib:.1f} MiB"


def parse_size_to_kb(size_str: str) -> int:
    """Parse a size string like '64G', '16384M', or '4096K' into page-aligned KiB."""
    normalized = size_str.strip().upper()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(|B|K|KB|KIB|M|MB|MIB|G|GB|GIB|T|TB|TIB)$", normalized)
    if not m:
        raise ValueError(f"Invalid size string: '{size_str}'")

    val = float(m.group(1))
    if val <= 0:
        raise ValueError(f"Swap size must be positive: '{size_str}'")

    unit = m.group(2)
    multipliers_to_kb: dict[str, float] = {
        "": 1 / 1024,
        "B": 1 / 1024,
        "K": 1,
        "KB": 1,
        "KIB": 1,
        "M": 1024,
        "MB": 1024,
        "MIB": 1024,
        "G": 1024**2,
        "GB": 1024**2,
        "GIB": 1024**2,
        "T": 1024**3,
        "TB": 1024**3,
        "TIB": 1024**3,
    }
    raw_kb = val * multipliers_to_kb[unit]
    kb = int(raw_kb)
    if raw_kb > kb:
        kb += 1

    if kb < MIN_SWAP_KB:
        raise ValueError(f"Swap size '{size_str}' is below the minimum supported size ({MIN_SWAP_KB} KiB).")

    return align_kb_to_page(kb)


def detect_environment(explicit_target: str | None = None) -> tuple[Path, str]:
    """Detect target root and execution mode: explicit, chroot, iso_target, or userspace."""
    if explicit_target:
        target = Path(explicit_target).resolve()
        if not target.is_dir():
            raise FileNotFoundError(f"Specified target '{explicit_target}' does not exist.")
        return target, "explicit"

    # Check chroot BEFORE live-ISO markers: arch-chroot bind-mounts /run, which
    # exposes /run/archiso inside Phase 2. Comparing / vs /proc/1/root via device
    # and inode identity is filesystem-agnostic (avoids ext4 inode-2 assumptions on Btrfs).
    try:
        if not os.path.samefile("/", "/proc/1/root"):
            return Path("/"), "chroot"
    except OSError:
        # Non-root invocations (e.g., --check) cannot stat /proc/1/root.
        try:
            r = run_cmd("systemd-detect-virt", "--chroot", check=False)
            if r.returncode == 0:
                return Path("/"), "chroot"
        except Exception:
            pass

    # Detect Live ISO environment targeting /mnt outside chroot
    mnt = Path("/mnt")
    is_live_iso = False
    try:
        root_fstype = run_cmd("findmnt", "-no", "FSTYPE", "/", check=False).stdout.strip()
        if root_fstype in ("overlay", "overlayfs", "squashfs", "iso9660") or Path("/run/archiso").exists():
            is_live_iso = True
    except Exception:
        pass

    if is_live_iso and mnt.is_mount():
        if (mnt / "etc").is_dir() or (mnt / "boot").is_dir():
            return mnt, "iso_target"

    return Path("/"), "userspace"


def verify_btrfs_filesystem(path: Path) -> None:
    """Enforce that the target filesystem is Btrfs."""
    r = run_cmd("findmnt", "-no", "FSTYPE", "-T", str(path), check=False)
    fstype = r.stdout.strip().lower()
    if fstype != "btrfs":
        raise RuntimeError(
            f"Hibernation swap must reside on a Btrfs filesystem, but {path} is '{fstype or 'unknown'}'."
        )


def is_btrfs_subvolume(path: Path) -> bool:
    """Return True if path is a Btrfs subvolume root (inode 256 on Btrfs)."""
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        if path.stat().st_ino != BTRFS_SUBVOLUME_INODE:
            return False
    except OSError:
        return False
    r = run_cmd("findmnt", "-no", "FSTYPE", "-T", str(path), check=False)
    return r.stdout.strip().lower() == "btrfs"


def find_systemd_boot_entries_dir(target_root: Path) -> Path | None:
    """Locate the systemd-boot loader entries directory under target_root."""
    for rel in (
        Path("boot/loader/entries"),
        Path("efi/loader/entries"),
        Path("boot/efi/loader/entries"),
    ):
        candidate = target_root / rel
        if candidate.is_dir():
            return candidate
    return None


def is_limine_installed(target_root: Path) -> bool:
    """Return True if Limine entry tooling is present inside target_root."""
    return (
        (target_root / LIMINE_DROPIN_DIR_REL).is_dir()
        or (target_root / "usr/bin/limine-entry-tool").is_file()
        or (target_root / "usr/bin/limine-update").is_file()
    )


def get_effective_mkinitcpio_hooks(
    target_root: Path,
    exclude_dropin: str | None = None,
) -> list[str]:
    """Evaluate target mkinitcpio.conf and drop-ins via bash to obtain effective HOOKS.

    Sourcing with bash mirrors mkinitcpio's own parser, handling multi-line arrays,
    legacy quoted HOOKS strings, comments, and drop-in overrides/appends accurately.
    """
    config_files: list[str] = []
    main_conf = target_root / "etc/mkinitcpio.conf"
    if main_conf.is_file():
        config_files.append(str(main_conf))

    dropin_dir = target_root / "etc/mkinitcpio.conf.d"
    if dropin_dir.is_dir():
        for dropin in sorted(dropin_dir.glob("*.conf")):
            if exclude_dropin and dropin.name == exclude_dropin:
                continue
            if dropin.is_file():
                config_files.append(str(dropin))

    if not config_files:
        return []

    script = (
        'HOOKS=()\n'
        'for f in "$@"; do\n'
        '  [[ -r "$f" ]] && source "$f" >/dev/null 2>&1 || true\n'
        'done\n'
        'printf "%s\\n" "${HOOKS[@]}"\n'
    )
    r = run_cmd("bash", "-c", script, "_", *config_files, check=False)
    if r.returncode != 0:
        return []
    return r.stdout.split()


def get_active_swap_entries() -> list[tuple[str, int]]:
    """Return active (filename, size_bytes) tuples parsed from /proc/swaps."""
    entries: list[tuple[str, int]] = []
    try:
        content = Path("/proc/swaps").read_text(encoding="utf-8")
        for line in content.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and parts[2].isdigit():
                entries.append((parts[0], int(parts[2]) * 1024))
    except OSError:
        pass
    return entries


def is_swapfile_active(swap_file: Path) -> bool:
    """Return True if swap_file is currently active in /proc/swaps."""
    candidates = {str(swap_file)}
    try:
        candidates.add(str(swap_file.resolve()))
    except OSError:
        pass
    return any(name in candidates for name, _ in get_active_swap_entries())


def has_fstab_swap_entry(target_root: Path, swap_fstab_path: str) -> bool:
    """Return True if target /etc/fstab has an active swap entry for swap_fstab_path."""
    fstab_path = target_root / "etc/fstab"
    if not fstab_path.is_file():
        return False
    try:
        content = fstab_path.read_text(encoding="utf-8")
    except OSError:
        return False
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split()
        if len(fields) >= 3 and fields[0] == swap_fstab_path and fields[2] == "swap":
            return True
    return False


def check_kernel_hibernation_support(target_root: Path, env_mode: str) -> tuple[bool, str]:
    """Inspect hardware platform, systemd sleep config, and kernel sysfs for S4 support."""
    # 1. Apple Silicon check (Asahi Linux does not support hibernation)
    try:
        arch = run_cmd("uname", "-m", check=False).stdout.strip()
        if arch == "aarch64":
            for dt_path in (
                Path("/proc/device-tree/compatible"),
                Path("/sys/firmware/devicetree/base/compatible"),
            ):
                if dt_path.is_file():
                    content = dt_path.read_text(encoding="utf-8", errors="ignore").lower()
                    if "apple" in content:
                        return False, "Hibernation is not supported on Apple Silicon (Asahi Linux)"
    except Exception:
        pass

    # 2. Evaluate systemd sleep.conf and drop-ins in systemd precedence order
    sleep_files: list[Path] = []
    main_sleep_conf = target_root / "etc/systemd/sleep.conf"
    if main_sleep_conf.is_file():
        sleep_files.append(main_sleep_conf)

    etc_sleep_dir = target_root / "etc/systemd/sleep.conf.d"
    if etc_sleep_dir.is_dir():
        sleep_files.extend(sorted(etc_sleep_dir.glob("*.conf")))

    if env_mode == "userspace":
        run_sleep_dir = Path("/run/systemd/sleep.conf.d")
        if run_sleep_dir.is_dir():
            sleep_files.extend(sorted(run_sleep_dir.glob("*.conf")))

    allow_hibernation: bool | None = None
    disabled_source = ""
    for scf in sleep_files:
        try:
            content = scf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        matched_directive = False
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            m = re.match(
                r"^AllowHibernation\s*=\s*(yes|true|1|no|false|0)\b",
                stripped,
                re.IGNORECASE,
            )
            if m:
                matched_directive = True
                val = m.group(1).lower()
                if val in ("no", "false", "0"):
                    allow_hibernation = False
                    disabled_source = str(scf)
                else:
                    allow_hibernation = True
                    disabled_source = ""

        # Respect Omarchy's sleep-disabled sentinel filenames unless overridden later
        if not matched_directive and (
            "omarchy-sleep-disabled" in scf.name or "sleep-disabled" in scf.name
        ):
            allow_hibernation = False
            disabled_source = scf.name

    if allow_hibernation is False:
        return False, f"Hibernation is disabled in {disabled_source}"

    # 3. Check /sys/power/state for exact 'disk' sleep state
    sys_power = Path("/sys/power")
    if not sys_power.is_dir():
        return False, "/sys/power sysfs directory does not exist"

    state_file = sys_power / "state"
    if not state_file.is_file():
        return False, "/sys/power/state not readable"

    try:
        states_raw = state_file.read_text(encoding="utf-8").strip()
        if "disk" not in states_raw.split():
            lockdown_file = Path("/sys/kernel/security/lockdown")
            if lockdown_file.is_file():
                lockdown = lockdown_file.read_text(encoding="utf-8").strip()
                if "confidentiality" in lockdown or "integrity" in lockdown:
                    return False, f"Kernel Lockdown is active ({lockdown}), which disallows hibernation"
            return False, f"Kernel does not offer 'disk' sleep state (available: {states_raw})"
    except Exception as e:
        return False, f"Failed to read /sys/power/state: {e}"

    # 4. Check /sys/power/image_size
    if not (sys_power / "image_size").is_file():
        return False, "/sys/power/image_size does not exist"

    return True, "Kernel hibernation supported"


def is_s2idle_system() -> bool:
    """Return True if s2idle (modern standby) is active in /sys/power/mem_sleep."""
    mem_sleep = Path("/sys/power/mem_sleep")
    if mem_sleep.is_file():
        try:
            return "[s2idle]" in mem_sleep.read_text(encoding="utf-8")
        except OSError:
            pass
    return False


def calculate_resume_device(swapfile_path: Path) -> str:
    """Calculate the kernel resume device identifier for swapfile_path.

    Uses filesystem UUID on raw block devices to avoid NVMe probe reordering,
    while preserving /dev/mapper/* names for dm-crypt encrypted volumes.
    """
    r_src = run_cmd("findmnt", "-no", "SOURCE", "-T", str(swapfile_path), check=True)
    source = r_src.stdout.strip().split("[", 1)[0].strip()

    if not source.startswith("/dev/mapper/"):
        r_uuid = run_cmd("findmnt", "-no", "UUID", "-T", str(swapfile_path), check=False)
        uuid = r_uuid.stdout.strip()
        if uuid:
            return f"UUID={uuid}"
    return source


def calculate_btrfs_resume_offset(swapfile_path: Path) -> str:
    """Calculate Btrfs physical page resume offset via btrfs inspect-internal map-swapfile -r."""
    r = run_cmd("btrfs", "inspect-internal", "map-swapfile", "-r", str(swapfile_path), check=True)
    offset = r.stdout.strip()
    if not offset.isdigit():
        raise RuntimeError(f"Invalid resume offset returned by btrfs map-swapfile: '{offset}'")
    return offset


def install_system_sleep_hooks(target_root: Path, dry_run: bool = False) -> None:
    """Install systemd system-sleep hooks for keyboard backlight and fingerprint hardware."""
    sleep_dir = target_root / "usr/lib/systemd/system-sleep"

    # Prevent ASUS/laptop keyboard controllers from blocking S4 power-off while LEDs are active.
    kbd_hook = target_root / KBD_BACKLIGHT_HOOK_REL
    kbd_content = """#!/bin/bash
# Turn off keyboard backlight before hibernate to prevent hang on power-off.
# The ASUS keyboard controller can block S4 shutdown if LEDs are active.

sleep_action=${SYSTEMD_SLEEP_ACTION:-$2}

if [[ $1 == "pre" && $sleep_action == "hibernate" ]]; then
  device=""
  for candidate in /sys/class/leds/*kbd_backlight*; do
    if [[ -e "$candidate" ]]; then
      device="$(basename "$candidate")"
      break
    fi
  done

  if [[ -n "$device" ]] && command -v brightnessctl >/dev/null 2>&1; then
    brightnessctl -d "$device" set 0 >/dev/null 2>&1
  fi
fi
"""

    # Prevent fprintd sensor claims from wedging across suspend/hibernate resume.
    fprintd_hook = target_root / FPRINTD_RESUME_HOOK_REL
    fprintd_content = """#!/bin/bash
# Suspend/hibernate can wedge fprintd's claim; restart it after resume to clear it.
# Upstream: https://gitlab.freedesktop.org/libfprint/fprintd/-/issues/173

if [[ $1 == "post" ]]; then
  # user.slice stays frozen until this hook returns; enqueue rather than wait.
  systemctl --no-block try-restart fprintd.service 2>/dev/null || true
fi
"""

    has_fprintd = (target_root / "usr/bin/fprintd-verify").is_file()

    if dry_run:
        console.print(f"[dim][Dry-run] Would ensure keyboard-backlight sleep hook at {kbd_hook}[/dim]")
        if has_fprintd:
            console.print(f"[dim][Dry-run] Would ensure fprintd-resume sleep hook at {fprintd_hook}[/dim]")
        return

    sleep_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(kbd_hook, kbd_content, mode=0o755)
    console.print(f"[green]✔ Installed keyboard-backlight sleep hook:[/green] {kbd_hook}")

    if has_fprintd:
        atomic_write(fprintd_hook, fprintd_content, mode=0o755)
        console.print(f"[green]✔ Installed fprintd-resume sleep hook:[/green] {fprintd_hook}")


def update_mkinitcpio_config(target_root: Path, dry_run: bool = False) -> bool:
    """Configure mkinitcpio resume support according to systemd vs udev initramfs hooks.

    Returns True if mkinitcpio drop-in state changed (meaning initramfs needs rebuilding).
    """
    dropin_file = target_root / MKINITCPIO_DROPIN_REL
    base_hooks = get_effective_mkinitcpio_hooks(target_root, exclude_dropin=dropin_file.name)

    # Modern Arch installs using the 'systemd' hook bundle systemd-hibernate-resume
    # natively; adding the busybox 'resume' hook is unnecessary and causes warnings.
    if "systemd" in base_hooks:
        if dropin_file.is_file():
            if dry_run:
                console.print(
                    f"[dim][Dry-run] Would remove redundant {dropin_file} "
                    f"(systemd initramfs hook already handles hibernation resume)[/dim]"
                )
            else:
                dropin_file.unlink(missing_ok=True)
                console.print(
                    f"[green]✔ Removed redundant initramfs drop-in:[/green] {dropin_file} "
                    f"(systemd hook handles resume natively)"
                )
            return True
        console.print("[green]✔ Initramfs uses systemd hook (native hibernation resume support).[/green]")
        return False

    if "resume" in base_hooks:
        if dropin_file.is_file():
            if dry_run:
                console.print(f"[dim][Dry-run] Would remove duplicate {dropin_file} (resume hook already present)[/dim]")
            else:
                dropin_file.unlink(missing_ok=True)
                console.print(f"[green]✔ Removed duplicate initramfs drop-in:[/green] {dropin_file}")
            return True
        console.print("[green]✔ Initramfs already includes the resume hook.[/green]")
        return False

    content = (
        "# Btrfs Hibernation Configuration Drop-in\n"
        "# Generated by Dusky 162_hibernation_setup.py\n"
        "HOOKS+=(resume)\n"
    )
    if dry_run:
        console.print(f"[dim][Dry-run] Would write {dropin_file}[/dim]")
        return not dropin_file.is_file() or dropin_file.read_text(encoding="utf-8") != content

    changed = atomic_write(dropin_file, content)
    if changed:
        console.print(f"[green]✔ Configured initramfs resume hook drop-in:[/green] {dropin_file}")
    else:
        console.print(f"[green]✔ Initramfs resume hook drop-in already up to date:[/green] {dropin_file}")
    return changed


def is_linux_loader_entry(lines: list[str]) -> bool:
    """Return True if a Boot Loader Specification entry defines a Linux kernel."""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.split(maxsplit=1)[0] == "linux":
            return True
    return False


def _strip_resume_kernel_params(opts: str) -> str:
    """Strip hibernation-managed kernel parameters from an options string."""
    cleaned = re.sub(r"\bresume=\S+", "", opts)
    cleaned = re.sub(r"\bresume_offset=\S*", "", cleaned)
    cleaned = re.sub(r"\brtc_cmos\.use_acpi_alarm=\S+", "", cleaned)
    return " ".join(cleaned.split())


def update_systemd_boot_entries(
    target_root: Path,
    resume_device: str,
    resume_offset: str,
    s2idle: bool,
    dry_run: bool = False,
) -> tuple[bool, list[str]]:
    """Inject fresh resume parameters into Linux systemd-boot loader entries.

    Returns:
        (linux_entries_found, modified_entry_filenames)
    """
    entries_dir = find_systemd_boot_entries_dir(target_root)
    if entries_dir is None:
        return False, []

    found_linux_entries = False
    modified_entries: list[str] = []
    fresh_params = f"resume={resume_device} resume_offset={resume_offset}"
    if s2idle:
        fresh_params += " rtc_cmos.use_acpi_alarm=1"

    for conf_file in sorted(entries_dir.glob("*.conf")):
        try:
            original_text = conf_file.read_text(encoding="utf-8")
        except OSError:
            continue

        lines = original_text.splitlines()
        if not is_linux_loader_entry(lines):
            continue
        found_linux_entries = True

        new_lines: list[str] = []
        injected = False
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and stripped.split(maxsplit=1)[0] == "options":
                parts = stripped.split(maxsplit=1)
                opts = _strip_resume_kernel_params(parts[1] if len(parts) > 1 else "")
                if not injected:
                    combined = f"{opts} {fresh_params}".strip()
                    new_lines.append(f"options {combined}")
                    injected = True
                elif opts:
                    # Preserve non-empty subsequent options lines without duplicating resume params
                    new_lines.append(f"options {opts}")
            else:
                new_lines.append(line)

        if not injected:
            new_lines.append(f"options {fresh_params}")

        new_text = "\n".join(new_lines) + "\n"
        if new_text != original_text:
            modified_entries.append(conf_file.name)
            if not dry_run:
                atomic_write(conf_file, new_text)

    return found_linux_entries, modified_entries


def update_limine_dropins(
    target_root: Path,
    resume_device: str,
    resume_offset: str,
    s2idle: bool,
    dry_run: bool = False,
) -> tuple[bool, bool]:
    """Deploy Limine bootloader drop-ins when Limine is present in target_root.

    Returns:
        (limine_present, changed)
    """
    if not is_limine_installed(target_root):
        return False, False

    limine_dir = target_root / LIMINE_DROPIN_DIR_REL
    resume_dropin = limine_dir / "resume.conf"
    rtc_dropin = limine_dir / "rtc-alarm.conf"
    resume_content = f'KERNEL_CMDLINE[default]+=" resume={resume_device} resume_offset={resume_offset}"\n'
    rtc_content = 'KERNEL_CMDLINE[default]+=" rtc_cmos.use_acpi_alarm=1"\n'

    changed = False

    if dry_run:
        console.print(f"[dim][Dry-run] Would write Limine drop-in: {resume_dropin}[/dim]")
        if not resume_dropin.is_file() or resume_dropin.read_text(encoding="utf-8") != resume_content:
            changed = True
        if s2idle:
            console.print(f"[dim][Dry-run] Would write Limine s2idle RTC drop-in: {rtc_dropin}[/dim]")
            if not rtc_dropin.is_file() or rtc_dropin.read_text(encoding="utf-8") != rtc_content:
                changed = True
        elif rtc_dropin.is_file():
            console.print(f"[dim][Dry-run] Would remove stale Limine RTC drop-in: {rtc_dropin}[/dim]")
            changed = True
        return True, changed

    limine_dir.mkdir(parents=True, exist_ok=True)
    if atomic_write(resume_dropin, resume_content):
        changed = True
        console.print(f"[green]✔ Configured Limine drop-in:[/green] {resume_dropin}")
    else:
        console.print(f"[green]✔ Limine drop-in already up to date:[/green] {resume_dropin}")

    if s2idle:
        if atomic_write(rtc_dropin, rtc_content):
            changed = True
            console.print(f"[green]✔ Configured Limine s2idle RTC drop-in:[/green] {rtc_dropin}")
    elif rtc_dropin.is_file():
        rtc_dropin.unlink(missing_ok=True)
        changed = True
        console.print(f"[green]✔ Removed stale Limine s2idle RTC drop-in:[/green] {rtc_dropin}")

    return True, changed


def update_fstab(target_root: Path, swap_fstab_path: str, dry_run: bool = False) -> bool:
    """Ensure swapfile is configured in target /etc/fstab with priority 0."""
    fstab_path = target_root / "etc/fstab"
    if not fstab_path.is_file():
        console.print(f"[yellow]Warning: {fstab_path} does not exist; skipping fstab update.[/yellow]")
        return False

    if has_fstab_swap_entry(target_root, swap_fstab_path):
        console.print(f"[green]✔ {fstab_path} already contains swap entry for {swap_fstab_path}.[/green]")
        return False

    if dry_run:
        console.print(f"[dim][Dry-run] Would add {swap_fstab_path} (pri=0) to {fstab_path}[/dim]")
        return True

    content = fstab_path.read_text(encoding="utf-8")
    new_lines: list[str] = []
    found_commented = False
    desired_entry = f"{swap_fstab_path} none swap defaults,pri=0 0 0"

    for line in content.splitlines():
        stripped = line.strip()
        if not found_commented and stripped.startswith("#"):
            uncommented = stripped.lstrip("#").strip()
            fields = uncommented.split()
            if len(fields) >= 3 and fields[0] == swap_fstab_path and fields[2] == "swap":
                new_lines.append(desired_entry)
                found_commented = True
                continue
        new_lines.append(line)

    if not found_commented:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        new_lines.append("# Btrfs swapfile for system hibernation")
        new_lines.append(desired_entry)

    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    backup_path = target_root / "etc" / f"fstab.{stamp}.back"
    shutil.copy2(fstab_path, backup_path)
    console.print(f"[dim]Backed up fstab to {backup_path}[/dim]")

    atomic_write(fstab_path, "\n".join(new_lines).rstrip("\n") + "\n")
    console.print(f"[green]✔ Updated {fstab_path} with pri=0 swap.[/green]")
    return True


def run_target_command(
    target_root: Path,
    env_mode: str,
    *cmd: str,
) -> subprocess.CompletedProcess[str] | None:
    """Run a command inside target_root directly (userspace/chroot) or via arch-chroot."""
    if env_mode in ("userspace", "chroot"):
        return run_cmd(*cmd, check=False)

    arch_chroot = shutil.which("arch-chroot")
    if not arch_chroot:
        return None
    return run_cmd(arch_chroot, str(target_root), *cmd, check=False)


def run_system_rebuilds(
    target_root: Path,
    env_mode: str,
    rebuild_initramfs: bool,
    rebuild_limine: bool,
    dry_run: bool = False,
    no_rebuild: bool = False,
) -> bool:
    """Regenerate initramfs and/or Limine entries across all supported environments."""
    marker_file = target_root / REBUILD_MARKER_REL
    if marker_file.is_file():
        rebuild_initramfs = True

    if not rebuild_initramfs and not rebuild_limine:
        return True

    if no_rebuild:
        console.print("[dim]Skipping initramfs/bootloader rebuilds (--no-rebuild).[/dim]")
        return True

    if dry_run:
        if rebuild_initramfs:
            console.print("[dim][Dry-run] Would regenerate initramfs (mkinitcpio -P)[/dim]")
        if rebuild_limine and (target_root / "usr/bin/limine-update").is_file():
            console.print("[dim][Dry-run] Would update Limine boot entries (limine-update)[/dim]")
        return True

    if rebuild_initramfs:
        if not (target_root / "usr/bin/mkinitcpio").is_file():
            console.print("[yellow]Warning: mkinitcpio not found in target; skipping initramfs rebuild.[/yellow]")
        else:
            console.print("[yellow]Regenerating initramfs (mkinitcpio -P)...[/yellow]")
            r_mk = run_target_command(target_root, env_mode, "mkinitcpio", "-P")
            if r_mk is None:
                marker_file.parent.mkdir(parents=True, exist_ok=True)
                marker_file.touch()
                console.print(
                    "[yellow]Warning: arch-chroot is unavailable; recorded pending initramfs "
                    f"rebuild marker at {marker_file}.[/yellow]"
                )
            elif r_mk.returncode == 0:
                marker_file.unlink(missing_ok=True)
                console.print("[green]✔ Initramfs generated successfully.[/green]")
            else:
                detail = (r_mk.stderr or r_mk.stdout or "").strip()
                if detail:
                    console.print(f"[dim red]{detail}[/dim red]")
                marker_file.parent.mkdir(parents=True, exist_ok=True)
                marker_file.touch()
                console.print("[bold red]Initramfs generation failed; recorded pending rebuild marker.[/bold red]")
                return False

    if rebuild_limine and (target_root / "usr/bin/limine-update").is_file():
        console.print("[yellow]Updating Limine boot entries (limine-update)...[/yellow]")
        r_lim = run_target_command(target_root, env_mode, "limine-update")
        if r_lim is None:
            console.print(
                "[yellow]Warning: arch-chroot is unavailable; run 'limine-update' inside the "
                "target system to apply Limine hibernation drop-ins.[/yellow]"
            )
        elif r_lim.returncode == 0:
            console.print("[green]✔ Limine boot entries updated successfully.[/green]")
        else:
            detail = (r_lim.stderr or r_lim.stdout or "").strip()
            if detail:
                console.print(f"[dim red]{detail}[/dim red]")
            console.print("[bold red]Limine update failed.[/bold red]")
            return False

    return True


def check_hibernation_status(target_root: Path, env_mode: str) -> dict[str, Any]:
    """Audit current hibernation readiness across kernel, swap, initramfs, and bootloaders."""
    results: dict[str, Any] = {}

    # 1. Kernel & systemd sleep configuration support
    supported, reason = check_kernel_hibernation_support(target_root, env_mode)
    results["kernel_supported"] = supported
    results["kernel_reason"] = reason

    # 2. Memory and swap sizing
    img_size_file = Path("/sys/power/image_size")
    image_size_bytes = 0
    if img_size_file.is_file():
        try:
            image_size_bytes = int(img_size_file.read_text(encoding="utf-8").strip())
        except Exception:
            pass
    results["image_size"] = image_size_bytes

    non_zram_swap_bytes = sum(
        size for name, size in get_active_swap_entries() if "zram" not in name
    )
    results["active_swap_bytes"] = non_zram_swap_bytes

    swap_file = target_root / SWAP_FILE_REL
    swapfile_exists = swap_file.is_file()
    swapfile_size = swap_file.stat().st_size if swapfile_exists else 0
    fstab_configured = has_fstab_swap_entry(target_root, f"/{SWAP_FILE_REL}")

    results["swapfile_exists"] = swapfile_exists
    results["swapfile_size"] = swapfile_size
    results["fstab_configured"] = fstab_configured

    mem_total_bytes = get_mem_total_kb() * 1024
    results["mem_total"] = mem_total_bytes

    if env_mode == "userspace":
        effective_swap = non_zram_swap_bytes
        swap_sufficient = non_zram_swap_bytes > image_size_bytes and non_zram_swap_bytes > 0
        if swap_sufficient:
            swap_detail = f"Active: {format_bytes_human(non_zram_swap_bytes)} (Image target: {format_bytes_human(image_size_bytes)})"
        elif swapfile_exists and non_zram_swap_bytes == 0:
            swap_detail = f"Inactive (On-disk: {format_bytes_human(swapfile_size)}, Active: 0.0 MiB)"
        else:
            swap_detail = f"Active: {format_bytes_human(non_zram_swap_bytes)} (Requires > {format_bytes_human(image_size_bytes)})"
    else:
        effective_swap = swapfile_size
        swap_sufficient = swapfile_size > image_size_bytes and swapfile_size > 0 and fstab_configured
        fstab_note = "fstab ok" if fstab_configured else "missing fstab entry"
        swap_detail = (
            f"On-disk: {format_bytes_human(swapfile_size)} ({fstab_note}; "
            f"Requires > {format_bytes_human(image_size_bytes)})"
        )

    if swap_sufficient and effective_swap < int(mem_total_bytes * 0.95):
        swap_detail += f" [below RAM {format_bytes_human(mem_total_bytes)}]"

    results["swap_sufficient"] = swap_sufficient
    results["swap_detail"] = swap_detail

    # 3. Initramfs hook check (recognizes both modern systemd hook and udev resume hook)
    effective_hooks = get_effective_mkinitcpio_hooks(target_root)
    pending_rebuild = (target_root / REBUILD_MARKER_REL).is_file()
    results["pending_rebuild"] = pending_rebuild

    if "systemd" in effective_hooks:
        results["mkinitcpio_hook"] = True
        results["mkinitcpio_detail"] = "systemd hook (native resume support)"
    elif "resume" in effective_hooks:
        results["mkinitcpio_hook"] = True
        results["mkinitcpio_detail"] = "resume hook configured"
    else:
        results["mkinitcpio_hook"] = False
        results["mkinitcpio_detail"] = "Missing 'systemd' or 'resume' hook in mkinitcpio"

    if pending_rebuild:
        results["mkinitcpio_detail"] += " (pending mkinitcpio rebuild)"

    # 4. Bootloader resume parameter audit (systemd-boot and Limine)
    has_boot_resume = False
    has_boot_offset = False
    bootloader_notes: list[str] = []

    entries_dir = find_systemd_boot_entries_dir(target_root)
    if entries_dir is not None:
        linux_total = 0
        linux_resume = 0
        linux_offset = 0
        for conf in sorted(entries_dir.glob("*.conf")):
            try:
                lines = conf.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            if not is_linux_loader_entry(lines):
                continue
            linux_total += 1
            opts_lines = [
                line.strip().split(maxsplit=1)[1]
                for line in lines
                if line.strip()
                and not line.strip().startswith("#")
                and line.strip().split(maxsplit=1)[0] == "options"
                and len(line.strip().split(maxsplit=1)) > 1
            ]
            combined_opts = " ".join(opts_lines)
            if re.search(r"\bresume=\S+", combined_opts):
                linux_resume += 1
            if re.search(r"\bresume_offset=\d+\b", combined_opts):
                linux_offset += 1

        if linux_total > 0:
            sd_resume_ok = linux_resume == linux_total
            sd_offset_ok = linux_offset == linux_total
            has_boot_resume = has_boot_resume or sd_resume_ok
            has_boot_offset = has_boot_offset or sd_offset_ok
            bootloader_notes.append(f"systemd-boot ({linux_resume}/{linux_total} resume, {linux_offset}/{linux_total} offset)")

    if is_limine_installed(target_root):
        limine_resume = target_root / LIMINE_DROPIN_DIR_REL / "resume.conf"
        lim_res = False
        lim_off = False
        if limine_resume.is_file():
            try:
                c = limine_resume.read_text(encoding="utf-8")
                lim_res = bool(re.search(r"\bresume=\S+", c))
                lim_off = bool(re.search(r"\bresume_offset=\d+\b", c))
            except OSError:
                pass
        has_boot_resume = has_boot_resume or lim_res
        has_boot_offset = has_boot_offset or lim_off
        bootloader_notes.append(f"Limine ({'ok' if (lim_res and lim_off) else 'incomplete'})")

    results["boot_resume"] = has_boot_resume
    results["boot_offset"] = has_boot_offset
    results["bootloader_detail"] = "; ".join(bootloader_notes) if bootloader_notes else "No systemd-boot or Limine entries found"

    results["ready"] = (
        supported
        and swap_sufficient
        and results["mkinitcpio_hook"]
        and has_boot_resume
        and has_boot_offset
        and not pending_rebuild
    )
    return results


def setup_hibernation(
    target_root: Path,
    env_mode: str,
    desired_kb: int | None = None,
    explicit_size: bool = False,
    dry_run: bool = False,
    auto_mode: bool = False,
    no_rebuild: bool = False,
) -> bool:
    """Execute complete Btrfs hibernation setup."""
    console.print(
        Panel(
            f"[bold cyan]Dusky Hibernation Setup Engine (Btrfs-Dedicated)[/bold cyan]\n"
            f"[dim]Target: {target_root} | Environment: {env_mode}[/dim]",
            box=box.ROUNDED,
        )
    )

    # 1. Enforce Btrfs root filesystem
    verify_btrfs_filesystem(target_root)

    # 2. Pre-flight hardware/kernel checks
    supported, reason = check_kernel_hibernation_support(target_root, env_mode)
    if not supported:
        if auto_mode or env_mode == "chroot":
            console.print(f"[yellow]Skipping hibernation setup:[/yellow] {reason}")
            return True
        console.print(f"[bold red]Cannot configure hibernation:[/bold red] {reason}")
        return False
    console.print(f"[green]✔[/green] {reason}")

    mem_total_kb = get_mem_total_kb()
    if desired_kb is None:
        desired_kb = mem_total_kb
    desired_bytes = desired_kb * 1024

    console.print(
        f"[cyan]Target swap capacity:[/cyan] {format_bytes_human(desired_bytes)} "
        f"(System RAM: {format_bytes_human(mem_total_kb * 1024)})"
    )

    swap_subvol = target_root / SWAP_SUBVOLUME_REL
    swap_file = target_root / SWAP_FILE_REL
    swap_fstab_path = f"/{SWAP_FILE_REL}"

    # 3. Ensure /swap is a genuine Btrfs subvolume (prevents root snapshot conflicts)
    if swap_subvol.exists() or swap_subvol.is_symlink():
        if is_btrfs_subvolume(swap_subvol):
            console.print(f"[green]✔ Verified Btrfs swap subvolume:[/green] {swap_subvol}")
        elif swap_subvol.is_dir() and not swap_subvol.is_symlink() and not any(swap_subvol.iterdir()):
            if dry_run:
                console.print(f"[dim][Dry-run] Would convert empty directory {swap_subvol} into a Btrfs subvolume[/dim]")
            else:
                console.print(f"[yellow]Converting empty directory {swap_subvol} into a Btrfs subvolume...[/yellow]")
                swap_subvol.rmdir()
                run_cmd("btrfs", "subvolume", "create", str(swap_subvol))
                run_cmd("chattr", "+C", str(swap_subvol), check=False)
                console.print(f"[green]✔ Created Btrfs subvolume:[/green] {swap_subvol} (nodatacow)")
        else:
            raise RuntimeError(
                f"{swap_subvol} exists as a plain directory or non-subvolume path and is not empty; "
                f"refusing to place a swapfile inside the root subvolume."
            )
    else:
        if dry_run:
            console.print(f"[dim][Dry-run] Would create Btrfs subvolume {swap_subvol} with chattr +C[/dim]")
        else:
            console.print("[yellow]Creating Btrfs subvolume for swap...[/yellow]")
            run_cmd("btrfs", "subvolume", "create", str(swap_subvol))
            run_cmd("chattr", "+C", str(swap_subvol), check=False)
            console.print(f"[green]✔ Created Btrfs subvolume:[/green] {swap_subvol} (nodatacow)")

    # 4. Evaluate existing swapfile (size match + valid Btrfs extent mapping)
    reuse_existing = False
    existing_size = 0
    if swap_file.is_file():
        existing_size = swap_file.stat().st_size
        console.print(
            f"[yellow]Existing swapfile found:[/yellow] {swap_file} ({format_bytes_human(existing_size)})"
        )
        size_matches = (
            abs(existing_size - desired_bytes) <= desired_bytes * 0.05
            if explicit_size
            else existing_size >= desired_bytes * 0.95
        )
        if size_matches:
            try:
                calculate_btrfs_resume_offset(swap_file)
                reuse_existing = True
                console.print(
                    "[green]✔ Existing swapfile is valid and sized appropriately. Reusing without disk writes.[/green]"
                )
            except Exception:
                console.print(
                    "[yellow]Existing swapfile failed Btrfs resume-offset validation; will recreate.[/yellow]"
                )
        else:
            console.print(
                f"[yellow]Existing swapfile size ({format_bytes_human(existing_size)}) does not match target "
                f"({format_bytes_human(desired_bytes)}); recreating.[/yellow]"
            )

    # 5. Verify free disk space headroom before creating or resizing swapfile
    if not reuse_existing:
        usage_anchor = swap_subvol if swap_subvol.is_dir() else target_root
        free_bytes = shutil.disk_usage(usage_anchor).free
        effective_free = free_bytes + existing_size
        required_bytes = desired_bytes + DISK_HEADROOM_BYTES
        if effective_free < required_bytes:
            msg = (
                f"Insufficient disk space for {format_bytes_human(desired_bytes)} swapfile: "
                f"{format_bytes_human(effective_free)} available, "
                f"{format_bytes_human(required_bytes)} required (includes "
                f"{format_bytes_human(DISK_HEADROOM_BYTES)} headroom)."
            )
            if not explicit_size and (auto_mode or env_mode == "chroot"):
                console.print(f"[yellow]{msg} Skipping hibernation setup.[/yellow]")
                return True
            raise RuntimeError(msg)

        if swap_file.is_file():
            if dry_run:
                console.print(
                    f"[dim][Dry-run] Would disable, remove, and recreate {swap_file} "
                    f"at {format_bytes_human(desired_bytes)}[/dim]"
                )
            else:
                if is_swapfile_active(swap_file):
                    run_cmd("swapoff", str(swap_file), check=True)
                swap_file.unlink(missing_ok=True)
                console.print(
                    f"[yellow]Allocating Btrfs swapfile via btrfs filesystem mkswapfile -s {desired_kb}k...[/yellow]"
                )
                run_cmd("btrfs", "filesystem", "mkswapfile", "-s", f"{desired_kb}k", str(swap_file))
                console.print(f"[green]✔ Created Btrfs swapfile:[/green] {swap_file}")
        else:
            if dry_run:
                console.print(
                    f"[dim][Dry-run] Would allocate Btrfs swapfile {swap_file} "
                    f"({format_bytes_human(desired_bytes)})[/dim]"
                )
            else:
                console.print(
                    f"[yellow]Allocating Btrfs swapfile via btrfs filesystem mkswapfile -s {desired_kb}k...[/yellow]"
                )
                run_cmd("btrfs", "filesystem", "mkswapfile", "-s", f"{desired_kb}k", str(swap_file))
                console.print(f"[green]✔ Created Btrfs swapfile:[/green] {swap_file}")

    # 6. Configure /etc/fstab with priority 0 so zram remains preferred for routine swap
    update_fstab(target_root, swap_fstab_path, dry_run=dry_run)

    # 7. Activate swap immediately in live userspace
    if env_mode == "userspace":
        if dry_run:
            console.print(f"[dim][Dry-run] Would activate swap on {swap_file} (priority 0)[/dim]")
        elif is_swapfile_active(swap_file):
            console.print(f"[green]✔ Swap already active on {swap_file}.[/green]")
        else:
            run_cmd("swapon", "-p", "0", str(swap_file), check=True)
            console.print(f"[green]✔ Enabled swap on {swap_file} (priority 0).[/green]")

    # 8. Install system-sleep hardware hooks
    install_system_sleep_hooks(target_root, dry_run=dry_run)

    # 9. Configure mkinitcpio resume hook (systemd-hook aware)
    mkinitcpio_changed = update_mkinitcpio_config(target_root, dry_run=dry_run)

    # 10. Calculate resume device and physical Btrfs resume offset
    if swap_file.is_file() and not (dry_run and not reuse_existing):
        resume_dev = calculate_resume_device(swap_file)
        resume_off = calculate_btrfs_resume_offset(swap_file)
        console.print(
            f"[cyan]Calculated resume parameters:[/cyan] "
            f"[bold]resume={resume_dev} resume_offset={resume_off}[/bold]"
        )
    else:
        resume_dev = "UUID=<target-uuid>"
        resume_off = "<offset>"
        console.print(
            f"[dim][Dry-run] Simulated resume parameters: "
            f"resume={resume_dev} resume_offset={resume_off}[/dim]"
        )

    s2idle = is_s2idle_system()
    if s2idle:
        console.print(
            "[cyan]s2idle mode detected:[/cyan] Configuring rtc_cmos.use_acpi_alarm=1 for suspend-then-hibernate."
        )

    # 11. Configure bootloaders (systemd-boot and Limine)
    sd_found, mod_entries = update_systemd_boot_entries(
        target_root,
        resume_dev,
        resume_off,
        s2idle=s2idle,
        dry_run=dry_run,
    )
    if mod_entries:
        prefix = "[dim][Dry-run] Would update" if dry_run else "[green]✔ Updated"
        suffix = "[/dim]" if dry_run else ""
        console.print(f"{prefix} systemd-boot entries:{'' if dry_run else '[/green]'} {', '.join(mod_entries)}{suffix}")
    elif sd_found:
        console.print("[green]✔ systemd-boot entries already up to date.[/green]")

    limine_found, limine_changed = update_limine_dropins(
        target_root,
        resume_dev,
        resume_off,
        s2idle=s2idle,
        dry_run=dry_run,
    )

    if not sd_found and not limine_found:
        console.print(
            Panel(
                "[bold yellow]No systemd-boot or Limine configuration detected.[/bold yellow]\n"
                "Add the following kernel parameters to your bootloader manually:\n"
                f"[bold]resume={resume_dev} resume_offset={resume_off}"
                f"{' rtc_cmos.use_acpi_alarm=1' if s2idle else ''}[/bold]",
                box=box.ROUNDED,
            )
        )

    # 12. Regenerate initramfs and/or Limine entries when needed
    rebuilt_ok = run_system_rebuilds(
        target_root=target_root,
        env_mode=env_mode,
        rebuild_initramfs=mkinitcpio_changed,
        rebuild_limine=limine_changed,
        dry_run=dry_run,
        no_rebuild=no_rebuild,
    )
    if not rebuilt_ok:
        return False

    console.print(
        Panel(
            "[bold green]Hibernation Setup Completed Successfully![/bold green]\n"
            "Disk swap priority is set to 0, ensuring daily memory compression\n"
            "stays on zram without causing SSD wear until hibernation is triggered.",
            box=box.ROUNDED,
        )
    )
    return True


def remove_hibernation(
    target_root: Path,
    env_mode: str,
    dry_run: bool = False,
    no_rebuild: bool = False,
) -> bool:
    """Cleanly dismantle hibernation configuration across swap, fstab, hooks, and bootloaders."""
    console.print(
        Panel(
            f"[bold yellow]Dusky Hibernation Removal (Btrfs)[/bold yellow]\n"
            f"[dim]Target: {target_root} | Environment: {env_mode}[/dim]",
            box=box.ROUNDED,
        )
    )

    swap_subvol = target_root / SWAP_SUBVOLUME_REL
    swap_file = target_root / SWAP_FILE_REL
    swap_fstab_path = f"/{SWAP_FILE_REL}"

    # 1. Disable and delete swapfile
    if swap_file.is_file():
        if dry_run:
            console.print(f"[dim][Dry-run] Would disable and delete {swap_file}[/dim]")
        else:
            if is_swapfile_active(swap_file):
                console.print(f"[yellow]Disabling active swap on {swap_file}...[/yellow]")
                r_off = run_cmd("swapoff", str(swap_file), check=False)
                if r_off.returncode != 0:
                    detail = (r_off.stderr or r_off.stdout or "").strip()
                    console.print(
                        f"[bold red]Failed to disable active swap on {swap_file} "
                        f"(check free RAM before removing hibernation).[/bold red]"
                    )
                    if detail:
                        console.print(f"[dim red]{detail}[/dim red]")
                    return False
            swap_file.unlink(missing_ok=True)
            console.print(f"[green]✔ Removed swapfile:[/green] {swap_file}")

    # 2. Delete Btrfs subvolume ONLY if it is a non-mounted, empty Btrfs subvolume
    if is_btrfs_subvolume(swap_subvol) and not swap_subvol.is_mount():
        remaining = [p for p in swap_subvol.iterdir() if not (dry_run and p == swap_file)]
        if not remaining:
            if dry_run:
                console.print(f"[dim][Dry-run] Would delete empty Btrfs subvolume: {swap_subvol}[/dim]")
            else:
                r_del = run_cmd("btrfs", "subvolume", "delete", str(swap_subvol), check=False)
                if r_del.returncode == 0:
                    console.print(f"[green]✔ Removed Btrfs subvolume:[/green] {swap_subvol}")

    # 3. Clean exact swapfile entry from /etc/fstab (backup only when modified)
    fstab = target_root / "etc/fstab"
    if fstab.is_file():
        original = fstab.read_text(encoding="utf-8")
        new_lines: list[str] = []
        changed = False
        for line in original.splitlines():
            stripped = line.strip()
            if stripped == "# Btrfs swapfile for system hibernation":
                changed = True
                continue
            if stripped and not stripped.startswith("#"):
                fields = stripped.split()
                if len(fields) >= 3 and fields[0] == swap_fstab_path and fields[2] == "swap":
                    changed = True
                    continue
            new_lines.append(line)

        if changed:
            if dry_run:
                console.print(f"[dim][Dry-run] Would back up and clean {swap_fstab_path} from {fstab}[/dim]")
            else:
                stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                backup_path = target_root / "etc" / f"fstab.{stamp}.back"
                shutil.copy2(fstab, backup_path)
                console.print(f"[dim]Backed up fstab to {backup_path}[/dim]")
                atomic_write(fstab, "\n".join(new_lines).rstrip("\n") + "\n")
                console.print(f"[green]✔ Cleaned {fstab}[/green]")

    # 4. Remove mkinitcpio resume drop-ins
    mkinitcpio_changed = False
    for dropin_rel in (MKINITCPIO_DROPIN_REL, OMARCHY_MKINITCPIO_DROPIN_REL):
        dropin = target_root / dropin_rel
        if dropin.is_file():
            mkinitcpio_changed = True
            if dry_run:
                console.print(f"[dim][Dry-run] Would remove initramfs drop-in: {dropin}[/dim]")
            else:
                dropin.unlink(missing_ok=True)
                console.print(f"[green]✔ Removed initramfs drop-in:[/green] {dropin}")

    # 5. Clean system-sleep hooks
    for hook_rel in (KBD_BACKLIGHT_HOOK_REL, FPRINTD_RESUME_HOOK_REL):
        hook = target_root / hook_rel
        if hook.is_file():
            if dry_run:
                console.print(f"[dim][Dry-run] Would remove sleep hook: {hook}[/dim]")
            else:
                hook.unlink(missing_ok=True)
                console.print(f"[green]✔ Removed sleep hook:[/green] {hook}")

    # 6. Clean systemd-boot Linux entry resume parameters
    entries_dir = find_systemd_boot_entries_dir(target_root)
    if entries_dir is not None:
        for conf_file in sorted(entries_dir.glob("*.conf")):
            try:
                original_text = conf_file.read_text(encoding="utf-8")
            except OSError:
                continue
            lines = original_text.splitlines()
            if not is_linux_loader_entry(lines):
                continue

            new_lines = []
            for line in lines:
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and stripped.split(maxsplit=1)[0] == "options":
                    parts = stripped.split(maxsplit=1)
                    opts = _strip_resume_kernel_params(parts[1] if len(parts) > 1 else "")
                    if opts:
                        new_lines.append(f"options {opts}")
                else:
                    new_lines.append(line)

            new_text = "\n".join(new_lines) + "\n"
            if new_text != original_text:
                if dry_run:
                    console.print(f"[dim][Dry-run] Would clean boot parameters from: {conf_file.name}[/dim]")
                else:
                    atomic_write(conf_file, new_text)
                    console.print(f"[green]✔ Cleaned boot parameters from:[/green] {conf_file.name}")

    # 7. Clean Limine drop-ins
    limine_changed = False
    for lconf in ("resume.conf", "rtc-alarm.conf"):
        p = target_root / LIMINE_DROPIN_DIR_REL / lconf
        if p.is_file():
            limine_changed = True
            if dry_run:
                console.print(f"[dim][Dry-run] Would remove Limine drop-in: {p}[/dim]")
            else:
                p.unlink(missing_ok=True)
                console.print(f"[green]✔ Removed Limine drop-in:[/green] {p}")

    # 8. Clear pending rebuild marker before evaluating whether a rebuild is still required
    marker_file = target_root / REBUILD_MARKER_REL
    if marker_file.is_file():
        if dry_run:
            console.print(f"[dim][Dry-run] Would remove pending rebuild marker: {marker_file}[/dim]")
        else:
            marker_file.unlink(missing_ok=True)

    # 9. Rebuild initramfs / Limine only for components that changed
    rebuilt_ok = run_system_rebuilds(
        target_root=target_root,
        env_mode=env_mode,
        rebuild_initramfs=mkinitcpio_changed,
        rebuild_limine=limine_changed,
        dry_run=dry_run,
        no_rebuild=no_rebuild,
    )
    if not rebuilt_ok:
        return False

    console.print(Panel("[bold green]Hibernation dismantled successfully.[/bold green]", box=box.ROUNDED))
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Dusky Universal Hibernation Setup & Validator (Btrfs-Dedicated)"
    )
    parser.add_argument("--target", "-t", type=str, default=None, help="Target root directory (e.g. /mnt or /)")
    parser.add_argument("--check", "-c", action="store_true", help="Audit hibernation status")
    parser.add_argument("--remove", action="store_true", help="Remove hibernation setup")
    parser.add_argument("--dry-run", "-n", action="store_true", help="Simulate actions without touching disk")
    parser.add_argument("--size", "-s", type=str, default=None, help="Custom swap size (e.g. 64G, 16G)")
    parser.add_argument("--no-rebuild", action="store_true", help="Skip rebuilding initramfs and Limine entries")
    parser.add_argument("--auto", "-y", action="store_true", help="Non-interactive automatic mode")
    args = parser.parse_args()

    if os.geteuid() != 0 and not args.check:
        console.print("[bold red]Error: Root privileges required for hibernation configuration.[/bold red]")
        return 1

    try:
        target_root, env_mode = detect_environment(args.target)

        if args.check:
            status = check_hibernation_status(target_root, env_mode)
            table = Table(title="Dusky Btrfs Hibernation Status Report", box=box.ROUNDED)
            table.add_column("Component", style="cyan")
            table.add_column("Status", style="bold")
            table.add_column("Details")

            table.add_row(
                "Kernel Sleep Support",
                "[green]Supported[/green]" if status["kernel_supported"] else "[red]Not Supported[/red]",
                status["kernel_reason"],
            )
            table.add_row(
                "Physical Memory",
                format_bytes_human(status["mem_total"]),
                f"Image target: {format_bytes_human(status['image_size'])}",
            )
            table.add_row(
                "Btrfs Swapfile",
                "[green]Detected[/green]" if status["swapfile_exists"] else "[yellow]None[/yellow]",
                (
                    f"/{SWAP_FILE_REL} ({format_bytes_human(status['swapfile_size'])})"
                    if status["swapfile_exists"]
                    else f"No /{SWAP_FILE_REL} found"
                ),
            )
            table.add_row(
                "Swap Capacity",
                "[green]Sufficient[/green]" if status["swap_sufficient"] else "[red]Insufficient[/red]",
                status["swap_detail"],
            )
            table.add_row(
                "Initramfs Resume Hook",
                (
                    "[green]Configured[/green]"
                    if (status["mkinitcpio_hook"] and not status["pending_rebuild"])
                    else "[yellow]Rebuild Pending[/yellow]"
                    if status["mkinitcpio_hook"]
                    else "[yellow]Missing[/yellow]"
                ),
                status["mkinitcpio_detail"],
            )
            table.add_row(
                "Bootloader Resume Device",
                "[green]Configured[/green]" if status["boot_resume"] else "[yellow]Missing[/yellow]",
                status["bootloader_detail"],
            )
            table.add_row(
                "Bootloader Resume Offset",
                "[green]Configured[/green]" if status["boot_offset"] else "[yellow]Missing[/yellow]",
                "resume_offset= parameter in bootloader configuration",
            )

            console.print(table)
            if status["ready"]:
                console.print("[bold green]✔ System is ready for hibernation.[/bold green]")
                return 0
            console.print("[bold yellow]Hibernation is not yet fully configured.[/bold yellow]")
            return 1

        if args.remove:
            ok = remove_hibernation(
                target_root=target_root,
                env_mode=env_mode,
                dry_run=args.dry_run,
                no_rebuild=args.no_rebuild,
            )
            return 0 if ok else 1

        desired_kb = parse_size_to_kb(args.size) if args.size else None
        ok = setup_hibernation(
            target_root=target_root,
            env_mode=env_mode,
            desired_kb=desired_kb,
            explicit_size=args.size is not None,
            dry_run=args.dry_run,
            auto_mode=args.auto,
            no_rebuild=args.no_rebuild,
        )
        return 0 if ok else 1
    except (
        ValueError,
        FileNotFoundError,
        RuntimeError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as e:
        if not isinstance(e, subprocess.CalledProcessError):
            console.print(f"[bold red]Error:[/bold red] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
