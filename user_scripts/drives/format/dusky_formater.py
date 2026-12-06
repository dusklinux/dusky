#!/usr/bin/env python3
"""Interactive and automated block-device formatter for the Dusky Linux ISO."""

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, NamedTuple, TypedDict
import uuid

# ==============================================================================
# 1. ARCHITECTURAL TYPE DEFINITIONS
# ==============================================================================

class FormatPlan(TypedDict):
    device: str
    partition_table: str  # "none", "gpt", "mbr"
    partition_size: str   # "100%", "50%", etc.
    encrypt: bool
    fs_type: str
    csum: str | None
    label: str
    passphrase: str | None
    non_interactive: bool


class ExecutionStep(TypedDict):
    action: str
    desc: str
    cmd: list[str]
    input_data: str | None


class TopologyFingerprint(NamedTuple):
    dev_type: str
    ro: bool
    capacity_bytes: int
    part_children: tuple[str, ...]


class SignalInterrupt(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


# ==============================================================================
# 2. CLI ARGUMENT PARSING & HELP / MANUAL DISPLAY (NO ROOT REQUIRED)
# ==============================================================================

MANUAL_TEXT = """
Dusky Formatter — Linux block-device formatter

Run without arguments for the interactive device tree and setup.
Use --device DEVICE --fs TYPE for CLI setup; add --yes to skip confirmation.
A final confirmation precedes unmounting, signature wiping, and formatting.
Busy mounts and unsupported active holders abort the operation; detach them first.
Dependencies must already be installed (this tool does not invoke pacman).

--partition none formats the selected block device directly.
--partition gpt or mbr creates one partition. --part-size accepts a percentage
of disk capacity (100% fills available space) or an sfdisk size such as 20GiB.
Partition types use Linux for native filesystems/LUKS and Microsoft for FAT/NTFS.

Formatting destroys existing data. Signature wiping is not secure erasure.
Filesystem tools use discard on nonrotational devices where supported; HDDs
skip discard. Ext3/Ext4 filesystems use lazy initialization. Initialization
still writes metadata and lazy inode initialization can continue after mounting.

Encryption uses LUKS2, Argon2id, and cryptsetup's hardware-based sector size.
On nonrotational devices the mapping permits discard and bypasses crypto
workqueues. These flags persist in the LUKS2 header.
--passphrase supplies the UTF-8 key for both formatting and opening.
SIGTERM and SIGHUP trigger normal LUKS mapper cleanup.

Examples:
  dusky_formater.py --device /dev/sda --fs exfat --partition gpt --yes
  dusky_formater.py --device /dev/sda1 --fs ext4 --encrypt --passphrase secret --yes
"""

SUPPORTED_FS = ["btrfs", "ext4", "f2fs", "exfat", "xfs", "fat32", "ntfs", "bcachefs", "nilfs2", "ext2", "ext3"]
PROTECTED_MOUNTPOINTS = frozenset({"/", "/usr", "/run/archiso"})
MBR_MAX_SECTORS = (1 << 32) - 1


def parse_cli_args() -> tuple[argparse.Namespace, bool]:
    parser = argparse.ArgumentParser(
        description="Dusky Formatter - Linux Storage Utility",
        formatter_class=argparse.RawTextHelpFormatter,
        add_help=False,
    )

    parser.add_argument("-h", "--help", action="store_true", help="Show this help message and exit.")
    parser.add_argument("--manual", action="store_true", help="Display full system architecture manual.")
    parser.add_argument("-d", "--device", type=str, help="Target block device path (e.g., /dev/sda or /dev/sda1)")
    parser.add_argument("-f", "--fs", choices=SUPPORTED_FS, help="Target filesystem type")
    parser.add_argument("-l", "--label", type=str, default="", help="Volume label")
    parser.add_argument("-p", "--partition", choices=["none", "gpt", "mbr"], default="none", help="Partition table scheme to write if device is a disk")
    parser.add_argument("--part-size", type=str, default="100%", help="Partition size allocation (e.g., 50%% to reserve 50%% as unallocated space)")
    parser.add_argument("-e", "--encrypt", action="store_true", help="Encrypt volume with LUKS2")
    parser.add_argument("--passphrase", type=str, help="LUKS2 passphrase for automated non-interactive format")
    parser.add_argument("--csum", choices=["crc32c", "xxhash", "sha256", "blake2"], default=None, help="BTRFS checksum algorithm (default: xxhash for btrfs)")
    parser.add_argument("-y", "--yes", "--non-interactive", dest="non_interactive", action="store_true", help="Execute without interactive confirmation")

    args = parser.parse_args()

    if args.help:
        print("Dusky Formatter")
        print(parser.format_help())
        print(f"\nSupported Filesystems ({len(SUPPORTED_FS)}): {', '.join(SUPPORTED_FS)}")
        print("Run with '--manual' for technical specifications and design rationale.")
        sys.exit(0)

    if args.manual:
        print(MANUAL_TEXT)
        sys.exit(0)

    if bool(args.device) != bool(args.fs):
        parser.error("--device and --fs must be supplied together")
    if args.non_interactive and not args.device:
        parser.error("--yes requires --device and --fs")
    if not args.device and len(sys.argv) > 1:
        parser.error("CLI options require --device and --fs")
    if args.csum is not None and args.fs != "btrfs":
        parser.error("--csum is only valid with --fs btrfs")
    if args.passphrase is not None and not args.encrypt:
        parser.error("--passphrase requires --encrypt")
    is_cli_mode = bool(args.device)
    return args, is_cli_mode


def ensure_root_privileges() -> None:
    if os.geteuid() != 0:
        if not shutil.which("sudo"):
            raise PermissionError("Root privileges are required and 'sudo' was not found in PATH")
        sys.stdout.flush()
        sys.stderr.flush()
        argv = [os.path.abspath(sys.argv[0]), *sys.argv[1:]]
        os.execvp("sudo", ["sudo", sys.executable, *argv])


try:
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel
    from rich.prompt import Confirm, Prompt
    from rich.syntax import Syntax
    from rich.table import Table
except ImportError:
    # Help and manual remain available without Rich or root privileges.
    if __name__ == "__main__":
        parse_cli_args()
    raise SystemExit("Missing python-rich; install it before running the formatter.")

console = Console()

FS_TOOLS = {
    "xfs": "mkfs.xfs",
    "btrfs": "mkfs.btrfs",
    "ext4": "mkfs.ext4",
    "ext3": "mkfs.ext3",
    "ext2": "mkfs.ext2",
    "f2fs": "mkfs.f2fs",
    "exfat": "mkfs.exfat",
    "fat32": "mkfs.fat",
    "ntfs": "mkfs.ntfs",
    "bcachefs": "bcachefs",
    "nilfs2": "mkfs.nilfs2",
}


# ==============================================================================
# 3. SUBPROCESS LAYER & VALIDATION INVARIANTS
# ==============================================================================

def run_cmd(
    cmd: list[str],
    *,
    input_data: str | None = None,
    capture_output: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        input=input_data,
        capture_output=capture_output,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "LC_ALL": "C.UTF-8"},
        check=check,
    )


