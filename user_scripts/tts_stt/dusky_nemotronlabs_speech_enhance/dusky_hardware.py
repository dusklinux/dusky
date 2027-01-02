"""Passive Linux sysfs, DRM, and Vulkan ICD discovery; never wakes a sleeping dGPU.

Maintains compatibility with both Python 3.14 and Python 3.15 so external tools
such as dusky_tui can import this module regardless of the host default python3.
"""

import functools
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

PCI_DEVICES_DIR = Path("/sys/bus/pci/devices")
DRM_CLASS_DIR = Path("/sys/class/drm")
PCI_IDS_PATHS = (
    Path("/usr/share/hwdata/pci.ids"),
    Path("/usr/share/misc/pci.ids"),
)
VULKAN_LOADER_CANDIDATES = (
    Path("/usr/lib/libvulkan.so.1"),
    Path("/usr/lib64/libvulkan.so.1"),
)
DEFAULT_ICD_DIRS = (
    Path("/etc/vulkan/icd.d"),
    Path("/usr/share/vulkan/icd.d"),
)

ACTIVE_ICD_SUFFIXES = (".json",)
INACTIVE_ICD_SUFFIXES = (".json_inactive", ".json.inactive", ".json.disabled")
ALL_ICD_SUFFIXES = ACTIVE_ICD_SUFFIXES + INACTIVE_ICD_SUFFIXES

VENDOR_NAMES = {
    "0x10de": "nvidia",
    "0x1002": "amd",
    "0x8086": "intel",
    "0x1af4": "virtio",
}
VENDOR_TITLES = {
    "nvidia": "NVIDIA",
    "amd": "AMD",
    "intel": "Intel",
    "virtio": "VirtIO",
}

SOFTWARE_ICD_TOKENS = ("lvp", "lavapipe", "swiftshader", "llvmpipe")
FALLBACK_DRIVERS = frozenset({"simpledrm", "vesadrm", "ofdrm", "efifb", "simple-framebuffer"})
BMC_DRIVERS = frozenset({"ast", "mgag200"})
NON_COMPUTE_DRIVERS = FALLBACK_DRIVERS | BMC_DRIVERS | frozenset({"vfio-pci", "vfio_pci"})
SLEEPING_STATES = frozenset({"suspended", "suspending"})

PCI_BDF_RE = re.compile(r"^([0-9a-fA-F]{4,}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])$")
SHORT_BDF_RE = re.compile(r"^([0-9a-fA-F]{2}):([0-9a-fA-F]{2})(?:\.([0-7]))?$")
INTERNAL_PANEL_RE = re.compile(r"^card\d+-(?:eDP|LVDS|DSI)-", re.IGNORECASE)
CARD_NODE_RE = re.compile(r"^card(\d+)$")
SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9_.-]+")
IS_64BIT_HOST = sys.maxsize > 2**32


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _pci_sort_key(pci_id: str) -> tuple[int, int, int, int, str]:
    match = PCI_BDF_RE.match(pci_id)
    if not match:
        return (0xFFFF_FFFF, 0xFF, 0xFF, 0xFF, pci_id)
    return (
        int(match.group(1), 16),
        int(match.group(2), 16),
        int(match.group(3), 16),
        int(match.group(4), 16),
        pci_id,
    )


def default_state_dir() -> Path:
    """Prefer mounted writable /mnt/zram1/dusky_enhance to avoid SSD write amplification."""
    zram_root = Path("/mnt/zram1")
    if zram_root.is_dir() and os.path.ismount(zram_root) and os.access(zram_root, os.W_OK | os.X_OK):
        return zram_root / "dusky_enhance"
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local/state"
    return base / "dusky_enhance"


def normalize_pci_bdf(raw: str) -> str:
    text = raw.strip().casefold()
    if PCI_BDF_RE.match(text):
        return text
    short = SHORT_BDF_RE.match(text)
    if short:
        func = short.group(3) or "0"
        return f"0000:{short.group(1)}:{short.group(2)}.{func}"
    return text


