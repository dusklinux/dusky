#!/usr/bin/env python3
"""Read SMART telemetry, map partition gaps, sample content, and discard gaps.

Targets Arch Linux (rolling), Linux 7.3+, Python 3.15+, util-linux 2.42+,
nvme-cli 3.3+, and smartmontools 7.5+.
Sector samples describe readable bytes, not controller FTL allocation or lifespan.
Live discard is explicit, confirmed, and limited to verified free ranges.
"""

import argparse
import os
import re
import sys
from contextlib import suppress
from dataclasses import asdict, dataclass
from math.integer import lcm
from typing import Any, Final

lazy import json
lazy import shlex
lazy import shutil
lazy import stat
lazy import subprocess
lazy from concurrent.futures import ThreadPoolExecutor

# --- Rich console (hard dependency) -------------------------------------------
try:
    from rich.align import Align
    from rich.columns import Columns
    from rich.console import Console, Group
    from rich.markup import escape
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except ImportError:
    sys.stderr.write(
        "[!] python-rich is required for console rendering.\n"
        "    Arch Linux:  sudo pacman -S --needed python-rich\n"
    )
    sys.exit(1)

VERSION: Final[str] = "3.0.0"
console: Final[Console] = Console()
err_console: Final[Console] = Console(stderr=True)

# --- PEP 695 type statements --------------------------------------------------
type SectorRange = tuple[int, int]
type DeviceTree = dict[str, dict[str, Any]]

# =============================================================================
# Constants & Immutable Reference Tables
# =============================================================================
DISCARD_ALIGNMENT_BYTES: Final[int] = 4 * 1024 * 1024  # 4 MiB inward policy margin
DEFAULT_MAX_DISCARD_CHUNK: Final[int] = 2 * 1024 * 1024 * 1024  # 2 GiB step ceiling

DISK_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:nvme\d+(?:c\d+)?n\d+|sd[a-z]+|mmcblk\d+|vd[a-z]+|xvd[a-z]+|hd[a-z]+)$"
)
NVME_NS_RE: Final[re.Pattern[str]] = re.compile(r"^nvme\d+(?:c\d+)?n\d+$")
EXTENDED_MBR_TYPES: Final[frozenset[str]] = frozenset({"5", "05", "f", "0f", "85"})
QLC_PATTERNS: Final[tuple[str, ...]] = ("QLC", "QVO", "660P", "670P")

FS_COLORS: Final = frozendict({
    "btrfs": "green", "ext4": "cyan", "ext3": "cyan", "ext2": "cyan",
    "xfs": "blue", "f2fs": "magenta", "vfat": "yellow", "fat32": "yellow",
    "fat16": "yellow", "ntfs": "red", "exfat": "yellow", "bcachefs": "bright_green",
    "nilfs2": "bright_blue", "swap": "bright_red", "crypto_LUKS": "bright_magenta",
    "BitLocker": "bright_magenta", "bitlk": "bright_magenta",
    "zfs": "bright_cyan", "zfs_member": "bright_cyan",
})

NVME_CRIT_BITS: Final = frozendict({
    0x01: "Available spare fell below threshold",
    0x02: "Temperature exceeded warning/critical threshold",
    0x04: "NVM subsystem reliability degraded",
    0x08: "Media placed in read-only mode",
    0x10: "Volatile memory backup device failed",
    0x20: "Persistent memory region became read-only",
})

ATA_WEAR_REMAIN_NAMES: Final[frozenset[str]] = frozenset({
    "percent_lifetime_remain", "ssd_life_left", "media_wearout_indicator",
    "wear_leveling_count", "remaining_lifetime_perc",
})
ATA_WEAR_USED_NAMES: Final[frozenset[str]] = frozenset({
    "percent_lifetime_used", "percentage_used_endurance_indicator",
})
ATA_TBW_UNITS: Final = frozendict({
    "TOTAL_LBAS_WRITTEN": 0,  # 0 signals logical_block_size multiplier
    "HOST_WRITES_32MIB": 1 << 25,
    "HOST_WRITES_32MB": 1 << 25,
    "HOST_WRITES_GIB": 1 << 30,
    "LIFETIME_WRITES_GIB": 1 << 30,
    "TOTAL_WRITES_GIB": 1 << 30,
    "HOST_WRITES_MIB": 1 << 20,
})
ATA_UNSAFE_SHUTDOWN_NAMES: Final[frozenset[str]] = frozenset({
    "unexpected_power_loss", "power-off_retract_count",
    "unsafe_shutdown_count", "por_recovery_count",
})
EMMC_EOL_LABELS: Final = frozendict({
    1: "Normal (<80% reserved blocks consumed)",
    2: "Warning (~80% reserved blocks consumed)",
    3: "Urgent (90%+ reserved blocks consumed)",
})
PCIE_SPEED_TO_GEN: Final = frozendict({
    "2.5": ("1.0", 2.5), "5.0": ("2.0", 5.0), "8.0": ("3.0", 8.0),
    "16.0": ("4.0", 16.0), "32.0": ("5.0", 32.0), "64.0": ("6.0", 64.0),
})
VERDICT_STYLE: Final = frozendict({
    "HEALTHY": ("bold green", "green"),
    "ATTENTION": ("bold cyan", "cyan"),
    "WARNING": ("bold yellow", "yellow"),
    "CRITICAL": ("bold red", "red"),
    "UNAVAILABLE": ("bold yellow", "yellow"),
    "VIRTUAL": ("bold blue", "blue"),
})


# =============================================================================
# Data Models
# =============================================================================
@dataclass(frozen=True, slots=True)
class HostTelemetry:
    kernel: str
    fstrim_timer: str
    fstrim_active: bool
    mount_discards: dict[str, str]


@dataclass(frozen=True, slots=True)
class DriveInfo:
    device: str
    name: str
    model: str
    serial: str
    size_bytes: int
    rotational: bool
    transport: str
    removable: bool
    sector_size: int
    discard_granularity: int
    discard_max_bytes: int
    storage_driver: str
    pcie_link: str | None = None
    pcie_degraded: bool = False
    mount_summary: str = ""

    @property
    def media_label(self) -> str:
        if self.transport == "VirtIO":
            return "Virtual Disk"
        if self.transport == "eMMC":
            return "eMMC Flash"
        kind = "HDD" if self.rotational else "SSD"
        return f"{self.transport} {kind}" if self.transport != "Unknown" else kind


@dataclass(frozen=True, slots=True)
class PartitionInfo:
    name: str
    start_sector: int
    end_sector: int
    size_sectors: int
    fs_type: str
    inner_fs_type: str = ""
    mountpoints: tuple[str, ...] = ()
    crypto_type: str = ""
    crypt_mapped: bool = False
    allow_discards: bool = False
    leaf_disc_gran: int = 0
    discard_option: str = ""
    is_extended_container: bool = False
    trim_status: str = ""
    trim_state: str = "neutral"

    @property
    def is_encrypted(self) -> bool:
        return bool(self.crypto_type)

    @property
    def display_fs(self) -> str:
        if self.crypto_type and self.inner_fs_type:
            return f"{self.crypto_type} -> {self.inner_fs_type}"
        return self.fs_type

    @property
    def color_key(self) -> str:
        if self.inner_fs_type and self.inner_fs_type in FS_COLORS:
            return self.inner_fs_type
        return self.fs_type

    @property
    def display_mountpoint(self) -> str:
        if not self.mountpoints:
            return "[SWAP]" if self.fs_type == "swap" or self.inner_fs_type == "swap" else "unmounted"
        if len(self.mountpoints) <= 2:
            return ", ".join(self.mountpoints)
        return f"{self.mountpoints[0]}, {self.mountpoints[1]} (+{len(self.mountpoints) - 2} more)"


@dataclass(frozen=True, slots=True)
class DiskLayout:
    device: str
    total_sectors: int
    sector_size: int
    label: str
    partitions: tuple[PartitionInfo, ...]
    unallocated_gaps: tuple[SectorRange, ...]
    discard_granularity: int = 0
    discard_max_bytes: int = 0

    def geometry_key(self) -> tuple[Any, ...]:
        """Return immutable physical geometry for safe pre-discard revalidation."""
        return (
            self.device, self.label, self.total_sectors, self.sector_size,
            tuple((p.start_sector, p.end_sector) for p in self.partitions),
            self.unallocated_gaps, self.discard_granularity, self.discard_max_bytes,
        )


@dataclass(frozen=True, slots=True)
class SmartReport:
    device: str
    interface: str
    model: str
    serial: str = "N/A"
    firmware: str = "N/A"
    flash_type: str = "Unknown"
    available: bool = True
    unavailable_reason: str = ""
    health_passed: bool | None = None
    smartctl_status: int | None = None
    critical_warning: int | None = None
    critical_warning_flags: tuple[str, ...] = ()
    temp_c: int | None = None
    temp_warn_c: int | None = None
    temp_crit_c: int | None = None
    percentage_used: int | None = None
    available_spare: int | None = None
    available_spare_thresh: int | None = None
    tb_written: float | None = None
    tb_read: float | None = None
    power_on_hours: int | None = None
    power_cycles: int | None = None
    unsafe_shutdowns: int | None = None
    reallocated_sectors: int | None = None
    pending_sectors: int | None = None
    uncorrectable_sectors: int | None = None
    crc_errors: int | None = None
    media_errors: int | None = None
    error_log_entries: int | None = None
    pre_fail_active: bool = False
    emmc_eol: str = ""


@dataclass(frozen=True, slots=True)
class Finding:
    severity: str  # "critical" | "warning" | "info" | "ok"
    message: str
    action: str = ""


@dataclass(frozen=True, slots=True)
class DriveReport:
    drive: DriveInfo
    layout: DiskLayout | None
    smart: SmartReport
    scan_ratio: float | None
    discard_executed: bool
    discard_commands: tuple[str, ...]
    findings: tuple[Finding, ...]
    verdict: str


# =============================================================================
# Subprocess, Sysfs & Formatting Helpers
# =============================================================================
def _panel_width() -> int:
    return min(console.width, 132) if console.is_terminal else 132


def _run(args: list[str], timeout: float | None = 5.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C", "LIBSMARTCOLS_JSON": "compact",
                 "LIBSMARTCOLS_DEBUG_PADDING": "off"},
        )
    except (subprocess.TimeoutExpired, OSError):
        return None


def _run_json(args: list[str], timeout: float = 5.0, *, smartctl: bool = False) -> dict[str, Any] | None:
    """Reject invocation/open failures while allowing smartctl health status bits."""
    res = _run(args, timeout=timeout)
    if res is None or res.returncode < 0 or (res.returncode & 3 if smartctl else res.returncode != 0):
        return None
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _read_int(path: str, base: int = 10) -> int | None:
    content = _read_text(path)
    if not content:
        return None
    with suppress(ValueError):
        return int(content, base)
    return None