def format_cmd_error(exc: subprocess.CalledProcessError) -> str:
    parts: list[str] = []
    if exc.stderr and exc.stderr.strip():
        parts.append(exc.stderr.strip())
    if exc.stdout and exc.stdout.strip():
        out = exc.stdout.strip()
        if out not in parts:
            parts.append(out)
    return "\n".join(parts)


def ensure_fs_tool(fs_type: str) -> None:
    if not shutil.which(FS_TOOLS[fs_type]):
        raise ValueError(f"Missing required tool: {FS_TOOLS[fs_type]}. Install it first.")


def loop_partscan_enabled(dev_path: str) -> bool:
    block_sysfs = sysfs_block(dev_path)
    if block_sysfs is None:
        return False
    partscan_file = block_sysfs / "loop" / "partscan"
    try:
        return partscan_file.is_file() and partscan_file.read_text(encoding="ascii").strip() == "1"
    except OSError:
        return False


def validate_holders(dev: dict[str, Any]) -> None:
    """Allow partitions only directly under disks/loops and crypt under disks/loops/partitions."""
    parent_type = get_val(dev, "type")
    for child in get_val(dev, "children", []):
        kind = get_val(child, "type")
        path = get_val(child, "path", "unknown")
        if kind == "part":
            if parent_type not in ("disk", "loop"):
                raise ValueError(f"Detach active nested partition {path} under {parent_type} device first")
        elif kind == "crypt":
            if parent_type not in ("disk", "loop", "part"):
                raise ValueError(f"Detach active encrypted device {path} under {parent_type} device first")
            if not shutil.which("cryptsetup"):
                raise ValueError("cryptsetup is required to close active encrypted children")
        else:
            raise ValueError(f"Detach active {kind} device {path} first")
        validate_holders(child)


def validate_target_device(node: dict[str, Any] | None, dev_path: str) -> None:
    if node is None or not Path(dev_path).is_block_device():
        raise ValueError("Target must be an existing block device")
    if get_val(node, "ro", False) or get_val(node, "type") == "rom":
        raise ValueError("Cannot format a read-only device")
    validate_holders(node)
    for _path, mountpoint in get_all_mountpoints(node):
        if is_protected_mountpoint(mountpoint):
            raise ValueError(f"Refusing to unmount protected system mountpoint '{mountpoint}' on {dev_path}")


def validate_partition_size(partition_table: str, size: str) -> None:
    if partition_table == "none":
        if size != "100%":
            raise ValueError("--part-size requires a partition table")
    elif size.endswith("%"):
        if not re.fullmatch(r"\d+(?:\.\d+)?%", size) or not 0 < Decimal(size[:-1]) <= 100:
            raise ValueError("Partition percentage must be greater than 0 and at most 100")
    elif not re.fullmatch(r"[1-9]\d*(?:KiB|MiB|GiB|TiB|PiB|EiB)?", size):
        raise ValueError("Partition size must be a positive sector count, KiB/MiB/GiB size, or percentage")


def validate_label(fs_type: str, label: str) -> None:
    if any(ord(c) < 32 or ord(c) == 127 for c in label):
        raise ValueError("Volume labels cannot contain control characters")
    utf8_limits = {
        "ext2": 16,
        "ext3": 16,
        "ext4": 16,
        "xfs": 12,
        "btrfs": 255,
        "nilfs2": 80,
        "bcachefs": 31,
    }
    utf8_limit = utf8_limits.get(fs_type)
    if utf8_limit and len(label.encode("utf-8")) > utf8_limit:
        raise ValueError(f"{fs_type} labels must fit in {utf8_limit} UTF-8 bytes")
    if fs_type == "xfs" and " " in label:
        raise ValueError("xfs labels cannot contain spaces")
    utf16_limits = {
        "exfat": (11, 22),
        "f2fs": (512, 1024),
        "ntfs": (128, 256),
    }
    if fs_type in utf16_limits:
        code_units, byte_limit = utf16_limits[fs_type]
        if len(label.encode("utf-16-le")) > byte_limit:
            raise ValueError(f"{fs_type} labels must fit in {code_units} UTF-16 code units")
    if fs_type == "fat32":
        if (
            not label.isascii()
            or label != label.upper()
            or len(label) > 11
            or any(c in '*?.,;:/\\|+=<>[]"' for c in label)
        ):
            raise ValueError("FAT labels must be at most 11 uppercase ASCII characters without reserved punctuation")


def validate_plan(plan: FormatPlan, devices: list[dict[str, Any]]) -> None:
    """Validate all user input, device topology, and dependencies before touching the device."""
    node = find_device_node(devices, plan["device"])
    validate_target_device(node, plan["device"])
    assert node is not None

    dev_type = get_val(node, "type")
    if plan["partition_table"] != "none":
        if dev_type not in ("disk", "loop") or plan["device"].startswith("/dev/zram"):
            raise ValueError("Partition tables require a whole disk or loop device")
        if dev_type == "loop" and not loop_partscan_enabled(plan["device"]):
            raise ValueError(
                f"Loop device {plan['device']} does not have partition scanning enabled; "
                "reattach it with 'losetup -P' or use '--partition none'"
            )

    ensure_fs_tool(plan["fs_type"])
    required = ["lsblk", "wipefs", "udevadm", "umount", "swapoff", "blockdev"]
    if plan["partition_table"] != "none":
        required.append("sfdisk")
    if plan["encrypt"]:
        required.append("cryptsetup")
        if not plan["passphrase"]:
            raise ValueError("Encryption requires a nonempty passphrase")
    for binary in required:
        if not shutil.which(binary):
            raise ValueError(f"Missing required tool: {binary}")

    validate_label(plan["fs_type"], plan["label"])
    validate_partition_size(plan["partition_table"], plan["partition_size"])


