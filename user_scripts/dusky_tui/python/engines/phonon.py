#!/usr/bin/env python3
"""
===============================================================================
DUSKY TUI: DUSKY PHONON TTS CONFIGURATION ENGINE
===============================================================================
Engine Type: "phonon" (alias: "dusky_phonon")
Target: ~/.config/dusky_phonon/config.toml (Python 3.15+)
===============================================================================
Inherits from TomlEngine, adding:
- Automatic segment-budget invariant preservation (max_segment_chars >= target)
- Virgin config.toml auto-creation matching dusky_main.py
- Zero-wake daemon liveness detection (systemd unit state + daemon.pid cmdline)
- Live Unix socket IPC hot-reload and status/GPU telemetry without waking idle units
===============================================================================
"""

lazy import json
import os
lazy import socket
lazy import subprocess
lazy from pathlib import Path
lazy from typing import Any

from python.engines.toml import TomlEngine

_DISPLAY_CLASSES = ("0x0300", "0x0302", "0x0380")
_NVIDIA_VENDOR = "0x10de"
_DELETE_SENTINELS = (None, "nil", "__DELETE__")
_INT_COERCE_PATHS = frozenset({("archive", "bit_depth")})


def _get_default_config_path() -> Path:
    if env_cfg := os.environ.get("DUSKY_PHONON_CONFIG"):
        return Path(os.path.expandvars(env_cfg)).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return (base / "dusky_phonon" / "config.toml").resolve()


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except TypeError, ValueError:
        return default


DEFAULT_CONFIG_TEMPLATE = """# Dusky Phonon TTS - configuration (TOML)
# Location: ~/.config/dusky_phonon/config.toml   (override with DUSKY_PHONON_CONFIG)
# Every key is optional; omitted keys use the built-in defaults shown here.
# Apply changes with:  dusky_phonon --reload   (or: systemctl --user restart dusky_phonon)

[engine]
model = "31m-en"           # 31m-en (Apache 2.0) | 40m-en (gated CC BY-NC 4.0) | local path | hf://...
quant = "q8"               # q8 (model.q8.gguf, default) | f32 (model.safetensors) | auto
device = "cpu"             # cpu (default, fast & 0W dGPU) | cuda (requires CUDA-built ptts) | auto
threads = 0                # 0 = auto min(4, available CPUs) via RAYON_NUM_THREADS
temperature = 0.3          # flow-matching sampling temperature (0.0 .. 2.0)
seed = 4242424242424242
models_dir = ""            # "" = <install dir>/models
voice_catalog_dir = ""     # "" = <models_dir>/voices (offline English catalog)
custom_voices_dir = ""     # "" = <models_dir>/custom_voices (*.safetensors auto-loaded)
cuda_lib_dir = ""          # "" = auto-detect /opt/cuda/lib64 when present
offline = false            # true = force HF_HUB_OFFLINE=1 (local checkpoints & voices only)
require_accelerator = false   # true = refuse CPU fallback if CUDA was requested
warmup = false             # false avoids adding a throwaway pass onto cold start latency
worker_start_timeout_s = 120.0
model_idle_timeout_s = 30.0   # terminate synthesis worker after idle seconds (0.0 = right after synthesis)

[engine.env]               # extra environment variables applied before ptts loads
# CUDA_VISIBLE_DEVICES = "0"

[voice]
name = "Zoey"              # English catalog voice name, "default", or custom voice stem
custom_file = ""           # optional explicit path to a custom .safetensors voice file
duration_delta = 0.0       # Phonon neural rate: -0.50 (faster) .. +0.50 (slower); keep within -0.30..+0.30
gain_db = 0.0              # optional output loudness boost (-12.0 .. +12.0 dB, -1 dBFS peak limited)

[text]
max_chars = 10000000       # 10M chars (~2,500 pages); 0 = unlimited
url_mode = "domain"        # domain | placeholder | omit
url_placeholder = "link"
emoji_mode = "strip"       # strip | name
read_code_blocks = false
strip_citations = true     # remove [12], [4, 5], [1-3], [^3] style markers
target_segment_chars = 350 # paragraph chunk target (ptts streams 80 ms frames immediately)
max_segment_chars = 600
min_segment_chars = 24
sentence_pause_ms = 140
paragraph_pause_ms = 380
trim_silence = true        # zero-latency leading-only silence gate

[playback]
mpv_binary = "mpv"
mpv_speed = 1.0            # pitch-preserving playback tempo via scaletempo2 (0.50 .. 2.00)
window = true              # show compact floating Wayland mpv window (space = pause, q = stop)
window_geometry = "420x96"
window_title = "Phonon TTS"
audio_device = ""          # mpv --audio-device (list with: mpv --audio-device=help)
audio_buffer_s = 0.15      # mpv audio output buffer in seconds (0.02 .. 2.0)
volume = 100
cache_max_mb = 512         # mpv demuxer cache: synthesis may run this far ahead of playback
use_user_mpv_config = true    # true loads ~/.config/mpv/ (set false for --no-config)
extra_args = []
prefetch_chunks = 32       # 80 ms PCM chunks buffered ahead of mpv (32 ~= 2.56 s)
write_stall_timeout_s = 0.0   # abort if mpv stops consuming audio for this long (0 = never)

[archive]
enabled = true
dir = ""                   # "" = /mnt/zram1/dusky_phonon (fallback: ~/.cache/dusky_phonon/audio)
max_files = 32
bit_depth = 16             # 16 | 24 (sets worker -> daemon -> mpv & WAV PCM bit depth)

[daemon]
socket_path = ""           # "" = $XDG_RUNTIME_DIR/dusky_phonon/control.sock
default_mode = "interrupt" # interrupt | enqueue
dedup_window_s = 2.0
max_queue = 8
process_idle_timeout_s = 30.0
exit_when_idle = true      # exit after idling: releases GPU contexts completely; socket relaunches on demand
desktop_notifications = true
request_timeout_s = 10.0
max_request_bytes = 67108864

[logging]
level = "INFO"             # DEBUG | INFO | WARNING | ERROR
file = ""                  # optional rotating log file (journald already captures stderr)
file_max_mb = 5
"""