def _format_bytes(value: int) -> str:
    if value <= 0:
        return "0 B"
    for unit, threshold in (("TiB", 1 << 40), ("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if value >= threshold:
            return f"{value / threshold:.1f} {unit}"
    return f"{value} B"


def _format_hours(hours: int) -> str:
    if hours < 48:
        return f"{hours:,} h"
    days = hours / 24
    if days >= 365:
        return f"{hours:,} h ({days / 365.25:.1f} yr)"
    return f"{hours:,} h ({int(days):,} d)"


def _format_endurance_bar(used: int) -> str:
    clamped = max(0, min(100, used))
    filled = round(clamped / 10)
    bar = "█" * filled + "░" * (10 - filled)
    remaining = max(0, 100 - used)
    if used > 100:
        return f"[bold red]{bar} {used}% used (rated endurance exceeded)[/]"
    color = "red" if used > 80 else "yellow" if used > 50 else "green"
    return f"[{color}]{bar} {used}% used ({remaining}% remaining)[/]"


def _detect_flash_type(model: str, rotational: bool, transport: str) -> str:
    if transport == "VirtIO":
        return "Virtual Block Device"
    if transport == "eMMC":
        return "eMMC Embedded Flash"
    if rotational:
        return "Magnetic Platter (HDD)"
    upper = model.upper()
    if any(pattern in upper for pattern in QLC_PATTERNS):
        return "QLC (model inference)"
    if "TLC" in upper:
        return "TLC (model inference)"
    return "Solid-State Flash"


# =============================================================================
# Host Telemetry, Multipath Sysfs & Unified Device Discovery
# =============================================================================
def _unescape_mountinfo(token: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), token)


def _get_mount_discards() -> dict[str, str]:
    """Map device keys and mountpoint fallbacks to active discard mount options."""
    discards: dict[str, str] = {}
    content = _read_text("/proc/self/mountinfo")
    if not content:
        return discards
    for line in content.splitlines():
        fields = line.split()
        try:
            sep = fields.index("-")
        except ValueError:
            continue
        if sep < 6 or len(fields) <= sep + 3:
            continue
        mountpoint = _unescape_mountinfo(fields[4])
        source = _unescape_mountinfo(fields[sep + 2])
        options = fields[5].split(",") + fields[sep + 3].split(",")
        found = ""
        for opt in options:
            if opt == "discard" or (opt.startswith("discard=") and opt != "discard=none"):
                if len(opt) > len(found):
                    found = opt
        discards[f"mp:{mountpoint}"] = found
        keys = [fields[2], source]
        if source.startswith("/dev/"):
            keys.append(os.path.realpath(source))
        for key in keys:
            if not key:
                continue
            # Prefer specific value (e.g. discard=async) over generic discard or empty.
            if key not in discards or len(found) > len(discards[key]):
                discards[key] = found
    return discards


def collect_host_telemetry() -> HostTelemetry:
    kernel = os.uname().release
    timer_state = "unknown"
    if res := _run(["systemctl", "is-active", "fstrim.timer"], timeout=3.0):
        out = res.stdout.strip().lower()
        if out:
            timer_state = out
        elif res.returncode == 0:
            timer_state = "active"
    return HostTelemetry(
        kernel=kernel,
        fstrim_timer=timer_state,
        fstrim_active=(timer_state == "active"),
        mount_discards=_get_mount_discards(),
    )


def _parse_pcie_speed(raw: str | None) -> tuple[str, float] | None:
    if not raw:
        return None
    if match := re.search(r"(\d+(?:\.\d+)?)\s*GT/s", raw):
        token = match[1]
        if token in PCIE_SPEED_TO_GEN:
            return PCIE_SPEED_TO_GEN[token]
        with suppress(ValueError):
            val = float(token)
            return (f"{token} GT/s", val)
    return None


def _resolve_nvme_sysfs(dev_name: str) -> tuple[str | None, str | None]:
    """Return (controller_dir, pci_dir), handling Linux NVMe multipath subsystems."""
    dev_link = f"/sys/class/block/{dev_name}/device"
    if not os.path.exists(dev_link):
        return None, None
    target = os.path.realpath(dev_link)
    ctrl_dir = target
    if os.path.basename(target).startswith("nvme-subsys"):
        # Under nvme_core.multipath=Y, block/<dev>/device points to nvme-subsysN.
        with suppress(OSError):
            ctrls = [
                (0 if _read_text(os.path.join(e.path, "state")) == "live" else 1, int(e.name[4:]), e.path)
                for e in os.scandir(target)
                if re.fullmatch(r"nvme\d+", e.name)
            ]
            if ctrls:
                ctrls.sort()
                ctrl_dir = os.path.realpath(ctrls[0][2])
    pci_link = os.path.join(ctrl_dir, "device")
    pci_dir = os.path.realpath(pci_link) if os.path.exists(pci_link) else None
    return ctrl_dir, pci_dir


def _query_driver_and_pcie(dev_name: str) -> tuple[str, str | None, bool]:
    start_dir: str | None
    pci_dir: str | None = None
    if NVME_NS_RE.fullmatch(dev_name):
        ctrl_dir, pci_dir = _resolve_nvme_sysfs(dev_name)
        start_dir = pci_dir or ctrl_dir
    else:
        dev_link = f"/sys/class/block/{dev_name}/device"
        start_dir = os.path.realpath(dev_link) if os.path.exists(dev_link) else None

    driver = "Unknown"
    if start_dir:
        cursor = start_dir
        for _ in range(8):
            drv_link = os.path.join(cursor, "driver")
            if os.path.islink(drv_link):
                with suppress(OSError):
                    name = os.path.basename(os.readlink(drv_link))
                    if name not in ("sd", "sr", "scsi", "mmcblk", "nvme-subsys"):
                        driver = name
                        break
            parent = os.path.dirname(cursor)
            if parent == cursor or parent == "/":
                break
            cursor = parent

    pcie_link: str | None = None
    pcie_degraded = False
    if pci_dir:
        cur_spd = _parse_pcie_speed(_read_text(os.path.join(pci_dir, "current_link_speed")))
        max_spd = _parse_pcie_speed(_read_text(os.path.join(pci_dir, "max_link_speed")))
        cur_w = _read_int(os.path.join(pci_dir, "current_link_width"))
        max_w = _read_int(os.path.join(pci_dir, "max_link_width"))
        if cur_spd and cur_w:
            gen = f"PCIe {cur_spd[0]}" if not cur_spd[0].endswith("GT/s") else cur_spd[0]
            pcie_link = f"{gen} x{cur_w}"
            if max_spd and max_w and (cur_spd[1] < max_spd[1] or cur_w < max_w):
                pcie_degraded = True
                mgen = f"PCIe {max_spd[0]}" if not max_spd[0].endswith("GT/s") else max_spd[0]
                pcie_link = f"{pcie_link} (max {mgen} x{max_w})"
    return driver, pcie_link, pcie_degraded


def _normalize_transport(name: str, raw_tran: Any, driver: str) -> str:
    tran = str(raw_tran or "").strip().lower()
    if NVME_NS_RE.fullmatch(name) or tran == "nvme":
        return "NVMe"
    if name.startswith("mmcblk") or tran == "mmc":
        return "eMMC"
    if name.startswith(("vd", "xvd")) or driver == "virtio_blk":
        return "VirtIO"
    if tran == "usb" or driver in ("uas", "usb-storage"):
        return "USB"
    if tran == "sata":
        return "SATA"
    if tran == "sas":
        return "SAS"
    if tran in ("scsi", "fc", "iscsi"):
        return tran.upper()
    if tran == "ata" or driver == "ahci":
        return "SATA"
    return "Unknown"


def _collect_mount_summary(node: dict[str, Any]) -> str:
    seen: list[str] = []

    def walk(item: dict[str, Any]) -> None:
        for mp in item.get("mountpoints") or ():
            if mp and mp not in seen:
                seen.append(str(mp))
        for child in item.get("children") or ():
            walk(child)

    walk(node)
    if not seen:
        return "unmounted"
    if len(seen) <= 2:
        return ", ".join(seen)
    return f"{seen[0]}, {seen[1]} (+{len(seen) - 2})"


def _build_drive_info(entry: dict[str, Any]) -> DriveInfo | None:
    name = str(entry.get("name") or "")
    if not DISK_NAME_RE.fullmatch(name):
        return None
    size_bytes = int(entry.get("size") or 0)
    if size_bytes <= 0:
        return None

    # Sysfs queue/rotational is the authoritative tie-breaker; fail safe to True.
    rota_sys = _read_text(f"/sys/class/block/{name}/queue/rotational")
    if rota_sys is not None:
        rotational = rota_sys != "0"
    else:
        rotational = str(entry.get("rota", 1)).lower() not in ("0", "false")

    driver, pcie_link, pcie_degraded = _query_driver_and_pcie(name)
    transport = _normalize_transport(name, entry.get("tran"), driver)
    if transport in ("NVMe", "eMMC"):
        rotational = False

    rm_flag = str(entry.get("rm", 0)).lower() in ("1", "true")
    removable = rm_flag or transport == "USB"

    sector_size = _read_int(f"/sys/class/block/{name}/queue/logical_block_size") or int(entry.get("log-sec") or 0)
    disc_gran = _read_int(f"/sys/class/block/{name}/queue/discard_granularity")
    if disc_gran is None:
        disc_gran = int(entry.get("disc-gran") or 0)
    disc_max = _read_int(f"/sys/class/block/{name}/queue/discard_max_bytes")
    if disc_max is None:
        disc_max = int(entry.get("disc-max") or 0)

    model = str(entry.get("model") or "").strip()
    serial = str(entry.get("serial") or "").strip()
    if NVME_NS_RE.fullmatch(name):
        ctrl_dir, _ = _resolve_nvme_sysfs(name)
        if ctrl_dir:
            model = model or (_read_text(os.path.join(ctrl_dir, "model")) or "")
            serial = serial or (_read_text(os.path.join(ctrl_dir, "serial")) or "")
    if not model and transport == "eMMC":
        model = _read_text(f"/sys/class/block/{name}/device/name") or ""
    model = model or _read_text(f"/sys/class/block/{name}/device/model") or "Unknown Device"
    serial = serial or "N/A"

    return DriveInfo(
        device=f"/dev/{name}",
        name=name,
        model=model,
        serial=serial,
        size_bytes=size_bytes,
        rotational=rotational,
        transport=transport,
        removable=removable,
        sector_size=sector_size,
        discard_granularity=disc_gran,
        discard_max_bytes=disc_max,
        storage_driver=driver,
        pcie_link=pcie_link,
        pcie_degraded=pcie_degraded,
        mount_summary=_collect_mount_summary(entry),
    )


def discover_drives(*, include_removable: bool = False) -> list[DriveInfo]:
    data = _run_json([
        "lsblk", "-J", "-b", "-o",
        "NAME,TYPE,ROTA,TRAN,RM,SIZE,MODEL,SERIAL,LOG-SEC,DISC-GRAN,DISC-MAX,MOUNTPOINTS",
    ])
    if not data or not isinstance(data.get("blockdevices"), list):
        return []
    drives: list[DriveInfo] = []
    for entry in data["blockdevices"]:
        if not isinstance(entry, dict) or entry.get("type") != "disk":
            continue
        info = _build_drive_info(entry)
        if info is None:
            continue
        if info.removable and not include_removable:
            continue
        drives.append(info)
    return sorted(drives, key=lambda d: d.device)


def resolve_explicit_device(path: str) -> DriveInfo | None:
    try:
        mode = os.stat(path).st_mode
    except OSError:
        err_console.print(f"[bold red][!] Device path does not exist: {escape(path)}[/]")
        return None
    if not stat.S_ISBLK(mode):
        err_console.print(f"[bold red][!] Not a block device node: {escape(path)}[/]")
        return None
    real_path = os.path.realpath(path)
    dev_name = os.path.basename(real_path)
    if not os.path.isdir(f"/sys/block/{dev_name}"):
        err_console.print(f"[bold red][!] Target must be a whole disk, not a partition: {escape(path)}[/]")
        return None
    data = _run_json([
        "lsblk", "-J", "-b", "-o",
        "NAME,TYPE,ROTA,TRAN,RM,SIZE,MODEL,SERIAL,LOG-SEC,DISC-GRAN,DISC-MAX,MOUNTPOINTS",
        real_path,
    ])
    if data and isinstance(data.get("blockdevices"), list) and data["blockdevices"]:
        entry = data["blockdevices"][0]
        if isinstance(entry, dict):
            # Allow explicitly targeted disks even with unusual kernel names.
            size_bytes = int(entry.get("size") or 0)
            if size_bytes > 0:
                if info := _build_drive_info(entry):
                    return info
                if entry.get("type") != "disk" or dev_name.startswith(("zram", "loop", "ram")):
                    err_console.print(
                        f"[bold red][!] Target must be a physical whole disk "
                        f"(got type={escape(str(entry.get('type') or 'unknown'))}): {escape(path)}[/]"
                    )
                    return None
                driver, pcie_link, pcie_degraded = _query_driver_and_pcie(dev_name)
                rota_sys = _read_text(f"/sys/class/block/{dev_name}/queue/rotational")
                return DriveInfo(
                    device=real_path,
                    name=dev_name,
                    model=str(entry.get("model") or "Unknown Device").strip(),
                    serial=str(entry.get("serial") or "N/A").strip(),
                    size_bytes=size_bytes,
                    rotational=(rota_sys != "0") if rota_sys is not None else True,
                    transport=_normalize_transport(dev_name, entry.get("tran"), driver),
                    removable=str(entry.get("rm", 0)).lower() in ("1", "true"),
                    sector_size=_read_int(f"/sys/class/block/{dev_name}/queue/logical_block_size") or 512,
                    discard_granularity=_read_int(f"/sys/class/block/{dev_name}/queue/discard_granularity") or 0,
                    discard_max_bytes=_read_int(f"/sys/class/block/{dev_name}/queue/discard_max_bytes") or 0,
                    storage_driver=driver,
                    pcie_link=pcie_link,
                    pcie_degraded=pcie_degraded,
                    mount_summary=_collect_mount_summary(entry),
                )
    err_console.print(f"[bold red][!] Could not inspect block device metadata for {escape(real_path)}[/]")
    return None


# =============================================================================
# Partition Table, Gap Parsing & TRIM Pipeline Analysis
# =============================================================================
def _build_device_tree(device: str) -> DeviceTree:
    result: DeviceTree = {}
    data = _run_json(["lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,FSTYPE,MOUNTPOINTS,MAJ:MIN,DISC-GRAN", device])
    if not data:
        return result

    def walk(node: dict[str, Any]) -> None:
        name = str(node.get("name") or "")
        if name:
            result[name] = {
                "path": str(node.get("path") or ""),
                "type": str(node.get("type") or ""),
                "fstype": str(node.get("fstype") or ""),
                "mountpoints": [str(mp) for mp in (node.get("mountpoints") or ()) if mp],
                "maj_min": str(node.get("maj:min") or ""),
                "disc_gran": int(node.get("disc-gran") or 0),
                "children": [str(c.get("name") or "") for c in (node.get("children") or ()) if c.get("name")],
            }
        for child in node.get("children") or ():
            walk(child)

    for dev in data.get("blockdevices") or ():
        walk(dev)
    return result


def _analyze_partition_stack(
    part_name: str,
    tree: DeviceTree,
    drive: DriveInfo,
    host: HostTelemetry,
) -> tuple[str, tuple[str, ...], str, bool, bool, int, str, str, str]:
    """Traverse partition descendants to resolve inner FS, crypto, and TRIM state."""
    root = tree.get(part_name, {})
    non_swap_inner_fs = ""
    has_swap_inner_fs = False
    has_non_swap_fs = False
    has_swap = False
    mountpoints: list[str] = []
    crypto_types: set[str] = set()
    crypt_discards: list[bool] = []
    mounted_leaves: list[tuple[int, str]] = []
    all_leaf_grans: list[int] = []
    visited: set[str] = set()
    container_types = frozenset({"crypto_luks", "bitlocker", "bitlk", "lvm2_member", "linux_raid_member"})

    def walk(name: str, depth: int) -> None:
        nonlocal non_swap_inner_fs, has_swap_inner_fs, has_non_swap_fs, has_swap
        if name in visited:
            return
        visited.add(name)
        node = tree.get(name, {})
        fstype = str(node.get("fstype") or "")
        low_fs = fstype.lower()
        node_mps = [mp for mp in (node.get("mountpoints") or ()) if mp]
        real_mps = [mp for mp in node_mps if mp != "[SWAP]"]
        node_is_swap = low_fs == "swap" or (bool(node_mps) and not real_mps)

        if low_fs == "crypto_luks":
            crypto_types.add("LUKS")
        elif low_fs in {"bitlocker", "bitlk"}:
            crypto_types.add("BitLocker")
        if node.get("type") == "crypt":
            crypt_discards.append(int(node.get("disc_gran") or 0) > 0)
            if not crypto_types:
                crypto_types.add("Crypt")

        if node_is_swap:
            has_swap = True
            if depth > 0:
                has_swap_inner_fs = True
        elif fstype and low_fs not in container_types:
            has_non_swap_fs = True
            if depth > 0 and not non_swap_inner_fs:
                non_swap_inner_fs = fstype

        for mp in node_mps:
            if mp not in mountpoints:
                mountpoints.append(mp)

        children = node.get("children") or []
        if not children:
            disc_gran = int(node.get("disc_gran") or 0)
            all_leaf_grans.append(disc_gran)
            if real_mps and not node_is_swap:
                node_path = str(node.get("path") or "")
                keys = [k for k in (node.get("maj_min", ""), f"/dev/mapper/{name}", f"/dev/{name}") if k]
                if node_path:
                    keys.append(node_path)
                    with suppress(OSError):
                        keys.append(os.path.realpath(node_path))
                matched_dev = False
                leaf_opt = ""
                for key in keys:
                    if key in host.mount_discards:
                        matched_dev = True
                        opt = host.mount_discards[key]
                        if len(opt) > len(leaf_opt):
                            leaf_opt = opt
                if not matched_dev:
                    for mp in real_mps:
                        opt = host.mount_discards.get(f"mp:{mp}", "")
                        if len(opt) > len(leaf_opt):
                            leaf_opt = opt
                mounted_leaves.append((disc_gran, leaf_opt))
        for child in children:
            walk(child, depth + 1)

    walk(part_name, 0)
    inner_fs = non_swap_inner_fs or ("swap" if has_swap_inner_fs else "")
    crypto_type = "/".join(sorted(crypto_types))
    crypt_mapped = bool(crypt_discards)
    allow_discards = crypt_mapped and all(crypt_discards)
    if mounted_leaves:
        leaf_disc_gran = min(gran for gran, _ in mounted_leaves)
    elif all_leaf_grans:
        leaf_disc_gran = min(all_leaf_grans)
    else:
        leaf_disc_gran = int(root.get("disc_gran") or 0)

    all_mount_discard = bool(mounted_leaves) and all(bool(opt) for _, opt in mounted_leaves)
    discard_opt = max((opt for _, opt in mounted_leaves), key=len, default="")
    is_swap = has_swap and not has_non_swap_fs and not mounted_leaves

    # Determine holistic end-to-end TRIM pipeline status.
    if drive.rotational:
        trim_status, trim_state = "N/A (HDD)", "neutral"
    elif drive.discard_max_bytes <= 0:
        trim_status, trim_state = "Unsupported by hardware", "neutral"
    elif is_swap:
        trim_status, trim_state = "N/A (Swap)", "neutral"
    elif crypto_type and not crypt_mapped:
        trim_status, trim_state = "Locked (unmapped)", "neutral"
    elif crypto_type and not allow_discards:
        trim_status, trim_state = f"Blocked at {crypto_type} layer", "warn"
    elif not mounted_leaves:
        trim_status, trim_state = "Unmounted", "neutral"
    elif leaf_disc_gran <= 0:
        trim_status, trim_state = "Blocked by intermediate layer", "warn"
    elif all_mount_discard:
        trim_status, trim_state = f"Active ({discard_opt})", "ok"
    elif host.fstrim_active:
        trim_status, trim_state = "Active (fstrim.timer)", "ok"
    elif host.fstrim_timer == "unknown":
        if discard_opt:
            trim_status, trim_state = f"Partial ({discard_opt}); fstrim unknown", "neutral"
        else:
            trim_status, trim_state = "Unknown (no systemd)", "neutral"
    elif discard_opt:
        trim_status, trim_state = f"Partial ({discard_opt}); enable fstrim.timer", "warn"
    else:
        trim_status, trim_state = "Inactive (enable fstrim.timer)", "warn"

    return (
        inner_fs, tuple(mountpoints), crypto_type, crypt_mapped,
        allow_discards, leaf_disc_gran, discard_opt, trim_status, trim_state,
    )


def _compute_gpt_gaps(pt_json: dict[str, Any], total_sectors: int, sector_size: int) -> list[SectorRange]:
    """Compute GPT free extents strictly within usable LBAs (excluding headers)."""
    pt = pt_json["partitiontable"]
    if pt.get("label") != "gpt" or pt.get("unit") != "sectors":
        raise ValueError("GPT with sector units required")
    if int(pt.get("sectorsize", 0)) != sector_size:
        raise ValueError("Partition table and device sector sizes differ")
    first, last = int(pt["firstlba"]), int(pt["lastlba"])
    if not 0 < first <= last < total_sectors:
        raise ValueError("Invalid GPT usable LBA bounds")
    minimum = (1024 * 1024 + sector_size - 1) // sector_size
    gaps: list[SectorRange] = []
    cursor = first
    for part in sorted(pt.get("partitions", []), key=lambda p: int(p["start"])):
        start, size = int(part["start"]), int(part["size"])
        end = start + size - 1
        if size <= 0 or start < cursor or end > last:
            raise ValueError("Overlapping or out-of-bounds GPT partition")
        if start - cursor >= minimum:
            gaps.append((cursor, start - 1))
        cursor = end + 1
    if last - cursor + 1 >= minimum:
        gaps.append((cursor, last))
    return gaps


def _compute_mbr_gaps(device: str, total_sectors: int, sector_size: int) -> list[SectorRange]:
    """Delegate MBR free-extent discovery to libfdisk for EBR reservation safety."""
    res = _run(["sfdisk", "--list-free", "--color=never", device])
    if res is None or res.returncode != 0:
        raise ValueError("Cannot read MBR free extents")
    minimum = (1024 * 1024 + sector_size - 1) // sector_size
    gaps: list[SectorRange] = []
    for line in res.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 3 and all(f.isdecimal() for f in fields[:3]):
            start, end, count = map(int, fields[:3])
            if not 0 < start <= end < total_sectors or count != end - start + 1:
                raise ValueError("Invalid MBR free extent")
            if count >= minimum:
                gaps.append((start, end))
    return gaps


def parse_partition_table(drive: DriveInfo, host: HostTelemetry) -> DiskLayout | None:
    """Parse partition layout and verified free ranges; malformed metadata returns None."""
    try:
        return _parse_partition_table(drive, host)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as err:
        err_console.print(f"[red]Cannot parse partition layout for {escape(drive.device)}: {escape(str(err))}[/]")
        return None


def _parse_partition_table(drive: DriveInfo, host: HostTelemetry) -> DiskLayout | None:
    if not shutil.which("sfdisk"):
        err_console.print("[red]sfdisk not found. Install util-linux.[/]")
        return None
    sector_size = drive.sector_size
    if sector_size <= 0:
        return None
    raw_sectors = _read_int(f"/sys/class/block/{drive.name}/size")
    total_sectors = (raw_sectors * 512) // sector_size if raw_sectors else drive.size_bytes // sector_size
    if total_sectors <= 0:
        return None

    pt_res = _run(["sfdisk", "--json", drive.device])
    if pt_res is None or pt_res.returncode < 0:
        raise ValueError("sfdisk failed or timed out")

    pt_data: dict[str, Any] | None = None
    if pt_res.returncode == 0:
        try:
            parsed = json.loads(pt_res.stdout)
        except ValueError as err:
            raise ValueError("sfdisk returned malformed JSON") from err
        if not isinstance(parsed, dict):
            raise ValueError("sfdisk returned unexpected JSON payload")
        pt_data = parsed
    elif "does not contain a recognized partition table" not in pt_res.stderr.lower():
        detail = pt_res.stderr.strip() or f"exit status {pt_res.returncode}"
        raise ValueError(f"sfdisk failed: {detail}")

    tree = _build_device_tree(drive.device)

    if not pt_data or not pt_data.get("partitiontable"):
        root = tree.get(drive.name, {})
        fstype = str(root.get("fstype") or "")
        parts: list[PartitionInfo] = []
        if fstype:
            inner_fs, mps, crypto, mapped, allow_d, leaf_g, d_opt, t_stat, t_state = _analyze_partition_stack(
                drive.name, tree, drive, host
            )
            parts.append(PartitionInfo(
                name=drive.name, start_sector=0, end_sector=total_sectors - 1,
                size_sectors=total_sectors, fs_type=fstype, inner_fs_type=inner_fs,
                mountpoints=mps, crypto_type=crypto, crypt_mapped=mapped,
                allow_discards=allow_d, leaf_disc_gran=leaf_g, discard_option=d_opt,
                trim_status=t_stat, trim_state=t_state,
            ))
        return DiskLayout(
            device=drive.device, total_sectors=total_sectors, sector_size=sector_size,
            label="none", partitions=tuple(parts), unallocated_gaps=(),
            discard_granularity=drive.discard_granularity, discard_max_bytes=drive.discard_max_bytes,
        )

    pt = pt_data["partitiontable"]
    label = str(pt.get("label") or "unknown")
    if label == "gpt":
        gaps = _compute_gpt_gaps(pt_data, total_sectors, sector_size)
    elif label == "dos" and pt.get("unit") == "sectors" and int(pt.get("sectorsize", 0)) == sector_size:
        gaps = _compute_mbr_gaps(drive.device, total_sectors, sector_size)
    else:
        raise ValueError(f"Unsupported partition table format: {label}")

    partitions: list[PartitionInfo] = []
    for part in pt.get("partitions", []):
        node_str = str(part.get("node") or "")
        name = node_str.rsplit("/", 1)[-1] if node_str else ""
        start, size = int(part["start"]), int(part["size"])
        if start < 0 or size <= 0 or start + size > total_sectors:
            raise ValueError("Invalid partition sector extent")

        part_type = str(part.get("type") or "").strip().lower()
        is_ext = label == "dos" and part_type in EXTENDED_MBR_TYPES
        node = tree.get(name, {}) if name else {}
        fs_type = "extended" if is_ext else (str(node.get("fstype") or "") or "unknown")
        if is_ext or not name:
            inner_fs, mps, crypto, mapped, allow_d, leaf_g, d_opt, t_stat, t_state = (
                "", (), "", False, False, 0, "", "N/A", "neutral"
            )
        else:
            inner_fs, mps, crypto, mapped, allow_d, leaf_g, d_opt, t_stat, t_state = _analyze_partition_stack(
                name, tree, drive, host
            )

        partitions.append(PartitionInfo(
            name=name or f"part@{start}", start_sector=start, end_sector=start + size - 1,
            size_sectors=size, fs_type=fs_type, inner_fs_type=inner_fs, mountpoints=mps,
            crypto_type=crypto, crypt_mapped=mapped, allow_discards=allow_d,
            leaf_disc_gran=leaf_g, discard_option=d_opt, is_extended_container=is_ext,
            trim_status=t_stat, trim_state=t_state,
        ))

    # Exclude free extents inside MBR extended containers (EBR metadata lives there).
    if label == "dos":
        gaps = [
            (s, e) for s, e in gaps
            if not any(s <= p.end_sector and e >= p.start_sector for p in partitions)
        ]

    return DiskLayout(
        device=drive.device, total_sectors=total_sectors, sector_size=sector_size,
        label=label, partitions=tuple(partitions), unallocated_gaps=tuple(gaps),
        discard_granularity=drive.discard_granularity, discard_max_bytes=drive.discard_max_bytes,
    )


# =============================================================================
# SMART & Hardware Health Telemetry (NVMe, SATA/ATA, SCSI/SAS, eMMC, VirtIO)
# =============================================================================
def _nvme_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, dict) and "value" in val:
        return _nvme_int(val["value"])
    if isinstance(val, str):
        with suppress(ValueError):
            return int(val, 0)
    return None


