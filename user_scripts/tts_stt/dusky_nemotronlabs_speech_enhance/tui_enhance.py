#!/usr/bin/env python3
"""
===============================================================================
DUSKY TUI: DUSKY NEMOTRONLABS RE-USE SPEECH ENHANCEMENT SCHEMA
===============================================================================
Target: ~/contained_apps/uv/dusky_enhance/config.json (or $DUSKY_ENHANCE_CONFIG)
Engine: json (JsonEngine in dusky_tui)
Compatible with both Python 3.14 and Python 3.15.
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
    os.environ.get("DUSKY_ENHANCE_APP_DIR", str(Path.home() / "contained_apps/uv/dusky_enhance"))
).expanduser()

for _cand in (str(_HERE), str(_APP_DIR)):
    if _cand not in sys.path:
        sys.path.insert(0, _cand)

from dusky_hardware import (  # noqa: E402
    detect_gpus,
    normalize_gpu_device_pref,
    select_igpu,
    select_preferred_gpu,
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
    Path(
        os.path.expandvars(
            os.environ.get("DUSKY_ENHANCE_CONFIG", str(_APP_DIR / "config.json"))
        )
    ).expanduser()
)
APP_TITLE = "Dusky RE-USE Enhancer"

DEFAULT_MODE = "auto"
THEME_FILE = "~/.config/matugen/generated/dusky_tui.json"
ENABLE_USER_PRESETS = True
USER_PRESETS_TAB = "Presets"


def _resolve_cli_cmd() -> str:
    bin_cmd = Path.home() / ".local/bin/dusky_enhance"
    if bin_cmd.is_file():
        return shlex.quote(str(bin_cmd))
    which_cmd = shutil.which("dusky_enhance")
    if which_cmd:
        return shlex.quote(which_cmd)
    script = _HERE / "dusky_trigger.py"
    return f"python3 {shlex.quote(str(script))}"


def _resolve_verify_cmd() -> str:
    bin_verify = Path.home() / ".local/bin/dusky_enhance_verify"
    if bin_verify.is_file():
        return shlex.quote(str(bin_verify))
    which_verify = shutil.which("dusky_enhance_verify")
    if which_verify:
        return shlex.quote(which_verify)
    script = _HERE / "dusky_verify.sh"
    return f"bash {shlex.quote(str(script))}"


_CLI_CMD = _resolve_cli_cmd()
_VERIFY_CMD = _resolve_verify_cmd()


# =============================================================================
# 2. PASSIVE GPU DISCOVERY & DYNAMIC OPTIONS (ZERO D3 WAKEUP)
# =============================================================================
def _read_saved_config(cfg_path: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _format_gpu_hint(gpu: dict[str, Any], preferred_pci: str | None) -> str:
    kind = "dGPU" if gpu.get("device_type") == "gpu" else "iGPU"
    power = gpu.get("runtime_status", "unknown")
    icd_state = gpu.get("icd_state", "none")
    driver = gpu.get("driver") or "none"
    parts = [
        f"{gpu.get('device_name', gpu['pci_id'])} ({kind}, {driver}, power={power}, icd={icd_state})"
    ]
    if gpu.get("compositor_primary"):
        parts.append("compositor")
    elif gpu.get("connected_outputs", 0) > 0:
        parts.append(",".join(gpu.get("connected_connectors", ())))
    if preferred_pci and gpu["pci_id"] == preferred_pci:
        parts.append("auto pick")
    return " · ".join(parts)


_SAVED_CFG = _read_saved_config(TARGET_FILE)
_SAVED_GPU_DEVICE = normalize_gpu_device_pref(_SAVED_CFG.get("gpu_device"))

_DETECTED_GPUS = detect_gpus()
_PREFERRED_GPU, _PREFERRED_REASON = select_preferred_gpu(_DETECTED_GPUS)
_PREFERRED_PCI = _PREFERRED_GPU["pci_id"] if _PREFERRED_GPU else None
_IGPU = select_igpu(_DETECTED_GPUS)
_VULKAN_GPUS = [g for g in _DETECTED_GPUS if g.get("vulkan_capable")]
_NON_VULKAN_GPUS = [g for g in _DETECTED_GPUS if not g.get("vulkan_capable")]

_GPU_OPTIONS: list[str] = ["auto"]
if _PREFERRED_GPU is not None:
    _AUTO_HINT = (
        f"dGPU-first auto: {_PREFERRED_GPU['device_name']} "
        f"({_PREFERRED_GPU['pci_id']}, icd={_PREFERRED_GPU.get('icd_state', 'none')}, "
        f"power={_PREFERRED_GPU.get('runtime_status', 'unknown')}) — {_PREFERRED_REASON}"
    )
else:
    _AUTO_HINT = "No Vulkan GPU detected — falls back cleanly to CPU"
_GPU_HINTS: list[str] = [_AUTO_HINT]

for _gpu in _VULKAN_GPUS:
    _GPU_OPTIONS.append(_gpu["pci_id"])
    _GPU_HINTS.append(_format_gpu_hint(_gpu, _PREFERRED_PCI))

if _SAVED_GPU_DEVICE and _SAVED_GPU_DEVICE not in _GPU_OPTIONS:
    _GPU_OPTIONS.append(_SAVED_GPU_DEVICE)
    _GPU_HINTS.append(f"Saved device {_SAVED_GPU_DEVICE} (not currently detected as Vulkan GPU)")

_DISABLED_SUMMARY = ""
if _NON_VULKAN_GPUS:
    _names = ", ".join(
        f"{g['device_name']} [{g['driver'] or 'no driver'}]" for g in _NON_VULKAN_GPUS
    )
    _DISABLED_SUMMARY = f"\n- **Non-Vulkan GPUs ignored:** {_names}"

_BWE_OPTIONS: list[int] = [0, 16000, 24000, 32000, 44100, 48000]
_BWE_HINTS: list[str] = [
    "Disabled (preserve native sample rate, clamped to 8-48 kHz)",
    "16 kHz wideband speech (lowest VRAM, ~1.0 GiB)",
    "24 kHz clean voice / podcast",
    "32 kHz super-wideband speech",
    "44.1 kHz CD-rate fullband",
    "48 kHz studio fullband BWE (~2.2 GiB VRAM at 5.0 s chunks)",
]
_saved_bwe = _SAVED_CFG.get("bwe_hz")
if isinstance(_saved_bwe, int) and 8000 <= _saved_bwe <= 48000 and _saved_bwe not in _BWE_OPTIONS:
    _BWE_OPTIONS.append(_saved_bwe)
    _BWE_HINTS.append(f"{_saved_bwe} Hz (custom saved target rate)")


# =============================================================================
# 3. TABS & PRESETS
# =============================================================================
TABS = [
    "Compute & Model",
    "Enhancement & Audio",
    "Daemon & Integration",
    "Presets",
]

TAB_NOTICES = {
    0: {
        "level": "info",
        "message": (
            f"Auto selection -> {_PREFERRED_GPU['device_name']} [{_PREFERRED_PCI}] "
            f"(icd={_PREFERRED_GPU.get('icd_state', 'none')}, "
            f"power={_PREFERRED_GPU.get('runtime_status', 'unknown')})"
            if _PREFERRED_GPU
            else "Auto selection -> CPU (no Vulkan-capable hardware GPU detected)"
        ),
        "position": "top",
    }
}

_BATTERY_PAYLOAD: dict[str, Any] = (
    {
        "backend": "gpu",
        "gpu_device": _IGPU["pci_id"],
        "idle_timeout_seconds": 0,
    }
    if _IGPU is not None
    else {
        "backend": "cpu",
        "gpu_device": "auto",
        "idle_timeout_seconds": 0,
    }
)
_BATTERY_DESC = (
    f"Pins inference to {_IGPU['device_name']} ({_IGPU['pci_id']}) with `idle_timeout_seconds = 0` "
    "so the discrete GPU never wakes and VRAM/RAM evicts immediately."
    if _IGPU is not None
    else "No integrated Vulkan GPU detected; switches to CPU with `idle_timeout_seconds = 0`."
)

_PRESET_ITEMS: list[ConfigItem] = [
    ConfigItem(
        label="Balanced dGPU Auto (Recommended)",
        key="preset_balanced_auto",
        scope="DEFAULT",
        type_="preset",
        default=None,
        group="Hardware Profiles",
        confirm_message="Apply Balanced dGPU Auto (dGPU-first with scoped ICD, 30 s grace, 5.0 s chunks)?",
        preset_payload={
            "backend": "auto",
            "gpu_device": "auto",
            "chunk_size_in_seconds": 5.0,
            "hop_length_portion": 0.5,
            "idle_timeout_seconds": 30,
        },
        extended_help=(
            "**Balanced dGPU-First Auto**\n\n"
            "Uses `backend = auto` and `gpu_device = auto`. Automatically selects your discrete Vulkan GPU "
            "(including scoped `*_inactive` ICDs) only for active jobs, holds a 30 s warm grace window, "
            "then evicts cleanly so the dGPU returns to D3 `suspended`."
        ),
    ),
    ConfigItem(
        label="Battery Saver (iGPU + Instant Evict)",
        key="preset_battery_saver",
        scope="DEFAULT",
        type_="preset",
        default=None,
        group="Hardware Profiles",
        confirm_message="Apply Battery Saver (zero dGPU wakeup, instant worker eviction)?",
        preset_payload=_BATTERY_PAYLOAD,
        extended_help=f"**Zero-Wake Battery Profile**\n\n{_BATTERY_DESC}",
    ),
    ConfigItem(
        label="CPU Only (Zero GPU Usage)",
        key="preset_cpu_only",
        scope="DEFAULT",
        type_="preset",
        default=None,
        group="Hardware Profiles",
        confirm_message="Switch RE-USE enhancement strictly to CPU (zero Vulkan/GPU usage)?",
        preset_payload={
            "backend": "cpu",
            "gpu_device": "auto",
        },
        extended_help=(
            "**Pure CPU Isolation**\n\n"
            "Uses the dedicated `native/cpu/speech` binary with zero Vulkan linkage or GPU wakeups."
        ),
    ),
]

for _gpu in _VULKAN_GPUS:
    _kind = "dGPU" if _gpu["device_type"] == "gpu" else "iGPU"
    _pci_slug = _gpu["pci_id"].replace(":", "_").replace(".", "_")
    _PRESET_ITEMS.append(
        ConfigItem(
            label=f"Pin {_gpu['device_name']} ({_kind}, {_gpu['pci_id']})",
            key=f"preset_gpu_{_pci_slug}",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Detected GPUs",
            confirm_message=f"Pin RE-USE inference to {_gpu['device_name']} ({_gpu['pci_id']})?",
            preset_payload={"backend": "gpu", "gpu_device": _gpu["pci_id"]},
            extended_help=(
                f"**Pin to {_gpu['device_name']}**\n\n"
                f"Sets `backend = gpu` and `gpu_device = {_gpu['pci_id']}` "
                f"(power `{_gpu['runtime_status']}`, driver `{_gpu['driver']}`, icd `{_gpu['icd_state']}`). "
                "Scoped `VK_DRIVER_FILES` isolates only this GPU without modifying `/usr/share/vulkan/icd.d/`."
            ),
        )
    )

_PRESET_ITEMS.extend(
    [
        ConfigItem(
            label="Studio 48 kHz BWE (Lossless FLAC)",
            key="preset_studio_48k_bwe",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Workflow Profiles",
            confirm_message="Apply Studio 48 kHz BWE profile (bwe_hz=48000, preserve channels, FLAC)?",
            preset_payload={
                "bwe_hz": 48000,
                "channel_mode": "preserve",
                "output_format": "flac",
                "chunk_size_in_seconds": 5.0,
                "hop_length_portion": 0.5,
            },
            extended_help=(
                "**48 kHz Bandwidth Extension**\n\n"
                "Upsamples and extends narrowband recordings (phone calls, 16 kHz mics) to 48 kHz lossless FLAC. "
                "Peak Vulkan VRAM is ~2.2 GiB at `5.0 s` chunks (fits cleanly inside 4 GiB GPUs)."
            ),
        ),
        ConfigItem(
            label="Laughter Preserve (Podcasts & Calls)",
            key="preset_laughter_preserve",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Workflow Profiles",
            confirm_message="Switch default model to re-use-laughter (keeps natural laughter)?",
            preset_payload={
                "model_variant": "re-use-laughter",
                "channel_mode": "preserve",
            },
            extended_help=(
                "**RE-USE Laughter Variant**\n\n"
                "Uses `NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf` so natural laughter is retained "
                "while still removing background noise, reverb, and codec artifacts."
            ),
        ),
        ConfigItem(
            label="Reset User Settings to Defaults",
            key="preset_reset_user_defaults",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="System",
            confirm_message="Restore all user settings to defaults (keeps models_dir and state_dir)?",
            preset_payload={
                "backend": "auto",
                "gpu_device": "auto",
                "model_variant": "re-use",
                "chunk_size_in_seconds": 5.0,
                "hop_length_portion": 0.5,
                "bwe_hz": 0,
                "channel_mode": "preserve",
                "output_format": "flac",
                "output_suffix": "_enhanced",
                "overwrite": False,
                "threads": 0,
                "warmup": False,
                "idle_timeout_seconds": 30,
                "job_timeout_seconds": 180,
                "notifications": True,
                "capture_target": "",
                "auto_play": False,
            },
            extended_help=(
                "**Safe Reset**\n\n"
                "Restores user preferences while preserving `schema_version`, `models_dir`, and `state_dir`."
            ),
        ),
    ]
)


# =============================================================================
# 4. SCHEMA DEFINITION
# =============================================================================
SCHEMA: dict[int, list[ConfigItem]] = {
    # -------------------------------------------------------------------------
    # TAB 0: COMPUTE & MODEL
    # -------------------------------------------------------------------------
    0: [
        ConfigItem(
            label="Backend Mode",
            key="backend",
            scope="DEFAULT",
            type_="cycle",
            default="auto",
            options=["auto", "gpu", "cpu"],
            hints=[
                "dGPU-first Vulkan auto with alternate GPU and CPU fallback",
                "Require Vulkan GPU (honors GPU Device; errors on VRAM OOM)",
                "Pure CPU via isolated native/cpu/speech (never touches Vulkan)",
            ],
            group="Accelerator Selection",
            extended_help=(
                "**RE-USE Compute Backend**\n\n"
                "- `auto`: Prefers a discrete Vulkan GPU (including scoped `*_inactive` ICDs), "
                "falling back to integrated GPU then CPU.\n"
                "- `gpu`: Requires Vulkan execution on the chosen GPU without silently burning CPU time.\n"
                "- `cpu`: Runs the dedicated CPU-only `speech.cpp` binary with zero Vulkan probing."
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
                "Choose `auto` for dGPU-first selection, or pin any detected PCI GPU explicitly.\n"
                "Inactive system ICDs (e.g. `nvidia_icd.json_inactive`) are staged into a temporary "
                "runtime `.json` manifest strictly for the active worker without modifying `/usr/share/vulkan/icd.d/`."
                + _DISABLED_SUMMARY
            ),
        ),
        ConfigItem(
            label="Model Variant",
            key="model_variant",
            scope="DEFAULT",
            type_="cycle",
            default="re-use",
            options=["re-use", "re-use-laughter"],
            hints=[
                "Standard RE-USE F32 (removes noise, reverb, clipping, and laughter)",
                "RE-USE Laughter F32 (removes noise/reverb while preserving natural laughter)",
            ],
            group="Model Selection",
            extended_help=(
                "**NVIDIA NemotronLabs RE-USE Checkpoint (F32 GGUF)**\n\n"
                "Both variants are 9.6M-parameter exact F32 weights (~38.5 MB each, zero quantization loss). "
                "Changing variants evicts any mismatched warm worker on next reload or job."
            ),
        ),
        ConfigItem(
            label="CPU Threads (0 = Auto)",
            key="threads",
            scope="DEFAULT",
            type_="int",
            default=0,
            min_val=0,
            max_val=32,
            step=1,
            group="Worker Tuning",
            extended_help=(
                "**Worker Thread Count**\n\n"
                "Passed to `speech worker --threads N`. `0` lets `speech.cpp` pick automatically "
                "(used for CPU STFT/iSTFT and CPU fallback)."
            ),
        ),
        ConfigItem(
            label="Warmup on Worker Start",
            key="warmup",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Worker Tuning",
            extended_help=(
                "**Optional Startup Warmup**\n\n"
                "Disabled by default (`--no-warmup`) so single-file jobs avoid paying an extra throwaway pass "
                "before enhancement begins."
            ),
        ),
        ConfigItem(
            label="Apply & Reload Daemon",
            key="action_reload_compute",
            scope="DEFAULT",
            type_="action",
            default=f"{_CLI_CMD} --reload",
            group="Live Actions",
            extended_help=(
                "**Hot-Reload Config**\n\n"
                "Applies `config.json` edits to an idle daemon and immediately evicts any mismatched warm worker "
                "so a sleeping dGPU returns to D3."
            ),
        ),
        ConfigItem(
            label="Inspect GPUs & ICD State",
            key="action_gpus",
            scope="DEFAULT",
            type_="action",
            default=f"{_CLI_CMD} --gpus",
            group="Live Actions",
            extended_help=(
                "**Passive Hardware Inventory**\n\n"
                "Shows PCI GPUs, bound drivers, runtime D3 power state, ICD active/inactive state, "
                "and current resolved target without waking sleeping GPUs."
            ),
        ),
    ],
    # -------------------------------------------------------------------------
    # TAB 1: ENHANCEMENT & AUDIO
    # -------------------------------------------------------------------------
    1: [
        ConfigItem(
            label="Chunk Length (seconds)",
            key="chunk_size_in_seconds",
            scope="DEFAULT",
            type_="float",
            default=5.0,
            min_val=1.0,
            max_val=15.0,
            step=0.5,
            group="RE-USE Windowing & VRAM",
            extended_help=(
                "**Chunk Duration & VRAM Headroom**\n\n"
                "RE-USE processes audio in Hann-windowed overlapping chunks (`5.0 s` default).\n"
                "- **VRAM note:** `5.0 s` uses ~1.0 GiB VRAM at 16 kHz and ~2.2 GiB at 48 kHz — "
                "fitting comfortably on 4 GiB GPUs (e.g. RTX 3050 Ti).\n"
                "- Lower to `2.5`–`3.0 s` if running 48 kHz on tight 2 GiB VRAM GPUs or alongside heavy GPU apps."
            ),
        ),
        ConfigItem(
            label="Overlap Hop Portion",
            key="hop_length_portion",
            scope="DEFAULT",
            type_="float",
            default=0.5,
            min_val=0.25,
            max_val=1.0,
            step=0.05,
            group="RE-USE Windowing & VRAM",
            extended_help=(
                "**Chunk Step Ratio**\n\n"
                "Fraction of `chunk_size_in_seconds` advanced between consecutive chunks (`0.5` = 50% Hann overlap, "
                "matching official `inference_chunk.py`). Raising toward `1.0` speeds up enhancement at the cost "
                "of reduced boundary smoothing."
            ),
        ),
        ConfigItem(
            label="Bandwidth Extension (BWE Hz)",
            key="bwe_hz",
            scope="DEFAULT",
            type_="picker",
            default=0,
            options=_BWE_OPTIONS,
            hints=_BWE_HINTS,
            group="Sample Rate & Channels",
            extended_help=(
                "**Target Bandwidth Extension Rate**\n\n"
                "`0` preserves each file's native sample rate (clamped cleanly into `8000..48000 Hz`). "
                "Setting `48000` instructs RE-USE to resample and reconstruct missing high-frequency content."
            ),
        ),
        ConfigItem(
            label="Channel Mode",
            key="channel_mode",
            scope="DEFAULT",
            type_="cycle",
            default="preserve",
            options=["preserve", "mono"],
            hints=[
                "Enhance each channel independently to retain stereo/multi-channel layout",
                "Downmix to mono before enhancement (2x faster on stereo recordings)",
            ],
            group="Sample Rate & Channels",
            extended_help=(
                "**Multi-Channel Handling**\n\n"
                "`preserve` splits multi-channel audio, enhances each channel cleanly through RE-USE, and "
                "re-interleaves with exact sample alignment. `mono` downmixes first for faster processing."
            ),
        ),
        ConfigItem(
            label="Default Audio Output Format",
            key="output_format",
            scope="DEFAULT",
            type_="cycle",
            default="flac",
            options=["flac", "wav", "match"],
            hints=[
                "Lossless compressed FLAC (compact, matches upstream default)",
                "Uncompressed 16-bit PCM WAV",
                "Match source audio extension where supported (fallback: FLAC)",
            ],
            group="Output Files",
            extended_help=(
                "**Audio Output Container**\n\n"
                "Applies to audio-only inputs. Video inputs always stream-copy video (`-c:v copy`), "
                "subtitles, secondary audio tracks, and chapters while replacing only the primary audio track."
            ),
        ),
        ConfigItem(
            label="Output Filename Suffix",
            key="output_suffix",
            scope="DEFAULT",
            type_="string",
            default="_enhanced",
            group="Output Files",
            extended_help=(
                "**Auto-Naming Suffix**\n\n"
                "Appended before the extension when `-o` is omitted (e.g. `clip.wav` -> `clip_enhanced.flac`). "
                "Files already ending in this suffix are skipped during directory batch runs to avoid loops."
            ),
        ),
        ConfigItem(
            label="Overwrite Existing Outputs",
            key="overwrite",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Output Files",
            extended_help=(
                "**Output Clash Policy**\n\n"
                "When disabled, single-file `-o` refuses to clobber existing files and batch runs skip already "
                "enhanced outputs. In-place overwrites (`input == output`) are always refused."
            ),
        ),
    ],
    # -------------------------------------------------------------------------
    # TAB 2: DAEMON & INTEGRATION
    # -------------------------------------------------------------------------
    2: [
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
            extended_help=(
                "**Post-Job Warm Window**\n\n"
                "Keeps `speech worker` warm for back-to-back files, then evicts VRAM and exits the daemon "
                "completely so discrete GPUs return to PCI D3 `suspended`. Set `0` for instant eviction."
            ),
        ),
        ConfigItem(
            label="Job Timeout Floor (s)",
            key="job_timeout_seconds",
            scope="DEFAULT",
            type_="int",
            default=180,
            min_val=30,
            max_val=1800,
            step=30,
            group="Grace & D3 Power",
            extended_help=(
                "**Base Per-Channel Deadline**\n\n"
                "Minimum timeout ceiling (scaled upward automatically for long audio and CPU fallback) "
                "before declaring a hung worker."
            ),
        ),
        ConfigItem(
            label="Desktop Notifications",
            key="notifications",
            scope="DEFAULT",
            type_="bool",
            default=True,
            group="Wayland & PipeWire",
            extended_help=(
                "**Synchronous Wayland Alerts**\n\n"
                "Sends `notify-send` alerts when enhancement jobs finish, cancel, or encounter errors."
            ),
        ),
        ConfigItem(
            label="Auto-Play Clipboard & Record Outputs",
            key="auto_play",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Wayland & PipeWire",
            extended_help=(
                "**Automatic mpv Preview**\n\n"
                "When enabled, `--clipboard` and `--record` jobs open the enhanced output automatically in `mpv`."
            ),
        ),
        ConfigItem(
            label="PipeWire Capture Target",
            key="capture_target",
            scope="DEFAULT",
            type_="string",
            default="",
            group="Wayland & PipeWire",
            extended_help=(
                "**Optional Microphone Override (`--record`)**\n\n"
                "PipeWire source node name or serial for `dusky_enhance --record`. "
                "Leave empty to follow your system default microphone."
            ),
        ),
        ConfigItem(
            label="Show Live Status",
            key="action_status",
            scope="DEFAULT",
            type_="action",
            default=f"{_CLI_CMD} --status",
            group="Daemon Control",
            extended_help=(
                "**Passive Daemon & dGPU Status**\n\n"
                "Reports running state, active job progress, warm grace countdown, resolved target GPU, "
                "and passive PCI D3 runtime power status without spawning the daemon."
            ),
        ),
        ConfigItem(
            label="Unload VRAM & Worker Now",
            key="action_unload",
            scope="DEFAULT",
            type_="action",
            default=f"{_CLI_CMD} --unload",
            group="Daemon Control",
            extended_help=(
                "**Immediate VRAM Eviction**\n\n"
                "Stops the idle `speech worker` and exits the daemon immediately so the discrete GPU returns to D3."
            ),
        ),
        ConfigItem(
            label="Cancel Active / Queued Jobs",
            key="action_cancel",
            scope="DEFAULT",
            type_="action",
            default=f"{_CLI_CMD} --cancel",
            group="Daemon Control",
            extended_help=(
                "**Clean Chunk-Boundary Cancellation**\n\n"
                "Cancels any active and queued enhancement jobs cleanly while leaving partial files unlinked."
            ),
        ),
        ConfigItem(
            label="Follow Runtime Logs",
            key="action_logs",
            scope="DEFAULT",
            type_="action",
            default=f"{_CLI_CMD} --logs",
            group="Daemon Control",
            extended_help="**Tail Runtime Log**\n\nStreams `~/.local/state/dusky_enhance/runtime.log` live.",
        ),
        ConfigItem(
            label="Stop / Kill Daemon",
            key="action_kill",
            scope="DEFAULT",
            type_="action",
            default=f"{_CLI_CMD} --kill",
            group="Daemon Control",
            extended_help="**Force Stop**\n\nCancels any running job, evicts the worker, and exits the daemon.",
        ),
        ConfigItem(
            label="Verify Installation (Static)",
            key="action_verify",
            scope="DEFAULT",
            type_="action",
            default=f"{_VERIFY_CMD} static",
            group="Daemon Control",
            extended_help=(
                "**Static Diagnostics**\n\n"
                "Verifies Python 3.15 GIL, GPU-library isolation, GGUF SHA-256 checksums, "
                "direct CPU and Vulkan worker self-tests, and TUI schema integrity."
            ),
        ),
    ],
    # -------------------------------------------------------------------------
    # TAB 3: PRESETS
    # -------------------------------------------------------------------------
    3: _PRESET_ITEMS,
}


# =============================================================================
# 5. DIRECT EXECUTION HANDLER
# =============================================================================
if __name__ == "__main__":
    script_path = Path(__file__).resolve()
    main_router = _DUSKY_TUI_ROOT / "python" / "main" / "main.py"

    if main_router.exists():
        sys.exit(
            subprocess.run([sys.executable, str(main_router), str(script_path), *sys.argv[1:]]).returncode
        )
    print(f"[-] Error: Main Dusky TUI router not found at {main_router}", file=sys.stderr)
    sys.exit(1)
