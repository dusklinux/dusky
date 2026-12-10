#!/usr/bin/env python3
"""gpu-disable-toggle — stage PCI removal of dedicated GPU(s) on Arch Linux.

Disables one or more discrete GPUs for subsequent boots (hybrid laptops and
multi-GPU systems) and cleanly reverses the configuration on demand.
Vendor-agnostic: NVIDIA, AMD, Intel dGPU, or any PCI VGA/3D/Display device.

Method:
  1. /etc/udev/rules.d/60-gpu-hide.rules → sets ATTR{remove}="1" on add
     (synchronously before 80-drivers.rules) for exact PCI addresses and
     vendor:device IDs, plus ATTR{power/control}="auto" on exclusive
     upstream PCIe Root Ports for D3cold power savings.
  2. /etc/modprobe.d/99-gpu-disable.conf → options vfio-pci ids=<slot IDs>,
     blacklist <vendor DRM drivers>, softdep <each> pre: vfio-pci. Shared
     audio/USB/storage modules are softdep'd, never blacklisted.
  3. Bootloader kernel cmdline → vfio-pci.ids + module_blacklist + iommu=pt +
     intel_iommu=on (Intel) across UKI, systemd-boot (Type #1), GRUB, or Limine.
  4. /etc/mkinitcpio.conf.d/99-gpu-disable.conf → prepends vfio_pci, includes
     the udev hide rule, and ensures the modconf hook is present.

Usage:
  ./gpu_disable_toggle.py --status [--bootloader auto|uki|systemd-boot|grub|limine]
  ./gpu_disable_toggle.py --disable [--slot 0000:01:00 | --all] [--auto] [--yes]
                                    [--dry-run] [--no-rebuild] [--asus-power-gate]
  ./gpu_disable_toggle.py --enable [--dry-run] [--no-rebuild]

Targets Arch Linux (rolling), kernel 7.3+, Python 3.15+, Wayland/Hyprland,
mkinitcpio 42.2, and systemd 262.
"""

import argparse
import errno
import fcntl
import fnmatch
import functools
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

MIN_PY = (3, 15, 0)
MIN_KERNEL = (7, 3)

if sys.version_info[:3] < MIN_PY:
    sys.stderr.write(
        f"[FATAL] Python {MIN_PY[0]}.{MIN_PY[1]}.{MIN_PY[2]}+ required, "
        f"have {sys.version.split()[0]}.\n"
    )
    raise SystemExit(1)

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.prompt import Confirm, IntPrompt
    from rich.table import Table
except ModuleNotFoundError:
    sys.stderr.write("[FATAL] 'python-rich' is missing: pacman -S python-rich\n")
    raise SystemExit(1)

console = Console()

MODPROBE_FILE = Path("/etc/modprobe.d/99-gpu-disable.conf")
UDEV_RULE = Path("/etc/udev/rules.d/60-gpu-hide.rules")
LEGACY_UDEV_RULE = Path("/etc/udev/rules.d/99-gpu-hide.rules")
PRESET_DIR = Path("/etc/mkinitcpio.d")
MKINITCPIO_CONF = Path("/etc/mkinitcpio.conf")
MKINITCPIO_DROPIN_DIR = Path("/etc/mkinitcpio.conf.d")
MKINITCPIO_DROPIN = MKINITCPIO_DROPIN_DIR / "99-gpu-disable.conf"
MKINITCPIO_BRIDGE_BEGIN = "# BEGIN gpu-disable-toggle"
MKINITCPIO_BRIDGE_END = "# END gpu-disable-toggle"
KERNEL_CMDLINE = Path("/etc/kernel/cmdline")
VENDOR_CMDLINE = Path("/usr/lib/kernel/cmdline")
CMDLINE_D = Path("/etc/cmdline.d")
CMDLINE_D_DROPIN = CMDLINE_D / "99-gpu-disable.conf"
GRUB_DEFAULT = Path("/etc/default/grub")
LIMINE_DEFAULT = Path("/etc/default/limine")
STATE_DIR = Path("/var/lib/gpu-disable")
STATE_FILE = STATE_DIR / "state.json"
LOCK_FILE = Path("/run/gpu-disable-toggle.lock")
ASUS_DGPU_DISABLE = Path("/sys/devices/platform/asus-nb-wmi/dgpu_disable")
ASUS_ARMOURY_DGPU_DISABLE = Path(
    "/sys/devices/virtual/firmware-attributes/asus-armoury/attributes/dgpu_disable/current_value"
)
ASUS_TMPFILES = Path("/etc/tmpfiles.d/99-asus-dgpu-disable.conf")
EFI_LOADER_INFO = Path("/sys/firmware/efi/efivars/LoaderInfo-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f")
PCI_IDS_PATHS = (Path("/usr/share/hwdata/pci.ids"), Path("/usr/share/misc/pci.ids"))
SYS_PCI = Path("/sys/bus/pci/devices")
SYS_DRM = Path("/sys/class/drm")

BOOTLOADERS = ("auto", "uki", "systemd-boot", "grub", "limine")
MANAGED_KEYS = ("vfio-pci.ids", "module_blacklist", "iommu", "intel_iommu", "amd_iommu")
LIST_KEYS = {"vfio-pci.ids", "module_blacklist"}
VOLATILE_TOKENS = {
    "single", "1", "s", "S", "rescue", "emergency", "init=/bin/sh",
    "systemd.unit=rescue.target", "systemd.unit=emergency.target",
    "systemd.debug-shell",
}
VOLATILE_PREFIXES = ("BOOT_IMAGE=", "initrd=")
GPU_CLASSES = {"0300", "0301", "0302", "0380"}

VENDOR_DRM = frozendict({
    "10de": (
        "nouveau", "nvidia", "nvidia_drm", "nvidia_modeset", "nvidia_uvm",
        "nvidia_peermem", "nova", "nova_core", "nova_drm",
    ),
    "1002": ("amdgpu", "radeon"),
    "8086": ("i915", "xe"),
    "1af4": ("virtio_gpu",),
})

NEVER_BLACKLIST = {
    "snd_hda_intel", "snd_hda_codec_hdmi", "xhci_pci", "xhci_hcd",
    "i2c_designware_pci", "typec_ucsi", "ucsi_ccg", "ahci", "nvme",
}

DRY_RUN = False


# --------------------------------------------------------------------------
# bootstrap / I/O / state
# --------------------------------------------------------------------------

