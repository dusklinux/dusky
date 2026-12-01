"""Passive Linux sysfs PCI and Vulkan ICD discovery; never wakes a sleeping dGPU."""

import json
import os
from pathlib import Path
from typing import Any

PCI_DEVICES_DIR = Path("/sys/bus/pci/devices")
VULKAN_LOADER_CANDIDATES = (
    Path("/usr/lib/libvulkan.so.1"),
    Path("/usr/lib64/libvulkan.so.1"),
)
DEFAULT_ICD_DIRS = (
    Path("/etc/vulkan/icd.d"),
    Path("/usr/share/vulkan/icd.d"),
)

VENDOR_NAMES = {
    "0x10de": "nvidia",
    "0x1002": "amd",
    "0x8086": "intel",
    "0x1af4": "virtio",
}

SOFTWARE_ICD_TOKENS = ("lvp", "lavapipe", "swiftshader", "llvmpipe")


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _classify_icd_vendor(name: str, lib_path: str) -> str | None:
    text = f"{name} {lib_path}".casefold()
    if any(tok in text for tok in SOFTWARE_ICD_TOKENS):
        return None
    if "nvidia" in text or "nouveau" in text or "nvk" in text:
        return "nvidia"
    if "radeon" in text or "amd" in text or "radv" in text:
        return "amd"
    if "intel" in text or "hasvk" in text or "anv" in text:
        return "intel"
    return "unknown"


def has_vulkan_loader() -> bool:
    return any(p.is_file() for p in VULKAN_LOADER_CANDIDATES)


def vulkan_icds() -> list[dict[str, str]]:
    """Inspect Vulkan ICD manifests passively without loading libvulkan."""
    paths: list[Path] = []
    explicit = os.environ.get("VK_DRIVER_FILES") or os.environ.get("VK_ICD_FILENAMES")
    if explicit:
        for entry in explicit.split(":"):
            p = Path(entry.strip())
            if p.is_file():
                paths.append(p)
            elif p.is_dir():
                paths.extend(sorted(p.glob("*.json")))
    else:
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
        for directory in (xdg_data / "vulkan/icd.d", *DEFAULT_ICD_DIRS):
            if directory.is_dir():
                paths.extend(sorted(directory.glob("*.json")))

    icds: list[dict[str, str]] = []
    seen: set[str] = set()
    for path in paths:
        key = str(path.resolve()) if path.exists() else str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        icd = data.get("ICD", {}) if isinstance(data, dict) else {}
        lib_path = str(icd.get("library_path", ""))
        vendor = _classify_icd_vendor(path.name, lib_path)
        if vendor is None:
            continue
        icds.append({"path": str(path), "name": path.name, "library_path": lib_path, "vendor": vendor})
    return icds


def _classify_device_type(pci_id: str, vendor: str, pci_class: int, boot_vga: bool) -> str:
    # 0x0302xx = 3D controller (headless discrete dGPU on Optimus/hybrid laptops).
    if (pci_class >> 8) == 0x0302:
        return "gpu"
    if vendor == "nvidia":
        return "gpu"
    parts = pci_id.split(":")
    bus = parts[1] if len(parts) >= 3 else ""
    slot = parts[2].split(".")[0] if len(parts) >= 3 else ""
    if vendor == "intel":
        return "igpu" if (bus == "00" and slot == "02") else "gpu"
    if vendor == "amd":
        return "gpu" if not boot_vga else "igpu"
    return "igpu"


def _vendor_has_icd(vendor: str, driver: str, icds: list[dict[str, str]]) -> bool:
    if not icds:
        return False
    if vendor == "nvidia":
        if driver not in ("nvidia", "nouveau", "nova"):
            return False
        return any(icd["vendor"] == "nvidia" for icd in icds)
    if vendor == "amd":
        if driver != "amdgpu":
            return False
        return any(icd["vendor"] == "amd" for icd in icds)
    if vendor == "intel":
        if driver not in ("i915", "xe"):
            return False
        return any(icd["vendor"] == "intel" for icd in icds)
    return any(icd["vendor"] == "unknown" for icd in icds)