def _decode_nvme_crit_flags(mask: int | None) -> tuple[str, ...]:
    if not mask:
        return ()
    return tuple(desc for bit, desc in NVME_CRIT_BITS.items() if mask & bit)


def _valid_temp_threshold(val: int | None) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and 20 <= val <= 125:
        return val
    return None


def _read_nvme_hwmon_thresholds(ctrl_dir: str | None) -> tuple[int | None, int | None]:
    if not ctrl_dir:
        return None, None
    hwmon_root = os.path.join(ctrl_dir, "hwmon")
    with suppress(OSError):
        for hwmon_dir in sorted(e.path for e in os.scandir(hwmon_root) if e.name.startswith("hwmon")):
            raw_warn = _read_int(os.path.join(hwmon_dir, "temp1_max"))
            raw_crit = _read_int(os.path.join(hwmon_dir, "temp1_crit"))
            warn_c = _valid_temp_threshold(round(raw_warn / 1000)) if raw_warn is not None else None
            crit_c = _valid_temp_threshold(round(raw_crit / 1000)) if raw_crit is not None else None
            if warn_c is not None or crit_c is not None:
                return warn_c, crit_c
    return None, None


def _query_nvme_smart(drive: DriveInfo) -> SmartReport | None:
    if not NVME_NS_RE.fullmatch(drive.name) or not shutil.which("nvme"):
        return None
    log = _run_json(["nvme", "-o", "json", "--output-format-version=2", "log", "smart", drive.device], timeout=10.0)
    if not log:
        return None

    ctrl_dir, _ = _resolve_nvme_sysfs(drive.name)
    model = (_read_text(os.path.join(ctrl_dir, "model")) if ctrl_dir else None) or drive.model
    serial = (_read_text(os.path.join(ctrl_dir, "serial")) if ctrl_dir else None) or drive.serial
    firmware = (_read_text(os.path.join(ctrl_dir, "firmware_rev")) if ctrl_dir else None) or "N/A"
    temp_warn_c, temp_crit_c = _read_nvme_hwmon_thresholds(ctrl_dir)

    if firmware == "N/A" or serial == "N/A":
        if ident := _run_json(["nvme", "-o", "json", "--output-format-version=2", "id", "ctrl", drive.device], timeout=8.0):
            model = str(ident.get("mn") or model).strip()
            serial = str(ident.get("sn") or serial).strip()
            firmware = str(ident.get("fr") or firmware).strip()
            if temp_warn_c is None and (wct := _nvme_int(ident.get("wctemp"))) and wct > 0:
                temp_warn_c = _valid_temp_threshold(round(wct - 273.15))
            if temp_crit_c is None and (cct := _nvme_int(ident.get("cctemp"))) and cct > 0:
                temp_crit_c = _valid_temp_threshold(round(cct - 273.15))

    kelvin = _nvme_int(log.get("temperature"))
    temp_c = round(kelvin - 273.15) if kelvin and kelvin > 0 else None
    crit = _nvme_int(log.get("critical_warning"))
    duw = _nvme_int(log.get("data_units_written"))
    dur = _nvme_int(log.get("data_units_read"))

    return SmartReport(
        device=drive.device,
        interface="NVMe",
        model=model,
        serial=serial,
        firmware=firmware,
        flash_type=_detect_flash_type(model, False, "NVMe"),
        health_passed=(crit == 0) if crit is not None else None,
        critical_warning=crit,
        critical_warning_flags=_decode_nvme_crit_flags(crit),
        temp_c=temp_c,
        temp_warn_c=temp_warn_c,
        temp_crit_c=temp_crit_c,
        percentage_used=_nvme_int(log.get("percent_used")),
        available_spare=_nvme_int(log.get("avail_spare")),
        available_spare_thresh=_nvme_int(log.get("spare_thresh")),
        tb_written=round(duw * 512_000 / 1e12, 2) if duw is not None and duw >= 0 else None,
        tb_read=round(dur * 512_000 / 1e12, 2) if dur is not None and dur >= 0 else None,
        power_on_hours=_nvme_int(log.get("power_on_hours")),
        power_cycles=_nvme_int(log.get("power_cycles")),
        unsafe_shutdowns=_nvme_int(log.get("unsafe_shutdowns")),
        media_errors=_nvme_int(log.get("media_errors")),
        error_log_entries=_nvme_int(log.get("num_err_log_entries")),
    )