def normalize_gpu_device_pref(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.casefold() in ("auto", "none", "null"):
        return None
    return text


@functools.cache
def lookup_pci_ids(vendor_id: str, device_id: str) -> tuple[str, str]:
    """Read vendor and device names from local pci.ids without spawning lspci."""
    v_hex = vendor_id.casefold().removeprefix("0x")
    d_hex = device_id.casefold().removeprefix("0x")
    if len(v_hex) != 4 or len(d_hex) != 4:
        return "", ""
    for ids_path in PCI_IDS_PATHS:
        if not ids_path.is_file():
            continue
        try:
            in_vendor = False
            vendor_name = ""
            with ids_path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not line or line.startswith("#") or line.startswith("\t\t"):
                        continue
                    if not line.startswith("\t"):
                        if in_vendor:
                            break
                        if line[:4].casefold() == v_hex:
                            in_vendor = True
                            vendor_name = line[4:].strip()
                    elif in_vendor and line[1:5].casefold() == d_hex:
                        return vendor_name, line[5:].strip()
            if vendor_name:
                return vendor_name, ""
        except OSError:
            continue
    return "", ""


def _format_device_name(dev_dir: Path, vendor: str, vendor_id: str, device_id: str) -> str:
    vendor_title = VENDOR_TITLES.get(vendor, vendor.upper())
    _vname, dname = lookup_pci_ids(vendor_id, device_id)
    if dname:
        if vendor_title.casefold() in dname.casefold():
            return dname
        return f"{vendor_title} {dname}"
    label = _read_text(dev_dir / "label")
    if label:
        return label
    return f"{vendor_title} {vendor_id}:{device_id}"


def _classify_icd_vendor(name: str, lib_path: str) -> str | None:
    text = f"{name} {lib_path}".casefold()
    if any(tok in text for tok in SOFTWARE_ICD_TOKENS):
        return None
    if "nouveau" in text or "nvk" in text:
        return "nouveau"
    if "nvidia" in text:
        return "nvidia"
    if "radeon" in text or "amd" in text or "radv" in text:
        return "amd"
    if "intel" in text or "hasvk" in text or "anv" in text:
        return "intel"
    return "unknown"


def _is_wrong_arch_icd(path: Path, lib_path: str) -> bool:
    if not IS_64BIT_HOST:
        return False
    combined = f"{path} {lib_path}".casefold()
    return "/lib32/" in combined or "i686" in path.name.casefold()


def _icd_active_flag(name: str) -> bool | None:
    lower = name.casefold()
    if lower.endswith(ACTIVE_ICD_SUFFIXES):
        return True
    if lower.endswith(INACTIVE_ICD_SUFFIXES):
        return False
    return None


def has_vulkan_loader() -> bool:
    return any(p.is_file() for p in VULKAN_LOADER_CANDIDATES)


def _iter_icd_candidates_in_dir(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    return [p for p in entries if p.is_file() and _icd_active_flag(p.name) is not None]


def vulkan_icds(environ: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Inspect active and *_inactive Vulkan ICD manifests passively without loading libvulkan."""
    env = os.environ if environ is None else environ
    paths: list[Path] = []
    explicit = env.get("VK_DRIVER_FILES") or env.get("VK_ICD_FILENAMES") or ""
    if explicit.strip():
        for entry in explicit.split(":"):
            cleaned = entry.strip()
            if not cleaned:
                continue
            p = Path(cleaned)
            if p.is_file():
                paths.append(p)
            elif p.is_dir():
                paths.extend(_iter_icd_candidates_in_dir(p))

    xdg_data = Path(env.get("XDG_DATA_HOME") or (Path.home() / ".local/share")).expanduser()
    for directory in (xdg_data / "vulkan/icd.d", *DEFAULT_ICD_DIRS):
        paths.extend(_iter_icd_candidates_in_dir(directory))

    icds: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in paths:
        try:
            key = str(path.resolve()) if path.exists() else str(path)
        except OSError:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        active_flag = _icd_active_flag(path.name)
        if active_flag is None:
            active_flag = path.name.casefold().endswith(".json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        icd = data.get("ICD")
        if not isinstance(icd, dict):
            continue
        lib_path = str(icd.get("library_path") or "").strip()
        if not lib_path:
            continue
        if _is_wrong_arch_icd(path, lib_path):
            continue
        vendor = _classify_icd_vendor(path.name, lib_path)
        if vendor is None:
            continue
        icds.append({
            "path": str(path),
            "name": path.name,
            "library_path": lib_path,
            "vendor": vendor,
            "active_system_wide": active_flag,
        })
    return icds


def _drm_cards_by_pci() -> tuple[dict[str, list[str]], dict[str, str]]:
    """Map canonical PCI BDFs <-> DRM card names without opening DRM device nodes."""
    by_pci: dict[str, list[str]] = {}
    card_to_pci: dict[str, str] = {}
    if not DRM_CLASS_DIR.is_dir():
        return by_pci, card_to_pci
    try:
        cards = sorted(
            (p for p in DRM_CLASS_DIR.iterdir() if CARD_NODE_RE.match(p.name)),
            key=lambda p: int(p.name[4:]),
        )
    except OSError:
        return by_pci, card_to_pci
    for node in cards:
        try:
            cur = (node / "device").resolve()
        except OSError:
            continue
        pci_id = ""
        for _ in range(6):
            if PCI_BDF_RE.match(cur.name) and (cur / "vendor").exists():
                pci_id = cur.name.casefold()
                break
            if cur.parent == cur:
                break
            cur = cur.parent
        if not pci_id:
            continue
        by_pci.setdefault(pci_id, []).append(node.name)
        card_to_pci[node.name] = pci_id
    return by_pci, card_to_pci


def _aq_drm_primary_pcis(card_to_pci: dict[str, str], environ: dict[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    raw = env.get("AQ_DRM_DEVICES", "").strip()
    if not raw:
        return []
    ordered: list[str] = []
    for token in raw.split(":"):
        item = token.strip()
        if not item:
            continue
        resolved = ""
        try:
            target = Path(item).resolve()
            if CARD_NODE_RE.match(target.name):
                resolved = card_to_pci.get(target.name, "")
        except OSError:
            resolved = ""
        if not resolved:
            match = re.search(r"([0-9a-fA-F]{4,}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7])", item)
            if match:
                resolved = match.group(1).casefold()
        if resolved and resolved not in ordered:
            ordered.append(resolved)
    return ordered


def _probe_connectors(cards: list[str], runtime_status: str) -> tuple[str, int, list[str], bool]:
    """Read DRM connector sysfs state; never probe cards sleeping in D3."""
    if not cards:
        return "", 0, [], False
    primary_card = cards[0]
    if runtime_status in SLEEPING_STATES or not DRM_CLASS_DIR.is_dir():
        return primary_card, 0, [], False

    connected: list[str] = []
    has_internal = False
    for card_name in cards:
        try:
            entries = sorted(DRM_CLASS_DIR.glob(f"{card_name}-*"))
        except OSError:
            continue
        for conn in entries:
            if conn.name.startswith(f"{card_name}-Writeback"):
                continue
            status = _read_text(conn / "status").casefold()
            if status == "connected":
                connected.append(conn.name)
                if INTERNAL_PANEL_RE.match(conn.name):
                    has_internal = True
    return primary_card, len(connected), connected, has_internal


def _classify_device_type(
    pci_id: str,
    vendor: str,
    pci_class: int,
    boot_vga: bool,
    device_name: str = "",
) -> str:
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
        if not boot_vga:
            return "gpu"
        lower_name = device_name.casefold()
        if " rx " in lower_name or "radeon pro" in lower_name:
            return "gpu"
        return "igpu"
    return "igpu"


def _matching_icds(vendor: str, driver: str, icds: list[dict[str, Any]]) -> tuple[list[str], str]:
    """Match Vulkan ICD manifests for a PCI device, preferring active manifests if both exist."""
    if not icds or not driver or driver in NON_COMPUTE_DRIVERS:
        return [], "none"
    drv = driver.casefold()
    if vendor == "nvidia":
        if drv in ("nvidia", "nvidia_drm"):
            candidates = [i for i in icds if i["vendor"] == "nvidia"]
        elif drv in ("nouveau", "nova", "nova_drm", "nova_core"):
            candidates = [i for i in icds if i["vendor"] == "nouveau"]
        else:
            candidates = []
    elif vendor == "amd":
        candidates = [i for i in icds if i["vendor"] == "amd"] if drv == "amdgpu" else []
    elif vendor == "intel":
        candidates = [i for i in icds if i["vendor"] == "intel"] if drv in ("i915", "xe") else []
    else:
        candidates = [i for i in icds if i["vendor"] == "unknown"]

    if not candidates:
        return [], "none"
    active = [i["path"] for i in candidates if i.get("active_system_wide")]
    if active:
        return active, "active"
    inactive = [i["path"] for i in candidates if not i.get("active_system_wide")]
    return inactive, "inactive" if inactive else "none"


def _compute_gpu_sort_key(
    gpu: dict[str, Any],
) -> tuple[int, int, int, int, int, int, int, tuple[int, int, int, int, str]]:
    """Order Vulkan GPUs with discrete compute GPUs first, then awake iGPUs."""
    is_dgpu = gpu["device_type"] == "gpu"
    icd_active = gpu.get("icd_state") == "active"
    if is_dgpu:
        return (
            0 if gpu["vulkan_capable"] else 1,
            0,
            0 if icd_active else 1,
            0 if gpu["awake"] else 1,
            0 if gpu["compositor_primary"] else 1,
            0 if gpu["connected_outputs"] > 0 else 1,
            0 if gpu["boot_vga"] else 1,
            _pci_sort_key(gpu["pci_id"]),
        )
    return (
        0 if gpu["vulkan_capable"] else 1,
        1,
        0 if gpu["awake"] else 1,
        0 if gpu["compositor_primary"] else 1,
        0 if gpu["connected_outputs"] > 0 else 1,
        0 if icd_active else 1,
        0 if gpu["boot_vga"] else 1,
        _pci_sort_key(gpu["pci_id"]),
    )


def detect_gpus(environ: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Enumerate display/3D PCI GPUs purely from sysfs (zero driver wakeups)."""
    if not PCI_DEVICES_DIR.is_dir():
        return []
    loader_ok = has_vulkan_loader()
    icds = vulkan_icds(environ=environ) if loader_ok else []
    drm_by_pci, card_to_pci = _drm_cards_by_pci()
    aq_order = _aq_drm_primary_pcis(card_to_pci, environ=environ)
    gpus: list[dict[str, Any]] = []

    try:
        dev_dirs = sorted(PCI_DEVICES_DIR.iterdir(), key=lambda p: _pci_sort_key(p.name))
    except OSError:
        return []

    for dev_dir in dev_dirs:
        class_raw = _read_text(dev_dir / "class")
        if not class_raw.startswith("0x"):
            continue
        try:
            pci_class = int(class_raw, 16)
        except ValueError:
            continue
        if (pci_class >> 16) != 0x03:
            continue

        pci_id = dev_dir.name.casefold()
        vendor_id = _read_text(dev_dir / "vendor").casefold()
        device_id = _read_text(dev_dir / "device").casefold()
        vendor = VENDOR_NAMES.get(vendor_id, vendor_id or "unknown")
        boot_vga = _read_text(dev_dir / "boot_vga") == "1"
        driver_link = dev_dir / "driver"
        driver = driver_link.resolve().name if driver_link.is_symlink() else ""
        runtime_status = (_read_text(dev_dir / "power/runtime_status") or "unknown").casefold()
        awake = runtime_status not in SLEEPING_STATES
        device_name = _format_device_name(dev_dir, vendor, vendor_id, device_id)
        device_type = _classify_device_type(pci_id, vendor, pci_class, boot_vga, device_name)
        matched_icds, icd_state = _matching_icds(vendor, driver, icds) if loader_ok else ([], "none")
        vulkan_capable = loader_ok and bool(matched_icds)
        drm_card, connected_outputs, connected_connectors, has_internal_panel = _probe_connectors(
            drm_by_pci.get(pci_id, []),
            runtime_status,
        )

        gpus.append({
            "pci_id": pci_id,
            "vendor_id": vendor_id,
            "device_id": device_id,
            "vendor": vendor,
            "device_name": device_name,
            "driver": driver,
            "boot_vga": boot_vga,
            "device_type": device_type,
            "runtime_status": runtime_status,
            "awake": awake,
            "drm_card": drm_card,
            "connected_outputs": connected_outputs,
            "connected_connectors": connected_connectors,
            "has_internal_panel": has_internal_panel,
            "compositor_primary": False,
            "vulkan_capable": vulkan_capable,
            "icd_state": icd_state,
            "icd_paths": matched_icds,
        })

    if aq_order:
        by_id = {g["pci_id"]: g for g in gpus}
        for cand_pci in aq_order:
            card = by_id.get(cand_pci)
            if card and card["vulkan_capable"] and card["awake"]:
                card["compositor_primary"] = True
                break

    gpus.sort(key=_compute_gpu_sort_key)
    return gpus


def has_vulkan_gpu(gpus: list[dict[str, Any]] | None = None) -> bool:
    cards = detect_gpus() if gpus is None else gpus
    return any(g.get("vulkan_capable") for g in cards)


def _describe_auto_reason(gpu: dict[str, Any]) -> str:
    if gpu.get("device_type") == "gpu":
        notes: list[str] = []
        if gpu.get("icd_state") == "inactive":
            notes.append("scoped inactive ICD")
        if not gpu.get("awake", True):
            notes.append("D3 suspended, wakes on demand")
        if notes:
            return f"discrete Vulkan GPU ({', '.join(notes)})"
        return "discrete Vulkan GPU"
    if gpu.get("compositor_primary"):
        return "active compositor iGPU (AQ_DRM_DEVICES)"
    if gpu.get("connected_outputs", 0) > 0:
        conns = ", ".join(gpu.get("connected_connectors", ()))
        return f"active display iGPU ({conns or gpu['connected_outputs']})"
    if gpu.get("awake", True):
        return "awake Vulkan iGPU"
    return "only Vulkan GPU (currently suspended)"


def select_preferred_gpu(gpus: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any] | None, str]:
    """Select the preferred Vulkan compute GPU (dGPU-first, then awake iGPU)."""
    cards = detect_gpus() if gpus is None else sorted(gpus, key=_compute_gpu_sort_key)
    eligible = [g for g in cards if g.get("vulkan_capable")]
    if not eligible:
        return None, "No Vulkan-capable hardware GPU detected"
    top = eligible[0]
    return top, _describe_auto_reason(top)


def select_igpu(gpus: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    cards = detect_gpus() if gpus is None else sorted(gpus, key=_compute_gpu_sort_key)
    for card in cards:
        if card.get("vulkan_capable") and card.get("device_type") == "igpu":
            return card
    return None


def ordered_fallback_gpus(
    gpus: list[dict[str, Any]],
    exclude_pci: str | None = None,
) -> list[dict[str, Any]]:
    """Return remaining Vulkan-capable GPUs in priority order for auto fallback."""
    excluded = exclude_pci.casefold() if exclude_pci else ""
    cards = sorted(gpus, key=_compute_gpu_sort_key)
    return [
        g
        for g in cards
        if g.get("vulkan_capable") and g["pci_id"].casefold() != excluded
    ]


def is_same_vendor_multi_gpu(
    gpus: list[dict[str, Any]],
    target_gpu: dict[str, Any] | None,
) -> bool:
    if not target_gpu:
        return False
    vendor = target_gpu.get("vendor", "")
    if not vendor:
        return False
    same = [g for g in gpus if g.get("vulkan_capable") and g.get("vendor") == vendor]
    return len(same) > 1


def same_vendor_ordinal(
    gpus: list[dict[str, Any]],
    target_gpu: dict[str, Any],
) -> int:
    """Return PCI-ordered ordinal index of target_gpu among Vulkan GPUs of the same vendor."""
    vendor = target_gpu.get("vendor", "")
    same = sorted(
        (g for g in gpus if g.get("vulkan_capable") and g.get("vendor") == vendor),
        key=lambda g: _pci_sort_key(g["pci_id"]),
    )
    target_pci = target_gpu["pci_id"].casefold()
    for idx, card in enumerate(same):
        if card["pci_id"].casefold() == target_pci:
            return idx
    return 0


def resolve_gpu_identifier(gpus: list[dict[str, Any]], raw: str | int) -> dict[str, Any] | None:
    """Resolve PCI BDF, short BDF, dgpu/igpu alias, vendor name, ordinal, or unique model substring."""
    vulkan_cards = [g for g in sorted(gpus, key=_compute_gpu_sort_key) if g.get("vulkan_capable")]
    if not vulkan_cards:
        return None
    text = str(raw).strip()
    if not text:
        return None
    needle = text.casefold()
    if needle == "dgpu":
        for card in vulkan_cards:
            if card.get("device_type") == "gpu":
                return card
        return None
    if needle == "igpu":
        for card in vulkan_cards:
            if card.get("device_type") == "igpu":
                return card
        return None

    norm_bdf = normalize_pci_bdf(text)
    for card in vulkan_cards:
        if card["pci_id"].casefold() == norm_bdf:
            return card
    if text.isdigit():
        idx = int(text)
        if 0 <= idx < len(vulkan_cards):
            return vulkan_cards[idx]
        return None
    vendor_hits = [g for g in vulkan_cards if g.get("vendor", "").casefold() == needle]
    if len(vendor_hits) == 1:
        return vendor_hits[0]
    name_hits = [g for g in vulkan_cards if needle in g.get("device_name", "").casefold()]
    if len(name_hits) == 1:
        return name_hits[0]
    return None


def _select_target_icd_paths(
    target_gpu: dict[str, Any] | None,
    environ: dict[str, str] | None = None,
) -> list[str]:
    """Select scoped ICD paths for target_gpu; ambient env never hides an explicitly chosen GPU."""
    if not target_gpu:
        return []
    icd_paths = list(target_gpu.get("icd_paths") or ())
    if not icd_paths or target_gpu.get("vendor") == "unknown":
        return []
    env = os.environ if environ is None else environ
    explicit = env.get("VK_DRIVER_FILES") or env.get("VK_ICD_FILENAMES") or ""
    if explicit.strip():
        target_resolved = {
            str(Path(p).resolve()) if Path(p).exists() else str(p)
            for p in icd_paths
        }
        kept: list[str] = []
        for raw_entry in explicit.split(":"):
            cleaned = raw_entry.strip()
            if not cleaned:
                continue
            p = Path(cleaned)
            resolved = str(p.resolve()) if p.exists() else cleaned
            if cleaned in icd_paths or resolved in target_resolved:
                kept.append(cleaned)
        if kept:
            return kept
    return icd_paths


def resolve_worker_target(
    config: dict[str, Any],
    gpus: list[dict[str, Any]] | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any] | None, list[str], str]:
    """Return (effective_backend, target_gpu, target_icd_paths, reason) without waking dGPUs."""
    pref = str(config.get("backend", "auto") or "auto").strip().casefold()
    if pref not in ("auto", "gpu", "cpu"):
        raise ValueError("backend must be auto, gpu, or cpu")
    if pref == "cpu":
        return "cpu", None, [], "CPU mode configured"

    cards = detect_gpus(environ=environ) if gpus is None else sorted(gpus, key=_compute_gpu_sort_key)
    pinned = normalize_gpu_device_pref(config.get("gpu_device"))
    if pinned is not None:
        matched = resolve_gpu_identifier(cards, pinned)
        if matched is not None:
            icds = _select_target_icd_paths(matched, environ=environ)
            suffix = " [inactive ICD]" if matched.get("icd_state") == "inactive" else ""
            return (
                "gpu",
                matched,
                icds,
                f"pinned {matched['device_name']} ({matched['pci_id']}){suffix}",
            )
        if pref == "gpu":
            return "gpu", None, [], f"Pinned GPU {pinned!r} not found"
        preferred, pref_reason = select_preferred_gpu(cards)
        if preferred is not None:
            return (
                "gpu",
                preferred,
                _select_target_icd_paths(preferred, environ=environ),
                f"pinned {pinned!r} absent; using {pref_reason}",
            )
        return "cpu", None, [], f"Pinned GPU {pinned!r} unavailable; CPU fallback"

    preferred, reason = select_preferred_gpu(cards)
    if preferred is not None:
        return "gpu", preferred, _select_target_icd_paths(preferred, environ=environ), reason
    if pref == "gpu":
        return "gpu", None, [], reason
    return "cpu", None, [], reason


def _atomic_write_json(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def prepare_vk_driver_files(
    icd_paths: list[str],
    runtime_dir: Path,
    tag: str,
) -> tuple[str | None, list[Path]]:
    """Build VK_DRIVER_FILES value, staging ephemeral .json copies for *_inactive ICDs.

    Never touches /usr/share/vulkan/icd.d/. Any relative ICD.library_path inside an
    inactive manifest is resolved against the manifest's original directory.
    """
    if not icd_paths:
        return None, []

    safe_tag = SAFE_TAG_RE.sub("_", tag).strip("_") or f"w_{os.getpid()}"
    vk_dir = runtime_dir / "vk_icd"
    entries: list[str] = []
    created: list[Path] = []

    for idx, raw_path in enumerate(icd_paths):
        src = Path(raw_path)
        if src.name.casefold().endswith(".json"):
            entries.append(str(src))
            continue

        data = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("ICD"), dict):
            raise ValueError(f"Invalid Vulkan ICD manifest: {src}")
        normalized = dict(data)
        icd_section = dict(data["ICD"])
        lib_path = str(icd_section.get("library_path") or "").strip()
        if lib_path and "/" in lib_path and not Path(lib_path).is_absolute():
            icd_section["library_path"] = str((src.resolve().parent / lib_path).resolve())
        normalized["ICD"] = icd_section

        vk_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(vk_dir, 0o700)
        except OSError:
            pass
        staged = vk_dir / f"{safe_tag}_{idx}.json"
        _atomic_write_json(staged, normalized, mode=0o600)
        entries.append(str(staged))
        created.append(staged)

    return (":".join(entries) if entries else None), created


def cleanup_vk_driver_dir(runtime_dir: Path) -> None:
    """Sweep orphaned staged ICD manifests inside runtime_dir/vk_icd."""
    vk_dir = runtime_dir / "vk_icd"
    if not vk_dir.is_dir():
        return
    try:
        for item in vk_dir.iterdir():
            if item.is_file() or item.is_symlink():
                try:
                    item.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass


def recommend_backend(gpus: list[dict[str, Any]] | None = None) -> tuple[str, str]:
    top, reason = select_preferred_gpu(gpus)
    if top is None:
        return "cpu", reason
    kind = "discrete GPU" if top["device_type"] == "gpu" else "integrated GPU"
    return "gpu", f"{top['device_name']} ({kind}, {top['pci_id']}, {reason})"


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