def detect_gpus() -> list[dict[str, Any]]:
    """Enumerate display/3D PCI GPUs purely from sysfs (zero driver wakeups)."""
    if not PCI_DEVICES_DIR.is_dir():
        return []
    loader_ok = has_vulkan_loader()
    icds = vulkan_icds() if loader_ok else []
    gpus: list[dict[str, Any]] = []

    for dev_dir in sorted(PCI_DEVICES_DIR.iterdir(), key=lambda p: p.name):
        class_raw = _read_text(dev_dir / "class")
        if not class_raw.startswith("0x"):
            continue
        try:
            pci_class = int(class_raw, 16)
        except ValueError:
            continue
        if (pci_class >> 16) != 0x03:
            continue

        vendor_id = _read_text(dev_dir / "vendor").casefold()
        device_id = _read_text(dev_dir / "device").casefold()
        vendor = VENDOR_NAMES.get(vendor_id, vendor_id or "unknown")
        boot_vga = _read_text(dev_dir / "boot_vga") == "1"
        driver_link = dev_dir / "driver"
        driver = driver_link.resolve().name if driver_link.is_symlink() else ""
        runtime_status = _read_text(dev_dir / "power/runtime_status") or "unknown"
        device_type = _classify_device_type(dev_dir.name, vendor, pci_class, boot_vga)
        vulkan_capable = loader_ok and _vendor_has_icd(vendor, driver, icds)

        gpus.append({
            "pci_id": dev_dir.name,
            "vendor_id": vendor_id,
            "device_id": device_id,
            "vendor": vendor,
            "driver": driver,
            "boot_vga": boot_vga,
            "device_type": device_type,
            "runtime_status": runtime_status,
            "vulkan_capable": vulkan_capable,
        })

    gpus.sort(key=lambda g: (
        0 if g["vulkan_capable"] else 1,
        0 if g["device_type"] == "gpu" else 1,
        g["pci_id"],
    ))
    return gpus


def has_vulkan_gpu(gpus: list[dict[str, Any]] | None = None) -> bool:
    cards = detect_gpus() if gpus is None else gpus
    return any(g["vulkan_capable"] for g in cards)


def select_gpu_hint(gpus: list[dict[str, Any]], requested: str | int | None = None) -> dict[str, Any] | None:
    vulkan_cards = [g for g in gpus if g["vulkan_capable"]]
    if not vulkan_cards:
        return None
    if requested is None or requested == "":
        return vulkan_cards[0]
    needle = str(requested).strip().casefold()
    for card in vulkan_cards:
        if card["pci_id"].casefold() == needle:
            return card
    if needle.isdigit():
        idx = int(needle)
        if 0 <= idx < len(vulkan_cards):
            return vulkan_cards[idx]
    return None


def recommend_backend(gpus: list[dict[str, Any]] | None = None) -> tuple[str, str]:
    cards = detect_gpus() if gpus is None else gpus
    vulkan_cards = [g for g in cards if g["vulkan_capable"]]
    if not vulkan_cards:
        return "cpu", "No Vulkan-capable hardware GPU detected"
    top = vulkan_cards[0]
    kind = "discrete GPU" if top["device_type"] == "gpu" else "integrated GPU"
    return "gpu", f"{top['vendor'].upper()} {kind} ({top['pci_id']}, driver {top['driver']})"


def gpu_runtime_status(pci_id: str | None = None) -> dict[str, str]:
    """Read PCI power/runtime_status passively without waking any device."""
    if pci_id:
        status = _read_text(PCI_DEVICES_DIR / pci_id / "power/runtime_status")
        return {pci_id: status or "unknown"}
    result: dict[str, str] = {}
    for gpu in detect_gpus():
        if gpu["device_type"] == "gpu":
            result[gpu["pci_id"]] = gpu["runtime_status"]
    return result