def _query_emmc_health(drive: DriveInfo) -> SmartReport:
    dev_dir = f"/sys/class/block/{drive.name}/device"
    fw = _read_text(os.path.join(dev_dir, "fwrev")) or "N/A"
    serial = _read_text(os.path.join(dev_dir, "serial")) or drive.serial
    pre_eol = _read_int(os.path.join(dev_dir, "pre_eol_info"), base=0)
    life_raw = _read_text(os.path.join(dev_dir, "life_time"))

    pct_used: int | None = None
    if life_raw:
        # eMMC EXT_CSD[268..269]: 0x01=0-10% .. 0x0a=90-100%, 0x0b=>100%.
        vals: list[int] = []
        for tok in life_raw.split():
            with suppress(ValueError):
                v = int(tok, 0)
                if 1 <= v <= 11:
                    vals.append(min(105, v * 10))
        if vals:
            pct_used = max(vals)

    eol_str = EMMC_EOL_LABELS.get(pre_eol or 0, "")
    available = pct_used is not None or bool(eol_str)
    return SmartReport(
        device=drive.device,
        interface="eMMC",
        model=drive.model,
        serial=serial,
        firmware=fw,
        flash_type="eMMC Embedded Flash",
        available=available,
        unavailable_reason="" if available else "eMMC sysfs life_time/pre_eol_info unavailable",
        health_passed=(pre_eol != 3) if pre_eol in (1, 2, 3) else None,
        percentage_used=pct_used,
        emmc_eol=eol_str,
    )