# ==============================================================================
# 4. DEVICE PROBING & SYSTEM INTELLIGENCE
# ==============================================================================

def get_val(d: dict[str, Any] | None, key: str, default: Any = "") -> Any:
    value = d.get(key) if isinstance(d, dict) else None
    return default if value is None else value


def sysfs_block(dev_path: str) -> Path | None:
    try:
        p = Path(dev_path).resolve(strict=True)
        node = Path("/sys/class/block") / p.name
        return node if node.exists() else None
    except OSError:
        return None


def _sysfs_is_rotational(node: Path, visited: set[str]) -> bool:
    name = node.name
    if name in visited:
        return False
    visited.add(name)
    try:
        real = node.resolve()
        slaves_dir = real / "slaves"
        slaves = list(slaves_dir.iterdir()) if slaves_dir.is_dir() else []
        if slaves:
            return any(
                _sysfs_is_rotational(Path("/sys/class/block") / slave.name, visited)
                for slave in slaves
            )
        for cand in (real / "queue" / "rotational", real.parent / "queue" / "rotational"):
            if cand.is_file():
                return cand.read_text(encoding="ascii").strip() == "1"
    except (OSError, ValueError):
        pass
    return False


def is_rotational(dev_path: str) -> bool:
    """Check if the device, its parent disk, or underlying slaves are rotational HDD."""
    if not dev_path or dev_path == "N/A":
        return False
    node = sysfs_block(dev_path)
    if node is None:
        return False
    return _sysfs_is_rotational(node, set())


def classify_media(path: str, dev_type: str) -> str:
    node = sysfs_block(path)
    block_name = node.name if node is not None else Path(path).name
    if dev_type in ("crypt", "dm", "lvm") or block_name.startswith("dm-"):
        return "Mapped"
    if dev_type == "loop" or block_name.startswith("loop"):
        return "Loop"
    if block_name.startswith("zram"):
        return "ZRAM"
    if is_rotational(path):
        return "HDD"
    if block_name.startswith("nvme"):
        return "NVMe"
    return "SSD/Flash"


def get_mount_options() -> dict[str, dict[str, str]]:
    cmd = ["findmnt", "-A", "-l", "--json", "-o", "TARGET,FSTYPE,OPTIONS"]
    mounts: dict[str, dict[str, str]] = {}
    try:
        result = run_cmd(cmd, check=False)
        if result.returncode == 0 and result.stdout.strip():
            data = json.loads(result.stdout)
            for fs in data.get("filesystems", []):
                target = get_val(fs, "target")
                if target:
                    mounts[target] = {
                        "fstype": get_val(fs, "fstype", "unknown"),
                        "flags": get_val(fs, "options", "unknown"),
                    }
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError):
        console.print("[bold yellow]Warning:[/] Could not parse findmnt output.")
    return mounts


def get_block_devices() -> list[dict[str, Any]]:
    cmd = ["lsblk", "--json", "--tree", "-o", "NAME,PATH,MODEL,TYPE,SIZE,FSTYPE,LABEL,MOUNTPOINTS,RO"]
    try:
        result = run_cmd(cmd)
        data = json.loads(result.stdout)
        return data.get("blockdevices", [])
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Failed to read block devices via lsblk: {exc}") from exc


def get_all_paths(devices: list[dict[str, Any]]) -> list[str]:
    paths: list[str] = []
    for dev in devices:
        path = get_val(dev, "path")
        if path:
            paths.append(path)
        if "children" in dev:
            paths.extend(get_all_paths(get_val(dev, "children", [])))
    return paths


def get_all_mountpoints(device_node: dict[str, Any] | None) -> list[tuple[str, str]]:
    if not device_node:
        return []
    mounts: list[tuple[str, str]] = []
    path = get_val(device_node, "path", "unknown_path")
    raw_mounts = get_val(device_node, "mountpoints", [])

    if isinstance(raw_mounts, list):
        for m in raw_mounts:
            if m:
                mounts.append((path, m))

    for child in get_val(device_node, "children", []):
        mounts.extend(get_all_mountpoints(child))
    return mounts


def get_all_mappings(device_node: dict[str, Any] | None) -> list[str]:
    if not device_node:
        return []
    mappings: list[str] = []
    for child in get_val(device_node, "children", []):
        if get_val(child, "type") in ("crypt", "dm", "lvm"):
            path = get_val(child, "path")
            if path:
                mappings.append(path)
        mappings.extend(get_all_mappings(child))
    return mappings


def get_dm_name(dev: dict[str, Any]) -> str:
    node = sysfs_block(get_val(dev, "path"))
    if node is not None:
        dm_name_file = node / "dm" / "name"
        try:
            if dm_name_file.is_file():
                name = dm_name_file.read_text(encoding="utf-8", errors="replace").strip()
                if name:
                    return name
        except OSError:
            pass
    name = get_val(dev, "name")
    if name:
        return name
    return Path(get_val(dev, "path")).name


def dm_mapper_exists(mapper_name: str) -> bool:
    if Path(f"/dev/mapper/{mapper_name}").is_block_device():
        return True
    try:
        dm_nodes = list(Path("/sys/class/block").glob("dm-*"))
    except OSError:
        return False
    for dm_node in dm_nodes:
        name_file = dm_node / "dm" / "name"
        try:
            if name_file.is_file() and name_file.read_text(encoding="utf-8", errors="replace").strip() == mapper_name:
                return True
        except OSError:
            continue
    return False


def capture_topology_fingerprint(node: dict[str, Any], dev_path: str) -> TopologyFingerprint:
    capacity = int(run_cmd(["blockdev", "--getsize64", dev_path]).stdout)
    part_children = tuple(
        sorted(
            get_val(child, "path")
            for child in get_val(node, "children", [])
            if get_val(child, "type") == "part"
        )
    )
    return TopologyFingerprint(
        dev_type=str(get_val(node, "type")),
        ro=bool(get_val(node, "ro", False)),
        capacity_bytes=capacity,
        part_children=part_children,
    )


def is_mounted_recursively(device_node: dict[str, Any] | None) -> bool:
    if not device_node:
        return False
    mounts = get_val(device_node, "mountpoints", [])
    if isinstance(mounts, list) and any(m for m in mounts if m):
        return True
    for child in get_val(device_node, "children", []):
        if is_mounted_recursively(child):
            return True
    return False