def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _resolve_path(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _path_is_missing(path: Path) -> bool:
    """True only on ENOENT/ENOTDIR, never on EACCES (e.g. non-root with 0700 /boot)."""
    try:
        path.stat()
        return False
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def bail(msg: str) -> NoReturn:
    console.print(Panel(f"[bold red]FATAL[/bold red]\n{msg}", border_style="red"))
    raise SystemExit(1)


def check_kernel_version(*, strict: bool) -> None:
    raw = _read(Path("/proc/sys/kernel/osrelease"))
    m = re.prefixmatch(r"(\d+)\.(\d+)", raw)
    ok = bool(m and (int(m.group(1)), int(m.group(2))) >= MIN_KERNEL)
    if not ok:
        msg = f"Kernel {MIN_KERNEL[0]}.{MIN_KERNEL[1]}+ expected (running {raw or 'unknown'})."
        if strict:
            bail(msg)
        console.print(f"[yellow]  ! {msg} Continuing for recovery/status.[/yellow]")


def elevate() -> None:
    if os.geteuid() == 0:
        return
    try:
        script = Path(sys.argv[0]).resolve(strict=True)
    except OSError:
        script = Path(sys.argv[0]).resolve()
    cmd_tail = [sys.executable, str(script), *sys.argv[1:]]

    if sudo := shutil.which("sudo"):
        if not sys.stdin.isatty() and not os.environ.get("SUDO_ASKPASS"):
            if subprocess.run([sudo, "-n", "true"], capture_output=True).returncode != 0:
                bail("Root required, terminal is non-interactive, and passwordless sudo is unavailable.")
        sys.stderr.write("[INFO] Elevating via sudo…\n")
        os.execv(sudo, [sudo, "--", *cmd_tail])
    if run0 := shutil.which("run0"):
        sys.stderr.write("[INFO] Elevating via run0…\n")
        os.execv(run0, [run0, "--", *cmd_tail])
    if doas := shutil.which("doas"):
        sys.stderr.write("[INFO] Elevating via doas…\n")
        os.execv(doas, [doas, "--", *cmd_tail])
    bail("Need root privileges (sudo, run0, or doas not found). Re-run as root.")


def run(argv: list[str], *, timeout: float = 30.0, input: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv, text=True, encoding="utf-8", errors="replace", capture_output=True,
            timeout=timeout, input=input,
            stdin=subprocess.DEVNULL if input is None else None, check=False,
            env=os.environ | {"LC_ALL": "C.UTF-8"},
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: command not found\n")
    except subprocess.TimeoutExpired:
        console.print(f"[yellow]  ! {argv[0]} timed out after {timeout}s.[/yellow]")
        return subprocess.CompletedProcess(argv, 124, "", f"{argv[0]}: timed out after {timeout}s\n")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 126, "", str(exc))


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in {errno.EINVAL, errno.EOPNOTSUPP}:
                raise
    finally:
        os.close(fd)


def remove_file(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    if DRY_RUN:
        console.print(f"[magenta]  (dry-run) would remove {path}[/magenta]")
        return True
    path.unlink(missing_ok=True)
    sync_directory(path.parent)
    return True


def atomic_write(path: Path, content: str) -> bool:
    """Write atomically and durably, preserving mode/ownership where supported."""
    if path.is_symlink():
        path = Path(os.path.realpath(path))
    if path.exists():
        try:
            unchanged = path.read_text(encoding="utf-8") == content
        except (UnicodeDecodeError, OSError):
            unchanged = False
        if unchanged:
            if not DRY_RUN:
                sync_directory(path.parent)
            return False
        st = path.stat()
        mode, uid, gid = stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid
    else:
        mode, uid, gid = 0o644, 0, 0
    if DRY_RUN:
        console.print(f"[magenta]  (dry-run) would write {path}[/magenta]")
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as h:
            h.write(content)
            h.flush()
            # FAT/exFAT/FUSE mounts reject per-file chmod/chown; ignore only unsupported ops.
            for op, args in ((os.fchmod, (mode,)), (os.fchown, (uid, gid))):
                try:
                    op(h.fileno(), *args)
                except OSError as exc:
                    if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.EINVAL}:
                        raise
            os.fsync(h.fileno())
        os.replace(tmp, path)
        sync_directory(path.parent)
        return True
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def state_load(*, allow_unreadable: bool = False) -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except PermissionError:
        if allow_unreadable:
            return {"_unreadable": True}
        bail(f"Permission denied reading {STATE_FILE}.")
    except (OSError, ValueError) as exc:
        bail(f"Cannot read recovery state {STATE_FILE}: {exc}")
    if not isinstance(data, dict):
        bail(f"Invalid recovery state in {STATE_FILE}: expected an object.")
    for key in ("preserved_cmdline", "bridges"):
        val = data.get(key, {})
        if not isinstance(val, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in val.items()):
            bail(f"Invalid recovery state: {key} must map strings to strings.")
    for key, allowed in (("action", {None, "disabled", "enabled"}), ("pending_action", {None, "disable", "enable"})):
        val = data.get(key)
        if not isinstance(val, (str, type(None))) or val not in allowed:
            bail(f"Invalid recovery state: unexpected {key}.")
    for key in ("rebuilt", "asus_power_gate"):
        if key in data and not isinstance(data[key], bool):
            bail(f"Invalid recovery state: {key} must be boolean.")
    for key in ("ids", "addrs", "slots", "blacklist"):
        if key in data and (not isinstance(data[key], list)
                            or not all(isinstance(v, str) for v in data[key])):
            bail(f"Invalid recovery state: {key} must be a list of strings.")
    # Backward-compatible inference for state files written by earlier versions.
    if "bootloader" not in data and isinstance(data.get("boot_kind"), str):
        data["bootloader"] = "uki" if data["boot_kind"] == "type2" else "systemd-boot"
    return data


def state_save(**kv: object) -> None:
    if DRY_RUN:
        return
    data = state_load()
    data.update(kv)
    data["updated"] = datetime.now(UTC).isoformat(timespec="seconds")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(STATE_DIR, 0o755)
    except OSError:
        pass
    atomic_write(STATE_FILE, json.dumps(data, indent=2, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# PCI / DRM / IOMMU discovery & GPU classification
# --------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PciDevice:
    addr: str
    vendor: str
    device: str
    klass: str
    driver: str | None
    module: str | None
    boot_vga: bool
    label: str

    @property
    def ids(self) -> str:
        return f"{self.vendor}:{self.device}"

    @property
    def slot(self) -> str:
        return self.addr.rsplit(".", 1)[0]

    @property
    def klass4(self) -> str:
        return self.klass[:4]


@dataclass(slots=True)
class Claim:
    functions: list[PciDevice] = field(default_factory=list)

    @property
    def ids(self) -> list[str]:
        return sorted({d.ids for d in self.functions})

    @property
    def addrs(self) -> list[str]:
        return [d.addr for d in self.functions]

    @property
    def slots(self) -> list[str]:
        return sorted({d.slot for d in self.functions})


@functools.cache
def lookup_pci_ids(vendor_hex: str, device_hex: str) -> str | None:
    v_clean = vendor_hex.lower().removeprefix("0x")
    d_clean = device_hex.lower().removeprefix("0x")
    if len(v_clean) != 4 or len(d_clean) != 4:
        return None
    for ids_path in PCI_IDS_PATHS:
        if not ids_path.exists():
            continue
        try:
            in_vendor = False
            v_name, d_name = "", ""
            with open(ids_path, encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    if not raw_line or raw_line.startswith("#"):
                        continue
                    if not raw_line.startswith("\t"):
                        if in_vendor:
                            break
                        if raw_line[:4].lower() == v_clean:
                            in_vendor = True
                            v_name = raw_line[4:].strip()
                    elif in_vendor and raw_line.startswith("\t") and not raw_line.startswith("\t\t"):
                        if raw_line[1:5].lower() == d_clean:
                            d_name = raw_line[5:].strip()
                            break
            if v_name and d_name:
                return f"{v_name} {d_name}"
            return d_name or v_name or None
        except OSError:
            pass
    return None


def lspci_labels() -> dict[str, str]:
    if shutil.which("lspci") is None:
        return {}
    res = run(["lspci", "-Dmm"], timeout=30)
    labels: dict[str, str] = {}
    for line in res.stdout.splitlines():
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if len(parts) >= 4:
            labels[parts[0]] = f"{parts[2]} {parts[3]}"
    return labels


def enumerate_pci() -> list[PciDevice]:
    if not SYS_PCI.is_dir():
        bail("/sys/bus/pci/devices missing — not a PCI Linux host?")
    labels = lspci_labels()
    devs: list[PciDevice] = []
    for node in sorted(SYS_PCI.iterdir()):
        vendor = _read(node / "vendor").removeprefix("0x").lower()
        device = _read(node / "device").removeprefix("0x").lower()
        klass = _read(node / "class").removeprefix("0x").lower()
        if not vendor or not device or not klass:
            continue
        drv_link = node / "driver"
        driver = drv_link.resolve().name if drv_link.is_symlink() else None
        mod_link = drv_link / "module"
        if mod_link.is_symlink():
            module = mod_link.resolve().name.replace("-", "_")
        elif driver:
            module = driver.replace("-", "_")
        else:
            module = None
        label = labels.get(node.name) or _read(node / "label") or lookup_pci_ids(vendor, device) or "unknown device"
        devs.append(PciDevice(
            addr=node.name, vendor=vendor, device=device, klass=klass,
            driver=driver, module=module, boot_vga=_read(node / "boot_vga") == "1",
            label=label,
        ))
    return devs


def cpu_vendor() -> str:
    text = _read(Path("/proc/cpuinfo"))
    if "GenuineIntel" in text:
        return "intel"
    if "AuthenticAMD" in text:
        return "amd"
    return "unknown"


def gpu_slots(devices: list[PciDevice]) -> list[str]:
    return sorted({d.slot for d in devices if d.klass4 in GPU_CLASSES})


def find_upstream_bridge(slot: str) -> Path | None:
    """Resolve the direct parent PCI bridge in sysfs rather than guessing bus numbers."""
    for node in SYS_PCI.glob(f"{slot}.*"):
        parent = _resolve_path(node).parent
        if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", parent.name):
            return SYS_PCI / parent.name
    return None


def bridge_is_exclusive(bridge: Path, claimed_addrs: set[str], devices: list[PciDevice]) -> bool:
    """True only if no unclaimed live PCI device sits directly under this bridge."""
    bridge_real = _resolve_path(bridge)
    for dev in devices:
        if dev.addr in claimed_addrs:
            continue
        parent = _resolve_path(SYS_PCI / dev.addr).parent
        if parent == bridge_real:
            return False
    return True


def pci_bridge_power_state(bridge: Path) -> tuple[str, str, str]:
    return (
        _read(bridge / "power_state") or "unknown",
        _read(bridge / "power" / "runtime_status") or "unknown",
        _read(bridge / "power" / "control") or "unknown",
    )


def connected_edp_slots() -> set[str]:
    """Identify PCI GPU slots currently driving an internal laptop eDP panel."""
    slots: set[str] = set()
    if not SYS_DRM.is_dir():
        return slots
    for conn in SYS_DRM.glob("card*-eDP-*"):
        if _read(conn / "status") != "connected":
            continue
        card_name = conn.name.split("-", 1)[0]
        dev_link = SYS_DRM / card_name / "device"
        if dev_link.is_symlink():
            addr = _resolve_path(dev_link).name
            if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", addr):
                slots.add(addr.rsplit(".", 1)[0])
    return slots


def classify_gpu_slots(devices: list[PciDevice], slots: list[str], cpu_vnd: str) -> dict[str, str]:
    """Classify each GPU slot as 'dgpu', 'igpu', or 'ambiguous' without relying on boot_vga."""
    roles: dict[str, str] = {}
    for slot in slots:
        gfuncs = [d for d in devices if d.slot == slot and d.klass4 in GPU_CLASSES]
        if not gfuncs:
            continue
        vendors = {d.vendor for d in gfuncs}
        classes = {d.klass4 for d in gfuncs}
        behind_bridge = find_upstream_bridge(slot) is not None
        if (classes & {"0302", "0380"}
                or "10de" in vendors
                or (cpu_vnd == "intel" and "1002" in vendors)
                or (cpu_vnd == "amd" and "8086" in vendors)
                or ("8086" in vendors and behind_bridge)):
            roles[slot] = "dgpu"
        elif "8086" in vendors and not behind_bridge:
            roles[slot] = "igpu"
        else:
            roles[slot] = "ambiguous"

    # Resolve CPU-matched iGPU (e.g., AMD Ryzen APU) when another slot is clearly discrete.
    has_dgpu = any(r == "dgpu" for r in roles.values())
    cpu_gpu_vendor = {"intel": "8086", "amd": "1002"}.get(cpu_vnd)
    if has_dgpu and cpu_gpu_vendor:
        for slot, role in list(roles.items()):
            if role != "ambiguous":
                continue
            vendors = {d.vendor for d in devices if d.slot == slot and d.klass4 in GPU_CLASSES}
            if vendors == {cpu_gpu_vendor}:
                roles[slot] = "igpu"
    return roles


def iommu_status(cpu_vnd: str) -> tuple[str, str]:
    """Return (state, detail) where state is 'active', 'firmware-ready', 'disabled', or 'unknown'."""
    groups = Path("/sys/kernel/iommu_groups")
    try:
        if groups.is_dir() and any(groups.iterdir()):
            return "active", "IOMMU groups active"
    except OSError:
        pass
    table = {"intel": Path("/sys/firmware/acpi/tables/DMAR"),
             "amd": Path("/sys/firmware/acpi/tables/IVRS")}.get(cpu_vnd)
    if table is not None:
        if table.exists():
            return "firmware-ready", f"ACPI {table.name} present (activates after reboot)"
        if os.geteuid() != 0:
            return "unknown", "inactive (run as root to inspect ACPI DMAR/IVRS)"
        return "disabled", f"ACPI {table.name} absent — enable VT-d / AMD-Vi in UEFI/BIOS"
    return "unknown", "IOMMU inactive"


def normalize_slot(slot_arg: str, slots: list[str]) -> str | None:
    slot_arg = slot_arg.lower()
    if not re.fullmatch(r"(?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}(?:\.[0-7])?", slot_arg):
        return None
    if "." in slot_arg:
        slot_arg = slot_arg.rsplit(".", 1)[0]
    if slot_arg in slots:
        return slot_arg
    hits = [s for s in slots if s.endswith(slot_arg)]
    return hits[0] if len(hits) == 1 else None


def claim_from_state(state: dict) -> Claim | None:
    metadata = state.get("functions", [])
    if not isinstance(metadata, list):
        bail("Invalid recovery state: functions must be a list.")
    functions: list[PciDevice] = []
    for item in metadata:
        if not isinstance(item, dict):
            bail("Invalid recovery state: function must be an object.")
        addr, ids, klass = item.get("addr"), item.get("ids"), item.get("klass4")
        if (not isinstance(addr, str) or not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", addr)
                or not isinstance(ids, str) or not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", ids)
                or not isinstance(klass, str) or not re.fullmatch(r"[0-9a-f]{4}", klass)):
            bail("Invalid recovery state: malformed PCI function metadata.")
        driver = item.get("driver")
        module = item.get("module") or (driver.replace("-", "_") if isinstance(driver, str) else None)
        vendor, device = ids.split(":")
        functions.append(PciDevice(addr, vendor, device, klass + "00", driver, module,
                                   False, "hidden (removed from PCI bus)"))
    if not functions and state.get("addrs"):
        bail("Recovery state lacks per-function metadata. Use --enable first.")
    return Claim(functions) if functions else None


def drm_blacklist_for(devices: list[PciDevice], claim: Claim) -> tuple[set[str], set[str]]:
    """Return (softdeps, blacklist). Shared host infra and surviving drivers are never blacklisted."""
    softdeps: set[str] = set()
    for dev in claim.functions:
        mod = dev.module
        if mod and mod not in {"vfio_pci", "pcieport"}:
            softdeps.add(mod)
        if dev.klass4 in GPU_CLASSES:
            softdeps.update(VENDOR_DRM.get(dev.vendor, ()))
        if dev.klass4 == "0403":
            softdeps.add("snd_hda_intel")
        if dev.klass4 in ("0c03", "0c80"):
            softdeps.add("xhci_pci")

    survivor_vendors = {d.vendor for d in devices if d.klass4 in GPU_CLASSES and d.addr not in claim.addrs}
    blacklist: set[str] = set()
    for dev in claim.functions:
        if dev.klass4 not in GPU_CLASSES:
            continue
        if dev.vendor in survivor_vendors:
            console.print(
                f"[yellow]  ! Another {dev.vendor} GPU stays active; its DRM driver "
                "will NOT be blacklisted (softdep + vfio-pci ordering only).[/yellow]"
            )
            continue
        blacklist.update(VENDOR_DRM.get(dev.vendor, ()))
        if dev.module and dev.module not in NEVER_BLACKLIST and dev.module != "vfio_pci":
            blacklist.add(dev.module)
    surviving_mods = {d.module for d in devices if d.addr not in claim.addrs and d.module}
    blacklist -= NEVER_BLACKLIST | surviving_mods
    softdeps -= {"vfio_pci"}
    return softdeps, blacklist


def render_gpus(devices: list[PciDevice], slots: list[str], roles: dict[str, str], edp: set[str]) -> None:
    table = Table(title="GPU slots (sysfs)", header_style="bold magenta")
    table.add_column("#", justify="center", style="cyan")
    table.add_column("Slot", style="dim")
    table.add_column("Functions", style="green")
    table.add_column("Driver", style="yellow")
    table.add_column("Flags")
    for i, slot in enumerate(slots, 1):
        funcs = [d for d in devices if d.slot == slot]
        fn = "\n".join(f"{d.addr} [{d.ids}] {d.klass4} {d.label}" for d in funcs)
        drv = "\n".join(d.driver or "-" for d in funcs)
        flags: list[str] = []
        role = roles.get(slot)
        if role == "dgpu":
            flags.append("[cyan]dGPU[/cyan]")
        elif role == "igpu":
            flags.append("[blue]iGPU[/blue]")
        if any(d.boot_vga for d in funcs):
            flags.append("[bold red]boot_vga[/bold red]")
        if slot in edp:
            flags.append("[bold yellow]eDP[/bold yellow]")
        if any(d.driver == "vfio-pci" for d in funcs):
            flags.append("[green]vfio-pci[/green]")
        table.add_row(str(i), slot, fn, drv, " ".join(flags))
    console.print(table)


def select_claim(devices: list[PciDevice], slots: list[str], roles: dict[str, str],
                 edp: set[str], args: argparse.Namespace) -> Claim:
    if args.slot is not None:
        slot = normalize_slot(args.slot, slots)
        return Claim([d for d in devices if d.slot == slot]) if slot else Claim()

    # Never auto-pick a slot driving boot_vga or an internal eDP panel.
    def is_safe_auto(slot: str) -> bool:
        return slot not in edp and not any(d.boot_vga for d in devices if d.slot == slot)

    dgpu_slots = [s for s in slots if roles.get(s) == "dgpu"]
    safe_dgpus = [s for s in dgpu_slots if is_safe_auto(s)]
    unsafe_dgpus = [s for s in dgpu_slots if not is_safe_auto(s)]

    if args.all:
        if not safe_dgpus:
            hint = (
                f" Detected dGPU slot(s) {', '.join(unsafe_dgpus)} hold boot_vga/eDP "
                "(external display or dGPU MUX mode)."
                if unsafe_dgpus else ""
            )
            bail(f"No safe discrete GPU slot to disable with --all.{hint} "
                 "Use --slot <addr> (with --allow-boot-vga if needed).")
        return Claim([d for d in devices if d.slot in safe_dgpus])

    headless = args.auto or not sys.stdin.isatty()
    if headless:
        if len(safe_dgpus) == 1:
            console.print(f"[dim]Auto-selected discrete GPU slot: {safe_dgpus[0]}[/dim]")
            return Claim([d for d in devices if d.slot == safe_dgpus[0]])
        # Fallback for dual same-vendor laptops where one slot owns boot_vga/eDP.
        ambig_safe = [s for s in slots if roles.get(s) == "ambiguous" and is_safe_auto(s)]
        ambig_host = [s for s in slots if roles.get(s) == "ambiguous" and not is_safe_auto(s)]
        if not dgpu_slots and len(ambig_safe) == 1 and len(ambig_host) >= 1:
            console.print(f"[dim]Auto-selected secondary GPU slot: {ambig_safe[0]}[/dim]")
            return Claim([d for d in devices if d.slot == ambig_safe[0]])
        render_gpus(devices, slots, roles, edp)
        if unsafe_dgpus:
            bail(f"Discrete GPU slot(s) {', '.join(unsafe_dgpus)} hold boot_vga/eDP "
                 "(likely external monitor or MUX-dGPU boot). Refusing to guess or target the iGPU; "
                 "pass --slot <addr> explicitly.")
        bail(f"Ambiguous GPU topology ({len(slots)} slot(s), {len(safe_dgpus)} safe dGPU). "
             "Pass --slot <addr> or --all.")

    render_gpus(devices, slots, roles, edp)
    idx = IntPrompt.ask("Slot to disable", choices=[str(i + 1) for i in range(len(slots))])
    slot = slots[idx - 1]
    return Claim([d for d in devices if d.slot == slot])


def check_id_collisions(devices: list[PciDevice], claim: Claim) -> None:
    claimed = set(claim.ids)
    strays = sorted(
        f"{d.addr} [{d.ids}] {d.klass4} {d.label}"
        for d in devices if d.ids in claimed and d.addr not in claim.addrs
    )
    if strays:
        bail("ID collision: devices outside the claim share vendor:device IDs:\n  "
             + "\n  ".join(strays)
             + "\n\nvfio-pci.ids is ID-based and would claim them too. "
               "Use --all to take matching slots, or pick a different slot.")


def guard_claim(claim: Claim, devices: list[PciDevice], edp: set[str],
                allow_boot_vga: bool, *, from_state: bool = False) -> None:
    if from_state:
        return
    hits_boot = any(d.boot_vga for d in claim.functions)
    hits_edp = any(s in edp for s in claim.slots)
    if hits_boot or hits_edp:
        reason = "boot_vga / internal eDP display" if (hits_boot and hits_edp) else (
            "firmware boot_vga device" if hits_boot else "connected internal eDP panel"
        )
        if not allow_boot_vga:
            bail(f"Slot {', '.join(claim.slots)} owns the {reason}. Refusing to blind "
                 "the host display. Re-run with --allow-boot-vga if you have SSH/serial access.")
        console.print(f"[bold yellow]  ! Disabling {reason}. Display may go dark.[/bold yellow]")
    remaining = [s for s in gpu_slots(devices) if s not in claim.slots]
    if not remaining and not allow_boot_vga:
        bail("This would disable the last GPU in the system. Re-run with --allow-boot-vga if intended.")
    if not remaining:
        console.print("[bold yellow]  ! Disabling the last GPU in the system.[/bold yellow]")


def check_conflicts(blacklist: set[str]) -> None:
    """Abort on duplicate vfio-pci ids in modprobe.d; warn on conflicting services/modules-load."""
    conflicts: list[str] = []
    seen: set[str] = set()
    pat = re.compile(r"^\s*options\s+vfio[-_]pci\b.*\bids=", re.MULTILINE)
    for d in (Path("/etc/modprobe.d"), Path("/run/modprobe.d"),
              Path("/usr/local/lib/modprobe.d"), Path("/usr/lib/modprobe.d")):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.conf")):
            if f.name in seen or f.name == MODPROBE_FILE.name:
                continue
            seen.add(f.name)
            if pat.search(_read(f).replace("\\\n", "")):
                conflicts.append(str(f))
    if conflicts:
        bail("Conflicting vfio-pci ids settings: " + ", ".join(conflicts)
             + ". Consolidate them before disabling a GPU.")
    for unit in ("optimus-manager.service", "supergfxd.service", "nvidia-persistenced.service"):
        if run(["systemctl", "is-enabled", "--quiet", unit]).returncode == 0:
            console.print(f"[bold yellow]  ! {unit} is enabled and may fight GPU disabling.[/bold yellow]")
    if blacklist and Path("/etc/modules-load.d").is_dir():
        for f in sorted(Path("/etc/modules-load.d").glob("*.conf")):
            mods = {
                line.strip().replace("-", "_")
                for line in _read(f).splitlines()
                if line.strip() and not line.lstrip().startswith(("#", ";"))
            }
            if overlap := sorted(mods & blacklist):
                console.print(f"[yellow]  ! {f} explicitly loads {', '.join(overlap)}.[/yellow]")


# --------------------------------------------------------------------------
# kernel cmdline parsing & merge
# --------------------------------------------------------------------------

def cmdline_tokens(text: str) -> list[str]:
    text = " ".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    if text.count('"') % 2:
        bail("Unbalanced double quotes in kernel command line.")
    return re.findall(r'(?:[^\s"]|"[^"]*")+', text)


def parse_managed_keys(options_text: str) -> dict[str, str]:
    """Parse and normalize MANAGED_KEYS, merging duplicates cleanly."""
    snap: dict[str, str] = {}
    for tok in cmdline_tokens(options_text):
        if tok == "--":
            break
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        key = k.replace("vfio_pci.", "vfio-pci.")
        if key not in MANAGED_KEYS:
            continue
        val = v.strip('"')
        if key in LIST_KEYS:
            items = {x for x in snap.get(key, "").split(",") if x}
            for item in val.split(","):
                item = item.strip()
                if not item:
                    continue
                items.add(item.replace("-", "_") if key == "module_blacklist" else item.lower())
            if items:
                snap[key] = ",".join(sorted(items))
        else:
            snap[key] = val
    return snap


def desired_params(blacklist: set[str], ids: list[str], vendor: str, amd_force: bool,
                   baseline: dict[str, str] | None = None) -> dict[str, str]:
    params = dict(baseline or {})
    params["iommu"] = "pt"
    match vendor:
        case "intel":
            params["intel_iommu"] = "on"
        case "amd":
            if params.get("amd_iommu") == "off":
                params.pop("amd_iommu", None)
            if amd_force:
                params["amd_iommu"] = "force_enable"
        case _:
            console.print("[yellow]  ! Unknown CPU vendor; emitting iommu=pt only.[/yellow]")
    for key, additions in (("vfio-pci.ids", [i.lower() for i in ids]),
                           ("module_blacklist", [m.replace("-", "_") for m in blacklist])):
        vals = {v for v in params.get(key, "").strip('"').split(",") if v}
        vals.update(additions)
        if vals:
            params[key] = ",".join(sorted(vals))
    return params


def merge_cmdline(current: str, desired: dict[str, str], *, running_seed: bool = False) -> str:
    tokens = cmdline_tokens(current)
    kept: list[str] = []
    tail: list[str] = []
    seen_sep = False
    for tok in tokens:
        if seen_sep:
            tail.append(tok)
            continue
        if tok == "--":
            seen_sep = True
            continue
        if running_seed and (tok in VOLATILE_TOKENS or tok.startswith(VOLATILE_PREFIXES)):
            continue
        if tok.split("=", 1)[0].replace("vfio_pci.", "vfio-pci.") in MANAGED_KEYS:
            continue
        kept.append(tok)
    for key in MANAGED_KEYS:
        if key in desired:
            kept.append(f"{key}={desired[key]}")
    if seen_sep:
        kept += ["--", *tail]
    return " ".join(kept)


# --------------------------------------------------------------------------
# mkinitcpio preset discovery & initramfs helpers
# --------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PresetEntry:
    preset_file: Path
    name: str
    config: str
    cmdline: str
    uki: Path | None
    image: Path | None
    kver_raw: str
    flags: tuple[str, ...]

    @property
    def is_fallback(self) -> bool:
        return self.name == "fallback" or self.name.endswith("-fallback")


def sorted_dropins(directory: Path, *, extra: Path | None = None) -> list[Path]:
    if not directory.is_dir():
        return [extra] if extra is not None else []
    names = {p.name for p in directory.glob("*.conf") if p.is_file()}
    if extra is not None:
        names.add(extra.name)
    if not names:
        return []
    result = run(["sort", "--zero-terminated", "--version-sort", "--unique"],
                 input="\0".join(sorted(names)) + "\0")
    if result.returncode:
        bail(f"Cannot order configuration drop-ins in {directory}: {result.stderr.strip()}")
    return [directory / name for name in result.stdout.split("\0") if name]


def load_mkinitcpio_presets() -> list[PresetEntry]:
    """Evaluate /etc/mkinitcpio.d/*.preset in Bash using namerefs to support array options."""
    if not PRESET_DIR.is_dir():
        return []
    script = r'''set -e
source "$1"
emit() {
    local p="$1"
    local -n cfg="${p}_config" opts="${p}_options" cmd="${p}_cmdline" uki="${p}_uki" img="${p}_image" kver="${p}_kver"
    local c="${cfg:-${ALL_config:-}}" cl="${cmd:-${ALL_cmdline:-}}" kv="${kver:-${ALL_kver:-}}"
    local decl=""
    decl="$(declare -p "${p}_options" 2>/dev/null || true)"
    if [[ "$decl" == "declare -a"* ]]; then
        printf '%s\0%s\0%s\0%s\0%s\0%s\0%d\0' "$p" "$c" "$cl" "${uki:-}" "${img:-}" "$kv" "${#opts[@]}"
        if (( ${#opts[@]} )); then printf '%s\0' "${opts[@]}"; fi
    elif [[ -n "${opts:-}" ]]; then
        printf '%s\0%s\0%s\0%s\0%s\0%s\0%d\0%s\0' "$p" "$c" "$cl" "${uki:-}" "${img:-}" "$kv" 1 "$opts"
    else
        printf '%s\0%s\0%s\0%s\0%s\0%s\0%d\0' "$p" "$c" "$cl" "${uki:-}" "${img:-}" "$kv" 0
    fi
}
for p in "${PRESETS[@]}"; do emit "$p"; done
'''
    entries: list[PresetEntry] = []
    for preset in sorted(PRESET_DIR.glob("*.preset")):
        proc = run(["bash", "--noprofile", "--norc", "-c", script, "gpu-presets", str(preset)])
        if proc.returncode:
            console.print(f"[yellow]  ! Skipping unreadable preset {preset.name}: {proc.stderr.strip()}[/yellow]")
            continue
        fields = proc.stdout.split("\0")[:-1]
        idx = 0
        while idx + 7 <= len(fields):
            name, cfg, cl, uki_s, img_s, kv = fields[idx:idx + 6]
            try:
                opt_count = int(fields[idx + 6])
            except ValueError:
                break
            idx += 7
            raw_opts = fields[idx:idx + opt_count]
            idx += opt_count
            if not kv:
                continue
            # Skip orphaned presets whose kernel image is genuinely absent.
            if kv.startswith("/") and _path_is_missing(Path(kv)):
                continue
            flags: list[str] = []
            for item in raw_opts:
                try:
                    flags.extend(shlex.split(item))
                except ValueError:
                    flags.append(item)
            entries.append(PresetEntry(
                preset_file=preset, name=name, config=cfg, cmdline=cl,
                uki=_resolve_path(Path(uki_s)) if uki_s else None,
                image=_resolve_path(Path(img_s)) if img_s else None,
                kver_raw=kv, flags=tuple(flags),
            ))
    return entries


def resolve_kernel_versions(presets: list[PresetEntry]) -> list[str]:
    """Map preset kver paths (e.g. /boot/vmlinuz-linux) to /usr/lib/modules/<ver> names."""
    mod_root = Path("/usr/lib/modules")
    pkgbase_map: dict[str, str] = {}
    if mod_root.is_dir():
        for d in mod_root.iterdir():
            if pb := _read(d / "pkgbase"):
                pkgbase_map[pb] = d.name
    kvers: list[str] = []
    for p in presets:
        kv = p.kver_raw
        if not kv.startswith("/"):
            kvers.append(kv)
        else:
            stem = Path(kv).name.removeprefix("vmlinuz-")
            if stem in pkgbase_map:
                kvers.append(pkgbase_map[stem])
    if not kvers:
        kvers.append(os.uname().release)
    return sorted(set(kvers))


def check_vfio_available(kvers: list[str]) -> None:
    """Verify vfio_pci exists as a module or built-in for target kernel(s)."""
    mod_root = Path("/usr/lib/modules")
    missing: list[str] = []
    for kv in kvers:
        builtin = _read(mod_root / kv / "modules.builtin")
        if "vfio-pci.ko" in builtin or "vfio_pci.ko" in builtin:
            continue
        if run(["modinfo", "-k", kv, "-n", "vfio_pci"]).returncode == 0:
            continue
        missing.append(kv)
    if missing:
        bail(f"Kernel module 'vfio_pci' is unavailable for kernel(s): {', '.join(missing)}.\n"
             "Ensure CONFIG_VFIO_PCI is enabled in your kernel.")


def _strip_mkinitcpio_bridge(content: str) -> str:
    """Remove the managed drop-in source block from /etc/mkinitcpio.conf cleanly."""
    out: list[str] = []
    skip = False
    for line in content.splitlines(keepends=True):
        stripped = line.strip()
        if stripped == MKINITCPIO_BRIDGE_BEGIN:
            if out and out[-1].strip() == "":
                out.pop()
            skip = True
            continue
        if skip:
            if stripped == MKINITCPIO_BRIDGE_END:
                skip = False
            continue
        out.append(line)
    return "".join(out)


def _sync_mkinitcpio_bridge(*, enable_bridge: bool) -> None:
    """Bridge 99-gpu-disable.conf from /etc/mkinitcpio.conf only when a preset pins ALL_config."""
    if not MKINITCPIO_CONF.is_file():
        return
    content = MKINITCPIO_CONF.read_text(encoding="utf-8")
    has_bridge = MKINITCPIO_BRIDGE_BEGIN in content
    if not enable_bridge:
        if not has_bridge:
            return
        cleaned = _strip_mkinitcpio_bridge(content)
        if atomic_write(MKINITCPIO_CONF, cleaned):
            console.print(f"[green]  ~[/green] removed drop-in bridge from {MKINITCPIO_CONF}")
        return
    block = (
        f"{MKINITCPIO_BRIDGE_BEGIN}\n"
        f"[[ -r {shlex.quote(str(MKINITCPIO_DROPIN))} ]] && source {shlex.quote(str(MKINITCPIO_DROPIN))}\n"
        f"{MKINITCPIO_BRIDGE_END}\n"
    )
    base = _strip_mkinitcpio_bridge(content) if has_bridge else content
    new = base.rstrip("\n") + "\n\n" + block if base.strip() else block
    if atomic_write(MKINITCPIO_CONF, new):
        console.print(
            f"[green]  ~[/green] {MKINITCPIO_CONF} (bridged {MKINITCPIO_DROPIN.name} for ALL_config preset)"
        )
    else:
        console.print(f"[bold green]  ok[/bold green] {MKINITCPIO_CONF} drop-in bridge already convergent.")


def effective_mkinitcpio(*, managed_payload: str | None = None,
                         include_dropins: bool = True) -> tuple[list[str], list[str], list[str]]:
    """Evaluate mkinitcpio.conf (and optionally version-sorted drop-ins) in isolated Bash."""
    sources = [f"source {shlex.quote(str(MKINITCPIO_CONF))}"]
    if include_dropins:
        for path in sorted_dropins(MKINITCPIO_DROPIN_DIR,
                                   extra=MKINITCPIO_DROPIN if managed_payload is not None else None):
            if path == MKINITCPIO_DROPIN:
                if managed_payload is not None:
                    sources.append(managed_payload)
            else:
                sources.append(f"source {shlex.quote(str(path))}")
    elif managed_payload is not None:
        sources.append(managed_payload)
    script = (
        "set -e\nMODULES=()\nFILES=()\nHOOKS=()\n"
        + "\n".join(sources)
        + '\nprintf "%s\\0" "${#MODULES[@]}" "${MODULES[@]}" "${#FILES[@]}" "${FILES[@]}" "${#HOOKS[@]}" "${HOOKS[@]}"\n'
    )
    proc = run(["bash", "--noprofile", "--norc", "-c", script])
    if proc.returncode:
        bail(f"Cannot evaluate mkinitcpio configuration: {proc.stderr.strip()}")
    fields = proc.stdout.split("\0")[:-1]
    arrays: list[list[str]] = []
    try:
        for _ in range(3):
            count = int(fields.pop(0))
            if count < 0 or count > len(fields):
                raise ValueError("invalid array length")
            arrays.append(fields[:count])
            del fields[:count]
        if fields:
            raise ValueError("unexpected output")
    except (IndexError, ValueError):
        bail("Unexpected output evaluating mkinitcpio configuration; check for stdout prints.")
    return arrays[0], arrays[1], arrays[2]


def initramfs_payload(*, bridge_main_conf: bool = False) -> str:
    """Build an idempotent drop-in payload safe for single or double sourcing."""
    rule_q = shlex.quote(str(UDEV_RULE))
    payload = (
        "# Managed by gpu-disable-toggle. Load vfio-pci before explicit GPU modules.\n"
        "_gpu_m=(vfio_pci)\n"
        'for _x in "${MODULES[@]}"; do if [[ "${_x//-/_}" != "vfio_pci" ]]; then _gpu_m+=("$_x"); fi; done\n'
        'MODULES=("${_gpu_m[@]}")\n'
        "_gpu_f=0\n"
        f'for _x in "${{FILES[@]}}"; do if [[ "$_x" == {rule_q} ]]; then _gpu_f=1; fi; done\n'
        f"if (( ! _gpu_f )); then FILES+=({rule_q}); fi\n"
        "_gpu_h=0\n"
        'for _x in "${HOOKS[@]}"; do if [[ "$_x" == "modconf" ]]; then _gpu_h=1; fi; done\n'
        "if (( ! _gpu_h )); then HOOKS+=(modconf); fi\n"
        "unset _gpu_m _gpu_f _gpu_h _x\n"
    )
    modules, files, hooks = effective_mkinitcpio(
        managed_payload=payload, include_dropins=not bridge_main_conf
    )
    if (not modules or modules[0].replace("-", "_") != "vfio_pci"
            or str(UDEV_RULE) not in files or "modconf" not in hooks
            or not ({"udev", "systemd"} & set(hooks))):
        bail("Effective mkinitcpio configuration overrides required vfio_pci, hide rule, or hooks.")
    return payload


def configure_initramfs(*, enable: bool, bridge_main_conf: bool = False) -> None:
    if enable:
        _sync_mkinitcpio_bridge(enable_bridge=False)
        if remove_file(MKINITCPIO_DROPIN):
            console.print(f"[green]  ~[/green] removed {MKINITCPIO_DROPIN.name}")
        else:
            console.print(f"[dim]No {MKINITCPIO_DROPIN.name} present.[/dim]")
        return
    if atomic_write(MKINITCPIO_DROPIN, initramfs_payload(bridge_main_conf=bridge_main_conf)):
        console.print(f"[green]  ~[/green] {MKINITCPIO_DROPIN}")
    else:
        console.print(f"[bold green]  ok[/bold green] {MKINITCPIO_DROPIN.name} already convergent.")
    _sync_mkinitcpio_bridge(enable_bridge=bridge_main_conf)


def _preset_explicit_configs(p: PresetEntry) -> list[str]:
    configs: list[str] = [p.config] if p.config else []
    i = 0
    while i < len(p.flags):
        flag = p.flags[i]
        if flag in {"-c", "--config"}:
            configs.append(p.flags[i + 1] if i + 1 < len(p.flags) else "")
            i += 2
        elif flag.startswith("--config="):
            configs.append(flag.split("=", 1)[1])
            i += 1
        elif flag.startswith("-c") and len(flag) > 2:
            configs.append(flag[2:])
            i += 1
        else:
            i += 1
    return configs


def validate_presets(presets: list[PresetEntry], backend: str) -> bool:
    """Validate active target presets; return True if /etc/mkinitcpio.conf bridging is needed."""
    main_conf = _resolve_path(MKINITCPIO_CONF)
    bridge_needed = False
    for p in presets:
        for cfg in _preset_explicit_configs(p):
            if cfg and _resolve_path(Path(cfg)) == main_conf:
                bridge_needed = True
            else:
                bail(
                    f"{p.preset_file} uses custom mkinitcpio config ({cfg or 'missing arg'}). "
                    "Use /etc/mkinitcpio.conf or default drop-ins first."
                )
        if backend == "uki" and (p.cmdline or any(f.startswith("--cmdline") or f == "--no-cmdline" for f in p.flags)):
            bail(f"{p.preset_file} overrides the UKI command line. Use the default cmdline source first.")
    return bridge_needed


def verify_images(images: list[Path], *, enable: bool) -> None:
    expected = {str(p).lstrip("/") for p in (UDEV_RULE, MODPROBE_FILE)}
    forbidden = expected | {str(LEGACY_UDEV_RULE).lstrip("/")}
    has_objcopy = shutil.which("objcopy") is not None
    checked = 0
    for image in images:
        if not image.exists():
            bail(f"Expected generated image missing after rebuild: {image}")
        if image.suffix == ".efi" and not has_objcopy:
            console.print(f"[yellow]  ! Skipping UKI content check for {image.name} (install binutils/objcopy).[/yellow]")
            continue
        res = run(["lsinitcpio", "--nocolor", "--list", str(image)], timeout=120)
        if res.returncode:
            bail(f"Cannot inspect rebuilt image {image}: {res.stderr.strip()}")
        contents = {line.removeprefix("./") for line in res.stdout.splitlines()}
        if enable:
            present = forbidden & contents
            if present:
                bail(f"Rebuilt image {image} still contains GPU hide files ({sorted(present)}). Recovery state retained.")
        else:
            present = expected & contents
            if present != expected:
                bail(f"Rebuilt image {image} is missing GPU hide files ({sorted(expected - present)}). Recovery state retained.")
        checked += 1
    if checked:
        console.print(f"[bold green]  ok[/bold green] GPU hide files verified in {checked} primary image(s).")


# --------------------------------------------------------------------------
# bootloader discovery & four flat backends (uki, systemd-boot, grub, limine)
# --------------------------------------------------------------------------

@dataclass(slots=True)
class BootTarget:
    backend: str                # "uki" | "systemd-boot" | "grub" | "limine"
    paths: list[Path]           # config files to edit/inspect
    presets: list[PresetEntry]  # presets generating this bootloader's images
    label: str
    aux_path: Path | None = None  # grub.cfg or limine.conf
    boot_id: str | None = None    # optional systemd-boot entry ID


def _esp_roots() -> list[Path]:
    roots: list[Path] = []
    for flag in ("--print-boot-path", "--print-esp-path"):
        res = run(["bootctl", flag])
        if res.returncode == 0 and res.stdout.strip():
            cand = _resolve_path(Path(res.stdout.splitlines()[0].strip()))
            if cand.is_dir() and cand not in roots:
                roots.append(cand)
    for raw in (Path("/boot"), Path("/efi")):
        cand = _resolve_path(raw)
        if cand.is_dir() and cand not in roots:
            roots.append(cand)
    return roots


def _efi_loader_hint() -> str | None:
    try:
        raw = EFI_LOADER_INFO.read_bytes()
    except OSError:
        return None
    if len(raw) <= 4:
        return None
    text = raw[4:].decode("utf-16-le", errors="ignore").rstrip("\x00").lower()
    if "systemd-boot" in text:
        return "systemd-boot"
    if "grub" in text:
        return "grub"
    if "limine" in text:
        return "limine"
    return None


def _bootctl_entries() -> list[dict]:
    res = run(["bootctl", "--no-pager", "list", "--json=short"])
    if res.returncode != 0 or not res.stdout.strip().startswith(("[", "{")):
        return []
    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    items = parsed if isinstance(parsed, list) else [parsed]
    return [e for e in items if isinstance(e, dict)]


def _entry_options_str(entry: dict) -> str:
    opts = entry.get("options", "")
    if isinstance(opts, list):
        return " ".join(str(x) for x in opts)
    return str(opts or "")


def _discover_uki(presets: list[PresetEntry]) -> BootTarget | None:
    uki_presets = [p for p in presets if p.uki is not None]
    if not uki_presets:
        return None
    b_entries = [e for e in _bootctl_entries() if e.get("type") == "type2"]
    boot_id = None
    if b_entries:
        best = max(b_entries, key=lambda e: (2 if e.get("isDefault") else 0) + (1 if e.get("isSelected") else 0))
        boot_id = str(best.get("id", "")) or None
    paths = [p.uki for p in uki_presets if p.uki is not None]
    return BootTarget("uki", paths, uki_presets, f"UKI ({len(paths)} image(s))", boot_id=boot_id)


def _discover_systemd_boot(presets: list[PresetEntry]) -> BootTarget | None:
    preset_by_img = {p.image: p for p in presets if p.image is not None}
    matched_confs: list[Path] = []
    matched_presets: list[PresetEntry] = []
    for root in _esp_roots():
        entries_dir = root / "loader" / "entries"
        if not entries_dir.is_dir():
            continue
        for conf in sorted(entries_dir.glob("*.conf")):
            try:
                text = conf.read_text(encoding="utf-8")
            except OSError:
                continue
            if not re.search(r"^[ \t]*linux[ \t]+\S+", text, re.MULTILINE):
                continue
            initrds = re.findall(r"^[ \t]*initrd[ \t]+(\S+)", text, re.MULTILINE)
            hits = [preset_by_img[r] for img in initrds if (r := _resolve_path(root / img.lstrip("/"))) in preset_by_img]
            if hits:
                matched_confs.append(conf)
                for h in hits:
                    if h not in matched_presets:
                        matched_presets.append(h)
    if not matched_confs:
        return None
    # Pick primary entry ID (default > selected > loader.conf default > first non-fallback).
    boot_id = None
    b_entries = [e for e in _bootctl_entries() if e.get("type") == "type1"]
    if b_entries:
        best = max(b_entries, key=lambda e: (2 if e.get("isDefault") else 0) + (1 if e.get("isSelected") else 0))
        if best.get("isDefault") or best.get("isSelected"):
            boot_id = str(best.get("id", "")) or None
    if boot_id is None:
        for root in _esp_roots():
            defaults = re.findall(r"^default[ \t]+(\S+)", _read(root / "loader" / "loader.conf"), re.MULTILINE)
            if defaults and not defaults[-1].startswith("@"):
                pat = defaults[-1] if defaults[-1].endswith(".conf") else defaults[-1] + ".conf"
                hits = [c for c in matched_confs if fnmatch.fnmatchcase(c.name, pat)]
                if hits:
                    boot_id = hits[0].name
                    break
    if boot_id is None:
        non_fb = [c for c in matched_confs if "fallback" not in c.stem]
        boot_id = (non_fb[0] if non_fb else matched_confs[0]).name
    return BootTarget("systemd-boot", matched_confs, matched_presets,
                      f"systemd-boot Type #1 ({len(matched_confs)} entry/entries)", boot_id=boot_id)


def _discover_grub(presets: list[PresetEntry]) -> BootTarget | None:
    if not GRUB_DEFAULT.is_file():
        return None
    grub_cfg = next(
        (p for p in (Path("/boot/grub/grub.cfg"), Path("/efi/grub/grub.cfg")) if p.is_file()),
        None,
    )
    if grub_cfg is None and shutil.which("grub-mkconfig") is None:
        return None
    img_presets = [p for p in presets if p.image is not None]
    return BootTarget("grub", [GRUB_DEFAULT], img_presets or presets,
                      f"GRUB ({grub_cfg or '/boot/grub/grub.cfg'})",
                      aux_path=grub_cfg or Path("/boot/grub/grub.cfg"))


def _discover_limine(presets: list[PresetEntry]) -> BootTarget | None:
    limine_conf = next(
        (p for p in (
            Path("/boot/limine.conf"), Path("/boot/limine/limine.conf"),
            Path("/efi/limine.conf"), Path("/efi/limine/limine.conf"),
            Path("/boot/EFI/limine/limine.conf"), Path("/efi/EFI/limine/limine.conf"),
        ) if p.is_file()),
        None,
    )
    img_presets = [p for p in presets if p.image is not None] or presets
    if LIMINE_DEFAULT.is_file() and shutil.which("limine-update"):
        return BootTarget("limine", [LIMINE_DEFAULT], img_presets,
                          f"Limine (limine-update / {LIMINE_DEFAULT.name})", aux_path=limine_conf)
    if limine_conf is not None:
        return BootTarget("limine", [limine_conf], img_presets,
                          f"Limine ({limine_conf})", aux_path=limine_conf)
    return None


def detect_bootloader(requested: str, presets: list[PresetEntry],
                      *, state_backend: str | None = None, allow_none: bool = False) -> BootTarget | None:
    discoverers = {
        "uki": _discover_uki,
        "systemd-boot": _discover_systemd_boot,
        "grub": _discover_grub,
        "limine": _discover_limine,
    }
    if requested != "auto":
        target = discoverers[requested](presets)
        if target is None and not allow_none:
            bail(f"Requested bootloader '{requested}' was not found or has no matching mkinitcpio presets.")
        return target

    avail = {name: fn(presets) for name, fn in discoverers.items()}
    found = {k: v for k, v in avail.items() if v is not None}
    if not found:
        if allow_none:
            return None
        bail("No supported bootloader found (UKI, systemd-boot, GRUB, or Limine).")
    if len(found) == 1:
        return next(iter(found.values()))

    hint = _efi_loader_hint()
    if hint == "systemd-boot":
        b_entries = _bootctl_entries()
        if b_entries:
            best = max(b_entries, key=lambda e: (2 if e.get("isDefault") else 0) + (1 if e.get("isSelected") else 0))
            if best.get("type") == "type2" and "uki" in found:
                return found["uki"]
            if best.get("type") == "type1" and "systemd-boot" in found:
                return found["systemd-boot"]
        if "uki" in found and "systemd-boot" not in found:
            return found["uki"]
        if "systemd-boot" in found:
            return found["systemd-boot"]
    elif hint in found:
        return found[hint]

    if state_backend in found:
        return found[state_backend]

    # When systemd-boot has both UKI and Type #1 presets without EFI hint, check bootctl default.
    if set(found) == {"uki", "systemd-boot"}:
        b_entries = _bootctl_entries()
        if b_entries:
            best = max(b_entries, key=lambda e: (2 if e.get("isDefault") else 0) + (1 if e.get("isSelected") else 0))
            if best.get("type") == "type2":
                return found["uki"]
            if best.get("type") == "type1":
                return found["systemd-boot"]

    if allow_none:
        return next(iter(found.values()))
    bail(f"Multiple bootloaders detected ({', '.join(sorted(found))}) without EFI disambiguation. "
         "Pass --bootloader <name> explicitly.")


def _bash_read_vars(path: Path, vars_expr: list[str]) -> list[str]:
    script = f'set -e\nsource {shlex.quote(str(path))}\nprintf "%s\\0" ' + " ".join(vars_expr) + "\n"
    proc = run(["bash", "--noprofile", "--norc", "-c", script])
    if proc.returncode:
        bail(f"Cannot evaluate {path}: {proc.stderr.strip()}")
    return proc.stdout.split("\0")[:-1]


def _bash_double_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'


def _read_type1_options(conf: Path) -> str:
    return " ".join(re.findall(r"^[ \t]*options[ \t]+(.*)$", conf.read_text(encoding="utf-8"), re.MULTILINE))


def _limine_blocks(text: str) -> list[list[str]]:
    """Split limine.conf into preamble + entry blocks (any '/', '//', '///' header)."""
    blocks: list[list[str]] = [[]]
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("/"):
            blocks.append([line])
        else:
            blocks[-1].append(line)
    return blocks


def _limine_linux_cmdlines(conf: Path) -> list[str]:
    cmdlines: list[str] = []
    for block in _limine_blocks(conf.read_text(encoding="utf-8"))[1:]:
        if not any(re.match(r"^[ \t]*protocol[ \t]*:[ \t]*linux\b", l, re.IGNORECASE) for l in block):
            continue
        for line in block:
            if m := re.match(r"^[ \t]*(?:kernel_)?cmdline[ \t]*:[ \t]*(.*)$", line, re.IGNORECASE):
                cmdlines.append(m.group(1).strip())
                break
    return cmdlines


def _read_limine_default(path: Path) -> str:
    """Parse KERNEL_CMDLINE[default] (= and +=) matching limine-entry-tool semantics."""
    parts: list[str] = []
    pat = re.compile(r"^[ \t]*KERNEL_CMDLINE\[default\][ \t]*(\+?=)[ \t]*(.*)$")
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        m = pat.match(raw_line)
        if not m:
            continue
        op, rhs = m.group(1), m.group(2).strip()
        try:
            val = " ".join(shlex.split(rhs, comments=True))
        except ValueError:
            val = rhs.strip().strip('"').strip("'")
        if op == "=":
            parts = [val] if val else []
        elif val:
            parts.append(val)
    return " ".join(parts)


def read_target_options(target: BootTarget) -> str:
    match target.backend:
        case "uki":
            parts: list[str] = []
            for p in (KERNEL_CMDLINE, VENDOR_CMDLINE):
                if p.is_file():
                    parts.append(p.read_text(encoding="utf-8"))
                    break
            parts.extend(p.read_text(encoding="utf-8") for p in sorted_dropins(CMDLINE_D))
            if parts:
                return "\n".join(parts)
            for e in _bootctl_entries():
                if e.get("type") == "type2" and (target.boot_id is None or e.get("id") == target.boot_id):
                    if opts := _entry_options_str(e):
                        return opts
            return _read(Path("/proc/cmdline"))
        case "systemd-boot":
            primary = next((p for p in target.paths if p.name == target.boot_id), target.paths[0])
            return _read_type1_options(primary)
        case "grub":
            vals = _bash_read_vars(GRUB_DEFAULT, ['"${GRUB_CMDLINE_LINUX_DEFAULT:-}"'])
            return vals[0] if vals else ""
        case "limine":
            if target.paths[0] == LIMINE_DEFAULT:
                return _read_limine_default(LIMINE_DEFAULT)
            cmdlines = _limine_linux_cmdlines(target.paths[0])
            return cmdlines[0] if cmdlines else ""
    return ""


def _patch_type1_file(conf: Path, desired: dict[str, str]) -> None:
    content = conf.read_text(encoding="utf-8")
    merged = merge_cmdline(_read_type1_options(conf), desired)
    new_lines: list[str] = []
    replaced = False
    for line in content.splitlines(keepends=True):
        if re.prefixmatch(r"[ \t]*options[ \t]+", line):
            if not replaced:
                if merged:
                    new_lines.append(f"options {merged}\n")
                replaced = True
        else:
            new_lines.append(line)
    new = "".join(new_lines)
    if not replaced and merged:
        new = new.rstrip("\n") + f"\noptions {merged}\n"
    if atomic_write(conf, new):
        console.print(f"[green]  ~[/green] {conf.name}: options {merged or '(removed)'}")
    else:
        console.print(f"[bold green]  ok[/bold green] {conf.name} already convergent.")


def _patch_shell_assignment(path: Path, var_pattern: str, assignment: str) -> None:
    """Replace all top-level '=' and '+=' lines for var_pattern with one canonical assignment."""
    pat = re.compile(rf"^[ \t]*{var_pattern}[ \t]*\+?=")
    new_lines: list[str] = []
    replaced = False
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        if pat.match(line):
            if not replaced:
                new_lines.append(f"{assignment}\n")
                replaced = True
        else:
            new_lines.append(line)
    new = "".join(new_lines)
    if not replaced:
        new = new.rstrip("\n") + f"\n{assignment}\n"
    if atomic_write(path, new):
        console.print(f"[green]  ~[/green] {path}: {assignment}")
    else:
        console.print(f"[bold green]  ok[/bold green] {path} already convergent.")


def _patch_limine_conf(conf: Path, desired: dict[str, str]) -> None:
    blocks = _limine_blocks(conf.read_text(encoding="utf-8"))
    patched_any = False
    for i in range(1, len(blocks)):
        block = blocks[i]
        if not any(re.match(r"^[ \t]*protocol[ \t]*:[ \t]*linux\b", l, re.IGNORECASE) for l in block):
            continue
        patched_any = True
        cmd_idx = next(
            (j for j, l in enumerate(block) if re.match(r"^[ \t]*(?:kernel_)?cmdline[ \t]*:", l, re.IGNORECASE)),
            None,
        )
        if cmd_idx is not None:
            m = re.match(r"^([ \t]*(?:kernel_)?cmdline[ \t]*:)[ \t]*(.*)$", block[cmd_idx], re.IGNORECASE)
            assert m is not None
            merged = merge_cmdline(m.group(2).strip(), desired)
            block[cmd_idx] = f"{m.group(1)} {merged}\n" if merged else ""
        elif desired:
            merged = merge_cmdline("", desired)
            indent = re.match(r"^([ \t]*)", block[1]).group(1) if len(block) > 1 else "    "
            block.append(f"{indent}cmdline: {merged}\n")
    if not patched_any:
        bail(f"No 'protocol: linux' entry found in {conf}.")
    new = "".join("".join(b) for b in blocks)
    if atomic_write(conf, new):
        console.print(f"[green]  ~[/green] {conf}")
    else:
        console.print(f"[bold green]  ok[/bold green] {conf} already convergent.")


def patch_bootloader(target: BootTarget, desired: dict[str, str], *, enable: bool) -> None:
    match target.backend:
        case "uki":
            foreign = [p for p in sorted_dropins(CMDLINE_D) if p != CMDLINE_D_DROPIN]
            for frag in foreign:
                if fkeys := parse_managed_keys(frag.read_text(encoding="utf-8")):
                    console.print(f"[yellow]  ! {frag} also sets {', '.join(sorted(fkeys))}; "
                                  "verify fragment ordering if values conflict.[/yellow]")
            if foreign and not KERNEL_CMDLINE.exists() and not VENDOR_CMDLINE.exists():
                if enable or not desired:
                    if remove_file(CMDLINE_D_DROPIN):
                        console.print(f"[green]  ~[/green] removed {CMDLINE_D_DROPIN}")
                else:
                    payload = " ".join(f"{k}={v}" for k, v in desired.items()) + "\n"
                    if atomic_write(CMDLINE_D_DROPIN, payload):
                        console.print(f"[green]  ~[/green] {CMDLINE_D_DROPIN}: {payload.strip()}")
                return
            seed_file = next((p for p in (KERNEL_CMDLINE, VENDOR_CMDLINE) if p.is_file()), None)
            if seed_file is not None:
                merged = merge_cmdline(seed_file.read_text(encoding="utf-8"), desired)
            else:
                merged = merge_cmdline(read_target_options(target), desired, running_seed=True)
            if atomic_write(KERNEL_CMDLINE, merged + "\n"):
                console.print(f"[green]  ~[/green] {KERNEL_CMDLINE}: {merged}")
            if remove_file(CMDLINE_D_DROPIN):
                console.print(f"[green]  ~[/green] removed stale {CMDLINE_D_DROPIN}")

        case "systemd-boot":
            for conf in target.paths:
                _patch_type1_file(conf, desired)

        case "grub":
            default_val, extra_val = _bash_read_vars(
                GRUB_DEFAULT, ['"${GRUB_CMDLINE_LINUX_DEFAULT:-}"', '"${GRUB_CMDLINE_LINUX:-}"']
            )
            if extra_keys := parse_managed_keys(extra_val):
                console.print(
                    f"[yellow]  ! GRUB_CMDLINE_LINUX in {GRUB_DEFAULT} also defines "
                    f"{', '.join(sorted(extra_keys))}.[/yellow]"
                )
            merged = merge_cmdline(default_val, desired)
            _patch_shell_assignment(
                GRUB_DEFAULT,
                r"GRUB_CMDLINE_LINUX_DEFAULT",
                f"GRUB_CMDLINE_LINUX_DEFAULT={_bash_double_quote(merged)}",
            )

        case "limine":
            if target.paths[0] == LIMINE_DEFAULT:
                cur = _read_limine_default(LIMINE_DEFAULT)
                merged = merge_cmdline(cur, desired)
                _patch_shell_assignment(
                    LIMINE_DEFAULT,
                    r"KERNEL_CMDLINE\[default\]",
                    f"KERNEL_CMDLINE[default]={_bash_double_quote(merged)}",
                )
            else:
                _patch_limine_conf(target.paths[0], desired)

    if enable and target.backend != "uki" and remove_file(CMDLINE_D_DROPIN):
        console.print(f"[green]  ~[/green] removed stale {CMDLINE_D_DROPIN}")


def rebuild_boot_artifacts(target: BootTarget, *, no_rebuild: bool) -> None:
    if no_rebuild or DRY_RUN:
        console.print("[yellow]Images/bootloader config were not rebuilt; rebuild before rebooting.[/yellow]")
        return
    console.print("\n[bold blue]==>[/bold blue] Rebuilding initramfs / UKI: mkinitcpio -P")
    proc = subprocess.run(["mkinitcpio", "-P"], check=False, stdin=subprocess.DEVNULL)
    if proc.returncode:
        bail(f"mkinitcpio failed (rc={proc.returncode}). Recovery state retained; fix before rebooting.")
    console.print("[bold green]  ok[/bold green] Initramfs / UKI regenerated.")

    if target.backend == "grub" and target.aux_path is not None:
        console.print(f"[bold blue]==>[/bold blue] Regenerating GRUB config: grub-mkconfig -o {target.aux_path}")
        gproc = subprocess.run(["grub-mkconfig", "-o", str(target.aux_path)],
                               check=False, stdin=subprocess.DEVNULL)
        if gproc.returncode:
            bail(f"grub-mkconfig failed (rc={gproc.returncode}). Recovery state retained.")
        console.print("[bold green]  ok[/bold green] GRUB configuration regenerated.")
    elif target.backend == "limine" and target.paths[0] == LIMINE_DEFAULT:
        console.print("[bold blue]==>[/bold blue] Updating Limine entries: limine-update")
        lproc = subprocess.run(["limine-update"], check=False, stdin=subprocess.DEVNULL)
        if lproc.returncode:
            bail(f"limine-update failed (rc={lproc.returncode}). Recovery state retained.")
        console.print("[bold green]  ok[/bold green] Limine configuration updated.")


def verify_staged_bootloader(target: BootTarget, expected: dict[str, str]) -> None:
    actual_opts = ""
    check_expected = dict(expected)
    match target.backend:
        case "uki":
            for e in _bootctl_entries():
                if e.get("type") == "type2" and (target.boot_id is None or e.get("id") == target.boot_id):
                    actual_opts = _entry_options_str(e)
                    break
            if not actual_opts:
                actual_opts = read_target_options(target)
        case "systemd-boot":
            for conf in target.paths:
                actual = parse_managed_keys(_read_type1_options(conf))
                if actual != expected:
                    bail(f"Staged options in {conf} mismatch.\nExpected: {expected}\nActual: {actual}")
            console.print(f"[bold green]  ok[/bold green] Verified {len(target.paths)} systemd-boot entry/entries.")
            return
        case "grub":
            if target.aux_path and target.aux_path.is_file():
                m = re.search(r"^[ \t]*linux[ \t]+\S+[ \t]+(.*)$",
                              target.aux_path.read_text(encoding="utf-8"), re.MULTILINE)
                if m:
                    actual_opts = m.group(1)
                    extra_val = _bash_read_vars(GRUB_DEFAULT, ['"${GRUB_CMDLINE_LINUX:-}"'])[0]
                    combined = " ".join([extra_val, *(f"{k}={v}" for k, v in expected.items())])
                    check_expected = parse_managed_keys(combined)
                else:
                    actual_opts = read_target_options(target)
            else:
                actual_opts = read_target_options(target)
        case "limine":
            if target.aux_path and target.aux_path.is_file():
                cmdlines = _limine_linux_cmdlines(target.aux_path)
                actual_opts = cmdlines[0] if cmdlines else read_target_options(target)
            else:
                actual_opts = read_target_options(target)

    actual = parse_managed_keys(actual_opts)
    mismatches = [
        f"{k}: expected '{check_expected.get(k) or '(absent)'}', got '{actual.get(k) or '(absent)'}'"
        for k in sorted(set(check_expected) | set(actual))
        if check_expected.get(k) != actual.get(k)
    ]
    if mismatches:
        bail("Staged boot options failed verification:\n" + "\n".join(mismatches)
             + "\nRecovery state retained. Fix before rebooting.")
    console.print(f"[bold green]  ok[/bold green] Staged {target.backend} boot options verified.")


# --------------------------------------------------------------------------
# modprobe, udev & ASUS WMI firmware gate
# --------------------------------------------------------------------------

def write_modprobe(claim: Claim, softdeps: set[str], blacklist: set[str], ids: list[str]) -> None:
    lines = [
        "# Managed by gpu-disable-toggle. Do not hand-edit — re-run the script.",
        "#",
        "# Disabled slot functions:",
        *[f"#   {d.addr}  {d.ids}  {d.klass4}  {d.label}" for d in claim.functions],
        "",
        f"options vfio-pci ids={','.join(ids)}",
        "",
        *[f"softdep {mod} pre: vfio-pci" for mod in sorted(softdeps)],
    ]
    if blacklist:
        lines += ["", *[f"blacklist {mod}" for mod in sorted(blacklist)]]
    if atomic_write(MODPROBE_FILE, "\n".join(lines) + "\n"):
        console.print(f"[green]  ~[/green] {MODPROBE_FILE}")
    else:
        console.print(f"[bold green]  ok[/bold green] {MODPROBE_FILE} already convergent.")
    console.print(f"[dim]    ids={','.join(ids)}  blacklist={','.join(sorted(blacklist)) or 'none'}[/dim]")


def reload_udev() -> None:
    res = run(["udevadm", "control", "--reload"])
    if res.returncode != 0:
        console.print("[yellow]  ! udevadm reload failed; rules apply after reboot.[/yellow]")
    else:
        console.print("[dim]    udev rules reloaded.[/dim]")


def write_udev_hide(claim: Claim, bridges: list[Path]) -> None:
    """Install 60-gpu-hide.rules (before 80-drivers.rules) and sweep legacy 99-gpu-hide.rules."""
    lines = [
        "# Managed by gpu-disable-toggle. Logically removes the disabled GPU",
        "# synchronously before 80-drivers.rules runs (boot coldplug + rescans).",
    ]
    for dev in sorted(claim.functions, key=lambda d: d.addr):
        lines.append(
            f'ACTION=="add", SUBSYSTEM=="pci", KERNEL=="{dev.addr}", '
            f'ATTR{{vendor}}=="0x{dev.vendor}", ATTR{{device}}=="0x{dev.device}", '
            'ATTR{remove}="1"'
        )
    if bridges:
        lines.append("# Allow exclusive upstream PCIe Root Port(s) to enter D3cold.")
        for br in sorted(bridges, key=lambda p: p.name):
            lines.append(
                f'ACTION=="add", SUBSYSTEM=="pci", KERNEL=="{br.name}", '
                'ATTR{power/control}="auto"'
            )
    changed = atomic_write(UDEV_RULE, "\n".join(lines) + "\n")
    if remove_file(LEGACY_UDEV_RULE):
        console.print(f"[green]  ~[/green] removed legacy {LEGACY_UDEV_RULE.name}")
    if DRY_RUN:
        return
    verified = run(["udevadm", "verify", str(UDEV_RULE)])
    if verified.returncode:
        bail(f"udev hide rule failed validation: {verified.stderr.strip()}")
    if changed:
        console.print(f"[green]  ~[/green] {UDEV_RULE}")
    else:
        console.print(f"[bold green]  ok[/bold green] {UDEV_RULE.name} already convergent.")
    reload_udev()


def remove_udev_hide() -> None:
    removed = False
    for rule in (UDEV_RULE, LEGACY_UDEV_RULE):
        if remove_file(rule):
            console.print(f"[green]  ~[/green] removed {rule}")
            removed = True
    if not removed:
        console.print(f"[dim]No {UDEV_RULE.name} present.[/dim]")
    if not DRY_RUN:
        reload_udev()


def asus_wmi_path() -> Path | None:
    return next((p for p in (ASUS_ARMOURY_DGPU_DISABLE, ASUS_DGPU_DISABLE) if p.exists()), None)


def set_asus_dgpu_disable(disabled: bool) -> None:
    if disabled:
        path = asus_wmi_path()
        if path is None:
            bail("--asus-power-gate requested, but no supported ASUS firmware attribute exists.")
        payload = (
            "# Managed by gpu-disable-toggle. Apply firmware dGPU disable at boot.\n"
            f"w- {path} - - - - 1\n"
        )
        atomic_write(ASUS_TMPFILES, payload)
        return
    if remove_file(ASUS_TMPFILES):
        console.print(f"[green]  ~[/green] removed {ASUS_TMPFILES}")
    path = asus_wmi_path()
    if path is None:
        console.print("[yellow]  ! ASUS firmware gate sysfs attribute absent; skipping direct reset.[/yellow]")
        return
    if DRY_RUN:
        console.print(f"[magenta]  (dry-run) would write 0 to {path}[/magenta]")
        return
    try:
        path.write_text("0", encoding="utf-8")
        console.print(f"[green]  ~[/green] cleared {path} -> 0")
    except OSError as exc:
        console.print(f"[yellow]  ! Could not clear {path}: {exc}. Reset in BIOS/Armoury if needed.[/yellow]")


# --------------------------------------------------------------------------
# actions: --status, --disable, --enable
# --------------------------------------------------------------------------

def do_status(args: argparse.Namespace) -> None:
    devices = enumerate_pci()
    slots = gpu_slots(devices)
    cpu_vnd = cpu_vendor()
    edp = connected_edp_slots()
    roles = classify_gpu_slots(devices, slots, cpu_vnd)
    render_gpus(devices, slots, roles, edp)

    state = state_load(allow_unreadable=True)
    presets = load_mkinitcpio_presets()
    target = detect_bootloader(args.bootloader, presets,
                               state_backend=state.get("bootloader"), allow_none=True)
    running_cmdline = _read(Path("/proc/cmdline"))
    running_ids = re.search(r"vfio[-_]pci\.ids=([0-9a-fA-F:,]+)", running_cmdline)

    staged_val = "[dim]absent[/dim]"
    if target is not None:
        try:
            opts = read_target_options(target)
            keys = parse_managed_keys(opts)
            if "vfio-pci.ids" in keys:
                staged_val = f"[green]{keys['vfio-pci.ids']}[/green]"
        except (PermissionError, OSError, SystemExit):
            staged_val = "[dim](run with sudo to inspect)[/dim]"
    elif os.geteuid() != 0:
        staged_val = "[dim](run with sudo to inspect)[/dim]"

    iommu_st, iommu_detail = iommu_status(cpu_vnd)
    iommu_style = {"active": "green", "firmware-ready": "cyan", "disabled": "red"}.get(iommu_st, "yellow")
    action = "(unreadable)" if state.get("_unreadable") else state.get("action", "unknown" if state else "none")
    pending = state.get("pending_action")
    staged_ids = state.get("ids", [])

    table = Table(title="Disable state", header_style="bold magenta")
    table.add_column("Component")
    table.add_column("State")
    bl_val = (
        f"[green]{target.label}[/green]" if target
        else ("[dim](run with sudo to inspect)[/dim]" if os.geteuid() != 0 else "[dim]none detected[/dim]")
    )
    table.add_row("Bootloader", bl_val)
    table.add_row("IOMMU", f"[{iommu_style}]{iommu_detail}[/{iommu_style}]")
    table.add_row(str(MODPROBE_FILE), "[green]present[/green]" if MODPROBE_FILE.exists() else "[dim]absent[/dim]")
    udev_present = UDEV_RULE.exists() or LEGACY_UDEV_RULE.exists()
    udev_label = str(UDEV_RULE if UDEV_RULE.exists() or not LEGACY_UDEV_RULE.exists() else LEGACY_UDEV_RULE)
    table.add_row(udev_label, "[green]present (bus-hide)[/green]" if udev_present else "[dim]absent[/dim]")
    has_bridge = MKINITCPIO_BRIDGE_BEGIN in _read(MKINITCPIO_CONF)
    dropin_state = (
        "[green]present (bridged in mkinitcpio.conf)[/green]" if (MKINITCPIO_DROPIN.exists() and has_bridge)
        else ("[green]present[/green]" if MKINITCPIO_DROPIN.exists()
              else ("[yellow]absent (stale bridge in mkinitcpio.conf)[/yellow]" if has_bridge else "[dim]absent[/dim]"))
    )
    table.add_row(str(MKINITCPIO_DROPIN), dropin_state)
    table.add_row("running cmdline vfio-pci.ids",
                  f"[green]{running_ids.group(1)}[/green]" if running_ids else "[dim]absent[/dim]")
    table.add_row("staged cmdline vfio-pci.ids", staged_val)
    table.add_row("state.json action", f"[cyan]{action}[/cyan]" if state else "[dim]none[/dim]")
    table.add_row("pending operation", str(pending or "none"))
    table.add_row("images rebuilt", str(state.get("rebuilt", "unknown")))
    table.add_row("state.json claimed IDs",
                  f"[green]{', '.join(staged_ids)}[/green]" if staged_ids else "[dim]none[/dim]")

    for s in state.get("slots", []):
        bridge = find_upstream_bridge(s)
        if bridge is None and isinstance(baddr := state.get("bridges", {}).get(s), str):
            bridge = SYS_PCI / baddr
        if bridge and bridge.exists():
            pst, rst, ctrl = pci_bridge_power_state(bridge)
            style = "green" if pst == "D3cold" else "yellow"
            table.add_row(f"PCIe Root Port ({bridge.name})", f"[{style}]{pst} ({rst}, control={ctrl})[/{style}]")

    if apath := asus_wmi_path():
        val = _read(apath)
        s_str = {"1": "[green]firmware disable requested[/green]",
                 "0": "[yellow]firmware disable cleared[/yellow]"}.get(val, f"unknown ({val})")
        table.add_row("ASUS WMI dgpu_disable", s_str)

    console.print(table)
    if MODPROBE_FILE.exists():
        if content := _read(MODPROBE_FILE):
            console.print(Panel(content, title=str(MODPROBE_FILE), border_style="dim"))
    if pending:
        console.print(f"[yellow]Operation '{pending}' is incomplete; rerun it before rebooting.[/yellow]")
    elif action == "disabled":
        visible = set(state.get("addrs", [])) & {d.addr for d in devices}
        if visible:
            console.print("[yellow]Claimed PCI functions remain visible. Reboot to apply staged removal.[/yellow]")
        else:
            console.print("[green]Claimed PCI functions are absent from the current PCI bus.[/green]")
    elif action == "enabled" and running_ids:
        console.print("[yellow]Running kernel still has VFIO IDs. Reboot to finish re-enabling.[/yellow]")


def _primary_images(target: BootTarget) -> list[Path]:
    """Select primary (non-fallback) generated images for fast lsinitcpio verification."""
    primary_presets = [p for p in target.presets if not p.is_fallback] or target.presets
    imgs: list[Path] = []
    for p in primary_presets:
        cand = p.uki if target.backend == "uki" else (p.image or p.uki)
        if cand is not None and cand not in imgs:
            imgs.append(cand)
    return imgs


def do_disable(args: argparse.Namespace) -> None:
    for cmd in ("mkinitcpio", "bash", "udevadm", "sort", "lsinitcpio"):
        if shutil.which(cmd) is None:
            bail(f"Required command missing: {cmd}.")

    devices = enumerate_pci()
    slots = gpu_slots(devices)
    cpu_vnd = cpu_vendor()
    edp = connected_edp_slots()
    roles = classify_gpu_slots(devices, slots, cpu_vnd)

    prior = state_load()
    from_state = False
    saved = claim_from_state(prior) if prior.get("action") == "disabled" else None
    if saved is not None:
        console.print(f"[dim]Reusing disabled claim: {', '.join(saved.slots)}[/dim]")
        if args.slot is not None and normalize_slot(args.slot, saved.slots) is None:
            bail("A different GPU claim is already staged. Run --enable before changing targets.")
        if "preserved_cmdline" not in prior:
            bail("Disabled recovery state lacks original cmdline snapshot. Run --enable first.")
        if any(d.slot in saved.slots and d.addr not in saved.addrs for d in devices):
            bail("PCI functions changed in the disabled slot. Run --enable first.")
        live = {d.addr: d for d in devices}
        functions: list[PciDevice] = []
        for dev in saved.functions:
            cur = live.get(dev.addr)
            if cur and cur.ids != dev.ids:
                bail(f"Hardware changed at {dev.addr}. Run --enable before selecting a new GPU.")
            if cur and cur.driver == "vfio-pci":
                cur = PciDevice(cur.addr, cur.vendor, cur.device, cur.klass,
                                dev.driver, dev.module, cur.boot_vga, cur.label)
            functions.append(cur or dev)
        claim = Claim(functions)
        from_state = not any(d.addr in live for d in saved.functions)
    else:
        if any(p.exists() for p in (MODPROBE_FILE, UDEV_RULE, LEGACY_UDEV_RULE, MKINITCPIO_DROPIN)):
            bail("Disable config exists without valid recovery state. Run --enable first.")
        claim = select_claim(devices, slots, roles, edp, args) if slots else Claim()

    if not claim.functions:
        bail(f"--slot {args.slot or '(auto)'} matches no visible GPU slot and no disabled state.\n"
             f"Visible GPU slots: {', '.join(slots) or 'none'}")

    guard_claim(claim, devices, edp, args.allow_boot_vga, from_state=from_state)
    check_id_collisions(devices, claim)

    softdeps, blacklist = drm_blacklist_for(devices, claim)
    check_conflicts(blacklist)

    presets = load_mkinitcpio_presets()
    if not presets:
        bail("No active mkinitcpio presets found in /etc/mkinitcpio.d.")
    target = detect_bootloader(args.bootloader, presets,
                               state_backend=prior.get("bootloader") if saved else None)
    assert target is not None
    bridge_main_conf = validate_presets(target.presets, target.backend)
    if bridge_main_conf:
        console.print(
            f"[dim]Preset pins {MKINITCPIO_CONF}; will bridge {MKINITCPIO_DROPIN.name} from {MKINITCPIO_CONF}.[/dim]"
        )
    check_vfio_available(resolve_kernel_versions(target.presets))
    initramfs_payload(bridge_main_conf=bridge_main_conf)

    # IOMMU readiness check: strict on same-vendor hybrids, warning on cross-vendor.
    iommu_st, iommu_detail = iommu_status(cpu_vnd)
    if iommu_st == "disabled":
        claimed_gpu_vendors = {d.vendor for d in claim.functions if d.klass4 in GPU_CLASSES}
        surviving_gpu_vendors = {d.vendor for d in devices if d.klass4 in GPU_CLASSES and d.addr not in claim.addrs}
        if claimed_gpu_vendors & surviving_gpu_vendors:
            bail(f"Same-vendor hybrid GPU requires IOMMU, but {iommu_detail}.\n"
                 "Enable VT-d / AMD-Vi in UEFI/BIOS first.")
        console.print(f"[bold yellow]  ! {iommu_detail}. Staging iommu=pt anyway; "
                      "DRM blacklist + udev bus removal will still hide the GPU.[/bold yellow]")

    if prior.get("action") == "disabled" and isinstance(prior.get("preserved_cmdline"), dict):
        preserved = {k: v for k, v in prior["preserved_cmdline"].items()
                     if isinstance(k, str) and isinstance(v, str) and k in MANAGED_KEYS}
        console.print("[dim]Reusing original cmdline snapshot taken before first disable.[/dim]")
    else:
        preserved = parse_managed_keys(read_target_options(target))

    # Resolve exclusive upstream PCIe Root Ports for D3cold power management.
    bridges_map = dict(prior.get("bridges", {})) if saved else {}
    exclusive_bridges: list[Path] = []
    claimed_addr_set = set(claim.addrs)
    for slot in claim.slots:
        br = find_upstream_bridge(slot)
        if br is None and isinstance(baddr := bridges_map.get(slot), str):
            cand = SYS_PCI / baddr
            br = cand if cand.exists() else None
        if br is not None:
            bridges_map[slot] = br.name
            if bridge_is_exclusive(br, claimed_addr_set, devices):
                exclusive_bridges.append(br)

    asus_gate = bool(prior.get("asus_power_gate")) or args.asus_power_gate
    if asus_gate and asus_wmi_path() is None:
        bail("--asus-power-gate requested, but no supported ASUS firmware attribute exists.")

    console.print(Panel(
        f"[bold red]Disabling {len(claim.functions)} function(s)[/bold red]\n"
        f"Slots: {', '.join(claim.slots)}\nAddrs: {', '.join(claim.addrs)}\n"
        f"IDs: {', '.join(claim.ids)}\n"
        f"Blacklist: {', '.join(sorted(blacklist)) or 'none'}\n"
        f"Bootloader: {target.label}",
        expand=False, border_style="red",
    ))
    if not args.yes and sys.stdin.isatty() and not DRY_RUN:
        if not Confirm.ask("Apply?", default=False):
            raise SystemExit(0)

    desired = desired_params(blacklist, claim.ids, cpu_vnd, args.amd_force_enable, preserved)
    state_save(
        ids=claim.ids, addrs=claim.addrs, slots=claim.slots,
        functions=[{"addr": d.addr, "ids": d.ids, "klass4": d.klass4, "driver": d.driver, "module": d.module}
                   for d in claim.functions],
        blacklist=sorted(blacklist), cpu_vendor=cpu_vnd, bridges=bridges_map,
        preserved_cmdline=preserved, bootloader=target.backend, boot_id=target.boot_id,
        asus_power_gate=asus_gate, action="disabled", pending_action="disable", rebuilt=False,
    )
    write_modprobe(claim, softdeps, blacklist, desired["vfio-pci.ids"].split(","))
    patch_bootloader(target, desired, enable=False)
    configure_initramfs(enable=False, bridge_main_conf=bridge_main_conf)
    write_udev_hide(claim, exclusive_bridges)
    if asus_gate:
        set_asus_dgpu_disable(True)
    rebuild_boot_artifacts(target, no_rebuild=args.no_rebuild)
    if not args.no_rebuild and not DRY_RUN:
        verify_images(_primary_images(target), enable=False)
        verify_staged_bootloader(target, desired)
        state_save(pending_action=None, rebuilt=True)

    if DRY_RUN:
        console.print("\n[magenta]Disable preview complete; nothing changed.[/magenta]")
    elif args.no_rebuild:
        console.print("\n[yellow]Disable config staged; rebuild images before rebooting.[/yellow]")
    else:
        console.print("\n[bold green]=== DISABLE STAGED — REBOOT TO APPLY ===[/bold green]")
    if os.environ.get("AQ_DRM_DEVICES"):
        console.print("[yellow]Note: AQ_DRM_DEVICES is set; verify /dev/dri/cardN paths in Hyprland after reboot.[/yellow]")
    console.print(f"[dim]Verify after reboot (must print nothing): lspci -Dnn | grep -E '{'|'.join(claim.ids)}'[/dim]")


def do_enable(args: argparse.Namespace) -> None:
    state = state_load()
    ids = state.get("ids", [])
    restore = {k: v for k, v in state.get("preserved_cmdline", {}).items()
               if isinstance(k, str) and isinstance(v, str) and k in MANAGED_KEYS}
    managed_files = (MODPROBE_FILE, UDEV_RULE, LEGACY_UDEV_RULE, MKINITCPIO_DROPIN, ASUS_TMPFILES, CMDLINE_D_DROPIN)
    console.print(Panel(
        "[bold yellow]Re-enabling dedicated GPU(s)[/bold yellow]\n"
        f"Releasing IDs: {', '.join(ids) or 'unknown (sweeping managed keys)'}\n"
        f"Restoring cmdline: {restore or 'none (clean sweep)'}",
        expand=False,
    ))
    has_managed = any(p.exists() for p in managed_files) or MKINITCPIO_BRIDGE_BEGIN in _read(MKINITCPIO_CONF)
    if state.get("action") == "enabled" and not state.get("pending_action") and not has_managed:
        console.print("[green]GPU disable configuration is already removed.[/green]")
        return
    if not state and not has_managed:
        console.print("[green]No GPU disable configuration to remove.[/green]")
        return

    presets = load_mkinitcpio_presets()
    target = detect_bootloader(args.bootloader, presets,
                               state_backend=state.get("bootloader"), allow_none=True)
    if target is None:
        console.print("[yellow]  ! No bootloader detected; removing modprobe/udev/mkinitcpio files only.[/yellow]")

    state_save(pending_action="enable", rebuilt=False,
               asus_power_gate=bool(state.get("asus_power_gate")) or ASUS_TMPFILES.exists())

    if remove_file(MODPROBE_FILE):
        console.print(f"[green]  ~[/green] removed {MODPROBE_FILE}")
    else:
        console.print(f"[dim]No {MODPROBE_FILE.name} present.[/dim]")
    remove_udev_hide()
    if state.get("asus_power_gate") or ASUS_TMPFILES.exists():
        set_asus_dgpu_disable(False)
    configure_initramfs(enable=True)
    if target is not None:
        patch_bootloader(target, restore, enable=True)
        rebuild_boot_artifacts(target, no_rebuild=args.no_rebuild)
        if not args.no_rebuild and not DRY_RUN:
            verify_images(_primary_images(target), enable=True)
            verify_staged_bootloader(target, restore)
    elif not args.no_rebuild and not DRY_RUN and shutil.which("mkinitcpio"):
        subprocess.run(["mkinitcpio", "-P"], check=False, stdin=subprocess.DEVNULL)

    if not args.no_rebuild and not DRY_RUN:
        state_save(action="enabled", pending_action=None, rebuilt=True,
                   ids=[], addrs=[], slots=[], functions=[], bridges={}, blacklist=[],
                   preserved_cmdline={}, asus_power_gate=False)

    if DRY_RUN:
        console.print("\n[magenta]Enable preview complete; nothing changed.[/magenta]")
    elif args.no_rebuild:
        console.print("\n[yellow]Enable config staged; rebuild images before rebooting.[/yellow]")
    else:
        console.print("\n[bold green]=== RE-ENABLE STAGED — REBOOT TO APPLY ===[/bold green]")
    console.print("[dim]The GPU re-enumerates on the PCI bus after reboot and loads its native driver.[/dim]")


def main() -> None:
    global DRY_RUN
    ap = argparse.ArgumentParser(description="Stage PCI removal / re-enable dedicated GPU(s) for the next boot.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--disable", action="store_true", help="Disable dedicated GPU slot(s).")
    g.add_argument("--enable", action="store_true", help="Remove disable configuration (re-enable).")
    g.add_argument("--status", action="store_true", help="Show GPUs and disable state.")

    sel = ap.add_mutually_exclusive_group()
    sel.add_argument("--slot", help="PCI slot, e.g. 0000:01:00 (bare 01:00 also works).")
    sel.add_argument("--all", action="store_true", help="With --disable: all safe discrete GPU slots.")

    ap.add_argument("--bootloader", choices=BOOTLOADERS, default="auto",
                    help="Target bootloader backend (default: auto).")
    ap.add_argument("--auto", action="store_true", help="Non-interactive (auto-select safe discrete GPU).")
    ap.add_argument("--allow-boot-vga", action="store_true",
                    help="Permit disabling the boot_vga / eDP / last GPU.")
    ap.add_argument("--amd-force-enable", action="store_true",
                    help="On AMD CPUs with a broken IVRS, emit amd_iommu=force_enable.")
    ap.add_argument("--asus-power-gate", action="store_true",
                    help="With --disable: stage the ASUS notebook firmware dGPU power gate.")
    ap.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt.")
    ap.add_argument("--dry-run", action="store_true", help="Print changes without modifying files.")
    ap.add_argument("--no-rebuild", action="store_true", help="Skip initramfs / bootloader regeneration.")
    args = ap.parse_args()

    if args.status and any((
        args.slot is not None, args.all, args.auto, args.allow_boot_vga,
        args.amd_force_enable, args.asus_power_gate, args.yes, args.dry_run, args.no_rebuild,
    )):
        ap.error("--status only accepts --bootloader.")
    if args.enable and any((
        args.slot is not None, args.all, args.auto, args.allow_boot_vga,
        args.amd_force_enable, args.asus_power_gate,
    )):
        ap.error("--slot/--all/--auto/--allow-boot-vga/--amd-force-enable/--asus-power-gate only apply to --disable.")

    DRY_RUN = args.dry_run
    check_kernel_version(strict=args.disable)

    if args.disable or args.enable:
        elevate()

    console.print(Panel.fit(
        "[bold cyan]GPU Disable Toggle[/bold cyan]  "
        f"kernel {_read(Path('/proc/sys/kernel/osrelease'))}  "
        f"python {'.'.join(map(str, sys.version_info[:3]))}",
        border_style="cyan",
    ))
    if DRY_RUN:
        console.print("[magenta]DRY RUN: no files will be modified.[/magenta]")

    if args.status:
        do_status(args)
        return

    with LOCK_FILE.open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            bail("Another GPU toggle operation is running.")
        if args.disable:
            do_disable(args)
        else:
            do_enable(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        bail(f"Operation failed: {exc}. Recovery state is retained if staging began.")
    except KeyboardInterrupt:
        console.print("\n[bold red]! Interrupted.[/bold red]")
        raise SystemExit(130) from None
