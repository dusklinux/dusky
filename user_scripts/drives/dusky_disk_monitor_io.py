#!/usr/bin/env python3

"""
Dusky Disk I/O Monitor for Linux.

Single-pass procfs/sysfs I/O telemetry, standby-safe background SMART and
hwmon polling, Matugen theming, circular drive navigation, and asynchronous
filesystem sync targeting Linux 7.3+, Python 3.15, and Textual 8.2+.
"""

import atexit
lazy from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
lazy import pwd
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Any

# ============================================================================
# 1. DEPENDENCIES, CAPABILITIES & PRIVILEGE LIFECYCLE
# ============================================================================
def ensure_dependencies() -> None:
    """Verify required runtime dependencies before importing Textual/Rich."""
    missing: list[str] = []
    for module, package in (("textual", "python-textual"), ("rich", "python-rich")):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    if shutil.which("lsblk") is None:
        missing.append("util-linux")
    if missing:
        print(
            f"Missing dependencies: {', '.join(missing)}. "
            "Install them before launching the monitor.",
            file=sys.stderr,
        )
        raise SystemExit(1)


if __name__ == "__main__":
    ensure_dependencies()


_HAS_NVME = shutil.which("nvme") is not None
_HAS_SMARTCTL = shutil.which("smartctl") is not None
_smart_access = os.geteuid() == 0
_sudo_keepalive_stop = threading.Event()
atexit.register(_sudo_keepalive_stop.set)