def find_device_node(devices: list[dict[str, Any]], target_path: str) -> dict[str, Any] | None:
    resolved_target = os.path.realpath(target_path)
    for dev in devices:
        dev_path = get_val(dev, "path")
        if dev_path and os.path.realpath(dev_path) == resolved_target:
            return dev
        if "children" in dev:
            found = find_device_node(get_val(dev, "children", []), target_path)
            if found:
                return found
    return None


def display_device_tree(devices: list[dict[str, Any]], table: Table, mount_data: dict[str, dict[str, str]], level: int = 0) -> None:
    for dev in devices:
        if get_val(dev, "type") == "rom" and level == 0:
            continue

        path = get_val(dev, "path", "N/A")
        indent = "  " * level + ("[blue]└─[/] " if level > 0 else "")

        model = escape(get_val(dev, "model", "").strip())
        dev_type = get_val(dev, "type", "").strip()
        label = escape(get_val(dev, "label", "").strip())

        media_desc = classify_media(path, dev_type)
        if label:
            identity_str = f"[green]{label}[/]\n[dim]({dev_type} • {media_desc})[/]"
        elif model:
            identity_str = f"[yellow]{model}[/]\n[dim]({dev_type} • {media_desc})[/]"
        else:
            identity_str = f"[dim]({dev_type} • {media_desc})[/]"

        size = get_val(dev, "size", "N/A")
        fstype = get_val(dev, "fstype") or "[dim]Raw[/]"

        raw_mounts = get_val(dev, "mountpoints", [])
        mounts = [m for m in raw_mounts if m] if isinstance(raw_mounts, list) else []
        mappings = get_all_mappings(dev)

        if mounts:
            mount_details = []
            for m in mounts:
                data = mount_data.get(m, {})
                m_fmt = data.get("fstype", "unknown")
                raw_flags = data.get("flags", "unknown")
                display_flags = escape(raw_flags.replace(",", ", "))
                mount_details.append(f"[bold white]{escape(m)}[/] [dim cyan]({m_fmt})[/]\n[dim magenta]↳ {display_flags}[/]")
            mount_str = "\n".join(mount_details)
        elif is_mounted_recursively(dev):
            mount_str = "[dim yellow]↳ Active Child Mount[/]"
        elif mappings:
            mount_str = "[dim magenta]↳ Active Mapped Volume[/]"
        else:
            mount_str = "[dim]Unmounted[/]"

        table.add_row(f"{indent}{path}", identity_str, size, fstype, mount_str)

        if "children" in dev:
            display_device_tree(get_val(dev, "children", []), table, mount_data, level + 1)


def is_protected_mountpoint(mountpoint: str) -> bool:
    return mountpoint in PROTECTED_MOUNTPOINTS or mountpoint.startswith(("/run/archiso/", "/usr/"))