def _extract_ata_dev_stats(data: dict[str, Any], sector_size: int, rotational: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    stats = data.get("ata_device_statistics")
    if not isinstance(stats, dict):
        return out
    lba_bytes = sector_size if sector_size > 0 else 512
    for page in stats.get("pages") or ():
        for entry in page.get("table") or ():
            if not isinstance(entry, dict):
                continue
            flags = entry.get("flags") or {}
            if isinstance(flags, dict) and not flags.get("valid", True):
                continue
            name = str(entry.get("name") or "").strip().lower()
            val = entry.get("value")
            if not isinstance(val, int) or val < 0:
                continue
            if not rotational and name == "percentage used endurance indicator":
                out["percentage_used"] = val
            elif name == "logical sectors written":
                out["tb_written"] = round(val * lba_bytes / 1e12, 2)
            elif name == "logical sectors read":
                out["tb_read"] = round(val * lba_bytes / 1e12, 2)
    return out


def _extract_ata_attrs(ata: dict[str, Any], sector_size: int, rotational: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    lba_bytes = sector_size if sector_size > 0 else 512
    uncorr_sum = 0
    uncorr_seen = False

    for attr in ata.get("table") or ():
        if not isinstance(attr, dict):
            continue
        if str(attr.get("when_failed") or "").lower() == "now":
            out["pre_fail_active"] = True
        name = str(attr.get("name") or "")
        low = name.lower()
        upper = name.upper()
        norm_val = attr.get("value")
        raw_val = (attr.get("raw") or {}).get("value")

        if not rotational and "percentage_used" not in out:
            if low in ATA_WEAR_REMAIN_NAMES and isinstance(norm_val, int) and 0 <= norm_val <= 100:
                out["percentage_used"] = 100 - norm_val
            elif low in ATA_WEAR_USED_NAMES and isinstance(raw_val, int) and raw_val >= 0:
                out["percentage_used"] = raw_val

        if "tb_written" not in out and upper in ATA_TBW_UNITS and isinstance(raw_val, int) and raw_val >= 0:
            unit = ATA_TBW_UNITS[upper] or lba_bytes
            out["tb_written"] = round(raw_val * unit / 1e12, 2)

        if "unsafe_shutdowns" not in out and low in ATA_UNSAFE_SHUTDOWN_NAMES and isinstance(raw_val, int) and raw_val >= 0:
            out["unsafe_shutdowns"] = raw_val

        if isinstance(raw_val, int) and raw_val >= 0:
            if low == "reallocated_sector_ct":
                out["reallocated_sectors"] = raw_val
            elif low == "current_pending_sector":
                out["pending_sectors"] = raw_val
            elif low in {"offline_uncorrectable", "reported_uncorrect"}:
                uncorr_sum += raw_val
                uncorr_seen = True
            elif low == "udma_crc_error_count":
                out["crc_errors"] = raw_val

    if uncorr_seen:
        out["uncorrectable_sectors"] = uncorr_sum
    return out


def _query_smartctl(drive: DriveInfo) -> SmartReport | None:
    if not shutil.which("smartctl"):
        return None
    attempts = [["smartctl", "-x", "--json", drive.device]]
    if drive.name.startswith("sd"):
        attempts.append(["smartctl", "-x", "--json", "-d", "sat", drive.device])

    payload_keys = (
        "ata_smart_attributes", "ata_device_statistics", "nvme_smart_health_information_log",
        "scsi_grown_defect_list", "scsi_error_counter_log", "smart_status",
    )
    data: dict[str, Any] | None = None
    for cmd in attempts:
        cand = _run_json(cmd, timeout=10.0, smartctl=True)
        if cand and any(k in cand for k in payload_keys):
            data = cand
            break
    if not data:
        return None

    protocol = str((data.get("device") or {}).get("protocol") or drive.transport)
    interface = f"{protocol} (HDD)" if drive.rotational else protocol
    model = str(data.get("model_name") or data.get("scsi_model_name") or drive.model).strip()
    serial = str(data.get("serial_number") or drive.serial).strip()
    firmware = str(data.get("firmware_version") or "N/A").strip()

    temp_obj = data.get("temperature")
    if not isinstance(temp_obj, dict):
        temp_obj = {}
    temp_cur = temp_obj.get("current")
    temp_c = round(float(temp_cur)) if isinstance(temp_cur, (int, float)) and not isinstance(temp_cur, bool) else None
    temp_warn_c = _valid_temp_threshold(temp_obj.get("op_limit_max"))
    temp_crit_c: int | None = None
    for key in ("critical_limit_max", "limit_max", "drive_trip"):
        if valid_crit := _valid_temp_threshold(temp_obj.get(key)):
            temp_crit_c = valid_crit
            break

    hours = (data.get("power_on_time") or {}).get("hours")
    cycles = data.get("power_cycle_count")
    passed = (data.get("smart_status") or {}).get("passed")
    exit_status = int((data.get("smartctl") or {}).get("exit_status", 0))

    fields: dict[str, Any] = {
        "health_passed": passed if isinstance(passed, bool) else None,
        "smartctl_status": exit_status,
        "temp_c": temp_c,
        "temp_warn_c": temp_warn_c,
        "temp_crit_c": temp_crit_c,
        "power_on_hours": hours if isinstance(hours, int) and not isinstance(hours, bool) else None,
        "power_cycles": cycles if isinstance(cycles, int) and not isinstance(cycles, bool) else None,
    }

    if nvme := data.get("nvme_smart_health_information_log"):
        crit = _nvme_int(nvme.get("critical_warning"))
        fields["critical_warning"] = crit
        fields["critical_warning_flags"] = _decode_nvme_crit_flags(crit)
        fields["percentage_used"] = _nvme_int(nvme.get("percentage_used"))
        fields["available_spare"] = _nvme_int(nvme.get("available_spare"))
        fields["available_spare_thresh"] = _nvme_int(nvme.get("available_spare_threshold"))
        fields["unsafe_shutdowns"] = _nvme_int(nvme.get("unsafe_shutdowns"))
        fields["media_errors"] = _nvme_int(nvme.get("media_errors"))
        fields["error_log_entries"] = _nvme_int(nvme.get("num_err_log_entries"))
        if (poh := _nvme_int(nvme.get("power_on_hours"))) is not None:
            fields["power_on_hours"] = poh
        if (pc := _nvme_int(nvme.get("power_cycles"))) is not None:
            fields["power_cycles"] = pc
        if (duw := _nvme_int(nvme.get("data_units_written"))) is not None and duw >= 0:
            fields["tb_written"] = round(duw * 512_000 / 1e12, 2)
        if (dur := _nvme_int(nvme.get("data_units_read"))) is not None and dur >= 0:
            fields["tb_read"] = round(dur * 512_000 / 1e12, 2)
    else:
        lba_size = int(data.get("logical_block_size") or drive.sector_size or 512)
        if "ata_device_statistics" in data:
            fields.update(_extract_ata_dev_stats(data, lba_size, drive.rotational))
        if isinstance(data.get("endurance_used"), int) and not drive.rotational and "percentage_used" not in fields:
            fields["percentage_used"] = data["endurance_used"]
        if isinstance(data.get("spare_available"), int):
            fields["available_spare"] = data["spare_available"]
        if ata := data.get("ata_smart_attributes"):
            for k, v in _extract_ata_attrs(ata, lba_size, drive.rotational).items():
                fields.setdefault(k, v)
        if isinstance(data.get("scsi_percentage_used_endurance_indicator"), int) and not drive.rotational:
            fields.setdefault("percentage_used", data["scsi_percentage_used_endurance_indicator"])
        if isinstance(data.get("scsi_grown_defect_list"), int):
            fields["media_errors"] = data["scsi_grown_defect_list"]
        if isinstance(scsi_err := data.get("scsi_error_counter_log"), dict):
            uncorr = sum(
                int((scsi_err.get(sec) or {}).get("total_uncorrected_errors") or 0)
                for sec in ("read", "write", "verify")
                if isinstance(scsi_err.get(sec), dict)
            )
            if uncorr > 0:
                fields["uncorrectable_sectors"] = uncorr

    return SmartReport(
        device=drive.device,
        interface=interface,
        model=model,
        serial=serial,
        firmware=firmware,
        flash_type=_detect_flash_type(model, drive.rotational, drive.transport),
        **fields,
    )


def query_smart_telemetry(drive: DriveInfo) -> SmartReport:
    if drive.transport == "VirtIO":
        return SmartReport(
            device=drive.device, interface="VirtIO", model=drive.model, serial=drive.serial,
            flash_type="Virtual Block Device", available=False,
            unavailable_reason="Virtual disk (SMART telemetry not exposed by hypervisor)",
        )
    if drive.transport == "eMMC":
        return _query_emmc_health(drive)

    if NVME_NS_RE.fullmatch(drive.name):
        try:
            if report := _query_nvme_smart(drive):
                return report
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as err:
            err_console.print(f"[yellow]NVMe JSON parse fallback for {escape(drive.device)}: {escape(str(err))}[/]")

    try:
        if report := _query_smartctl(drive):
            return report
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as err:
        err_console.print(f"[yellow]smartctl parse failed for {escape(drive.device)}: {escape(str(err))}[/]")

    if not shutil.which("smartctl") and not (NVME_NS_RE.fullmatch(drive.name) and shutil.which("nvme")):
        reason = "Neither smartctl nor nvme-cli is installed"
    elif drive.transport == "USB":
        reason = "USB bridge does not support standard SAT/NVMe SMART passthrough"
    else:
        reason = "Device did not respond with readable SMART data"
    return SmartReport(
        device=drive.device,
        interface=drive.media_label,
        model=drive.model,
        serial=drive.serial,
        flash_type=_detect_flash_type(drive.model, drive.rotational, drive.transport),
        available=False,
        unavailable_reason=reason,
    )


# =============================================================================
# Sector Content Sampling & Discard Engine
# =============================================================================
def scan_unallocated_regions(
    dev_path: str,
    gaps: tuple[SectorRange, ...],
    sector_size: int = 512,
    total_samples: int = 500,
) -> float | None:
    """Return the sampled nonzero/non-FF fraction; I/O failure returns None."""
    if sector_size <= 0 or total_samples <= 0:
        raise ValueError("Sector size and sample budget must be positive")
    valid = [(s, e) for s, e in gaps if 0 <= s <= e]
    total = sum(e - s + 1 for s, e in valid)
    if not total:
        return None
    samples = min(total_samples, total)
    dirty = 0
    zero_block, ff_block = bytes(4096), b"\xff" * 4096
    try:
        fd = os.open(dev_path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            gap_idx = 0
            base = 0
            for idx in range(samples):
                # Stratified midpoint sampling weighted across the union of gaps.
                pos = (2 * idx + 1) * total // (2 * samples)
                start, end = valid[gap_idx]
                while pos >= base + end - start + 1:
                    base += end - start + 1
                    gap_idx += 1
                    start, end = valid[gap_idx]
                sector = start + pos - base
                length = min(4096, (end - sector + 1) * sector_size)
                block = os.pread(fd, length, sector * sector_size)
                if len(block) != length:
                    raise OSError(f"Short read at sector {sector}: {len(block)}/{length} bytes")
                dirty += not (zero_block.startswith(block) or ff_block.startswith(block))
        finally:
            os.close(fd)
    except OSError as err:
        err_console.print(f"[red]Sector scan failed for {escape(dev_path)}: {escape(str(err))}[/]")
        return None
    return dirty / samples


def _discard_alignments(sector_size: int, disc_granularity: int) -> tuple[int, int]:
    """Return (hardware_align, policy_align >= 4 MiB) without non-power-of-2 LCM blowup."""
    hw_align = lcm(sector_size, max(1, disc_granularity))
    if DISCARD_ALIGNMENT_BYTES % hw_align == 0:
        policy_align = DISCARD_ALIGNMENT_BYTES
    else:
        policy_align = ((DISCARD_ALIGNMENT_BYTES + hw_align - 1) // hw_align) * hw_align
    return hw_align, policy_align


def align_gap_inward(gap: SectorRange, sector_size: int, disc_granularity: int) -> SectorRange | None:
    if sector_size <= 0 or gap[0] < 0 or gap[1] < gap[0]:
        return None
    _, align = _discard_alignments(sector_size, disc_granularity)
    start_b = ((gap[0] * sector_size + DISCARD_ALIGNMENT_BYTES + align - 1) // align) * align
    end_limit = (gap[1] + 1) * sector_size - DISCARD_ALIGNMENT_BYTES
    if end_limit <= start_b:
        return None
    end_b = (end_limit // align) * align
    return (start_b // sector_size, end_b // sector_size - 1) if end_b > start_b else None


def plan_discards(layout: DiskLayout, drive: DriveInfo, *, force: bool = True) -> list[list[str]]:
    if layout.sector_size <= 0 or layout.total_sectors <= 0:
        raise ValueError("Disk capacity and sector size must be positive")
    if drive.rotational or layout.discard_max_bytes <= 0 or not layout.unallocated_gaps:
        return []
    hw_align, _ = _discard_alignments(layout.sector_size, layout.discard_granularity)
    if hw_align > DEFAULT_MAX_DISCARD_CHUNK or hw_align > layout.discard_max_bytes:
        return []
    # Align --step to hardware discard granularity so intermediate chunk bounds stay aligned.
    step = (min(layout.discard_max_bytes, DEFAULT_MAX_DISCARD_CHUNK) // hw_align) * hw_align
    if step <= 0:
        return []

    commands: list[list[str]] = []
    prev_end = -1
    for gap in sorted(layout.unallocated_gaps):
        if not prev_end < gap[0] <= gap[1] < layout.total_sectors:
            raise ValueError("Invalid, overlapping, or out-of-bounds free extents")
        prev_end = gap[1]
        aligned = align_gap_inward(gap, layout.sector_size, layout.discard_granularity)
        if aligned is None:
            continue
        start, end = aligned
        if end >= layout.total_sectors or any(
            start <= p.end_sector and end >= p.start_sector for p in layout.partitions
        ):
            raise ValueError("Planned discard extent overlaps a partition or exceeds disk")
        args = ["blkdiscard"]
        if force:
            args.append("--force")
        args.extend([
            "--offset", str(start * layout.sector_size),
            "--length", str((end - start + 1) * layout.sector_size),
            "--step", str(step),
            layout.device,
        ])
        commands.append(args)
    return commands


def format_discard_commands(commands: list[list[str]], *, include_sudo: bool) -> tuple[str, ...]:
    prefix = ["sudo"] if include_sudo else []
    return tuple(shlex.join([*prefix, *cmd]) for cmd in commands)


def _verify_kernel_partitions(dev_name: str, commands: list[list[str]]) -> None:
    """Confirm no planned byte range overlaps any kernel-active partition table entry."""
    sys_disk = f"/sys/class/block/{dev_name}"
    with os.scandir(sys_disk) as entries:
        part_paths = [e.path for e in entries if os.path.isfile(f"{e.path}/partition")]
    for path in part_paths:
        raw_start = _read_int(f"{path}/start")
        raw_size = _read_int(f"{path}/size")
        if raw_start is None or raw_start < 0 or raw_size is None or raw_size <= 0:
            raise ValueError(f"Cannot read kernel partition bounds under {path}")
        start, size = raw_start * 512, raw_size * 512
        for args in commands:
            offset = int(args[args.index("--offset") + 1])
            length = int(args[args.index("--length") + 1])
            if offset < start + size and offset + length > start:
                raise ValueError("Planned discard overlaps a kernel-exposed partition")


def confirm_and_execute_discards(
    drive: DriveInfo,
    layout: DiskLayout,
    host: HostTelemetry,
    scan_ratio: float | None,
    *,
    assume_yes: bool,
) -> tuple[bool, bool, tuple[str, ...]]:
    """Return (executed_ok, hard_failure, executed_commands). Prompts before destructive blkdiscard."""
    if not shutil.which("blkdiscard"):
        err_console.print("[red]blkdiscard not found. Install util-linux.[/]")
        return False, True, ()
    try:
        commands = plan_discards(layout, drive, force=True)
    except ValueError as err:
        err_console.print(f"[red]Discard plan rejected for {escape(drive.device)}: {escape(str(err))}[/]")
        return False, True, ()
    if not commands:
        err_console.print(f"[dim]{escape(drive.device)}: no aligned free extents (>= 4 MiB margin) to discard.[/]")
        return False, False, ()

    total_bytes = sum(int(c[c.index("--length") + 1]) for c in commands)
    if not assume_yes:
        if not sys.stdin.isatty():
            err_console.print(
                f"[bold red][x] Refusing live discard on {escape(drive.device)} in non-interactive session without --yes.[/]"
            )
            return False, True, ()
        lines = [
            f"[bold]Target:[/]  {escape(drive.device)} ({escape(drive.model)} | S/N: {escape(drive.serial)})",
            f"[bold]Action:[/]  Discard [bold yellow]{_format_bytes(total_bytes)}[/] across {len(commands)} aligned unallocated extent(s).",
            "[dim]Note: --force is required by blkdiscard whenever a disk has mounted partitions; ranges are strictly outside all partitions with a 4 MiB margin.[/]",
        ]
        if scan_ratio == 0.0:
            lines.append("[yellow]Note: Sampled blocks were all zero/0xFF (may already be trimmed, though FTL deallocation is not guaranteed).[/]")
        for cmd in commands:
            lines.append(f"  [cyan]{escape(shlex.join(cmd))}[/]")
        err_console.print(Panel("\n".join(lines), title="[bold yellow]Confirm Live Discard[/]", border_style="yellow", width=_panel_width()))
        try:
            answer = err_console.input("[bold yellow]Proceed with discard on this drive? [y/N]: [/]").strip().lower()
        except (KeyboardInterrupt, EOFError):
            err_console.print("[yellow]Discard cancelled.[/]")
            return False, False, ()
        if answer not in ("y", "yes"):
            err_console.print(f"[dim]Skipped live discard on {escape(drive.device)}.[/]")
            return False, False, ()

    # Revalidate physical disk geometry right before executing.
    current = parse_partition_table(drive, host)
    if current is None or current.geometry_key() != layout.geometry_key():
        err_console.print(f"[red]Partition geometry changed on {escape(drive.device)}; discard aborted.[/]")
        return False, True, ()
    try:
        commands = plan_discards(current, drive, force=True)
        _verify_kernel_partitions(drive.name, commands)
    except (OSError, ValueError) as err:
        err_console.print(f"[red]Discard safety check failed for {escape(drive.device)}: {escape(str(err))}[/]")
        return False, True, ()

    for args in commands:
        err_console.print(f"[dim]Running: {escape(shlex.join(args))}[/]")
        result = _run(args, timeout=None)
        if result is None or result.returncode != 0:
            if result is not None and result.returncode == 2:
                detail = "device reported discard unsupported (exit status 2)"
            elif result is None:
                detail = "command failed to start"
            else:
                detail = result.stderr.strip() or f"exit status {result.returncode}"
            err_console.print(f"[red]Discard failed on {escape(drive.device)}: {escape(detail)}[/]")
            return False, True, ()

    err_console.print(f"[green]Discard completed on {escape(drive.device)} ({_format_bytes(total_bytes)} across {len(commands)} extent(s)).[/]")
    return True, False, format_discard_commands(commands, include_sudo=False)


# =============================================================================
# Actionable Evaluation & Plain-Language Findings Engine
# =============================================================================
def _temp_thresholds(smart: SmartReport, drive: DriveInfo) -> tuple[int, int]:
    default_warn = 50 if drive.rotational else 70
    default_crit = 60 if drive.rotational else 80
    if smart.temp_warn_c is not None and smart.temp_crit_c is not None:
        return smart.temp_warn_c, max(smart.temp_crit_c, smart.temp_warn_c)
    if smart.temp_warn_c is not None:
        return smart.temp_warn_c, max(default_crit, smart.temp_warn_c + 5)
    if smart.temp_crit_c is not None:
        return min(default_warn, smart.temp_crit_c - 5), smart.temp_crit_c
    return default_warn, default_crit


def evaluate_drive(
    drive: DriveInfo,
    layout: DiskLayout | None,
    smart: SmartReport,
    host: HostTelemetry,
    scan_ratio: float | None,
    discard_executed: bool,
) -> tuple[str, tuple[Finding, ...]]:
    findings: list[Finding] = []
    severity_rank = {"ok": 0, "info": 1, "warning": 2, "critical": 3}
    worst = "ok"

    def add(sev: str, msg: str, action: str = "") -> None:
        nonlocal worst
        findings.append(Finding(sev, msg, action))
        if severity_rank[sev] > severity_rank[worst]:
            worst = sev

    # 1. SMART availability & critical hardware signals
    if not smart.available:
        if drive.transport == "VirtIO":
            return "VIRTUAL", (Finding("info", smart.unavailable_reason, "Monitor underlying host storage from the hypervisor."),)
        add(
            "warning",
            f"SMART telemetry unavailable: {smart.unavailable_reason}.",
            "Check enclosure SMART support or run `smartctl -x` with an explicit `-d` device type."
            if drive.transport == "USB" else "Verify `smartmontools` / `nvme-cli` installation and drive health.",
        )
    else:
        if smart.health_passed is False or smart.pre_fail_active or (smart.smartctl_status or 0) & 24:
            add("critical", "Drive reported SMART health failure or failing pre-fail attribute.", "Back up critical data immediately and plan drive replacement.")
        for flag in smart.critical_warning_flags:
            add("critical", f"NVMe critical warning active: {flag}.", "Back up data immediately and inspect `nvme log smart` / `nvme log error`.")
        if smart.emmc_eol.startswith("Urgent"):
            add("critical", f"eMMC end-of-life status: {smart.emmc_eol}.", "Back up data and plan hardware replacement.")
        elif smart.emmc_eol.startswith("Warning"):
            add("warning", f"eMMC reserved block consumption elevated: {smart.emmc_eol}.", "Monitor wear regularly and keep backups current.")

        if (smart.pending_sectors or 0) > 0:
            add("critical", f"{smart.pending_sectors:,} current pending sector(s) awaiting remapping.", "Back up important data now and run an extended SMART self-test.")
        if (smart.uncorrectable_sectors or 0) > 0:
            add("critical", f"{smart.uncorrectable_sectors:,} uncorrectable sector error(s) recorded.", "Back up data promptly; media surface/flash integrity is degraded.")
        if (smart.media_errors or 0) > 0:
            add("warning", f"{smart.media_errors:,} media/data integrity error(s) logged by controller.", "Back up critical data and monitor whether this counter increases.")
        if (smart.reallocated_sectors or 0) > 0:
            add("warning", f"{smart.reallocated_sectors:,} sector(s) previously reallocated to spare area.", "Watch for growth over time; rising counts indicate declining media.")
        if (smart.crc_errors or 0) > 0:
            add("warning", f"{smart.crc_errors:,} UDMA CRC interface error(s) detected (usually a SATA cable/port issue, not failing media).", "Reseat or replace the SATA data cable and check if the counter stops growing.")

        if (
            smart.available_spare is not None
            and smart.available_spare_thresh is not None
            and smart.available_spare_thresh > 0
        ):
            if smart.available_spare < smart.available_spare_thresh:
                add("critical", f"Available spare ({smart.available_spare}%) is below threshold ({smart.available_spare_thresh}%).", "Back up data and prepare a replacement SSD.")
            elif smart.available_spare <= smart.available_spare_thresh + 10:
                add("warning", f"Available spare ({smart.available_spare}%) is approaching threshold ({smart.available_spare_thresh}%).", "Monitor spare blocks closely.")

        if smart.percentage_used is not None:
            if smart.percentage_used > 100:
                add("warning", f"Endurance estimate is {smart.percentage_used}% (beyond rated TBW specification).", "Drive may continue operating, but keep verified backups and plan replacement.")
            elif smart.percentage_used > 80:
                add("warning", f"High flash wear: {smart.percentage_used}% of rated endurance consumed.", "Keep backups current and review heavy write workloads.")
            elif smart.percentage_used > 50:
                add("info", f"Moderate flash wear: {smart.percentage_used}% of rated endurance consumed ({100 - smart.percentage_used}% remaining).")

        if smart.temp_c is not None:
            warn_t, crit_t = _temp_thresholds(smart, drive)
            if smart.temp_c >= crit_t:
                add("critical", f"Drive temperature is critically high ({smart.temp_c} °C).", "Improve airflow or add an M.2/drive heatsink immediately.")
            elif smart.temp_c >= warn_t:
                add("warning", f"Drive temperature is elevated ({smart.temp_c} °C).", "Check case airflow and NVMe thermal pads/heatsinks.")

        if (smart.smartctl_status or 0) & 4:
            add("info", "smartctl reported a command or checksum warning (partial telemetry).")
        if (smart.smartctl_status or 0) & 128:
            add("warning", "SMART self-test log records a previous test failure.", "Run `sudo smartctl -t short` / `-t long` and inspect `smartctl -l selftest`.")
        if (smart.smartctl_status or 0) & 32:
            add("info", "A SMART attribute reached its vendor threshold in the past.")

    # 2. PCIe link & TRIM pipeline checks
    if drive.pcie_degraded and drive.pcie_link:
        add("info", f"NVMe PCIe link is running below maximum capability: {drive.pcie_link}.", "Check M.2 slot lane sharing or BIOS PCIe generation settings if peak bandwidth matters.")

    if layout and not drive.rotational and drive.discard_max_bytes > 0:
        visible_parts = [p for p in layout.partitions if not p.is_extended_container]
        blocked_crypto = [p for p in visible_parts if p.is_encrypted and p.crypt_mapped and not p.allow_discards]
        blocked_layer = [p for p in visible_parts if p.trim_status == "Blocked by intermediate layer"]
        inactive_trim = [
            p for p in visible_parts
            if p.trim_state == "warn" and p not in blocked_crypto and p not in blocked_layer
        ]
        if blocked_crypto:
            names = ", ".join(p.name for p in blocked_crypto)
            add(
                "warning",
                f"TRIM/discard is blocked at the encryption layer on: {names}.",
                "Add `discard` in /etc/crypttab (or `rd.luks.options=discard` for root) and rebuild initramfs if you want TRIM passthrough.",
            )
        if blocked_layer:
            names = ", ".join(p.name for p in blocked_layer)
            add(
                "warning",
                f"TRIM/discard is blocked by an intermediate block layer (LVM/RAID/dm) on: {names}.",
                "Check `issue_discards = 1` in /etc/lvm/lvm.conf or array discard support.",
            )
        if inactive_trim and not host.fstrim_active and host.fstrim_timer != "unknown":
            add(
                "warning",
                "Mounted SSD filesystem(s) lack both continuous discard and periodic fstrim.timer.",
                "Enable weekly TRIM: `sudo systemctl enable --now fstrim.timer`",
            )

        if layout.unallocated_gaps and not discard_executed and scan_ratio is not None and scan_ratio > 0.0:
            free_bytes = sum(e - s + 1 for s, e in layout.unallocated_gaps) * layout.sector_size
            add(
                "info",
                f"{_format_bytes(free_bytes)} unallocated space contains {scan_ratio:.0%} nonzero/non-FF sampled blocks.",
                f"Preview safe gap discard: `sudo {os.path.basename(sys.argv[0])} --device {drive.device} --dry-run-discard`",
            )

    if not findings:
        add("ok", "No health warnings or TRIM pipeline issues detected.")
    else:
        findings.sort(key=lambda f: severity_rank[f.severity], reverse=True)

    if not smart.available:
        verdict = "CRITICAL" if worst == "critical" else "UNAVAILABLE"
    elif worst == "critical":
        verdict = "CRITICAL"
    elif worst == "warning":
        verdict = "WARNING"
    elif worst == "info":
        verdict = "ATTENTION"
    else:
        verdict = "HEALTHY"
    return verdict, tuple(findings)


# =============================================================================
# Rich Dashboard & JSON Rendering
# =============================================================================
def _draw_layout_bar(
    layout: DiskLayout,
    dirty_ratio: float | None,
    *,
    discard_executed: bool,
    bar_width: int,
) -> tuple[str, list[str]]:
    cells: list[str] = ["[dim grey]─[/]"] * bar_width
    occupied: list[bool] = [False] * bar_width
    single_cell_occupied: list[bool] = [False] * bar_width
    total = layout.total_sectors
    used_fs_legend: dict[str, str] = {}
    used_states: set[str] = set()

    def scale(start: int, end: int) -> tuple[int, int]:
        s = max(0, min(bar_width - 1, int((start / total) * bar_width)))
        e = max(s, min(bar_width - 1, int((end / total) * bar_width)))
        return s, e

    for part in layout.partitions:
        if part.is_extended_container:
            continue
        s, e = scale(part.start_sector, part.end_sector)
        color = FS_COLORS.get(part.color_key, "cyan")
        label = part.display_fs if part.display_fs != "unknown" else "Partition"
        used_fs_legend[label] = color
        is_single_cell = s == e
        for idx in range(s, e + 1):
            cells[idx] = f"[bold {color}]█[/]"
            occupied[idx] = True
            if is_single_cell:
                single_cell_occupied[idx] = True

    for gap in layout.unallocated_gaps:
        s, e = scale(gap[0], gap[1])
        free_indices = [i for i in range(s, e + 1) if not occupied[i]]
        if not free_indices and not single_cell_occupied[e]:
            # Preserve at least one visible cell for small gaps when adjacent to a multi-cell partition.
            free_indices = [e]
        if not free_indices:
            continue
        if discard_executed:
            used_states.add("discarded")
            for idx in free_indices:
                cells[idx] = "[bold bright_green]▒[/]"
        elif dirty_ratio is None:
            used_states.add("unsampled")
            for idx in free_indices:
                cells[idx] = "[dim]░[/]"
        else:
            dirty_n = max(1, round(len(free_indices) * dirty_ratio)) if dirty_ratio > 0.0 else 0
            for pos, idx in enumerate(free_indices):
                if pos < dirty_n:
                    cells[idx] = "[bold yellow]░[/]"
                    used_states.add("dirty")
                else:
                    cells[idx] = "[bold green]▒[/]"
                    used_states.add("clean")

    legend_parts = [f"[bold {col}]█[/] {escape(lbl)}" for lbl, col in used_fs_legend.items()]
    if "discarded" in used_states:
        legend_parts.append("[bold bright_green]▒[/] Discarded Free Space")
    if "dirty" in used_states:
        legend_parts.append("[bold yellow]░[/] Nonzero/Non-FF Samples")
    if "clean" in used_states:
        legend_parts.append("[bold green]▒[/] Zero/FF Samples")
    if "unsampled" in used_states:
        legend_parts.append("[dim]░[/] Unallocated (Unsampled)")
    if any(c == "[dim grey]─[/]" for c in cells):
        legend_parts.append("[dim grey]─[/] Alignment/Metadata")
    return "".join(cells), legend_parts


def _build_health_table(smart: SmartReport, drive: DriveInfo) -> Table:
    table = Table.grid(padding=(0, 2))
    table.add_column("Metric", style="dim", width=20)
    table.add_column("Value")

    if not smart.available:
        table.add_row("SMART Status:", f"[yellow]{escape(smart.unavailable_reason)}[/]")
        table.add_row("Media Type:", escape(smart.flash_type))
        return table

    if smart.health_passed is True:
        status_str = "[bold green]PASSED[/]"
    elif smart.health_passed is False:
        status_str = "[bold red]FAILED[/]"
    else:
        status_str = "[yellow]Unknown[/]"
    table.add_row("SMART Overall:", status_str)

    if smart.percentage_used is not None:
        table.add_row("Endurance / Wear:", _format_endurance_bar(smart.percentage_used))
    elif not drive.rotational:
        table.add_row("Endurance / Wear:", "[dim]Not reported by firmware[/]")

    if smart.available_spare is not None:
        has_thresh = smart.available_spare_thresh is not None and smart.available_spare_thresh > 0
        thresh = f" (threshold {smart.available_spare_thresh}%)" if has_thresh else ""
        if has_thresh and smart.available_spare < smart.available_spare_thresh:
            color = "red"
        elif has_thresh and smart.available_spare <= smart.available_spare_thresh + 10:
            color = "yellow"
        else:
            color = "green"
        table.add_row("Available Spare:", f"[{color}]{smart.available_spare}%{thresh}[/]")

    if smart.emmc_eol:
        table.add_row("eMMC EOL State:", escape(smart.emmc_eol))

    if smart.temp_c is not None:
        warn_t, crit_t = _temp_thresholds(smart, drive)
        t_col = "bold red" if smart.temp_c >= crit_t else "bold yellow" if smart.temp_c >= warn_t else "bold green"
        table.add_row("Temperature:", f"[{t_col}]{smart.temp_c} °C[/]")

    if smart.tb_written is not None or smart.tb_read is not None:
        w_str = f"{smart.tb_written:,.2f} TB written" if smart.tb_written is not None else "write N/A"
        r_str = f" / {smart.tb_read:,.2f} TB read" if smart.tb_read is not None else ""
        table.add_row("Lifetime I/O:", f"[bold]{w_str}{r_str}[/]")

    if smart.power_on_hours is not None:
        cyc = f" ({smart.power_cycles:,} cycles)" if smart.power_cycles is not None else ""
        table.add_row("Power-On Time:", f"{_format_hours(smart.power_on_hours)}{cyc}")

    if smart.unsafe_shutdowns is not None:
        table.add_row("Unsafe Shutdowns:", f"{smart.unsafe_shutdowns:,}")

    # Granular error summary so zero-error drives stay clean and faults stand out.
    err_parts: list[str] = []
    if (smart.pending_sectors or 0) > 0:
        err_parts.append(f"[bold red]{smart.pending_sectors:,} pending[/]")
    if (smart.uncorrectable_sectors or 0) > 0:
        err_parts.append(f"[bold red]{smart.uncorrectable_sectors:,} uncorrectable[/]")
    if (smart.media_errors or 0) > 0:
        err_parts.append(f"[bold yellow]{smart.media_errors:,} media[/]")
    if (smart.reallocated_sectors or 0) > 0:
        err_parts.append(f"[yellow]{smart.reallocated_sectors:,} reallocated[/]")
    if (smart.crc_errors or 0) > 0:
        err_parts.append(f"[yellow]{smart.crc_errors:,} cable CRC[/]")
    error_metrics = (
        smart.pending_sectors, smart.uncorrectable_sectors,
        smart.media_errors, smart.reallocated_sectors, smart.crc_errors,
    )
    if err_parts:
        table.add_row("Errors / Sectors:", ", ".join(err_parts))
    elif any(m is not None for m in error_metrics):
        table.add_row("Errors / Sectors:", "[green]0 media / sector errors[/]")
    else:
        table.add_row("Errors / Sectors:", "[dim]Not reported[/]")

    table.add_row("Flash / Media:", escape(smart.flash_type))
    return table


def _build_space_table(
    drive: DriveInfo,
    layout: DiskLayout | None,
    scan_ratio: float | None,
    discard_executed: bool,
) -> Table:
    table = Table.grid(padding=(0, 2))
    table.add_column("Metric", style="dim", width=23)
    table.add_column("Value")

    table.add_row("Capacity:", f"[bold]{_format_bytes(drive.size_bytes)}[/] ({drive.sector_size} B logical)")
    if layout is None:
        table.add_row("Partition Table:", "[red]Unreadable[/]")
        return table

    free_sectors = sum(e - s + 1 for s, e in layout.unallocated_gaps)
    free_bytes = free_sectors * layout.sector_size
    free_pct = (free_sectors / layout.total_sectors * 100) if layout.total_sectors else 0.0

    table.add_row("Partition Table:", f"[bold]{escape(layout.label.upper())}[/] ({sum(1 for p in layout.partitions if not p.is_extended_container)} partition(s))")
    if layout.label == "none":
        table.add_row("Unallocated Extents:", "[dim]Unknown (no partition table)[/]")
    else:
        table.add_row("Unallocated (>=1 MiB):", f"[bold]{_format_bytes(free_bytes)}[/] ({free_pct:.2f}% · {len(layout.unallocated_gaps)} gap(s))")

    if drive.rotational:
        table.add_row("Hardware TRIM/Discard:", "[dim]N/A (Rotational HDD)[/]")
    elif drive.discard_max_bytes > 0:
        table.add_row(
            "Hardware TRIM/Discard:",
            f"[green]Supported[/] (gran {_format_bytes(drive.discard_granularity)} · max {_format_bytes(drive.discard_max_bytes)})",
        )
    else:
        table.add_row("Hardware TRIM/Discard:", "[yellow]Unsupported (discard_max_bytes = 0)[/]")

    if discard_executed:
        table.add_row("Gap Discard Status:", "[bold green]Completed (4 MiB margins preserved)[/]")
    elif drive.rotational:
        table.add_row("Unallocated Sample:", "[dim]N/A (HDD)[/]")
    elif not layout.unallocated_gaps:
        table.add_row("Unallocated Sample:", "[dim]N/A (no unallocated gaps)[/]")
    elif scan_ratio is not None:
        color = "green" if scan_ratio == 0.0 else "yellow"
        table.add_row("Unallocated Sample:", f"[{color}]{scan_ratio:.1%} nonzero/non-FF blocks[/]")
    else:
        table.add_row("Unallocated Sample:", "[dim]Not sampled (pass --scan)[/]")

    table.add_row("Controller FTL / WAF:", "[dim]Internal to controller (not readable from LBAs)[/]")
    return table


def _build_partition_table(layout: DiskLayout, width: int) -> Table | None:
    visible = [p for p in layout.partitions if not p.is_extended_container]
    if not visible:
        return None
    table = Table(
        title="Partitions, Encryption & TRIM Pipeline",
        header_style="bold cyan",
        border_style="dim",
        expand=True,
        width=width,
    )
    table.add_column("Partition", style="bold green", ratio=1)
    table.add_column("Size", justify="right", style="white", ratio=1)
    table.add_column("Filesystem", style="blue", ratio=2)
    table.add_column("Mountpoint", style="white", ratio=2)
    table.add_column("Encryption", justify="center", ratio=1)
    table.add_column("TRIM Pipeline Status", justify="center", ratio=2)

    for p in visible:
        size_str = _format_bytes(p.size_sectors * layout.sector_size)
        if p.is_encrypted:
            enc_str = f"[bold magenta]{escape(p.crypto_type)}[/]" + (
                " [green](discard on)[/]" if p.allow_discards
                else " [dim](locked)[/]" if not p.crypt_mapped
                else " [yellow](blocked)[/]"
            )
        else:
            enc_str = "[dim]None[/]"

        t_style = "bold green" if p.trim_state == "ok" else "bold yellow" if p.trim_state == "warn" else "dim"
        table.add_row(
            Text(p.name), size_str, Text(p.display_fs), Text(p.display_mountpoint),
            enc_str, f"[{t_style}]{escape(p.trim_status)}[/]",
        )
    return table


def render_host_banner(host: HostTelemetry, drive_count: int, *, is_mock: bool = False) -> None:
    width = _panel_width()
    trim_col = "bold green" if host.fstrim_active else "bold yellow"
    mode_tag = "  |  [bold green]MOCK DEMO MODE[/]" if is_mock else ""
    line = (
        f"[bold cyan]DUSKY DRIVE HEALTH v{VERSION}[/]  |  "
        f"Kernel: [bold bright_blue]{escape(host.kernel)}[/]  |  "
        f"fstrim.timer: [{trim_col}]{escape(host.fstrim_timer)}[/]  |  "
        f"Drives: [bold]{drive_count}[/]{mode_tag}"
    )
    console.print(Panel(Align.center(Text.from_markup(line)), border_style="cyan", width=width))


def render_drive_report(report: DriveReport, *, dry_run: bool = False) -> None:
    width = _panel_width()
    drive, layout, smart = report.drive, report.layout, report.smart
    badge_style, border_style = VERDICT_STYLE.get(report.verdict, ("bold white", "white"))

    link_part = f"  |  Link: {escape(drive.pcie_link)}" if drive.pcie_link else ""
    rm_part = "  |  [yellow]Removable[/]" if drive.removable else ""
    header = Text.from_markup(
        f"[bold white]{escape(drive.device)}[/] — {escape(smart.model)}   "
        f"[{badge_style}][ {report.verdict} ][/]\n"
        f"[dim]Serial: {escape(smart.serial)}  |  FW: {escape(smart.firmware)}  |  "
        f"Interface: {escape(smart.interface)}  |  Driver: {escape(drive.storage_driver)}{link_part}{rm_part}[/]"
    )

    health_panel = Panel(_build_health_table(smart, drive), title="[bold white]Health & Endurance[/]", border_style="dim")
    space_panel = Panel(_build_space_table(drive, layout, report.scan_ratio, report.discard_executed), title="[bold white]Space & Discard Readiness[/]", border_style="dim")

    sections: list[Any] = [header]
    if width >= 110:
        sections.append(Columns([health_panel, space_panel], equal=True, expand=True))
    else:
        sections.extend([health_panel, space_panel])

    if layout is not None:
        bar_w = max(32, min(92, width - 12))
        visual_ratio = None if drive.rotational else report.scan_ratio
        bar, legend = _draw_layout_bar(layout, visual_ratio, discard_executed=report.discard_executed, bar_width=bar_w)
        sections.append(Text.from_markup(
            f"\n[bold white]Physical Disk Map:[/]\n{bar}\n[dim]{'   '.join(legend)}[/]"
        ))

    console.print(Panel(Group(*sections), border_style=border_style, width=width))

    if layout is not None:
        if part_table := _build_partition_table(layout, width):
            console.print(part_table)

    # Actionable findings panel
    if report.findings:
        sev_icon = {
            "critical": "[bold red][CRITICAL][/]",
            "warning": "[bold yellow][WARNING][/]",
            "info": "[bold cyan][INFO][/]",
            "ok": "[bold green][OK][/]",
        }
        finding_lines: list[str] = []
        for f in report.findings:
            line = f"{sev_icon.get(f.severity, '[INFO]')} {escape(f.message)}"
            if f.action:
                line += f"\n           [dim]Next step: {escape(f.action)}[/]"
            finding_lines.append(line)
        console.print(Panel(
            "\n".join(finding_lines),
            title="[bold white]Assessment & Recommended Actions[/]",
            border_style=border_style if report.verdict in ("CRITICAL", "WARNING") else "dim",
            width=width,
        ))

    if dry_run:
        body = "\n".join(report.discard_commands) if report.discard_commands else "No supported, aligned free extents (>= 4 MiB margin) to discard."
        console.print(Panel(Text(body), title="[bold cyan]Discard Plan (Dry Run — No Writes Performed)[/]", border_style="cyan", width=width))


def render_summary_table(reports: list[DriveReport]) -> None:
    width = _panel_width()
    table = Table(title="Drive Health Summary", header_style="bold cyan", expand=True, width=width)
    for col in ("Device", "Type", "Verdict", "Temp", "Wear Used", "Unallocated", "Action / Status"):
        table.add_column(col)

    for r in reports:
        badge_style, _ = VERDICT_STYLE.get(r.verdict, ("white", "white"))
        temp_s = f"{r.smart.temp_c} °C" if r.smart.temp_c is not None else "N/A"
        wear_s = f"{r.smart.percentage_used}%" if r.smart.percentage_used is not None else "N/A"
        if r.layout and r.layout.label != "none" and r.layout.total_sectors > 0:
            free_pct = sum(e - s + 1 for s, e in r.layout.unallocated_gaps) / r.layout.total_sectors * 100
            unalloc_s = f"{free_pct:.1f}%"
        else:
            unalloc_s = "N/A"

        if r.discard_executed:
            status_s = "[green]Discarded[/]"
        elif r.findings and r.verdict in ("CRITICAL", "WARNING", "ATTENTION", "UNAVAILABLE", "VIRTUAL"):
            status_s = escape(r.findings[0].message)
        elif r.scan_ratio is not None:
            status_s = f"Sampled: {r.scan_ratio:.0%} nonzero"
        else:
            status_s = "[green]Healthy[/]"

        table.add_row(
            Text(r.drive.device),
            Text(r.drive.media_label),
            f"[{badge_style}]{r.verdict}[/]",
            temp_s, wear_s, unalloc_s, status_s,
        )
    console.print(table)


def render_glossary() -> None:
    width = _panel_width()
    table = Table.grid(padding=(0, 2))
    table.add_column("Concept", style="bold cyan", width=24)
    table.add_column("Plain-Language Meaning")
    for term, desc in (
        ("Endurance / Wear Used:", "Firmware estimate of rated TBW consumed. 0–50% is light wear; >100% means rated spec is exceeded, not sudden failure."),
        ("Available Spare:", "Percentage of spare NAND blocks left to replace worn cells. Dropping to the threshold triggers a critical warning."),
        ("Periodic vs Mount TRIM:", "Arch recommends weekly `fstrim.timer` over continuous `discard` mounts for ext4/xfs; Btrfs defaults to `discard=async`."),
        ("LUKS Discard Passthrough:", "dm-crypt blocks TRIM by default unless `discard` is enabled in crypttab/kernel options."),
        ("Pending vs CRC Errors:", "Pending sectors mean unread/failing media (back up now). UDMA CRC errors almost always indicate a loose/bad SATA cable."),
        ("Unallocated Sampling:", "Readable zero/0xFF bytes do not prove FTL deallocation; nonzero bytes do not prove active controller mapping."),
    ):
        table.add_row(term, desc)
    console.print(Panel(table, title="[bold white]Quick Diagnostic Glossary[/]", border_style="dim", width=width))


def emit_json(host: HostTelemetry, reports: list[DriveReport]) -> None:
    payload = {
        "version": VERSION,
        "host": {
            "kernel": host.kernel,
            "fstrim_timer": host.fstrim_timer,
            "fstrim_active": host.fstrim_active,
        },
        "drives": [asdict(r) for r in reports],
    }
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


# =============================================================================
# Mock Profiles (Self-Contained Demo Covering All UI States)
# =============================================================================
def _build_mock_data(*, dry_run: bool, exec_discard: bool) -> tuple[HostTelemetry, list[DriveReport]]:
    host = HostTelemetry(kernel="7.4.0-arch1-1 (mock)", fstrim_timer="active", fstrim_active=True, mount_discards={})
    specs = [
        (
            DriveInfo("/dev/nvme0n1", "nvme0n1", "Samsung SSD 990 PRO 2TB", "S73WNU0X123456A", 2000398934016, False, "NVMe", False, 512, 4096, 2 << 40, "nvme", "PCIe 4.0 x4", False, "/, /home"),
            DiskLayout("/dev/nvme0n1", 3907029168, 512, "gpt", (
                PartitionInfo("nvme0n1p1", 2048, 2099199, 2097152, "vfat", "", ("/boot",), "", False, False, 4096, "", False, "Active (fstrim.timer)", "ok"),
                PartitionInfo("nvme0n1p2", 2099200, 3516326251, 3514227052, "crypto_LUKS", "btrfs", ("/", "/home", "/var/log", "/.snapshots"), "LUKS", True, True, 4096, "discard=async", False, "Active (discard=async)", "ok"),
            ), ((3516326252, 3907029134),), 4096, 2 << 40),
            SmartReport("/dev/nvme0n1", "NVMe", "Samsung SSD 990 PRO 2TB", "S73WNU0X123456A", "4B2QJXD7", "Solid-State Flash", True, "", True, None, 0, (), 38, None, None, 6, 100, 10, 42.3, 61.8, 3120, 412, 18, None, None, None, None, 0, 0),
            0.0,
        ),
        (
            DriveInfo("/dev/nvme1n1", "nvme1n1", "INTEL SSDPEKNU512GZ (670p QLC)", "PHPN12345678512D", 512110190592, False, "NVMe", False, 512, 512, 2 << 40, "nvme", "PCIe 3.0 x2 (max PCIe 3.0 x4)", True, "/mnt/games"),
            DiskLayout("/dev/nvme1n1", 1000215216, 512, "gpt", (
                PartitionInfo("nvme1n1p1", 2048, 600000000, 599997953, "ext4", "", ("/mnt/games",), "", False, False, 512, "", False, "Active (fstrim.timer)", "ok"),
            ), ((600000001, 1000215182),), 512, 2 << 40),
            SmartReport("/dev/nvme1n1", "NVMe", "INTEL SSDPEKNU512GZ (670p QLC)", "PHPN12345678512D", "CO20100F", "QLC (model inference)", True, "", True, None, 0, (), 44, None, None, 64, 96, 10, 118.4, 95.1, 18420, 920, 140, None, None, None, None, 0, 0),
            0.42,
        ),
        (
            DriveInfo("/dev/sda", "sda", "Samsung SSD 870 QVO 2TB", "S5XANGB1234567W", 2000398934016, False, "SATA", False, 512, 512, 2 << 30, "ahci", None, False, "/mnt/vault"),
            DiskLayout("/dev/sda", 3907029168, 512, "gpt", (
                PartitionInfo("sda1", 2048, 3700000000, 3699997953, "crypto_LUKS", "ext4", ("/mnt/vault",), "LUKS", True, False, 0, "", False, "Blocked at LUKS layer", "warn"),
            ), ((3700000001, 3907029134),), 512, 2 << 30),
            SmartReport("/dev/sda", "ATA", "Samsung SSD 870 QVO 2TB", "S5XANGB1234567W", "SVQ02B6Q", "QLC (model inference)", True, "", True, 0, None, (), 37, None, None, 22, None, None, 158.7, 94.2, 9120, 305, 19, 0, 0, 0, 7, None, None),
            0.35,
        ),
        (
            DriveInfo("/dev/sdb", "sdb", "WDC WD40EFPX-68C6CN0", "WD-WX42D1234567", 4000787030016, True, "SATA", False, 512, 0, 0, "ahci", None, False, "/mnt/archive"),
            DiskLayout("/dev/sdb", 7814037168, 512, "gpt", (
                PartitionInfo("sdb1", 2048, 7814035455, 7814033408, "xfs", "", ("/mnt/archive",), "", False, False, 0, "", False, "N/A (HDD)", "neutral"),
            ), (), 0, 0),
            SmartReport("/dev/sdb", "ATA (HDD)", "WDC WD40EFPX-68C6CN0", "WD-WX42D1234567", "81.00A81", "Magnetic Platter (HDD)", True, "", True, 0, None, (), 34, None, None, None, None, None, None, None, 14210, 188, 6, 0, 0, 0, 0, None, None),
            None,
        ),
    ]

    reports: list[DriveReport] = []
    for drive, layout, smart, ratio in specs:
        did_discard = exec_discard and not drive.rotational and bool(layout.unallocated_gaps)
        cmds = (
            format_discard_commands(plan_discards(layout, drive, force=True), include_sudo=dry_run)
            if (dry_run or did_discard)
            else ()
        )
        verdict, findings = evaluate_drive(drive, layout, smart, host, ratio, did_discard)
        reports.append(DriveReport(drive, layout, smart, ratio, did_discard, cmds, findings, verdict))
    return host, reports


# =============================================================================
# Interactive Menu, Privilege Elevation & Main Entrypoint
# =============================================================================
def _interactive_session() -> list[str] | None:
    """Guide interactive terminal users through drive & action selection before sudo."""
    drives = discover_drives(include_removable=True)
    console.print(Align.center(Panel(
        f"[bold cyan]DUSKY DRIVE HEALTH v{VERSION}[/]\n[dim]Interactive Storage Diagnostics & Safe Discard Tool[/]",
        border_style="cyan", expand=False,
    )))

    if not drives:
        err_console.print("[bold red][!] No physical disks detected on this host.[/]")
        return None

    tbl = Table(title="Detected Drives", header_style="bold cyan", border_style="dim")
    tbl.add_column("#", justify="right", style="bold green")
    tbl.add_column("Device", style="bold")
    tbl.add_column("Model")
    tbl.add_column("Size", justify="right")
    tbl.add_column("Type")
    tbl.add_column("Mounts")
    for idx, d in enumerate(drives, 1):
        rm_tag = " [yellow](USB/Removable)[/]" if d.removable else ""
        tbl.add_row(str(idx), d.device, escape(d.model), _format_bytes(d.size_bytes), f"{d.media_label}{rm_tag}", escape(d.mount_summary))
    console.print(Align.center(tbl))

    selected_flags: list[str] = []
    while True:
        try:
            raw = console.input(
                "\n[bold yellow]Select drive[/] [dim](a = all internal, 1-"
                f"{len(drives)} = specific drive, q = quit)[/] [bold][a][/]: "
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            return None
        if raw in ("q", "quit"):
            return None
        if raw in ("", "a", "all"):
            selected_flags = ["--all"]
            break
        if raw.isdecimal() and 1 <= int(raw) <= len(drives):
            selected_flags = ["--device", drives[int(raw) - 1].device]
            break
        console.print("[red]Enter 'a', a listed drive number, or 'q'.[/]")

    menu = Table(box=None, expand=False)
    menu.add_column("Option", style="bold green", justify="right")
    menu.add_column("Action")
    menu.add_row("[1]", "Health & TRIM Diagnostics (read-only)")
    menu.add_row("[2]", "Health Diagnostics + Sample Unallocated Sectors (read-only)")
    menu.add_row("[3]", "Preview Unallocated Discard Plan (dry-run, no writes)")
    menu.add_row("[4]", "Discard Unallocated Space [yellow](live blkdiscard — asks confirmation)[/]")
    menu.add_row("[5]", "Exit")
    console.print()
    console.print(Align.center(menu))

    while True:
        try:
            choice = console.input("\n[bold yellow]Choose action (1-5)[/] [bold][1][/]: ").strip() or "1"
        except (KeyboardInterrupt, EOFError):
            return None
        if choice == "5":
            return None
        if choice == "1":
            return selected_flags
        if choice == "2":
            return [*selected_flags, "--scan"]
        if choice == "3":
            return [*selected_flags, "--dry-run-discard"]
        if choice == "4":
            return [*selected_flags, "--execute-discard"]
        console.print("[red]Enter 1, 2, 3, 4, or 5.[/]")


def _elevate_via_sudo(forward_args: list[str]) -> None:
    script_path = os.path.abspath(__file__)
    if not sys.stdin.isatty():
        probe = _run(["sudo", "-n", "true"], timeout=3.0)
        if probe is None or probe.returncode != 0:
            err_console.print("[bold red][x] Root privileges required, but session is non-interactive and passwordless sudo is unavailable.[/]")
            err_console.print(f"Run interactively:\n  {shlex.join(['sudo', sys.executable, script_path, *forward_args])}")
            sys.exit(1)

    err_console.print("[yellow][!] Elevating privileges via sudo for raw hardware telemetry...[/]")
    try:
        os.execvp("sudo", ["sudo", sys.executable, script_path, *forward_args])
    except OSError as err:
        err_console.print(f"[bold red][x] Privilege elevation failed: {err}[/]")
        sys.exit(1)


def _inspect_single_drive(
    drive: DriveInfo,
    host: HostTelemetry,
    *,
    run_scan: bool,
    dry_run: bool,
) -> tuple[DriveInfo, DiskLayout | None, SmartReport, float | None, tuple[str, ...], bool]:
    """Perform all read-only per-drive work (thread-safe for parallel execution)."""
    failed = False
    layout = parse_partition_table(drive, host)
    if layout is None:
        failed = True

    smart = query_smart_telemetry(drive)
    if not smart.available and drive.transport != "VirtIO":
        failed = True

    scan_ratio: float | None = None
    if run_scan and layout and not drive.rotational and layout.unallocated_gaps:
        scan_ratio = scan_unallocated_regions(drive.device, layout.unallocated_gaps, layout.sector_size)
        if scan_ratio is None:
            failed = True

    dry_cmds: tuple[str, ...] = ()
    if dry_run and layout:
        try:
            raw_cmds = plan_discards(layout, drive, force=True)
            dry_cmds = format_discard_commands(raw_cmds, include_sudo=(os.geteuid() != 0))
        except ValueError as err:
            err_console.print(f"[red]Cannot compute dry-run discard plan for {escape(drive.device)}: {escape(str(err))}[/]")
            failed = True

    return drive, layout, smart, scan_ratio, dry_cmds, failed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dusky Drive Health — NVMe, SATA, SAS, eMMC & HDD Diagnostics and Safe Unallocated Discard",
        epilog=(
            "Examples:\n"
            "  dusky_drive_health.py                     Interactive drive & mode selector\n"
            "  dusky_drive_health.py --all               Diagnose all internal drives\n"
            "  dusky_drive_health.py -d /dev/nvme0n1 --scan\n"
            "  dusky_drive_health.py -d /dev/nvme0n1 --dry-run-discard\n"
            "  dusky_drive_health.py --mock              Offline demonstration mode"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-v", "--version", action="version", version=f"Dusky Drive Health v{VERSION}")
    parser.add_argument("-a", "--all", action="store_true", help="Inspect all detected internal physical drives non-interactively.")
    parser.add_argument("-d", "--device", action="append", default=[], help="Target whole-disk device path (repeatable, e.g. -d /dev/nvme0n1).")
    parser.add_argument("--include-removable", action="store_true", help="Include USB/removable drives in automatic discovery.")
    parser.add_argument("--scan", action="store_true", help="Sample unallocated sector content (read-only).")
    discard_grp = parser.add_mutually_exclusive_group()
    discard_grp.add_argument("--dry-run-discard", action="store_true", help="Preview aligned blkdiscard commands without modifying drives.")
    discard_grp.add_argument("--execute-discard", action="store_true", help="Discard verified unallocated extents on SSDs (prompts to confirm).")
    parser.add_argument("-y", "--yes", action="store_true", help="Skip interactive confirmation prompt for --execute-discard.")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Emit machine-readable JSON report to stdout.")
    parser.add_argument("--no-glossary", action="store_true", help="Omit the diagnostic glossary panel.")
    parser.add_argument("--mock", action="store_true", help="Run offline demonstration mode with synthetic multi-drive profiles.")
    return parser


def main() -> None:
    with suppress(AttributeError):
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")

    parser = _build_parser()
    args = parser.parse_args()

    has_op_flags = any((
        args.all, args.device, args.mock, args.scan,
        args.dry_run_discard, args.execute_discard, args.json_output, args.include_removable,
    ))
    forwarded_argv = list(sys.argv[1:])

    if not has_op_flags:
        if sys.stdin.isatty():
            chosen = _interactive_session()
            if chosen is None:
                sys.exit(0)
            forwarded_argv = [*forwarded_argv, *chosen]
            args = parser.parse_args(forwarded_argv)
        else:
            args.all = True
            forwarded_argv.append("--all")

    if args.execute_discard and not args.mock and not (args.all or args.device):
        err_console.print("[bold red][!] --execute-discard requires an explicit target (--device /dev/... or --all).[/]")
        sys.exit(2)

    if args.mock:
        host, reports = _build_mock_data(dry_run=args.dry_run_discard, exec_discard=args.execute_discard)
        if args.json_output:
            emit_json(host, reports)
        else:
            render_host_banner(host, len(reports), is_mock=True)
            for report in reports:
                render_drive_report(report, dry_run=args.dry_run_discard)
            render_summary_table(reports)
            if not args.no_glossary:
                render_glossary()
        sys.exit(0)

    if os.geteuid() != 0:
        _elevate_via_sudo(forwarded_argv)

    # Resolve target drives
    drives: list[DriveInfo] = []
    seen_paths: set[str] = set()
    if args.device:
        for raw_dev in args.device:
            info = resolve_explicit_device(raw_dev)
            if info is None:
                sys.exit(1)
            if info.device not in seen_paths:
                seen_paths.add(info.device)
                drives.append(info)
    else:
        drives = discover_drives(include_removable=args.include_removable)

    if not drives:
        err_console.print("[bold red][!] No physical drives detected (pass --include-removable for USB drives).[/]")
        sys.exit(1)

    host = collect_host_telemetry()

    # Collect read-only per-drive telemetry concurrently while preserving deterministic order.
    if len(drives) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(drives))) as pool:
            raw_results = list(pool.map(
                lambda d: _inspect_single_drive(d, host, run_scan=args.scan, dry_run=args.dry_run_discard),
                drives,
            ))
    else:
        raw_results = [_inspect_single_drive(drives[0], host, run_scan=args.scan, dry_run=args.dry_run_discard)]

    reports: list[DriveReport] = []
    any_failed = False
    for drive, layout, smart, scan_ratio, dry_cmds, failed in raw_results:
        any_failed |= failed
        discard_ok = False
        discard_cmds = dry_cmds
        if args.execute_discard:
            if layout is None:
                err_console.print(f"[red]{escape(drive.device)}: layout unreadable; discard skipped.[/]")
                any_failed = True
            elif drive.rotational or drive.discard_max_bytes <= 0:
                err_console.print(f"[dim]{escape(drive.device)}: discard skipped (rotational or unsupported).[/]")
            elif drive.removable and not args.device:
                err_console.print(f"[yellow]{escape(drive.device)}: removable drive skipped for bulk discard; target explicitly with --device.[/]")
            elif args.scan and layout.unallocated_gaps and scan_ratio is None:
                err_console.print(f"[red]{escape(drive.device)}: sector scan failed; discard skipped.[/]")
                any_failed = True
            else:
                discard_ok, disc_err, exec_cmds = confirm_and_execute_discards(
                    drive, layout, host, scan_ratio, assume_yes=args.yes
                )
                any_failed |= disc_err
                if discard_ok:
                    discard_cmds = exec_cmds

        verdict, findings = evaluate_drive(drive, layout, smart, host, scan_ratio, discard_ok)
        reports.append(DriveReport(drive, layout, smart, scan_ratio, discard_ok, discard_cmds, findings, verdict))

    if args.json_output:
        emit_json(host, reports)
    else:
        render_host_banner(host, len(reports))
        for report in reports:
            render_drive_report(report, dry_run=args.dry_run_discard)
        if len(reports) > 1:
            render_summary_table(reports)
        if not args.no_glossary:
            render_glossary()

    if any_failed:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        err_console.print("\n[yellow]Interrupted. Exiting cleanly.[/]")
        sys.exit(130)
