#!/usr/bin/env python3
"""
===============================================================================
DUSKY TUI: DUSKY GRANITE STT CONFIGURATION SCHEMA
===============================================================================
Target: ~/contained_apps/uv/dusky_stt/config.json (or $DUSKY_CONFIG)
Engine: json (JsonEngine in dusky_tui)
===============================================================================
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_APP_DIR = Path(
    os.environ.get("DUSKY_APP_DIR", str(Path.home() / "contained_apps/uv/dusky_stt"))
).expanduser()

for _cand in (str(_HERE), str(_APP_DIR)):
    if _cand not in sys.path:
        sys.path.insert(0, _cand)

from dusky_hardware import (  # noqa: E402
    detect_gpus,
    normalize_gpu_device_pref,
    select_active_gpu,
)

_DUSKY_TUI_ROOT = Path(
    os.environ.get("DUSKY_TUI_ROOT") or Path.home() / "user_scripts" / "dusky_tui"
).expanduser()
if str(_DUSKY_TUI_ROOT) not in sys.path:
    sys.path.insert(0, str(_DUSKY_TUI_ROOT))

from python.frontend.core_types import ConfigItem  # noqa: E402

# =============================================================================
# 1. CORE APPLICATION ROUTING & METADATA
# =============================================================================
ENGINE_TYPE = "json"
TARGET_FILE = str(
    Path(os.path.expandvars(os.environ.get("DUSKY_CONFIG", str(_APP_DIR / "config.json")))).expanduser()
)
APP_TITLE = "Dusky Granite STT"

DEFAULT_MODE = "auto"
THEME_FILE = "~/.config/matugen/generated/dusky_tui.json"
ENABLE_USER_PRESETS = True
USER_PRESETS_TAB = "Presets"


def _resolve_trigger_cmd() -> str:
    bin_trigger = Path.home() / ".local/bin/dusky_trigger"
    if bin_trigger.is_file():
        return shlex.quote(str(bin_trigger))
    which_trigger = shutil.which("dusky_trigger")
    if which_trigger:
        return shlex.quote(which_trigger)
    script = _HERE / "dusky_trigger.py"
    return f"python3 {shlex.quote(str(script))}"


def _resolve_verify_cmd() -> str:
    bin_verify = Path.home() / ".local/bin/dusky_verify"
    if bin_verify.is_file():
        return shlex.quote(str(bin_verify))
    which_verify = shutil.which("dusky_verify")
    if which_verify:
        return shlex.quote(which_verify)
    script = _HERE / "dusky_verify.sh"
    return f"bash {shlex.quote(str(script))}"


_TRIGGER_CMD = _resolve_trigger_cmd()
_VERIFY_CMD = _resolve_verify_cmd()


# =============================================================================
# 2. PASSIVE GPU DISCOVERY & DYNAMIC OPTIONS (ZERO D3 WAKEUP)
# =============================================================================
def _read_saved_gpu_device(cfg_path: str) -> str | None:
    try:
        data = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return normalize_gpu_device_pref(data.get("gpu_device"))
    except (OSError, ValueError):
        pass
    return None


def _format_gpu_hint(gpu: dict[str, Any], active_pci: str | None) -> str:
    kind = "dGPU" if gpu.get("device_type") == "gpu" else "iGPU"
    power = gpu.get("runtime_status", "unknown")
    driver = gpu.get("driver") or "none"
    parts = [f"{gpu.get('device_name', gpu['pci_id'])} ({kind}, {driver}, {power})"]
    if gpu.get("compositor_primary"):
        parts.append("compositor")
    elif gpu.get("connected_outputs", 0) > 0:
        parts.append(",".join(gpu.get("connected_connectors", ())))
    if active_pci and gpu["pci_id"] == active_pci:
        parts.append("auto pick")
    return " · ".join(parts)


_DETECTED_GPUS = detect_gpus()
_ACTIVE_GPU, _ACTIVE_REASON = select_active_gpu(_DETECTED_GPUS)
_ACTIVE_PCI = _ACTIVE_GPU["pci_id"] if _ACTIVE_GPU else None
_VULKAN_GPUS = [g for g in _DETECTED_GPUS if g.get("vulkan_capable")]
_NON_VULKAN_GPUS = [g for g in _DETECTED_GPUS if not g.get("vulkan_capable")]
_SAVED_GPU_DEVICE = _read_saved_gpu_device(TARGET_FILE)

_GPU_OPTIONS: list[str] = ["auto"]
if _ACTIVE_GPU is not None:
    _AUTO_HINT = f"Zero-wake active GPU: {_ACTIVE_GPU['device_name']} ({_ACTIVE_GPU['pci_id']}, {_ACTIVE_REASON})"
else:
    _AUTO_HINT = "No Vulkan GPU detected — falls back cleanly to CPU"
_GPU_HINTS: list[str] = [_AUTO_HINT]

for _gpu in _VULKAN_GPUS:
    _GPU_OPTIONS.append(_gpu["pci_id"])
    _GPU_HINTS.append(_format_gpu_hint(_gpu, _ACTIVE_PCI))

if _SAVED_GPU_DEVICE and _SAVED_GPU_DEVICE not in _GPU_OPTIONS:
    _GPU_OPTIONS.append(_SAVED_GPU_DEVICE)
    _GPU_HINTS.append(f"Saved device {_SAVED_GPU_DEVICE} (not currently detected as Vulkan GPU)")

_DISABLED_SUMMARY = ""
if _NON_VULKAN_GPUS:
    _names = ", ".join(f"{g['device_name']} [{g['driver'] or 'no driver'}]" for g in _NON_VULKAN_GPUS)
    _DISABLED_SUMMARY = f"\n- **Non-Vulkan GPUs ignored:** {_names}"


# =============================================================================
# 3. TABS & DYNAMIC CONFIG SCHEMA
# =============================================================================
TABS = ["Compute & Hardware", "Dictation & Power", "Presets"]

TAB_NOTICES = {
    0: {
        "level": "info",
        "message": (
            f"Auto selection -> {_ACTIVE_GPU['device_name']} [{_ACTIVE_PCI}] ({_ACTIVE_REASON})"
            if _ACTIVE_GPU
            else "Auto selection -> CPU (no Vulkan-capable hardware GPU detected)"
        ),
        "position": "top",
    }
}

_PRESET_ITEMS: list[ConfigItem] = [
    ConfigItem(
        label="Active GPU Auto (Zero-Wake Recommended)",
        key="preset_active_auto",
        scope="DEFAULT",
        type_="preset",
        default=None,
        group="Hardware Profiles",
        confirm_message="Switch to Active GPU Auto (zero dGPU wakeup on hybrid laptops)?",
        preset_payload={"backend": "auto", "gpu_device": "auto"},
        extended_help=(
            "**Zero-Wake Active GPU First**\n\n"
            "Sets `backend = auto` and `gpu_device = auto`. Automatically selects your currently active "
            "compositor/display Vulkan GPU without waking a sleeping discrete GPU."
        ),
    ),
]

for _idx, _gpu in enumerate(_VULKAN_GPUS):
    _kind = "dGPU" if _gpu["device_type"] == "gpu" else "iGPU"
    _pci_slug = _gpu["pci_id"].replace(":", "_").replace(".", "_")
    _PRESET_ITEMS.append(
        ConfigItem(
            label=f"Force {_gpu['device_name']} ({_kind}, {_gpu['pci_id']})",
            key=f"preset_gpu_{_pci_slug}",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Detected GPUs",
            confirm_message=f"Pin Granite inference to {_gpu['device_name']} ({_gpu['pci_id']})?",
            preset_payload={"backend": "gpu", "gpu_device": _gpu["pci_id"]},
            extended_help=(
                f"**Pin to {_gpu['device_name']}**\n\n"
                f"Sets `backend = gpu` and `gpu_device = {_gpu['pci_id']}` (currently `{_gpu['runtime_status']}`, "
                f"driver `{_gpu['driver']}`). On hybrid laptops, forcing the discrete GPU yields ~12× faster "
                f"transcription while still evicting VRAM after the grace timeout."
            ),
        )
    )

_PRESET_ITEMS.extend(
    [
        ConfigItem(
            label="CPU Only (Zero GPU Usage)",
            key="preset_cpu_only",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Hardware Profiles",
            confirm_message="Switch Granite inference strictly to CPU (zero GPU wakeups)?",
            preset_payload={"backend": "cpu", "gpu_device": "auto"},
            extended_help="**CPU Mode**\n\nRuns native x86-64 Granite CPU backend with zero GPU/VRAM usage.",
        ),
        ConfigItem(
            label="Battery Saver (Auto + Instant Unload)",
            key="preset_battery_saver",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Power Profiles",
            confirm_message="Use Active GPU Auto and unload immediately after each dictation (0s grace)?",
            preset_payload={"backend": "auto", "gpu_device": "auto", "idle_timeout_seconds": 0},
            extended_help="**Instant Eviction**\n\nKeeps `backend = auto` and sets `idle_timeout_seconds = 0` so no warm worker sits in RAM/VRAM between dictations.",
        ),
        ConfigItem(
            label="Reset Granite User Settings",
            key="preset_reset_user_defaults",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="System",
            confirm_message="Restore user settings (backend, gpu_device, timeouts, notifications) to defaults?",
            preset_payload={
                "backend": "auto",
                "gpu_device": "auto",
                "idle_timeout_seconds": 30,
                "max_chunk_seconds": 30,
                "finalize_timeout_seconds": 120,
                "notifications": True,
                "capture_target": "",
            },
            extended_help="**Safe Reset**\n\nRestores user preferences while preserving `schema_version`, `model_path`, and `state_dir`.",
        ),
    ]
)

SCHEMA: dict[int, list[ConfigItem]] = {
    0: [
        ConfigItem(
            label="Backend Mode",
            key="backend",
            scope="DEFAULT",
            type_="cycle",
            default="auto",
            options=["auto", "gpu", "cpu"],
            hints=[
                "Active GPU first (zero-wake dGPU guard, CPU fallback)",
                "Prefer Vulkan GPU (falls back to CPU on runtime failure)",
                "Force CPU only (never initializes Vulkan)",
            ],
            group="Accelerator Selection",
            extended_help=(
                "**Granite Compute Backend**\n\n"
                "- `auto`: Selects the currently active display/compositor GPU without waking a D3-suspended dGPU.\n"
                "- `gpu`: Requires GPU mode (honors `GPU Device` below, with automatic CPU safety fallback).\n"
                "- `cpu`: Runs exclusively on CPU using dynamic SIMD variants."
            ),
        ),
        ConfigItem(
            label="GPU Device",
            key="gpu_device",
            scope="DEFAULT",
            type_="picker",
            default="auto",
            options=_GPU_OPTIONS,
            hints=_GPU_HINTS,
            group="Accelerator Selection",
            extended_help=(
                "**Target Vulkan Device**\n\n"
                "Choose `auto` for universal active-GPU selection, or pick a specific PCI GPU explicitly.\n"
                "Run **Apply & Reload Daemon** below (or trigger a new dictation) to apply immediately if a warm worker is active."
                + _DISABLED_SUMMARY
            ),
        ),
        ConfigItem(
            label="Apply & Reload Daemon",
            key="action_reload",
            scope="DEFAULT",
            type_="action",
            default=f"{_TRIGGER_CMD} --reload",
            group="Live Actions",
            extended_help="**Instant Config Apply**\n\nReloads `config.json` on an idle daemon and immediately evicts any mismatched warm GPU worker so a sleeping dGPU returns to D3.",
        ),
        ConfigItem(
            label="Inspect GPUs & Active Pick",
            key="action_gpus",
            scope="DEFAULT",
            type_="action",
            default=f"{_TRIGGER_CMD} --gpus",
            group="Live Actions",
            extended_help="**Passive Hardware Inventory**\n\nLists all PCI GPUs, bound drivers, DRM connectors, runtime D3 power states, Vulkan status, and current active selection without waking sleeping GPUs.",
        ),
        ConfigItem(
            label="Show Live Status",
            key="action_status",
            scope="DEFAULT",
            type_="action",
            default=f"{_TRIGGER_CMD} --status",
            group="Live Actions",
            extended_help="**Daemon & dGPU Power Status**\n\nReports running state, warm grace countdown, resolved target device, and passive PCI runtime PM status.",
        ),
        ConfigItem(
            label="Unload VRAM & Worker Now",
            key="action_unload",
            scope="DEFAULT",
            type_="action",
            default=f"{_TRIGGER_CMD} --unload",
            group="Live Actions",
            extended_help="**Immediate Eviction**\n\nEvicts any warm worker from VRAM/RAM immediately so discrete GPUs return to D3 sleep without waiting 30 seconds.",
        ),
        ConfigItem(
            label="Verify Installation (Static)",
            key="action_verify",
            scope="DEFAULT",
            type_="action",
            default=f"{_VERIFY_CMD} static",
            group="Live Actions",
            extended_help="**Diagnostics**\n\nVerifies Python 3.15, capture GPU isolation, Granite GGUF SHA-256, native libraries, CPU/Vulkan self-tests, and Rust indicator.",
        ),
    ],
    1: [
        ConfigItem(
            label="Warm Grace Timeout (s)",
            key="idle_timeout_seconds",
            scope="DEFAULT",
            type_="int",
            default=30,
            min_val=0,
            max_val=300,
            step=5,
            group="Grace & D3 Power",
            extended_help="**Post-Dictation Warm Window**\n\nKeeps the loaded model warm for consecutive dictations, then evicts VRAM and exits completely. Set `0` for immediate eviction.",
        ),
        ConfigItem(
            label="Max Chunk Length (s)",
            key="max_chunk_seconds",
            scope="DEFAULT",
            type_="int",
            default=30,
            min_val=10,
            max_val=60,
            step=5,
            group="Inference & Audio",
            extended_help="**Long-Audio Chunk Cap**\n\nMaximum speech chunk length sent to Granite per forward pass (`30` seconds preserves headroom on 2 GiB VRAM GPUs).",
        ),
        ConfigItem(
            label="Finalize Timeout (s)",
            key="finalize_timeout_seconds",
            scope="DEFAULT",
            type_="int",
            default=120,
            min_val=30,
            max_val=600,
            step=15,
            group="Inference & Audio",
            extended_help="**Transcription Deadline**\n\nMinimum timeout (scaled dynamically for long recordings) before declaring worker hang.",
        ),
        ConfigItem(
            label="Desktop Notifications",
            key="notifications",
            scope="DEFAULT",
            type_="bool",
            default=True,
            group="Wayland Integration",
            extended_help="**Clipboard & Error Alerts**\n\nSends synchronous `notify-send` alerts when transcriptions finish or errors occur.",
        ),
        ConfigItem(
            label="PipeWire Capture Target",
            key="capture_target",
            scope="DEFAULT",
            type_="string",
            default="",
            group="Inference & Audio",
            extended_help="**Optional Source Override**\n\nPipeWire source node name or serial. Leave empty to follow your system default microphone.",
        ),
        ConfigItem(
            label="Follow Runtime Logs",
            key="action_logs",
            scope="DEFAULT",
            type_="action",
            default=f"{_TRIGGER_CMD} --logs",
            group="Daemon Maintenance",
            extended_help="**Tail Runtime Log**\n\nStreams `~/.local/state/dusky_stt/runtime.log` live.",
        ),
        ConfigItem(
            label="Stop / Kill Daemon",
            key="action_kill",
            scope="DEFAULT",
            type_="action",
            default=f"{_TRIGGER_CMD} --kill",
            group="Daemon Maintenance",
            extended_help="**Stop Daemon**\n\nCancels any active capture and terminates the daemon cleanly.",
        ),
    ],
    2: _PRESET_ITEMS,
}

# =============================================================================
# 4. DIRECT EXECUTION HANDLER
# =============================================================================
if __name__ == "__main__":
    script_path = Path(__file__).resolve()
    main_router = _DUSKY_TUI_ROOT / "python" / "main" / "main.py"

    if main_router.exists():
        sys.exit(subprocess.run([sys.executable, str(main_router), str(script_path), *sys.argv[1:]]).returncode)
    print(f"[-] Error: Main Dusky TUI router not found at {main_router}", file=sys.stderr)
    sys.exit(1)