class PhononEngine(TomlEngine):
    """
    Dusky Phonon Neural TTS Configuration Engine.

    Features:
    - Pure TOML backend with atomic disk commits and mtime conflict detection.
    - Automatic segment-budget invariant preservation (max_segment_chars >= target).
    - Integer coercion for integer-valued cycle controls (e.g. archive.bit_depth).
    - Zero-wake liveness check via systemd state + daemon.pid cmdline (never cold-boots idle socket units).
    - Live Unix socket IPC hot-reload and status / GPU D3cold telemetry.
    """

    def __init__(self, config_path: str = "") -> None:
        target = (
            Path(os.path.expandvars(config_path)).expanduser().resolve()
            if config_path
            else _get_default_config_path()
        )
        super().__init__(config_path=str(target))

    @staticmethod
    def _split_path(scope: str, key: str) -> tuple[str, ...]:
        parts: list[str] = []
        if scope and scope != "DEFAULT":
            parts.extend(scope.split("/") if "/" in scope else scope.split("."))
        parts.extend(key.split("/") if "/" in key else key.split("."))
        return tuple(p for p in parts if p)

    def _cached(self, section: str, key: str, default: Any = None) -> Any:
        with self._lock:
            dot = f"{section}.{key}"
            if dot in self.cache:
                return self.cache[dot]
            slash = f"{section}/{key}"
            if slash in self.cache:
                return self.cache[slash]
            return default

    def _ensure_virgin_config(self) -> None:
        """Atomically auto-creates the default config.toml if it does not exist."""
        if self.config_path.exists():
            return
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            with self.config_path.open("x", encoding="utf-8") as fh:
                fh.write(DEFAULT_CONFIG_TEMPLATE)
        except FileExistsError:
            pass
        except OSError as exc:
            print(f"[PhononEngine] Warning: Could not create virgin config: {exc}")

    def _socket_path(self) -> Path:
        configured = self._cached("daemon", "socket_path")
        value = os.environ.get("DUSKY_PHONON_SOCKET") or configured
        if value:
            return Path(os.path.expandvars(str(value))).expanduser()
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        return Path(runtime) / "dusky_phonon" / "control.sock"

    @staticmethod
    def _daemon_pid(sock_path: Path) -> int | None:
        """Zero-wake kernel check: returns daemon PID iff daemon.pid points to a live dusky_main.py daemon."""
        pid_file = sock_path.with_name("daemon.pid")
        try:
            raw = pid_file.read_text(encoding="ascii").strip()
            pid = int(raw)
        except OSError, ValueError:
            return None
        if pid <= 0:
            return None
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            return None
        has_main = any(arg.endswith(b"dusky_main.py") for arg in cmdline)
        has_daemon = b"daemon" in cmdline
        return pid if (has_main and has_daemon) else None

    @staticmethod
    def _systemd_states() -> tuple[str, str]:
        try:
            res = subprocess.run(
                ["systemctl", "--user", "is-active", "dusky_phonon.service", "dusky_phonon.socket"],
                capture_output=True,
                text=True,
                timeout=0.8,
            )
            lines = res.stdout.splitlines()
            svc = lines[0].strip() if len(lines) >= 1 else ""
            sock = lines[1].strip() if len(lines) >= 2 else ""
            return svc, sock
        except OSError, subprocess.SubprocessError:
            return "", ""

    @staticmethod
    def _uds_request(sock_path: Path, payload: dict[str, Any], timeout: float = 0.8) -> dict[str, Any] | None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(str(sock_path))
                sock.sendall(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
                sock.shutdown(socket.SHUT_WR)
                with sock.makefile("rb") as stream:
                    line = stream.readline(65536)
                if not line:
                    return None
                reply = json.loads(line)
                return reply if isinstance(reply, dict) else None
        except OSError, ValueError, TimeoutError:
            return None

    def _trigger_reload(self) -> tuple[bool, dict[str, Any] | None]:
        """Hot-reloads the daemon over UDS ONLY if it is already running (zero-wake)."""
        sock_path = self._socket_path()
        running = self._daemon_pid(sock_path) is not None
        if not running:
            svc_state, _ = self._systemd_states()
            running = svc_state == "active" and sock_path.exists()
        if not running:
            return False, None
        return True, self._uds_request(sock_path, {"cmd": "reload", "client": "tui"}, timeout=2.5)

    @staticmethod
    def _gpu_power_state(device_mode: str) -> str:
        if device_mode == "cpu":
            return "Not used (CPU)"
        drm_root = Path("/sys/class/drm")
        if not drm_root.is_dir():
            return "Unknown"
        cards = [
            dev for dev in drm_root.glob("card[0-9]*/device")
            if dev.parent.name.startswith("card") and dev.parent.name[4:].isdigit()
        ]
        cards.sort(key=lambda dev: int(dev.parent.name[4:]))
        states: list[str] = []
        for device in cards:
            card_name = device.parent.name
            try:
                pci_class = (device / "class").read_text().strip().lower()
                if not pci_class.startswith(_DISPLAY_CLASSES):
                    continue
                if (device / "vendor").read_text().strip().lower() != _NVIDIA_VENDOR:
                    continue
                power = (device / "power_state").read_text().strip()
                states.append(f"{card_name}: {power}")
            except OSError:
                continue
        return "; ".join(states) or "No NVIDIA dGPU"

    def _refresh_runtime_telemetry(self) -> None:
        """Populates zero-wake daemon status and GPU power telemetry in self.cache."""
        sock_path = self._socket_path()
        pid = self._daemon_pid(sock_path)
        is_running = False
        status_str = "STOPPED"

        if pid is not None:
            is_running = True
            st = self._uds_request(sock_path, {"cmd": "status", "client": "tui"}, timeout=0.35)
            if st and st.get("ok"):
                live_pid = st.get("pid") or pid
                eng = st.get("engine") if isinstance(st.get("engine"), dict) else {}
                mode = eng.get("active_device") if eng.get("loaded") else "idle"
                status_str = f"RUNNING (PID {live_pid} · {mode})"
            else:
                status_str = f"RUNNING (PID {pid})"
        else:
            svc_state, sock_state = self._systemd_states()
            if svc_state == "active":
                is_running = True
                status_str = "RUNNING (systemd)"
            elif svc_state == "activating":
                is_running = True
                status_str = "STARTING (systemd)"
            elif svc_state == "failed":
                status_str = "FAILED (systemd)"
            elif sock_state == "active":
                status_str = "STANDBY (Socket)"

        device_mode = str(self._cached("engine", "device", "cpu"))
        gpu_state = self._gpu_power_state(device_mode)

        with self._lock:
            self.cache["daemon.status"] = status_str
            self.cache["daemon/status"] = status_str
            self.cache["daemon.is_running"] = is_running
            self.cache["daemon/is_running"] = is_running
            self.cache["daemon.gpu_power_state"] = gpu_state
            self.cache["daemon/gpu_power_state"] = gpu_state

    def load_state(self) -> dict[str, Any]:
        self._ensure_virgin_config()
        super().load_state()
        self._refresh_runtime_telemetry()
        return self.cache

    def write_batch(self, changes: list[tuple[str, str, str, str]]) -> tuple[bool, str, str]:
        if not changes:
            return True, "No changes.", ""

        target_seg = _as_int(self._cached("text", "target_segment_chars", 350), 350)
        max_seg = _as_int(self._cached("text", "max_segment_chars", 600), 600)
        current_custom_file = str(self._cached("voice", "custom_file", "") or "").strip()

        edited_target = False
        edited_max = False
        edited_voice_name = False
        edited_custom_file = False
        new_custom_file = current_custom_file

        updated_changes: list[tuple[str, str, Any, str]] = []
        for key, scope, val, itype in changes:
            path = self._split_path(scope, key)
            # Coerce integer-typed cycle controls so TomlEngine writes TOML ints, not strings
            if path in _INT_COERCE_PATHS and val not in _DELETE_SENTINELS:
                itype = "int"

            if path == ("text", "target_segment_chars"):
                target_seg = 350 if val in _DELETE_SENTINELS else _as_int(val, target_seg)
                edited_target = True
            elif path == ("text", "max_segment_chars"):
                max_seg = 600 if val in _DELETE_SENTINELS else _as_int(val, max_seg)
                edited_max = True
            elif path == ("voice", "name"):
                edited_voice_name = True
            elif path == ("voice", "custom_file"):
                edited_custom_file = True
                new_custom_file = "" if val in _DELETE_SENTINELS else str(val).strip()

            updated_changes.append((key, scope, val, itype))

        notes: list[str] = []

        # Preserve dusky_main.py invariant: max_segment_chars >= target_segment_chars
        if (edited_target or edited_max) and max_seg < target_seg:
            if edited_max and not edited_target:
                updated_changes = [
                    c for c in updated_changes
                    if self._split_path(c[1], c[0]) != ("text", "target_segment_chars")
                ]
                updated_changes.append(("target_segment_chars", "text", str(max_seg), "int"))
                notes.append(f"clamped target_segment_chars={max_seg}")
            else:
                updated_changes = [
                    c for c in updated_changes
                    if self._split_path(c[1], c[0]) != ("text", "max_segment_chars")
                ]
                updated_changes.append(("max_segment_chars", "text", str(target_seg), "int"))
                notes.append(f"clamped max_segment_chars={target_seg}")

        ok, msg, debug = super().write_batch(updated_changes)
        if not ok:
            return ok, msg, debug

        if edited_voice_name and not edited_custom_file and current_custom_file:
            notes.append("Note: voice.custom_file is set and overrides voice.name")
        if edited_custom_file and new_custom_file:
            resolved_custom = Path(os.path.expandvars(new_custom_file)).expanduser()
            if not resolved_custom.is_file():
                notes.append(f"Warning: custom_file not found ({resolved_custom})")

        was_running, reply = self._trigger_reload()
        self._refresh_runtime_telemetry()

        if not was_running:
            reload_note = "Saved; applies on next start"
        elif reply is None:
            reload_note = "Saved; daemon reload failed or timed out"
        elif not reply.get("ok"):
            reload_note = f"Saved; reload error: {reply.get('error', 'unknown')}"
        elif reply.get("engine_changed"):
            reload_note = "Daemon reloaded; engine updated"
        else:
            reload_note = "Daemon hot-reloaded"

        suffix = "; ".join([reload_note, *notes])
        return True, f"{msg} ({suffix})", debug