def close_luks_mapper(mapper_name: str, *, settle_first: bool = True, retries: int = 5) -> None:
    if settle_first:
        run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    last_exc: subprocess.CalledProcessError | None = None
    for attempt in range(retries):
        try:
            run_cmd(["cryptsetup", "close", mapper_name])
            return
        except subprocess.CalledProcessError as exc:
            last_exc = exc
            if not dm_mapper_exists(mapper_name):
                return
            if attempt + 1 < retries:
                run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
                time.sleep(0.25 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def verify_exclusive_access(paths: list[str]) -> None:
    """Confirm no kernel holder (e.g., secondary multi-device FS member or VM) holds O_EXCL."""
    for path in paths:
        try:
            # O_RDONLY avoids triggering udev IN_CLOSE_WRITE / async BLKRRPART on whole disks
            # while still enforcing kernel BLK_OPEN_EXCL holder checks.
            fd = os.open(path, os.O_RDONLY | os.O_EXCL | os.O_NONBLOCK)
        except OSError as exc:
            raise ValueError(
                f"Device {path} is busy or held exclusively by the kernel "
                f"(e.g., active multi-device filesystem or VM): {exc.strerror or exc}"
            ) from exc
        else:
            os.close(fd)


def unmount_device_locks(
    target_device: str,
    current_devices: list[dict[str, Any]],
    expected_fingerprint: TopologyFingerprint,
) -> None:
    """Detach mounts and crypt children cleanly, confirm topology did not drift, and verify exclusive access."""
    node = find_device_node(current_devices, target_device)
    if node is None:
        raise ValueError(f"Device disappeared: {target_device}")

    validate_holders(node)

    mounts = get_all_mountpoints(node)
    for _path, mountpoint in mounts:
        if is_protected_mountpoint(mountpoint):
            raise ValueError(f"Refusing to unmount protected system mountpoint '{mountpoint}' on {target_device}")

    for path, mountpoint in sorted(mounts, key=lambda item: len(item[1]), reverse=True):
        cmd = ["swapoff", path] if mountpoint == "[SWAP]" else ["umount", "--", mountpoint]
        run_cmd(cmd)

    def close_children(dev: dict[str, Any]) -> None:
        for child in get_val(dev, "children", []):
            close_children(child)
            kind = get_val(child, "type")
            if kind == "crypt":
                close_luks_mapper(get_dm_name(child), settle_first=True)
            elif kind != "part":
                raise ValueError(f"Detach active {kind} device {get_val(child, 'path')} first")

    close_children(node)
    run_cmd(["udevadm", "settle", "--timeout=10"])

    refreshed = find_device_node(get_block_devices(), target_device)
    if refreshed is None or get_all_mountpoints(refreshed) or get_all_mappings(refreshed):
        raise ValueError("Device disappeared or still has active mounts/mappings")

    actual_fingerprint = capture_topology_fingerprint(refreshed, target_device)
    if actual_fingerprint != expected_fingerprint:
        raise ValueError(
            f"Target device topology changed before execution on {target_device}; aborting before writing"
        )

    subtree_paths = get_all_paths([refreshed])
    for path in subtree_paths:
        node_path = sysfs_block(path)
        if node_path is None or ((node_path / "holders").is_dir() and any((node_path / "holders").iterdir())):
            raise ValueError(f"Cannot verify that {path} is free of active holders")

    verify_exclusive_access(subtree_paths)


def print_destructive_summary(device: str, devices: list[dict[str, Any]]) -> None:
    node = find_device_node(devices, device)
    if node is None:
        return
    mounts = get_all_mountpoints(node)
    mappings = get_all_mappings(node)
    parts = [get_val(c, "path") for c in get_val(node, "children", []) if get_val(c, "type") == "part"]
    if mounts:
        console.print("\n[bold yellow]Active mounts/swap to detach:[/]")
        for path, mp in mounts:
            console.print(f"  • {path} -> {mp}", markup=False)
    if mappings:
        console.print("\n[bold yellow]Active encrypted mappings to close:[/]")
        for mp in mappings:
            console.print(f"  • {mp}", markup=False)
    if parts:
        console.print("\n[bold yellow]Existing partitions to wipe:[/]")
        for part in parts:
            console.print(f"  • {part}", markup=False)


# ==============================================================================
# 5. SETUP PIPELINE (INTERACTIVE & NON-INTERACTIVE)
# ==============================================================================

def generate_mapper_name() -> str:
    return f"dusky_luks_{uuid.uuid4().hex}"


def build_plan_from_cli(args: argparse.Namespace, devices: list[dict[str, Any]]) -> FormatPlan:
    target_device = os.path.realpath(args.device.strip())
    if find_device_node(devices, target_device) is None:
        raise ValueError(f"Selected device '{target_device}' not found in system block device tree")

    if args.encrypt and not args.passphrase:
        raise ValueError("'--encrypt' requires '--passphrase' in CLI mode")

    label = args.label or ""
    if args.fs == "fat32":
        label = label.upper()

    plan: FormatPlan = {
        "device": target_device,
        "partition_table": args.partition,
        "partition_size": getattr(args, "part_size", "100%"),
        "encrypt": bool(args.encrypt),
        "fs_type": args.fs,
        "csum": (args.csum or "xxhash") if args.fs == "btrfs" else None,
        "label": label,
        "passphrase": args.passphrase if args.encrypt else None,
        "non_interactive": args.non_interactive,
    }
    return plan


def interactive_setup(initial_devices: list[dict[str, Any]]) -> tuple[FormatPlan, list[dict[str, Any]]]:
    console.print(Panel.fit("[bold magenta]Dusky Formatter[/] - [cyan]Arch Linux Storage Utility[/]", border_style="magenta"))

    mount_data = get_mount_options()

    table = Table(
        title="Live Storage Topology & Active Mount Flags",
        header_style="bold cyan",
        border_style="blue",
        show_lines=True,
        expand=True,
    )

    table.add_column("Path", style="bold green", ratio=2, vertical="middle")
    table.add_column("Identity (Label/Model)", vertical="middle", ratio=3)
    table.add_column("Size", justify="right", style="white", no_wrap=True, vertical="middle")
    table.add_column("FS", style="blue", no_wrap=True, vertical="middle")
    table.add_column("Active Mounts & Flags", style="red", ratio=8)

    display_device_tree(initial_devices, table, mount_data)
    console.print(table)

    current_devices = initial_devices
    target_device: str | None = None
    device_node: dict[str, Any] | None = None

    while True:
        raw_input = Prompt.ask("\nEnter the [bold green]Path[/] of the device to format (e.g., /dev/sda or /dev/sda1)").strip()
        if not raw_input:
            console.print("[bold red]Device path cannot be empty.[/]")
            continue

        candidate = os.path.realpath(raw_input)
        node = find_device_node(current_devices, candidate)
        if node is None:
            current_devices = get_block_devices()
            node = find_device_node(current_devices, candidate)

        try:
            validate_target_device(node, candidate)
        except ValueError as exc:
            console.print(f"[bold red]{escape(str(exc))}[/]")
            continue

        target_device = candidate
        device_node = node
        break

    assert target_device is not None and device_node is not None
    dev_type = get_val(device_node, "type", "part")

    partition_table = "none"
    partition_size = "100%"
    can_partition = dev_type in ("disk", "loop") and not target_device.startswith("/dev/zram")
    if can_partition and dev_type == "loop" and not loop_partscan_enabled(target_device):
        console.print(
            "[yellow]Note:[/] Loop device lacks partition scanning ('losetup -P'); defaulting to '--partition none'."
        )
        can_partition = False

    if can_partition:
        console.print(Panel(
            "[bold cyan]Partition Table Schemes:[/]\n"
            "  • [bold green]none[/]: Format raw block device directly (superfloppy mode, best for USB drives/flash media)\n"
            "  • [bold yellow]gpt[/] : Modern GPT scheme (Recommended for UEFI boot drives or disks > 2TB)\n"
            "  • [bold magenta]mbr[/] : Legacy DOS/MBR scheme (For old BIOS systems or legacy hardware compatibility)",
            title="Partition Layout Options",
            border_style="cyan",
        ))
        partition_table = Prompt.ask(
            "Select Partition Table scheme to write",
            choices=["none", "gpt", "mbr"],
            default="none",
        )
        if partition_table in ("gpt", "mbr"):
            while True:
                candidate_size = Prompt.ask(
                    "Enter partition size (e.g. 50% to reserve 50% as over-provisioned space, or 100% for full disk)",
                    default="100%",
                ).strip()
                try:
                    validate_partition_size(partition_table, candidate_size)
                except ValueError as exc:
                    console.print(f"[bold red]{escape(str(exc))}[/]")
                    continue
                partition_size = candidate_size
                break

    console.print("\n[bold cyan]--- Security & Encryption ---[/]")
    encrypt = Confirm.ask("Encrypt target using [bold]LUKS2[/]?", default=False)

    passphrase = None
    if encrypt:
        while True:
            p1 = Prompt.ask("Enter a strong LUKS2 passphrase", password=True)
            p2 = Prompt.ask("Verify passphrase", password=True)
            if p1 == p2 and len(p1) > 0:
                passphrase = p1
                break
            console.print("[bold red]Passphrases do not match or are empty. Try again.[/]")

    console.print("\n[bold cyan]--- Filesystem Configuration ---[/]")
    while True:
        candidate_fs = Prompt.ask("Select target filesystem", choices=SUPPORTED_FS, default="btrfs")
        try:
            ensure_fs_tool(candidate_fs)
        except ValueError as exc:
            console.print(f"[bold red]{escape(str(exc))}[/]")
            continue
        fs_type = candidate_fs
        break

    csum = None
    if fs_type == "btrfs":
        csum = Prompt.ask("Select BTRFS checksum algorithm", choices=["crc32c", "xxhash", "sha256", "blake2"], default="xxhash")

    while True:
        candidate_label = Prompt.ask("Enter a volume label (leave blank for none)", default="")
        if fs_type == "fat32":
            candidate_label = candidate_label.upper()
        try:
            validate_label(fs_type, candidate_label)
        except ValueError as exc:
            console.print(f"[bold red]{escape(str(exc))}[/]")
            continue
        label = candidate_label
        break

    plan: FormatPlan = {
        "device": target_device,
        "partition_table": partition_table,
        "partition_size": partition_size,
        "encrypt": encrypt,
        "fs_type": fs_type,
        "csum": csum,
        "label": label,
        "passphrase": passphrase,
        "non_interactive": False,
    }

    return plan, current_devices


# ==============================================================================
# 6. EXECUTION PLAN GENERATION
# ==============================================================================

def compute_capped_partition_mib(device: str, percentage: Decimal, partition_table: str) -> int:
    capacity = int(run_cmd(["blockdev", "--getsize64", device]).stdout)
    sector_size = int(run_cmd(["blockdev", "--getss", device]).stdout)
    if partition_table == "gpt":
        gpt_entry_sectors = (128 * 128 + sector_size - 1) // sector_size
        tail_bytes = (1 + gpt_entry_sectors) * sector_size
    else:
        tail_bytes = 0
    usable_bytes = capacity - (1024 ** 2) - tail_bytes
    max_usable_mib = usable_bytes // (1024 ** 2)
    if max_usable_mib < 1:
        raise ValueError("Disk does not have at least 1 MiB of usable space for a partition")
    numerator, denominator = percentage.as_integer_ratio()
    requested_mib = ((capacity * numerator) // (denominator * 100)) // (1024 ** 2)
    if partition_table == "mbr":
        max_mbr_mib = (MBR_MAX_SECTORS * sector_size - (1024 ** 2)) // (1024 ** 2)
        if requested_mib > max_mbr_mib:
            raise ValueError("Requested MBR partition exceeds the 32-bit MBR limit; use GPT instead")
    size_mib = min(requested_mib, max_usable_mib)
    if size_mib < 1:
        raise ValueError("Requested partition is smaller than 1 MiB")
    return size_mib


def build_execution_plan(
    plan: FormatPlan,
    devices: list[dict[str, Any]],
) -> tuple[list[ExecutionStep], str, str | None, str | None, TopologyFingerprint]:
    device = plan["device"]
    fs_type = plan["fs_type"]
    label = plan["label"]
    encrypt = plan["encrypt"]
    passphrase = plan.get("passphrase")
    partition_table = plan["partition_table"]
    partition_size = plan.get("partition_size", "100%")

    commands: list[ExecutionStep] = []
    bash_script = "#!/bin/bash\n# Dusky Formatter Native Execution Pipeline\n\n"

    mapper_name: str | None = None
    partition_target: str | None = None

    rotational = is_rotational(device)
    # A disk-level wipefs only clears partition-table signatures. Clear old
    # partition signatures first so they cannot be rediscovered in the new layout.
    node = find_device_node(devices, device)
    if node is None:
        raise ValueError(f"Target device '{device}' disappeared during planning")
    fingerprint = capture_topology_fingerprint(node, device)

    part_children: list[str] = []
    for child in get_val(node, "children", []):
        path = get_val(child, "path")
        kind = get_val(child, "type")
        if kind == "crypt":
            continue  # Closed after confirmation, before signature wiping.
        if kind != "part":
            raise ValueError(f"Detach active child {path} before formatting")
        part_children.append(path)
        cmd = ["wipefs", "--all", "--lock", path]
        commands.append({
            "action": "wipe_fs",
            "desc": f"Clearing signatures on {path}",
            "cmd": cmd,
            "input_data": None,
        })
        bash_script += shlex.join(cmd) + "\n"

    wipe_cmd = ["wipefs", "--all", "--lock", device]
    commands.append({
        "action": "wipe_fs",
        "desc": f"Clearing signatures on {device}",
        "cmd": wipe_cmd,
        "input_data": None,
    })
    bash_script += f"# Clear signature headers\n{shlex.join(wipe_cmd)}\n"

    if partition_table == "none" and part_children:
        pre_settle_cmd = ["udevadm", "settle", "--timeout=10"]
        commands.append({
            "action": "settle",
            "desc": "Synchronizing udev before dropping kernel partition table",
            "cmd": pre_settle_cmd,
            "input_data": None,
        })
        reread_cmd = ["blockdev", "--rereadpt", device]
        commands.append({
            "action": "rereadpt",
            "desc": f"Dropping stale kernel partition table on {device}",
            "cmd": reread_cmd,
            "input_data": None,
        })
        post_settle_cmd = ["udevadm", "settle", "--timeout=10"]
        commands.append({
            "action": "settle",
            "desc": "Synchronizing kernel block layer device nodes",
            "cmd": post_settle_cmd,
            "input_data": None,
        })
        bash_script += f"{shlex.join(pre_settle_cmd)}\n{shlex.join(reread_cmd)}\n{shlex.join(post_settle_cmd)}\n"

    bash_script += "\n"
    target_block = device

    # Step 2: Create one aligned partition.
    if partition_table in ("gpt", "mbr"):
        size_field = ""
        if partition_size.endswith("%"):
            percentage = Decimal(partition_size[:-1])
            if percentage < 100:
                size_mib = compute_capped_partition_mib(device, percentage, partition_table)
                size_field = f"size={size_mib}MiB, "
            elif partition_table == "mbr":
                sector_size = int(run_cmd(["blockdev", "--getss", device]).stdout)
                if fingerprint.capacity_bytes // sector_size > MBR_MAX_SECTORS + 1:
                    raise ValueError("Disk exceeds the 32-bit MBR limit; use GPT instead")
        else:
            size_field = f"size={partition_size}, "

        # Use documented Linux alias and Microsoft basic-data GUID for GPT.
        microsoft = fs_type in ("fat32", "exfat", "ntfs")
        if partition_table == "gpt":
            part_type = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7" if microsoft and not encrypt else "linux"
        else:
            part_type = "83" if encrypt or not microsoft else "c" if fs_type == "fat32" else "7"
        sfdisk_table = f"label: {'gpt' if partition_table == 'gpt' else 'dos'}\n{size_field}type={part_type}\n"
        desc_str = f"Creating {partition_size} {partition_table.upper()} partition on {device}"

        # Validate the table against actual geometry before wiping signatures.
        try:
            run_cmd(["sfdisk", "--lock=no", "--no-act", "--no-reread", device], input_data=sfdisk_table)
        except subprocess.CalledProcessError as exc:
            detail = format_cmd_error(exc) or f"exit status {exc.returncode}"
            raise ValueError(f"Partition geometry validation failed before modifying {device}: {detail}") from exc

        part_cmd = ["sfdisk", "--lock", "--wipe", "always", "--wipe-partitions", "always", device]
        commands.append({
            "action": "partition",
            "desc": desc_str,
            "cmd": part_cmd,
            "input_data": sfdisk_table,
        })
        bash_script += f"# Partition drive via sfdisk\nprintf %s {shlex.quote(sfdisk_table)} | {shlex.join(part_cmd)}\n"

        # Devices ending in digits (loop0, nvme0n1, mmcblk0) use 'p1'; others (sda) use '1'.
        part_suffix = "p1" if device[-1].isdigit() else "1"
        target_block = f"{device}{part_suffix}"
        partition_target = target_block

        settle_cmd = ["udevadm", "settle", "--timeout=10"]
        commands.append({
            "action": "partition_settle",
            "desc": "Synchronizing kernel block layer device nodes",
            "cmd": settle_cmd,
            "input_data": None,
        })
        bash_script += "udevadm settle --timeout=10\n\n"

    # Step 3: LUKS2 Encryption Setup
    if encrypt and passphrase:
        mapper_name = generate_mapper_name()

        # Let cryptsetup select the encryption sector size from device geometry.
        luks_fmt = ["cryptsetup", "-q", "luksFormat", "--type", "luks2", "--pbkdf", "argon2id", target_block, "-"]
        commands.append({
            "action": "luks_format",
            "desc": f"Initializing LUKS2 Encryption Container on {target_block}",
            "cmd": luks_fmt,
            "input_data": passphrase,
        })
        bash_script += f"# Initialize LUKS2 Container\nprintf %s 'YOUR_PASSPHRASE' | {shlex.join(luks_fmt[:-1])} -\n"

        luks_open = ["cryptsetup", "open", "--type", "luks2", "--key-file", "-"]
        if not rotational:
            luks_open.extend(["--allow-discards", "--perf-no_read_workqueue", "--perf-no_write_workqueue", "--persistent"])
        luks_open.extend([target_block, mapper_name])

        desc_open = f"Opening encrypted volume as '/dev/mapper/{mapper_name}'"
        if not rotational:
            desc_open += " (TRIM enabled, workqueues bypassed, persistent)"

        commands.append({
            "action": "luks_open",
            "desc": desc_open,
            "cmd": luks_open,
            "input_data": passphrase,
        })
        bash_script += f"# Map LUKS volume\nprintf %s 'YOUR_PASSPHRASE' | {shlex.join(luks_open)}\n\n"

        target_block = f"/dev/mapper/{mapper_name}"

    # Step 4: Filesystem creation
    mkfs_cmd: list[str] = []
    match fs_type:
        case "btrfs":
            csum = plan.get("csum") or "xxhash"
            mkfs_cmd = ["mkfs.btrfs", "-f", "--csum", csum]
            if rotational:
                mkfs_cmd.append("-K")
            if label:
                mkfs_cmd.extend(["-L", label])
            mkfs_cmd.append(target_block)

        case "ext4" | "ext3" | "ext2":
            mkfs_binary = f"mkfs.{fs_type}"
            ext_opts_list: list[str] = []
            if fs_type in ("ext3", "ext4"):
                ext_opts_list.extend(["lazy_itable_init=1", "lazy_journal_init=1"])
            ext_opts_list.append("nodiscard" if rotational else "discard")
            mkfs_cmd = [mkfs_binary, "-F", "-v", "-E", ",".join(ext_opts_list)]
            if fs_type == "ext4":
                mkfs_cmd.extend(["-O", "fast_commit"])
            if label:
                mkfs_cmd.extend(["-L", label])
            mkfs_cmd.append(target_block)

        case "f2fs":
            trim_flag = "0" if rotational else "1"
            mkfs_cmd = ["mkfs.f2fs", "-f", "-t", trim_flag]
            if label:
                mkfs_cmd.extend(["-l", label])
            mkfs_cmd.append(target_block)

        case "exfat":
            mkfs_cmd = ["mkfs.exfat", "-F", "-P", "none"]
            if rotational:
                mkfs_cmd.append("-K")
            if label:
                mkfs_cmd.extend(["-L", label])
            mkfs_cmd.append(target_block)

        case "xfs":
            mkfs_cmd = ["mkfs.xfs", "-f"]
            if rotational:
                mkfs_cmd.append("-K")
            if label:
                mkfs_cmd.extend(["-L", label])
            mkfs_cmd.append(target_block)

        case "ntfs":
            mkfs_cmd = ["mkfs.ntfs", "-f", "-F"]
            if label:
                mkfs_cmd.extend(["-L", label])
            mkfs_cmd.append(target_block)

        case "bcachefs":
            mkfs_cmd = ["bcachefs", "format", "-f"]
            if label:
                mkfs_cmd.append(f"--fs_label={label}")
            if rotational:
                mkfs_cmd.extend(["--rotational", "--nodiscard"])
            else:
                mkfs_cmd.append("--discard")
            mkfs_cmd.append(target_block)

        case "nilfs2":
            mkfs_cmd = ["mkfs.nilfs2", "-f"]
            if rotational:
                mkfs_cmd.append("-K")
            if label:
                mkfs_cmd.extend(["-L", label])
            mkfs_cmd.append(target_block)

        case "fat32":
            mkfs_cmd = ["mkfs.fat", "-F", "32", "-I"]
            if label:
                mkfs_cmd.extend(["-n", label])
            mkfs_cmd.append(target_block)

    if not mkfs_cmd:
        raise ValueError(f"Unsupported filesystem: {fs_type}")

    commands.append({
        "action": "mkfs",
        "desc": f"Building {fs_type.upper()} filesystem on {target_block}",
        "cmd": mkfs_cmd,
        "input_data": None,
    })
    bash_script += f"# Format block device\n{shlex.join(mkfs_cmd)}\n\n"

    # Step 5: Settle udev and close LUKS container if active
    settle_cmd = ["udevadm", "settle", "--timeout=10"]
    if encrypt and mapper_name:
        commands.append({
            "action": "settle",
            "desc": "Synchronizing udev before locking volume",
            "cmd": settle_cmd,
            "input_data": None,
        })
        close_cmd = ["cryptsetup", "close", mapper_name]
        commands.append({
            "action": "luks_close",
            "desc": f"Locking and securing volume '{mapper_name}'",
            "cmd": close_cmd,
            "input_data": None,
        })
        bash_script += f"# Lock container\n{shlex.join(settle_cmd)}\n{shlex.join(close_cmd)}\n"
    else:
        commands.append({
            "action": "settle",
            "desc": "Synchronizing udev device metadata",
            "cmd": settle_cmd,
            "input_data": None,
        })
        bash_script += f"# Synchronize udev metadata\n{shlex.join(settle_cmd)}\n"

    return commands, bash_script, mapper_name, partition_target, fingerprint


# ==============================================================================
# 7. PIPELINE EXECUTION
# ==============================================================================

def run_rereadpt_with_retry(cmd: list[str], retries: int = 3) -> None:
    last_exc: subprocess.CalledProcessError | None = None
    for attempt in range(retries):
        try:
            run_cmd(cmd)
            return
        except subprocess.CalledProcessError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
                time.sleep(0.25 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def execute_plan(
    commands: list[ExecutionStep],
    mapper_name: str | None = None,
    partition_target: str | None = None,
) -> None:
    console.print("\n[bold cyan]Executing Dusky Formatting Plan...[/]")
    luks_open_attempted = False
    luks_is_open = False
    luks_close_failed = False

    try:
        for step in commands:
            if step["action"] == "mkfs":
                console.print(f"\n[bold yellow]Executing:[/] {step['desc']}...")
                console.print(f"$ {shlex.join(step['cmd'])}\n", style="dim", markup=False)
                run_cmd(step["cmd"], capture_output=False)
            elif step["action"] == "rereadpt":
                with console.status(f"[bold yellow]Executing:[/] {step['desc']}...", spinner="dots"):
                    run_rereadpt_with_retry(step["cmd"])
                console.print(f"[bold green]✔[/] {step['desc']} [dim](Completed)[/]")
            elif step["action"] == "luks_close" and mapper_name:
                with console.status(f"[bold yellow]Executing:[/] {step['desc']}...", spinner="dots"):
                    try:
                        close_luks_mapper(mapper_name, settle_first=False)
                    except (OSError, subprocess.CalledProcessError) as exc:
                        luks_close_failed = True
                        detail = (
                            format_cmd_error(exc)
                            if isinstance(exc, subprocess.CalledProcessError)
                            else str(exc)
                        )
                        console.print(
                            f"Could not close mapper '{mapper_name}': {detail}. Check its holders and close it manually.",
                            style="bold red",
                            markup=False,
                        )
                        raise
                    luks_is_open = False
                    luks_open_attempted = False
                console.print(f"[bold green]✔[/] {step['desc']} [dim](Completed)[/]")
            else:
                with console.status(f"[bold yellow]Executing:[/] {step['desc']}...", spinner="dots"):
                    if step["action"] == "luks_open":
                        luks_open_attempted = True
                    run_cmd(step["cmd"], input_data=step["input_data"])
                    if step["action"] == "luks_open":
                        luks_is_open = True
                    elif step["action"] == "partition_settle" and partition_target:
                        if not Path(partition_target).is_block_device():
                            raise ValueError(
                                f"Expected partition device {partition_target} did not appear after partitioning"
                            )
                console.print(f"[bold green]✔[/] {step['desc']} [dim](Completed)[/]")

        console.print("\n[bold green]✔ All formatting operations successfully completed![/]")

    finally:
        # cryptsetup can create the DM target just before an interruption prevents
        # subprocess.run from returning or udev from creating /dev/mapper/<name>.
        if mapper_name and not luks_close_failed and (luks_is_open or luks_open_attempted):
            prev_handlers = {
                sig: signal.signal(sig, signal.SIG_IGN)
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
            }
            try:
                run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
                if luks_is_open or dm_mapper_exists(mapper_name):
                    try:
                        close_luks_mapper(mapper_name, settle_first=False)
                    except (OSError, subprocess.CalledProcessError) as exc:
                        detail = (
                            format_cmd_error(exc)
                            if isinstance(exc, subprocess.CalledProcessError)
                            else str(exc)
                        )
                        console.print(
                            f"Could not close mapper '{mapper_name}': {detail}. Check its holders and close it manually.",
                            style="bold red",
                            markup=False,
                        )
                    else:
                        console.print(f"Closed mapper '{mapper_name}'.", style="bold green", markup=False)
            finally:
                for sig, handler in prev_handlers.items():
                    signal.signal(sig, handler)


# ==============================================================================
# ENTRY POINT
# ==============================================================================

def stop_on_signal(signum: int, _frame: Any) -> None:
    # Raising allows subprocess.run to stop its child and finally to close LUKS.
    raise SignalInterrupt(signum)


def main() -> None:
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, stop_on_signal)
    cli_args, is_cli_mode = parse_cli_args()
    ensure_root_privileges()

    devices = get_block_devices()
    if is_cli_mode:
        plan = build_plan_from_cli(cli_args, devices)
    else:
        plan, devices = interactive_setup(devices)

    validate_plan(plan, devices)
    # Planning is read-only, including sfdisk's geometry check.
    commands, bash_equivalent, mapper_name, partition_target, fingerprint = build_execution_plan(plan, devices)
    console.print("\n[bold green]Command Execution Pipeline:[/]")
    console.print(Panel(
        Syntax(bash_equivalent, "bash", theme="monokai", line_numbers=True),
        title="Subprocess Translation",
        border_style="green",
    ))
    print_destructive_summary(plan["device"], devices)
    console.print(f"\n[bold red]WARNING:[/] ALL DATA ON {plan['device']} WILL BE ERASED.")
    if not plan["non_interactive"] and not Confirm.ask("Proceed?", default=False):
        console.print("[yellow]Operation aborted.[/]")
        return
    unmount_device_locks(plan["device"], get_block_devices(), fingerprint)
    execute_plan(commands, mapper_name, partition_target)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        cmd_str = shlex.join(exc.cmd) if isinstance(exc.cmd, list) else str(exc.cmd)
        console.print(f"Command failed: {cmd_str}", style="bold red", markup=False)
        detail = format_cmd_error(exc)
        if detail:
            console.print(detail, style="red", markup=False)
        sys.exit(1)
    except (OSError, ValueError, RuntimeError) as exc:
        console.print(f"Operation failed: {exc}", style="bold red", markup=False)
        sys.exit(1)
    except SignalInterrupt as exc:
        console.print(f"\n[yellow]Process interrupted by signal {exc.signum}.[/]")
        sys.exit(128 + exc.signum)
    except KeyboardInterrupt:
        console.print("\n[yellow]Process interrupted via keyboard.[/]")
        sys.exit(130)
    except EOFError:
        console.print("\n[yellow]Input stream closed; operation aborted.[/]")
        sys.exit(1)