def _sudo_keepalive_worker() -> None:
    """Refresh sudo timestamp periodically; stop cleanly if credentials expire."""
    global _smart_access
    while not _sudo_keepalive_stop.wait(45.0):
        try:
            res = subprocess.run(
                ["sudo", "-n", "-v"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            _smart_access = False
            break
        if res.returncode != 0:
            _smart_access = False
            break


def _run_privileged(cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str]:
    """Execute a telemetry command with root privileges and detached stdin."""
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    return subprocess.run(
        [*prefix, *cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def ensure_smart_access() -> None:
    """Authenticate sudo once when SMART tools are installed; degrade gracefully otherwise."""
    global _smart_access
    if os.geteuid() == 0:
        _smart_access = True
        return
    if not (_HAS_NVME or _HAS_SMARTCTL):
        _smart_access = False
        return
    if shutil.which("sudo") is None:
        _smart_access = False
        return
    try:
        result = subprocess.run(
            ["sudo", "-n", "-v"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
        if result.returncode != 0:
            if not sys.stdin.isatty():
                _smart_access = False
                return
            print("SMART telemetry requires administrative privileges. Authenticate with sudo:")
            result = subprocess.run(["sudo", "-v"])
        _smart_access = result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        _smart_access = False
    except KeyboardInterrupt:
        raise SystemExit(0) from None

    if _smart_access:
        threading.Thread(
            target=_sudo_keepalive_worker,
            daemon=True,
            name="SudoKeepAlive",
        ).start()
    else:
        print("SMART access unavailable; I/O and hwmon monitoring remain active.")


from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.color import Color, ColorParseError
from textual.containers import Container, Horizontal, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Static
from textual.worker import Worker, get_current_worker

# ============================================================================
# 2. MATUGEN THEME COMPILER & STATIC RENDER TOKENS
# ============================================================================
def _theme_candidate_paths() -> list[Path]:
    """Resolve Matugen theme paths cleanly across regular and sudo launches."""
    rel = Path("matugen") / "generated" / "dusky_tui.json"
    candidates: list[Path] = []
    is_root = os.geteuid() == 0

    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and (not is_root or not xdg.startswith("/root")):
        candidates.append(Path(xdg) / rel)

    if is_root:
        sudo_user = os.environ.get("SUDO_USER")
        if sudo_user and sudo_user != "root":
            try:
                user_home = Path(pwd.getpwnam(sudo_user).pw_dir)
                candidates.append(user_home / ".config" / rel)
            except (KeyError, OSError):
                pass

    candidates.append(Path.home() / ".config" / rel)
    return list(dict.fromkeys(candidates))


def load_theme() -> dict[str, str]:
    """Load valid Matugen theme colors, falling back per key for malformed values."""
    defaults: dict[str, str] = {
        "bg": "#0e1416",
        "fg": "#dee3e5",
        "accent": "#82d3e2",
        "error": "#ffb4ab",
        "warning": "#b1cbd0",
        "success": "#bbc5ea",
        "muted": "#3f484a",
    }
    user_theme: Any = None
    for path in _theme_candidate_paths():
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(parsed, dict):
            user_theme = parsed
            break

    if isinstance(user_theme, dict):
        for key in defaults:
            value = user_theme.get(key)
            if isinstance(value, str):
                try:
                    defaults[key] = Color.parse(value).hex6
                except ColorParseError:
                    pass
    return defaults


THEME = frozendict(load_theme())
BG = THEME["bg"]
FG = THEME["fg"]
ACCENT = THEME["accent"]
ERROR = THEME["error"]
WARNING = THEME["warning"]
SUCCESS = THEME["success"]
MUTED = THEME["muted"]

# High-contrast readable palette for diagnostic labels and sub-grids
LABEL_COL = "#8fa7ab"
DIVIDER_COL = "#486368"
SPARK_BASE_COL = "#223c40"
TEMP_COL = "#fcd34d"

# Pre-built Rich Text label tokens to avoid per-tick markup parsing
LBL_READ = Text("Read:", style=WARNING)
LBL_WRITE = Text("Write:", style=WARNING)
LBL_LATENCY = Text("Latency:", style=WARNING)
LBL_TOTAL_RD = Text("Total Rd:", style=SUCCESS)
LBL_TOTAL_WR = Text("Total Wr:", style=ACCENT)
LBL_SPARK_READ = Text("READ  ", style=f"bold {SUCCESS}")
LBL_SPARK_WRITE = Text("WRITE ", style=f"bold {ACCENT}")
LBL_BUSY = Text.assemble(("BUSY    ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_HEALTH = Text.assemble(("HEALTH  ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_TEMP = Text.assemble(("TEMP    ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_CRITICAL = Text.assemble(("CRITICAL ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_ERRORS = Text.assemble(("ERRORS   ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_T1_TIME = Text.assemble(("T1 TIME  ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_PWR_CYC = Text.assemble(("PWR CYC ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_PWR_HRS = Text.assemble(("PWR HRS ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_PWR_CUT = Text.assemble(("PWR CUT ", LABEL_COL), ("│", DIVIDER_COL), " ")
LBL_RAM_DIRTY = Text("Dirty: ", style=LABEL_COL)
LBL_RAM_BADGE = Text(" Dusky Disk ", style=f"bold {BG} on {SUCCESS}")
LBL_RAM_WB = Text("Writeback: ", style=LABEL_COL)
LBL_SPACER_4 = Text("    ")

# ============================================================================
# 3. IMMUTABLE MODELS, FORMATTERS & SYSTEM TELEMETRY ENGINE
# ============================================================================
_EXCLUDED_BLOCK_PREFIXES = ("loop", "sr", "ram", "dm", "fd", "nbd")
_NO_SMART_PREFIXES = (
    "zram", "loop", "ram", "dm", "sr", "fd", "nbd",
    "md", "vd", "xvd", "bcache", "mmcblk", "rbd", "drbd",
)


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def format_bytes(bytes_val: float) -> str:
    """Format bytes into human-readable binary IEC units within 10 characters."""
    if bytes_val <= 0:
        return "0 B"
    if bytes_val < 1023.5:
        return f"{bytes_val:.0f} B"
    val = bytes_val / 1024.0
    for unit in ("KiB", "MiB", "GiB"):
        if val < 1023.95:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    if val < 99.995:
        return f"{val:.2f} TiB"
    if val < 1023.95:
        return f"{val:.1f} TiB"
    val /= 1024.0
    if val < 99.995:
        return f"{val:.2f} PiB"
    return f"{val:.1f} PiB"


def format_rate(rate_bytes_per_sec: float) -> str:
    """Format transfer rate into human-readable binary B/s..GiB/s within 12 characters."""
    if rate_bytes_per_sec <= 0.0:
        return "0.00 MiB/s"
    if rate_bytes_per_sec < 1023.5:
        return f"{rate_bytes_per_sec:.0f} B/s"
    kb_s = rate_bytes_per_sec / 1024.0
    if kb_s < 1023.95:
        return f"{kb_s:.1f} KiB/s"
    mb_s = kb_s / 1024.0
    if mb_s < 99.995:
        return f"{mb_s:.2f} MiB/s"
    if mb_s < 1023.95:
        return f"{mb_s:.1f} MiB/s"
    gb_s = mb_s / 1024.0
    if gb_s < 99.995:
        return f"{gb_s:.2f} GiB/s"
    return f"{gb_s:.1f} GiB/s"


def format_iops(iops: float) -> str:
    """Format IOPS compactly within 10 characters across idle through multi-million rates."""
    if iops <= 0.0:
        return "0.0 IOPS"
    if iops >= 999_500.0:
        m = iops / 1_000_000.0
        if m >= 99.95:
            return f"{m:.0f}M IOPS"
        if m >= 9.995:
            return f"{m:.1f}M IOPS"
        return f"{m:.2f}M IOPS"
    if iops >= 999.95:
        k = iops / 1_000.0
        if k >= 99.95:
            return f"{k:.0f}k IOPS"
        if k >= 9.995:
            return f"{k:.1f}k IOPS"
        return f"{k:.2f}k IOPS"
    return f"{iops:.1f} IOPS"


def format_latency(ms: float) -> str:
    """Format average I/O await latency compactly within 8 characters."""
    if ms <= 0.0:
        return "0.00 ms"
    if ms >= 999.95:
        sec = ms / 1000.0
        if sec >= 99.95:
            return f"{sec:.0f} s"
        if sec >= 9.995:
            return f"{sec:.1f} s"
        return f"{sec:.2f} s"
    if ms >= 99.995:
        return f"{ms:.1f} ms"
    return f"{ms:.2f} ms"


def format_duration(seconds: int) -> str:
    """Format thermal throttling duration compactly within 6 characters."""
    if seconds < 0:
        return "N/A"
    if seconds < 1000:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 359_820:
        return f"{seconds / 3600.0:.1f}h"
    if seconds < 864_000:
        return f"{round(seconds / 3600.0)}h"
    return f"{seconds // 86400}d"


def format_compact_int(val: int) -> str:
    """Format large integer counters compactly within 6 characters."""
    if val < 1_000_000:
        return str(val)
    if val < 999_950_000:
        return f"{val / 1_000_000.0:.1f}M"
    return f"{val / 1_000_000_000.0:.1f}G"


def format_nvme_units(units: Any) -> str:
    """Format NVMe data units (1 unit = 512 KB) into SI string matching nvme-cli."""
    if isinstance(units, bool) or units is None:
        return "N/A"
    try:
        bytes_val = int(units) * 512_000
        if bytes_val < 0:
            return "N/A"
        kb = bytes_val / 1e3
        if kb < 999.95:
            return f"{kb:.1f} KB"
        mb = bytes_val / 1e6
        if mb < 999.95:
            return f"{mb:.1f} MB"
        gb = bytes_val / 1e9
        if gb < 999.95:
            return f"{gb:.1f} GB"
        tb = bytes_val / 1e12
        if tb < 99.995:
            return f"{tb:.2f} TB"
        if tb < 999.95:
            return f"{tb:.1f} TB"
        pb = bytes_val / 1e15
        if pb < 99.995:
            return f"{pb:.2f} PB"
        return f"{pb:.1f} PB"
    except (ValueError, TypeError, OverflowError):
        return "N/A"


def format_temperatures(temps: list[Any]) -> str:
    """Deduplicate up to three sane integer Celsius sensors with a single trailing unit."""
    cleaned: list[int] = []
    seen: set[int] = set()
    for temp in temps:
        if not _is_number(temp) or not (-40.0 <= temp <= 150.0):
            continue
        rounded = round(temp)
        if rounded not in seen:
            seen.add(rounded)
            cleaned.append(rounded)
            if len(cleaned) == 3:
                break
    if not cleaned:
        return "N/A"
    return f"{'│'.join(str(t) for t in cleaned)}°C"


def _fmt_counter(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    if isinstance(val, int):
        return str(val)
    text = str(val).strip()
    return text or "N/A"


@dataclass(slots=True, frozen=True)
class BlockStats:
    timestamp: float
    read_ios: int
    read_sectors: int
    read_ticks: int
    write_ios: int
    write_sectors: int
    write_ticks: int
    io_ticks: int
    discard_ios: int = 0
    discard_ticks: int = 0
    flush_ios: int = 0
    flush_ticks: int = 0


@dataclass(slots=True, frozen=True)
class SmartInfo:
    temp: str = "N/A"
    tbr: str = "N/A"
    tbw: str = "N/A"
    health: str = "N/A"
    power_cycles: str = "N/A"
    power_on_hours: str = "N/A"
    unsafe_shutdowns: str = "N/A"
    media_errors: str = "N/A"
    critical_warning: str = "N/A"
    therm_t1: str = "N/A"


def _merge_smart(prev: SmartInfo, fresh: SmartInfo) -> SmartInfo:
    """Merge non-N/A fields from fresh telemetry onto cached SMART values."""
    return SmartInfo(
        temp=fresh.temp if fresh.temp != "N/A" else prev.temp,
        tbr=fresh.tbr if fresh.tbr != "N/A" else prev.tbr,
        tbw=fresh.tbw if fresh.tbw != "N/A" else prev.tbw,
        health=fresh.health if fresh.health != "N/A" else prev.health,
        power_cycles=fresh.power_cycles if fresh.power_cycles != "N/A" else prev.power_cycles,
        power_on_hours=fresh.power_on_hours if fresh.power_on_hours != "N/A" else prev.power_on_hours,
        unsafe_shutdowns=fresh.unsafe_shutdowns if fresh.unsafe_shutdowns != "N/A" else prev.unsafe_shutdowns,
        media_errors=fresh.media_errors if fresh.media_errors != "N/A" else prev.media_errors,
        critical_warning=fresh.critical_warning if fresh.critical_warning != "N/A" else prev.critical_warning,
        therm_t1=fresh.therm_t1 if fresh.therm_t1 != "N/A" else prev.therm_t1,
    )


@dataclass(slots=True, frozen=True)
class DeviceMeta:
    size: str = "?"
    dtype: str = "DISK"
    model: str = "N/A"
    rota: bool = False
    smart: SmartInfo = SmartInfo()


class SysStatParser:
    @staticmethod
    def _is_emmc_hw_part(dev: str) -> bool:
        return dev.startswith("mmcblk") and ("boot" in dev or "rpmb" in dev)

    @staticmethod
    def _read_sysfs_int(path: str) -> int | None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    @staticmethod
    def _get_active_zram_names(candidates: list[str]) -> set[str]:
        """Identify active ZRAM devices via swaps, mounts, and sysfs holders in one pass."""
        active: set[str] = set()
        remaining = set(candidates)

        for dev in tuple(remaining):
            try:
                if os.listdir(f"/sys/block/{dev}/holders"):
                    active.add(dev)
                    remaining.discard(dev)
            except OSError:
                pass
        if not remaining:
            return active

        dev_paths = {f"/dev/{dev}": dev for dev in remaining}
        try:
            with open("/proc/swaps", "r", encoding="utf-8") as f:
                next(f, None)
                for line in f:
                    fields = line.split(maxsplit=1)
                    if fields and (dev := dev_paths.get(fields[0])) is not None:
                        active.add(dev)
                        remaining.discard(dev)
        except OSError:
            pass
        if not remaining:
            return active

        dev_paths = {f"/dev/{dev}": dev for dev in remaining}
        try:
            with open("/proc/mounts", "r", encoding="utf-8") as f:
                for line in f:
                    fields = line.split(maxsplit=1)
                    if not fields:
                        continue
                    src = fields[0]
                    dev = dev_paths.get(src)
                    if dev is None and src.startswith("/dev/"):
                        try:
                            dev = dev_paths.get(os.path.realpath(src))
                        except OSError:
                            dev = None
                    if dev is not None:
                        active.add(dev)
                        remaining.discard(dev)
                        if not remaining:
                            break
        except OSError:
            pass
        return active

    @staticmethod
    def discover_block_devices() -> list[str] | None:
        """Enumerate active physical and ZRAM block devices from sysfs."""
        try:
            entries = os.listdir("/sys/block")
        except OSError:
            return None

        devices: list[str] = []
        zram_candidates: list[str] = []
        for dev in entries:
            if dev.startswith(_EXCLUDED_BLOCK_PREFIXES) or SysStatParser._is_emmc_hw_part(dev):
                continue
            if SysStatParser._read_sysfs_int(f"/sys/block/{dev}/hidden") == 1:
                continue
            size = SysStatParser._read_sysfs_int(f"/sys/block/{dev}/size")
            if size is None or size <= 0:
                continue
            if dev.startswith("zram"):
                zram_candidates.append(dev)
            else:
                devices.append(dev)

        if zram_candidates:
            devices.extend(SysStatParser._get_active_zram_names(zram_candidates))
        devices.sort()
        return devices

    @staticmethod
    def seed_device_meta(dev: str) -> DeviceMeta:
        """Seed immediate sysfs capacity and rotational flag to avoid tick-0 layout jumps."""
        sectors = SysStatParser._read_sysfs_int(f"/sys/block/{dev}/size")
        size = format_bytes(sectors * 512) if sectors and sectors > 0 else "?"
        rota = SysStatParser._read_sysfs_int(f"/sys/block/{dev}/queue/rotational") == 1
        if dev.startswith("zram"):
            return DeviceMeta(size=size, dtype="ZRAM", model="Compressed RAM", rota=False)
        dtype = "NVME" if dev.startswith("nvme") else "DISK"
        return DeviceMeta(size=size, dtype=dtype, model="N/A", rota=rota)

    @staticmethod
    def get_all_block_stats(devices: set[str]) -> dict[str, BlockStats]:
        """Read all requested block device counters in a single /proc/diskstats pass."""
        if not devices:
            return {}
        now = time.perf_counter()
        stats: dict[str, BlockStats] = {}
        try:
            with open("/proc/diskstats", "r", encoding="utf-8") as f:
                for line in f:
                    head = line.split(maxsplit=3)
                    if len(head) < 4:
                        continue
                    dev = head[2].replace("/", "!")
                    if dev not in devices:
                        continue
                    fields = line.split()
                    if len(fields) < 20:
                        continue
                    stats[dev] = BlockStats(
                        timestamp=now,
                        read_ios=int(fields[3]),
                        read_sectors=int(fields[5]),
                        read_ticks=int(fields[6]),
                        write_ios=int(fields[7]),
                        write_sectors=int(fields[9]),
                        write_ticks=int(fields[10]),
                        io_ticks=int(fields[12]),
                        discard_ios=int(fields[14]),
                        discard_ticks=int(fields[17]),
                        flush_ios=int(fields[18]),
                        flush_ticks=int(fields[19]),
                    )
                    if len(stats) == len(devices):
                        break
        except (OSError, ValueError, IndexError):
            pass
        return stats

    @staticmethod
    def get_hwmon_temp(device: str) -> str:
        """Read kernel hwmon temperatures (NVMe single/multipath and SATA drivetemp)."""
        dev_dir = Path("/sys/block") / device / "device"
        if not dev_dir.exists():
            return "N/A"
        sensor_paths: list[Path] = []
        for pattern in (
            "hwmon/hwmon*/temp*_input",
            "hwmon*/temp*_input",
            "nvme*/hwmon*/temp*_input",
        ):
            found = sorted(dev_dir.glob(pattern))
            if found:
                sensor_paths.extend(found)
                break
        temps: list[float] = []
        for path in sensor_paths:
            try:
                temps.append(int(path.read_text(encoding="utf-8").strip()) / 1000.0)
            except (OSError, ValueError):
                continue
        return format_temperatures(temps)

    @staticmethod
    def _parse_nvme_critical_warning(cw: Any) -> str:
        if _is_int(cw):
            return str(cw)
        if isinstance(cw, dict):
            val = cw.get("value")
            if _is_int(val):
                return str(val)
            active = sum(
                1 for v in cw.values()
                if (isinstance(v, bool) and v) or (_is_int(v) and v != 0)
            )
            return str(active)
        if isinstance(cw, str) and cw.strip():
            return cw.strip()
        return "N/A"

    @staticmethod
    def _get_nvme_smart(device: str) -> tuple[SmartInfo | None, bool]:
        """Query NVMe SMART log via nvme-cli v2 JSON. Returns (SmartInfo | None, timed_out)."""
        dev_path = f"/dev/{device.replace('!', '/')}"
        cmd = [
            "nvme", "log", "smart", dev_path,
            "-o", "json",
            "--output-format-version=2",
            "--timeout=1500",
            "--no-retries",
        ]
        try:
            res = _run_privileged(cmd, timeout=2.0)
        except subprocess.TimeoutExpired:
            return None, True
        except OSError:
            return None, False

        if res.returncode != 0 or not res.stdout:
            return None, False
        try:
            data = json.loads(res.stdout)
        except ValueError:
            return None, False
        if not isinstance(data, dict):
            return None, False

        temps = [
            data.get("temperature"),
            *(data.get(f"temperature_sensor_{i}") for i in range(1, 9)),
        ]
        temp_str = format_temperatures([
            temp - 273 for temp in temps
            if _is_number(temp) and 200.0 <= temp <= 500.0
        ])

        health = "N/A"
        pct_used = data.get("percent_used")
        if pct_used is None:
            pct_used = data.get("percentage_used")
        if _is_int(pct_used) and pct_used >= 0:
            health = f"{max(0, 100 - pct_used)}%"

        tbr = format_nvme_units(data.get("data_units_read"))
        tbw = format_nvme_units(data.get("data_units_written"))

        media_raw = data.get("media_errors")
        media_errors = format_compact_int(media_raw) if _is_int(media_raw) and media_raw >= 0 else _fmt_counter(media_raw)

        t1_raw = data.get("thm_temp1_total_time")
        therm_t1 = format_duration(t1_raw) if _is_int(t1_raw) and t1_raw >= 0 else "N/A"

        return SmartInfo(
            temp=temp_str,
            tbr=tbr,
            tbw=tbw,
            health=health,
            power_cycles=_fmt_counter(data.get("power_cycles")),
            power_on_hours=_fmt_counter(data.get("power_on_hours")),
            unsafe_shutdowns=_fmt_counter(data.get("unsafe_shutdowns")),
            media_errors=media_errors,
            critical_warning=SysStatParser._parse_nvme_critical_warning(data.get("critical_warning")),
            therm_t1=therm_t1,
        ), False

    @staticmethod
    def _get_smartctl_data(device: str, *, is_rotational: bool = False) -> SmartInfo | None:
        """Query smartmontools 7.5 compact JSON while respecting HDD standby state."""
        cmd = ["smartctl", "--json=c", "-H", "-A", "-i", "-l", "devstat"]
        if is_rotational:
            cmd.extend(["-n", "standby,3"])
        cmd.append(f"/dev/{device.replace('!', '/')}")
        try:
            res = _run_privileged(cmd, timeout=3.0)
            if is_rotational and res.returncode == 3:
                return None
            if not res.stdout:
                return None
            data = json.loads(res.stdout)
            if not isinstance(data, dict):
                return None
            return SysStatParser.parse_smartctl(data)
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            return None

    @staticmethod
    def parse_smartctl(data: dict[str, Any]) -> SmartInfo | None:
        """Parse smartmontools 7.5 JSON without guessing vendor-specific units."""
        values: dict[str, str] = {}

        nvme = data.get("nvme_smart_health_information_log")
        if isinstance(nvme, dict) and nvme:
            pct = nvme.get("percentage_used")
            if _is_int(pct) and pct >= 0:
                values["health"] = f"{max(0, 100 - pct)}%"
            for key, field in (("tbr", "data_units_read"), ("tbw", "data_units_written")):
                if field in nvme:
                    formatted = format_nvme_units(nvme[field])
                    if formatted != "N/A":
                        values[key] = formatted
            for key in ("power_cycles", "power_on_hours", "unsafe_shutdowns", "critical_warning"):
                val = _fmt_counter(nvme.get(key))
                if val != "N/A":
                    values[key] = val
            me = nvme.get("media_errors")
            if _is_int(me) and me >= 0:
                values["media_errors"] = format_compact_int(me)
            temps = [nvme.get("temperature"), *(nvme.get("temperature_sensors") or ())]
            t_str = format_temperatures(temps)
            if t_str != "N/A":
                values["temp"] = t_str
            t1 = nvme.get("thermal_mgmt_temperature_1_total_time")
            if _is_int(t1) and t1 >= 0:
                values["therm_t1"] = format_duration(t1)

        # smartmontools 7.5 unified endurance object (ATA, SCSI, NVMe)
        endurance = data.get("endurance_used")
        if isinstance(endurance, dict):
            eu_pct = endurance.get("current_percent")
            if _is_int(eu_pct) and eu_pct >= 0:
                values.setdefault("health", f"{max(0, 100 - eu_pct)}%")

        stats: dict[tuple[Any, Any], int] = {
            (page.get("number"), item.get("offset")): item["value"]
            for page in data.get("ata_device_statistics", {}).get("pages", [])
            if isinstance(page, dict)
            for item in page.get("table", [])
            if isinstance(item, dict)
            and isinstance(item.get("flags"), dict)
            and item["flags"].get("valid") is True
            and _is_int(item.get("value"))
        }
        sector_size = data.get("logical_block_size")
        if _is_int(sector_size) and sector_size > 0:
            for key, offset in (("tbw", 0x18), ("tbr", 0x28)):
                if (1, offset) in stats and stats[1, offset] >= 0:
                    values.setdefault(key, format_bytes(stats[1, offset] * sector_size))
        if (7, 8) in stats and stats[7, 8] >= 0:
            values.setdefault("health", f"{max(0, 100 - stats[7, 8])}%")
        for key, offset in (("power_cycles", 8), ("power_on_hours", 16)):
            if (1, offset) in stats and stats[1, offset] >= 0:
                values.setdefault(key, str(stats[1, offset]))

        units = {
            "Lifetime_Writes_GiB": ("tbw", 1024 ** 3),
            "Lifetime_Reads_GiB": ("tbr", 1024 ** 3),
            "Host_Writes_32MiB": ("tbw", 32 * 1024 ** 2),
            "Host_Reads_32MiB": ("tbr", 32 * 1024 ** 2),
        }
        for attr in data.get("ata_smart_attributes", {}).get("table", []):
            if not isinstance(attr, dict):
                continue
            name = attr.get("name", "")
            raw = attr.get("raw", {}).get("value") if isinstance(attr.get("raw"), dict) else None
            if not _is_int(raw) or raw < 0:
                continue
            if name in units:
                key, multiplier = units[name]
                values.setdefault(key, format_bytes(raw * multiplier))
            if name in ("SSD_Life_Left", "Percent_Lifetime_Remain"):
                remaining = attr.get("value")
                if _is_int(remaining) and 0 <= remaining <= 100:
                    values.setdefault("health", f"{remaining}%")
            if name in ("Unsafe_Shutdown_Count", "Unexpect_Power_Loss_Ct"):
                values.setdefault("unsafe_shutdowns", str(raw))
            if name == "Reported_Uncorrect":
                values.setdefault("media_errors", format_compact_int(raw))

        if "temp" not in values:
            temp_obj = data.get("temperature")
            current_temp = temp_obj.get("current") if isinstance(temp_obj, dict) else None
            if current_temp is None:
                current_temp = stats.get((5, 8))
            t_str = format_temperatures([current_temp])
            if t_str != "N/A":
                values["temp"] = t_str

        smart_status = data.get("smart_status")
        passed = smart_status.get("passed") if isinstance(smart_status, dict) else None
        if passed is False:
            values["health"] = "FAILED"
        elif passed is True:
            values.setdefault("health", "PASSED")

        pot = data.get("power_on_time")
        pot_hours = pot.get("hours") if isinstance(pot, dict) else None
        for key, value in (("power_cycles", data.get("power_cycle_count")),
                           ("power_on_hours", pot_hours)):
            if _is_int(value) and value >= 0:
                values.setdefault(key, str(value))

        return SmartInfo(**values) if values else None

    @staticmethod
    def get_smart_data(device: str, *, is_rotational: bool = False) -> SmartInfo | None:
        """Fetch SMART or hwmon telemetry, returning None on standby skip or failure."""
        if device.startswith(_NO_SMART_PREFIXES):
            return None

        if not _smart_access:
            hw_temp = SysStatParser.get_hwmon_temp(device)
            return SmartInfo(temp=hw_temp) if hw_temp != "N/A" else None

        info: SmartInfo | None = None
        if device.startswith("nvme") and _HAS_NVME:
            info, timed_out = SysStatParser._get_nvme_smart(device)
            if timed_out:
                return None

        if info is None and _HAS_SMARTCTL:
            info = SysStatParser._get_smartctl_data(device, is_rotational=is_rotational)

        if info is not None:
            if info.temp == "N/A":
                hw_temp = SysStatParser.get_hwmon_temp(device)
                if hw_temp != "N/A":
                    info = replace(info, temp=hw_temp)
            return info

        if not _HAS_SMARTCTL:
            hw_temp = SysStatParser.get_hwmon_temp(device)
            if hw_temp != "N/A":
                return SmartInfo(temp=hw_temp)
        return None

    @staticmethod
    def get_ram_buffers() -> tuple[float, float]:
        """Read kernel dirty and writeback page cache sizes in MiB from /proc/meminfo."""
        dirty = writeback = 0.0
        found = 0
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("Dirty:"):
                        dirty = float(line.split()[1]) / 1024.0
                        found += 1
                    elif line.startswith("Writeback:"):
                        writeback = float(line.split()[1]) / 1024.0
                        found += 1
                    if found == 2:
                        break
        except (OSError, IndexError, ValueError):
            pass
        return dirty, writeback

    @staticmethod
    def get_basic_metadata() -> frozendict[str, DeviceMeta] | None:
        """Query lsblk once for device model, transport, rotational flag, and display size."""
        try:
            res = subprocess.run(
                ["lsblk", "--json", "--list", "--output", "KNAME,SIZE,TYPE,MODEL,ROTA,TRAN"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
                timeout=3.0,
            )
            data = json.loads(res.stdout)
            results: dict[str, DeviceMeta] = {}
            for dev in data.get("blockdevices", []):
                kname = dev.get("kname")
                if not kname:
                    continue
                name = str(kname).replace("/", "!")
                if (
                    dev.get("type") == "part"
                    or name.startswith(_EXCLUDED_BLOCK_PREFIXES)
                    or SysStatParser._is_emmc_hw_part(name)
                ):
                    continue
                is_zram = name.startswith("zram")
                dtype = str(
                    dev.get("tran")
                    or ("ZRAM" if is_zram else "NVME" if name.startswith("nvme") else dev.get("type") or "DISK")
                ).upper().strip()
                model = str(
                    dev.get("model") or ("Compressed RAM" if is_zram else "N/A")
                ).strip()
                results[name] = DeviceMeta(
                    size=str(dev.get("size") or "?").strip(),
                    dtype=dtype,
                    model=model,
                    rota=dev.get("rota") in (True, 1, "1", "true", "True"),
                )
            return frozendict(results)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            return None


# ============================================================================
# 4. TEXTUAL WIDGETS & ZERO-MARKUP DRIVE CARD
# ============================================================================
class DriveWidget(Static, can_focus=True):
    DEFAULT_CSS = f"""
    DriveWidget {{
        border: solid {MUTED};
        background: {BG};
        height: auto;
        margin: 0 0 1 0;
        padding: 0 1;
        transition: border 150ms;
    }}
    DriveWidget:focus {{
        border: solid {ACCENT};
        background: {BG};
    }}
    """

    def __init__(self, dev_name: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.dev_name = dev_name
        self.history_read: deque[float] = deque([0.0] * 16, maxlen=16)
        self.history_write: deque[float] = deque([0.0] * 16, maxlen=16)
        self.peak_read: float = 10.0
        self.peak_write: float = 10.0
        self.prev_stats: BlockStats | None = None
        self._title_key: tuple[str, str, str] | None = None

    def generate_sparkline(
        self,
        data: deque[float],
        current_peak: float,
        width: int = 16,
        color_hex: str = ACCENT,
    ) -> tuple[Text, float]:
        """Build a fixed-width styled sparkline where any active I/O renders visibly."""
        ticks = "▁▂▃▄▅▆▇█"
        visible = list(data)[-width:]
        line = Text(" " * (width - len(visible)), style=SPARK_BASE_COL, overflow="crop")
        if not visible:
            return line, 10.0
        new_peak = max(max(visible), current_peak * 0.90, 10.0)
        n_ticks = len(ticks)
        for value in visible:
            if value <= 0.01:
                line.append(" ", style=SPARK_BASE_COL)
            else:
                index = min(int((min(value / new_peak, 1.0) ** 0.6) * n_ticks), n_ticks - 1)
                line.append(ticks[index], style=color_hex)
        return line, new_peak

    def tick_update(self, curr: BlockStats, meta: DeviceMeta) -> None:
        is_compact = meta.rota or self.dev_name.startswith("zram")
        smart = meta.smart

        title_key = (meta.size, meta.dtype, meta.model)
        if title_key != self._title_key:
            self.border_title = (
                f"[bold {FG}]/dev/{self.dev_name.replace('!', '/')}[/]  [{MUTED}]│[/]  "
                f"[{ACCENT}]{escape(meta.size)}[/]  [{MUTED}]│[/]  "
                f"[{SUCCESS}]{escape(meta.dtype)}[/]  [{MUTED}]│[/]  "
                f"[{WARNING}]{escape(meta.model)}[/]"
            )
            self._title_key = title_key

        reset = self.prev_stats is not None and (
            curr.read_sectors < self.prev_stats.read_sectors
            or curr.write_sectors < self.prev_stats.write_sectors
        )
        if reset:
            self.history_read.clear()
            self.history_read.extend([0.0] * 16)
            self.history_write.clear()
            self.history_write.extend([0.0] * 16)
            self.peak_read = self.peak_write = 10.0

        if self.prev_stats is None or reset:
            self.prev_stats = curr
            r_bps = w_bps = r_iops = w_iops = await_ms = util_pct = 0.0
        else:
            prev = self.prev_stats
            dt = curr.timestamp - prev.timestamp
            if dt > 0.0:
                r_sec_d = max(0, curr.read_sectors - prev.read_sectors)
                w_sec_d = max(0, curr.write_sectors - prev.write_sectors)
                r_io_d = max(0, curr.read_ios - prev.read_ios)
                w_io_d = max(0, curr.write_ios - prev.write_ios)
                d_io_d = max(0, curr.discard_ios - prev.discard_ios)
                f_io_d = max(0, curr.flush_ios - prev.flush_ios)

                total_ios_d = r_io_d + w_io_d + d_io_d + f_io_d
                total_ticks_d = (
                    max(0, curr.read_ticks - prev.read_ticks)
                    + max(0, curr.write_ticks - prev.write_ticks)
                    + max(0, curr.discard_ticks - prev.discard_ticks)
                    + max(0, curr.flush_ticks - prev.flush_ticks)
                )
                io_ticks_d = max(0, curr.io_ticks - prev.io_ticks)

                r_bps = (r_sec_d * 512.0) / dt
                w_bps = (w_sec_d * 512.0) / dt
                r_iops = r_io_d / dt
                w_iops = w_io_d / dt
                util_pct = min((io_ticks_d / 1000.0) / dt * 100.0, 100.0)
                await_ms = (total_ticks_d / total_ios_d) if total_ios_d > 0 else 0.0

                self.history_read.append(r_bps / 1_048_576.0)
                self.history_write.append(w_bps / 1_048_576.0)
                self.prev_stats = curr
            else:
                r_bps = w_bps = r_iops = w_iops = await_ms = util_pct = 0.0

        read_total_str = format_bytes(curr.read_sectors * 512)
        write_total_str = format_bytes(curr.write_sectors * 512)
        r_spd = format_rate(r_bps)
        w_spd = format_rate(w_bps)
        r_iops_str = format_iops(r_iops)
        w_iops_str = format_iops(w_iops)
        lat_str = format_latency(await_ms)
        lat_col = ERROR if await_ms >= 50.0 else (WARNING if await_ms >= 15.0 else FG)

        r_spark, self.peak_read = self.generate_sparkline(
            self.history_read, self.peak_read, width=16, color_hex=SUCCESS
        )
        w_spark, self.peak_write = self.generate_sparkline(
            self.history_write, self.peak_write, width=16, color_hex=ACCENT
        )

        table = Table.grid(padding=(0, 1), expand=True)
        table.add_column("C1_L", justify="left", no_wrap=True, width=10)
        table.add_column("C1_V", justify="left", no_wrap=True, width=10)
        table.add_column("F1", ratio=1)
        table.add_column("C2", justify="left", no_wrap=True, width=23)
        table.add_column("F2", ratio=1)
        table.add_column("C3", justify="left", no_wrap=True, width=17)
        table.add_column("F3", ratio=1)
        table.add_column("C4", justify="left", no_wrap=True, width=19)

        if is_compact:
            if smart.temp != "N/A":
                compact_temp = smart.temp
                if len(r_iops_str) + 1 + len(compact_temp) > 19:
                    compact_temp = f"{compact_temp.split('│', 1)[0].rstrip('°C')}°C"
                r_c4 = Text.assemble((r_iops_str, SUCCESS), " ", (compact_temp, TEMP_COL))
            else:
                r_c4 = Text(f"{r_iops_str:>10}", style=SUCCESS)
            w_c4 = Text.assemble((w_iops_str, ACCENT), " ", (lat_str, f"bold {lat_col}"))
        else:
            r_c4 = Text(f"{r_iops_str:>12}", style=SUCCESS)
            w_c4 = Text(f"{w_iops_str:>12}", style=ACCENT)

        # Row 1: Read activity
        table.add_row(
            LBL_READ,
            Text(read_total_str, style=f"bold {SUCCESS}"),
            "",
            Text.assemble(LBL_SPARK_READ, r_spark),
            "",
            Text(f"{r_spd:>12}", style=f"bold {FG}"),
            "",
            r_c4,
        )

        # Row 2: Write activity
        table.add_row(
            LBL_WRITE,
            Text(write_total_str, style=f"bold {ACCENT}"),
            "",
            Text.assemble(LBL_SPARK_WRITE, w_spark),
            "",
            Text(f"{w_spd:>12}", style=f"bold {FG}"),
            "",
            w_c4,
        )

        if not is_compact:
            m_str = smart.media_errors.strip()
            if m_str in ("N/A", "?", ""):
                err_col = MUTED
            elif m_str in ("0", "0x0", "0x00"):
                err_col = SUCCESS
            else:
                err_col = ERROR

            c_str = smart.critical_warning.strip()
            if c_str in ("N/A", "?", ""):
                crit_col = MUTED
            elif c_str in ("0", "0x0", "0x00"):
                crit_col = SUCCESS
            else:
                crit_col = ERROR

            h_str = smart.health.strip()
            if h_str == "FAILED":
                health_col = ERROR
            elif h_str in ("N/A", "?", ""):
                health_col = MUTED
            elif h_str.endswith("%"):
                try:
                    h_val = int(h_str[:-1])
                    health_col = ERROR if h_val < 30 else (WARNING if h_val < 70 else ACCENT)
                except ValueError:
                    health_col = ACCENT
            else:
                health_col = SUCCESS

            u_str = smart.unsafe_shutdowns.strip()
            if u_str in ("N/A", "?", ""):
                pwr_cut_col = MUTED
            elif u_str in ("0", "0x0"):
                pwr_cut_col = SUCCESS
            else:
                pwr_cut_col = WARNING

            t1_str = smart.therm_t1.strip()
            if t1_str in ("N/A", "?", ""):
                t1_col = MUTED
            elif t1_str in ("0s", "0"):
                t1_col = SUCCESS
            else:
                t1_col = WARNING

            util_col = ERROR if util_pct >= 85.0 else (WARNING if util_pct >= 50.0 else FG)

            # Row 3: Latency / Utilization / Critical Warning / Power Cycles
            table.add_row(
                LBL_LATENCY,
                Text(lat_str, style=f"bold {lat_col}"),
                "",
                Text.assemble(LBL_BUSY, (f"{util_pct:>5.1f}%", f"bold {util_col}")),
                "",
                Text.assemble(LBL_CRITICAL, (f"{c_str:>6}", f"bold {crit_col}")),
                "",
                Text.assemble(LBL_PWR_CYC, (f"{smart.power_cycles:>7}", f"bold {FG}")),
            )

            # Row 4: Total Read / Health / Media Errors / Power-On Hours
            table.add_row(
                LBL_TOTAL_RD,
                Text(smart.tbr, style=f"bold {SUCCESS}"),
                "",
                Text.assemble(LBL_HEALTH, (f"{h_str:>6}", f"bold {health_col}")),
                "",
                Text.assemble(LBL_ERRORS, (f"{m_str:>6}", f"bold {err_col}")),
                "",
                Text.assemble(LBL_PWR_HRS, (f"{smart.power_on_hours:>7}", f"bold {FG}")),
            )

            # Row 5: Total Write / Temperature / Thermal Throttle T1 / Unsafe Shutdowns
            table.add_row(
                LBL_TOTAL_WR,
                Text(smart.tbw, style=f"bold {ACCENT}"),
                "",
                Text.assemble(LBL_TEMP, (f"{smart.temp:>6}", f"bold {TEMP_COL}")),
                "",
                Text.assemble(LBL_T1_TIME, (f"{t1_str:>6}", f"bold {t1_col}")),
                "",
                Text.assemble(LBL_PWR_CUT, (f"{u_str:>7}", f"bold {pwr_cut_col}")),
            )

        self.update(table)


# ============================================================================
# 5. SCREENS, MESSAGES & APPLICATION LIFECYCLE
# ============================================================================
class ShortcutsScreen(ModalScreen[None]):
    AUTO_FOCUS = None
    BINDINGS = [
        Binding("escape", "dismiss", "Dismiss", priority=True),
        Binding("f1", "dismiss", "Dismiss", priority=True),
        Binding("question_mark", "dismiss", "Dismiss", priority=True),
        Binding("q", "dismiss", "Dismiss", priority=True),
        Binding("enter", "dismiss", "Dismiss"),
        Binding("space", "dismiss", "Dismiss"),
    ]

    def compose(self) -> ComposeResult:
        with Container(id="help_dialog"):
            yield Static("󰌌 Dusky Disk Monitor Shortcuts", id="modal-title")

            text = Text()
            text.append("Drive Navigation (Vim & Keys)\n", style=f"bold {ACCENT}")
            text.append("  j / Down       Select next drive\n")
            text.append("  k / Up         Select previous drive\n")
            text.append("  g / Home       Jump to first drive\n")
            text.append("  G / End        Jump to last drive\n\n")

            text.append("Card Reordering\n", style=f"bold {ACCENT}")
            text.append("  J / Shift+Down Move selected drive down\n")
            text.append("  K / Shift+Up   Move selected drive up\n\n")

            text.append("Actions & Controls\n", style=f"bold {ACCENT}")
            text.append("  s / Sync Btn   Flush dirty page cache to disks (sync)\n")
            text.append("  F1 / ?         Open / close this shortcuts modal\n")
            text.append("  q / Ctrl+C     Quit monitor\n\n")
            text.append("BUSY is kernel active time, not SSD bandwidth saturation.\n")
            text.append("Health % estimates remaining endurance, not overall reliability.\n")
            text.append("Unsupported or standby SMART metrics preserve last value or show N/A.\n")

            yield Static(text, id="modal-text")

            with Horizontal(id="modal_btn_container"):
                yield Button("Close [F1 / Esc]", id="btn_modal_close")

    @on(Button.Pressed, "#btn_modal_close")
    def on_close_click(self) -> None:
        self.dismiss(None)

    @on(events.Click)
    def on_background_click(self, event: events.Click) -> None:
        if event.control is self:
            self.dismiss(None)

    def action_dismiss(self) -> None:
        self.dismiss(None)


class TopologyLoaded(Message):
    """Deliver an immutable lsblk topology snapshot (or None on transient failure)."""

    def __init__(self, topology: frozendict[str, DeviceMeta] | None) -> None:
        super().__init__()
        self.topology = topology


class SmartLoaded(Message):
    """Deliver immutable per-device SMART/hwmon updates for successful queries only."""

    def __init__(self, updates: frozendict[str, SmartInfo]) -> None:
        super().__init__()
        self.updates = updates


class SyncFinished(Message):
    """Deliver asynchronous os.sync completion state to the UI."""

    def __init__(self, state: str) -> None:
        super().__init__()
        self.state = state


class MainScreen(Screen[None]):
    AUTO_FOCUS = None
    BINDINGS = [
        Binding("f1", "help", "Help", priority=True),
        Binding("question_mark", "help", "Help", priority=True),
        Binding("j", "next_drive", "Next Drive"),
        Binding("k", "prev_drive", "Prev Drive"),
        Binding("down", "next_drive", "Next Drive", priority=True),
        Binding("up", "prev_drive", "Prev Drive", priority=True),
        Binding("J", "move_down", "Move Down"),
        Binding("K", "move_up", "Move Up"),
        Binding("shift+down", "move_down", "Move Down", priority=True),
        Binding("shift+up", "move_up", "Move Up", priority=True),
        Binding("g", "first_drive", "First Drive"),
        Binding("home", "first_drive", "First Drive", priority=True),
        Binding("G", "last_drive", "Last Drive"),
        Binding("end", "last_drive", "Last Drive", priority=True),
        Binding("s", "sync", "Sync"),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, DeviceMeta] = {}
        self.drive_widgets: dict[str, DriveWidget] = {}
        self._topology_worker: Worker[None] | None = None
        self._smart_worker: Worker[None] | None = None
        self._topology_dirty = False
        self._topology_retry_countdown = 0
        self._topology_retries_left = 0
        self._smart_dirty = False
        self._syncing = False
        self._ticking = False
        self.sync_button = Button("󰚰 Sync", id="btn_sync")
        self.ram_text = Static(id="ram_txt")
        self.drive_scroll = VerticalScroll(id="main_scroll")

    def compose(self) -> ComposeResult:
        with Horizontal(id="ram_bar"):
            yield Button("󰌌 F1", id="btn_help")
            yield self.ram_text
            yield self.sync_button
        yield self.drive_scroll

    async def on_mount(self) -> None:
        await self.tick()
        self._topology_retries_left = 3
        self._request_topology_refresh()
        self._request_smart_refresh()
        self.set_interval(1.0, self.tick)
        self.set_interval(20.0, self._request_smart_refresh)

    def on_unmount(self) -> None:
        self.app.workers.cancel_all()
        _sudo_keepalive_stop.set()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_sync":
            self.action_sync()
        elif event.button.id == "btn_help":
            self.action_help()

    def action_sync(self) -> None:
        if self._syncing:
            return
        self._syncing = True
        self._set_sync_state("syncing")
        self._do_sync()

    @work(thread=True, group="sync")
    def _do_sync(self) -> None:
        """Flush dirty page cache without blocking the UI event loop."""
        worker = get_current_worker()
        try:
            os.sync()
        except OSError:
            state = "failed"
        else:
            state = "synced"
        if not worker.is_cancelled:
            self.post_message(SyncFinished(state))

    def on_sync_finished(self, event: SyncFinished) -> None:
        self._set_sync_state(event.state)
        self.set_timer(1.8, lambda: self._set_sync_state("idle"))

    def _set_sync_state(self, state: str) -> None:
        btn = self.sync_button
        btn.set_class(state == "syncing", "-syncing")
        btn.set_class(state == "synced", "-synced")
        btn.disabled = state != "idle"
        btn.label = {
            "syncing": "󱑂 Syncing",
            "synced": "󰄬 Synced!",
            "failed": "Failed!",
            "idle": "󰚰 Sync",
        }[state]
        if state == "idle":
            self._syncing = False

    # ------------------------------------------------------------------------
    # Track A: Event-driven topology refresh (lsblk)
    # ------------------------------------------------------------------------
    def _request_topology_refresh(self) -> None:
        if self._topology_worker is None or self._topology_worker.is_finished:
            self._topology_dirty = False
            self._topology_retry_countdown = 0
            self._topology_worker = self._fetch_topology()
        else:
            self._topology_dirty = True

    @work(thread=True, group="topology")
    def _fetch_topology(self) -> None:
        worker = get_current_worker()
        topology = SysStatParser.get_basic_metadata()
        if not worker.is_cancelled:
            self.post_message(TopologyLoaded(topology))

    def on_topology_loaded(self, event: TopologyLoaded) -> None:
        self._topology_worker = None
        if event.topology is None:
            if self._topology_dirty:
                self._request_topology_refresh()
            elif self._topology_retries_left > 0:
                self._topology_retries_left -= 1
                self._topology_retry_countdown = 5
            return

        missing_any = False
        for dev in self.drive_widgets:
            topo = event.topology.get(dev)
            if topo is None:
                missing_any = True
                continue
            prev = self.meta.get(dev)
            if prev is not None and prev.model in ("N/A", topo.model):
                self.meta[dev] = replace(topo, smart=prev.smart)
            else:
                self.meta[dev] = topo

        if self._topology_dirty:
            self._request_topology_refresh()
        elif missing_any and self._topology_retries_left > 0:
            self._topology_retries_left -= 1
            self._topology_retry_countdown = 5

    # ------------------------------------------------------------------------
    # Track B: Periodic SMART / hwmon polling (20s + hotplug)
    # ------------------------------------------------------------------------
    def _request_smart_refresh(self) -> None:
        targets = tuple(
            (dev, self.meta.get(dev, DeviceMeta()).rota)
            for dev in self.drive_widgets
            if not dev.startswith(_NO_SMART_PREFIXES)
        )
        if not targets:
            return
        if self._smart_worker is None or self._smart_worker.is_finished:
            self._smart_dirty = False
            self._smart_worker = self._fetch_smart(targets)
        else:
            self._smart_dirty = True

    @work(thread=True, group="smart")
    def _fetch_smart(self, targets: tuple[tuple[str, bool], ...]) -> None:
        worker = get_current_worker()
        updates: dict[str, SmartInfo] = {}
        if len(targets) == 1:
            dev, rota = targets[0]
            if (info := SysStatParser.get_smart_data(dev, is_rotational=rota)) is not None:
                updates[dev] = info
        else:
            def _query(item: tuple[str, bool]) -> tuple[str, SmartInfo | None]:
                d, r = item
                return d, SysStatParser.get_smart_data(d, is_rotational=r)

            with ThreadPoolExecutor(max_workers=min(8, len(targets))) as executor:
                for dev, info in executor.map(_query, targets):
                    if worker.is_cancelled:
                        return
                    if info is not None:
                        updates[dev] = info

        if not worker.is_cancelled:
            self.post_message(SmartLoaded(frozendict(updates)))

    def on_smart_loaded(self, event: SmartLoaded) -> None:
        self._smart_worker = None
        for dev, smart in event.updates.items():
            if dev in self.drive_widgets and (cur := self.meta.get(dev)) is not None:
                self.meta[dev] = replace(cur, smart=_merge_smart(cur.smart, smart))
        if self._smart_dirty:
            self._request_smart_refresh()

    # ------------------------------------------------------------------------
    # Circular Navigation & Card Reordering
    # ------------------------------------------------------------------------
    def _ordered_drives(self) -> list[DriveWidget]:
        return [c for c in self.drive_scroll.children if isinstance(c, DriveWidget)]

    def action_next_drive(self) -> None:
        drives = self._ordered_drives()
        if not drives:
            return
        focused = self.focused
        target = drives[(drives.index(focused) + 1) % len(drives)] if focused in drives else drives[0]
        target.focus()
        target.scroll_visible()

    def action_prev_drive(self) -> None:
        drives = self._ordered_drives()
        if not drives:
            return
        focused = self.focused
        target = drives[(drives.index(focused) - 1) % len(drives)] if focused in drives else drives[-1]
        target.focus()
        target.scroll_visible()

    def action_first_drive(self) -> None:
        drives = self._ordered_drives()
        if drives:
            drives[0].focus()
            drives[0].scroll_visible()

    def action_last_drive(self) -> None:
        drives = self._ordered_drives()
        if drives:
            drives[-1].focus()
            drives[-1].scroll_visible()

    def action_move_down(self) -> None:
        focused = self.focused
        if isinstance(focused, DriveWidget):
            drives = self._ordered_drives()
            if len(drives) > 1:
                idx = drives.index(focused)
                if idx < len(drives) - 1:
                    self.drive_scroll.move_child(focused, after=drives[idx + 1])
                else:
                    self.drive_scroll.move_child(focused, before=drives[0])
                focused.scroll_visible()

    def action_move_up(self) -> None:
        focused = self.focused
        if isinstance(focused, DriveWidget):
            drives = self._ordered_drives()
            if len(drives) > 1:
                idx = drives.index(focused)
                if idx > 0:
                    self.drive_scroll.move_child(focused, before=drives[idx - 1])
                else:
                    self.drive_scroll.move_child(focused, after=drives[-1])
                focused.scroll_visible()

    def action_help(self) -> None:
        self.app.push_screen(ShortcutsScreen())

    # ------------------------------------------------------------------------
    # 1-Second Telemetry Tick
    # ------------------------------------------------------------------------
    async def tick(self) -> None:
        if self._ticking:
            return
        self._ticking = True
        try:
            dirty, wb = SysStatParser.get_ram_buffers()
            wb_col = ERROR if wb > 50.0 else (WARNING if wb > 0.0 else SUCCESS)
            dirty_col = WARNING if dirty > 500.0 else ACCENT
            self.ram_text.update(
                Text.assemble(
                    LBL_RAM_DIRTY,
                    (f"{dirty:.1f} MiB", f"bold {dirty_col}"),
                    LBL_SPACER_4,
                    LBL_RAM_BADGE,
                    LBL_SPACER_4,
                    LBL_RAM_WB,
                    (f"{wb:.1f} MiB", f"bold {wb_col}"),
                )
            )

            current_drives = SysStatParser.discover_block_devices()
            if current_drives is None:
                return

            is_initial = not self.drive_widgets
            current_set = set(current_drives)
            removed = self.drive_widgets.keys() - current_set

            focus_restore_idx: int | None = None
            if removed:
                ordered = self._ordered_drives()
                if isinstance(self.focused, DriveWidget) and self.focused.dev_name in removed:
                    focus_restore_idx = ordered.index(self.focused)
                for dev in removed:
                    await self.drive_widgets.pop(dev).remove()
                    self.meta.pop(dev, None)

            new_widgets: list[DriveWidget] = []
            for dev in current_drives:
                if dev not in self.drive_widgets:
                    widget = DriveWidget(id=f"drive_{dev.encode().hex()}", dev_name=dev)
                    self.drive_widgets[dev] = widget
                    self.meta[dev] = SysStatParser.seed_device_meta(dev)
                    new_widgets.append(widget)

            if new_widgets:
                await self.drive_scroll.mount_all(new_widgets)
                if not is_initial:
                    self._topology_retries_left = 3
                    self._request_topology_refresh()
                    self._request_smart_refresh()

            if is_initial and self.drive_widgets:
                next(iter(self.drive_widgets.values())).focus()
            elif focus_restore_idx is not None:
                remaining = self._ordered_drives()
                if remaining:
                    target = remaining[min(focus_restore_idx, len(remaining) - 1)]
                    target.focus()
                    target.scroll_visible()

            if self._topology_retry_countdown > 0:
                self._topology_retry_countdown -= 1
                if self._topology_retry_countdown == 0:
                    self._request_topology_refresh()

            stats_map = SysStatParser.get_all_block_stats(set(self.drive_widgets))
            for dev, widget in self.drive_widgets.items():
                if (curr := stats_map.get(dev)) is not None:
                    widget.tick_update(curr, self.meta.get(dev, DeviceMeta()))
        finally:
            self._ticking = False


class IOMonitorApp(App[None]):
    """Dusky Disk I/O Monitor."""

    TITLE = "Dusky Disk"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+c", "quit", "Quit", priority=True)]

    CSS = f"""
    MainScreen {{
        background: {BG};
        layout: vertical;
    }}

    #ram_bar {{
        height: 1;
        background: {BG};
        color: {FG};
        padding: 0 1;
    }}

    Button#btn_help, Button#btn_sync {{
        height: 1;
        min-width: 0;
        width: 8;
        border: none;
        background: {ACCENT};
        color: {BG};
        text-style: bold;
        padding: 0;
        margin: 0;
    }}

    Button#btn_help:hover, Button#btn_help:focus,
    Button#btn_sync:hover, Button#btn_sync:focus {{
        background: {SUCCESS};
        color: {BG};
    }}

    #ram_txt {{
        width: 1fr;
        height: 1;
        text-align: center;
    }}

    Button#btn_sync.-syncing {{
        background: {WARNING};
        color: {BG};
    }}

    Button#btn_sync.-synced {{
        background: {SUCCESS};
        color: {BG};
    }}

    ShortcutsScreen {{
        align: center middle;
    }}

    #help_dialog {{
        width: 68;
        height: auto;
        max-height: 85%;
        background: {BG};
        border: heavy {ACCENT};
        padding: 1 2;
    }}

    #modal-title {{
        color: {ACCENT};
        text-style: bold;
        text-align: center;
        margin-bottom: 1;
    }}

    #modal-text {{
        color: {FG};
        margin-bottom: 1;
    }}

    #modal_btn_container {{
        height: 1;
        align-horizontal: center;
    }}

    Button#btn_modal_close {{
        height: 1;
        width: auto;
        min-width: 0;
        border: none;
        background: {ACCENT};
        color: {BG};
        text-style: bold;
        padding: 0 1;
        margin: 0;
    }}

    Button#btn_modal_close:hover, Button#btn_modal_close:focus {{
        background: {SUCCESS};
        color: {BG};
    }}

    #main_scroll {{
        height: 1fr;
        padding: 0 1;
        overflow-y: auto;
        scrollbar-size: 1 1;
        scrollbar-background: {BG};
        scrollbar-color: {MUTED};
        scrollbar-color-hover: {ACCENT};
    }}
    """

    def get_default_screen(self) -> MainScreen:
        return MainScreen()


if __name__ == "__main__":
    ensure_smart_access()
    app = IOMonitorApp()
    try:
        app.run()
    finally:
        _sudo_keepalive_stop.set()
