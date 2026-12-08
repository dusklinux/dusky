#!/usr/bin/env python3
# =============================================================================
#  dusky_main.py - Dusky Phonon TTS  (daemon + control client, single file)
#  Target: Arch Linux rolling (2026+), Wayland/Hyprland, CPython 3.14+/3.15+,
#          uv-managed virtualenv ($HOME/contained_apps/uv/dusky_phonon).
#  Engine: Gradium Phonon via ptts >= 0.7.1 (gradium-ai/xn-ptts), English only.
#  License: MIT
# =============================================================================
"""
Dusky Phonon TTS v1.0

Process model
-------------
* One asyncio event loop owns ALL mutable state (jobs, player, timers, sockets)
  and stays pure-stdlib (zero numpy/ptts imports in the daemon or control
  client processes).
* A separate synthesis process (`synth-worker`) owns `ptts` and `numpy`. It
  streams 24 kHz mono 80 ms frames natively via `tts.stream()`, applies
  leading-only silence gating, 3 ms half-cosine de-click fades, optional
  -1 dBFS peak-limited gain, and quantizes once into s16le or s24le PCM.
* Framing protocol over worker stdout: zero or more `{"type": "chunk"}`
  frames carrying raw PCM bytes followed unconditionally by `{"type": "done"}`.
  Interrupting an active stream writes a 4-byte `req_id` to `--abort-fd` while
  the daemon actively drains remaining frames until `done`, preventing pipe
  deadlocks and exiting `with tts.stream(...)` cleanly while keeping the worker
  and its primed voice KV cache warm. Unloading or idle exit terminates the
  worker process completely (releasing RAM/VRAM and CUDA driver contexts for
  0-Watt laptop dGPU D3cold sleep).
* mpv is a per-utterance Wayland child process started concurrently with
  first-frame synthesis: raw s16le/s24le PCM streams over stdin, while
  pause/quit/property observation runs over a socketpair (`--input-ipc-client`).
* Control plane: newline-delimited JSON over a Unix domain socket inside
  XDG_RUNTIME_DIR with systemd socket activation (`sd_listen_fds`).

A SyntaxError on import means the interpreter is older than 3.14: PEP 758
unparenthesized `except` clauses and PEP 695 `type` aliases are used directly.
"""

import argparse
import asyncio
import contextlib
import dataclasses
import fcntl
import gc
import hashlib
import html
import inspect
import json
import logging
import logging.handlers
import math
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unicodedata
import warnings
import wave
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Final, NoReturn, get_args, get_origin, get_type_hints
from urllib.parse import urlsplit

type JsonDict = dict[str, Any]

VERSION: Final = "1.0.0"
PROTOCOL: Final = 1
APP_NAME: Final = "dusky_phonon"
APP_TITLE: Final = "Dusky Phonon"
APP_DIR: Final = Path(__file__).resolve().parent

SAMPLE_RATE: Final = 24_000
FRAME_SAMPLES: Final = 1_920            # 80 ms @ 24 kHz (12.5 Hz Mimi frame rate)
FADE_SAMPLES: Final = 72                # 3 ms half-cosine fade-in / fade-out
UNITY_LIMITER_THRESHOLD: Final = 0.94406088  # -0.5 dBFS transparent safety knee at unity gain
UNITY_LIMITER_CEILING: Final = 0.98855309    # -0.1 dBFS soft safety ceiling at unity gain
LIMITER_THRESHOLD: Final = 0.70794578   # -3 dBFS linear knee; soft-limits above up to -1 dBFS
LIMITER_CEILING: Final = 0.89125094     # -1 dBFS peak ceiling for non-zero gain_db
SILENCE_THRESHOLD: Final = 3.16227766e-3  # -50 dBFS leading-frame silence gate
MAX_TRIM_FRAMES: Final = 12             # cap leading trim (~0.96 s) to protect quiet speech
MPV_FLUSH_SILENCE_MS: Final = 80        # trailing silence written to mpv only before stdin EOF
ARCHIVE_COALESCE_BYTES: Final = 65_536

TERMINAL_EVENTS: Final = frozenset({"finished", "cancelled", "error", "deduplicated"})
CLIENT_ENV_KEYS: Final = (
    "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "DBUS_SESSION_BUS_ADDRESS",
    "PULSE_SERVER", "PIPEWIRE_REMOTE", "PIPEWIRE_RUNTIME_DIR",
)
MODEL_ALIASES: Final[dict[str, tuple[str, str]]] = {
    "31m-en": ("phonon_31m_en", "hf://gradium/phonon-31m-en"),
    "40m-en": ("phonon_40m_en", "hf://gradium/phonon-40m-en"),
}
DEFAULT_CUDA_LIB_DIRS: Final = (
    "/opt/cuda/lib64",
    "/opt/cuda/targets/x86_64-linux/lib",
)

log = logging.getLogger("dusky_phonon")


def sample_width_for(bit_depth: int) -> int:
    return 3 if bit_depth == 24 else 2


def pcm_format_for(bit_depth: int) -> str:
    return "s24le" if bit_depth == 24 else "s16le"


# =============================================================================
#  Errors
# =============================================================================
class DuskyError(Exception):
    """Base class for user-facing errors (message is safe to show verbatim)."""


class ConfigError(DuskyError):
    pass


class EngineError(DuskyError):
    pass


class InferenceError(EngineError):
    """The model returned unusable audio."""


class VoiceError(DuskyError):
    pass


class PlayerClosed(DuskyError):
    """mpv went away (user closed the window / pressed q)."""


class PlayerError(DuskyError):
    """mpv failed (no audio device, bad option, ...)."""


class ClientError(DuskyError):
    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# =============================================================================
#  XDG paths (runtime-discovered; zero hardcoded usernames or home directories)
# =============================================================================
def xdg_runtime_dir() -> Path:
    if value := os.environ.get("XDG_RUNTIME_DIR"):
        return Path(value)
    return Path(f"/run/user/{os.getuid()}")


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def xdg_cache_home() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def default_socket_path() -> Path:
    if value := os.environ.get("DUSKY_PHONON_SOCKET"):
        return Path(os.path.expandvars(value)).expanduser()
    return xdg_runtime_dir() / APP_NAME / "control.sock"


def default_config_path() -> Path:
    if value := os.environ.get("DUSKY_PHONON_CONFIG"):
        return Path(os.path.expandvars(value)).expanduser()
    return xdg_config_home() / APP_NAME / "config.toml"


# =============================================================================
#  Configuration (TOML -> frozen dataclasses; unknown keys are hard errors)
# =============================================================================
@dataclass(slots=True, frozen=True, kw_only=True)
class EngineConfig:
    model: str = "31m-en"                  # 31m-en | 40m-en | local path | hf://...
    quant: str = "q8"                      # q8 | f32 | auto
    device: str = "cpu"                    # cpu | cuda | auto
    threads: int = 0                       # 0 = auto min(4, available CPUs) via RAYON_NUM_THREADS
    temperature: float = 0.3
    seed: int = 4242424242424242
    models_dir: str = ""
    voice_catalog_dir: str = ""
    custom_voices_dir: str = ""
    cuda_lib_dir: str = ""
    offline: bool = False
    require_accelerator: bool = False
    warmup: bool = False
    worker_start_timeout_s: float = 120.0
    model_idle_timeout_s: float = 30.0
    env: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True, frozen=True, kw_only=True)
class VoiceConfig:
    name: str = "Zoey"                     # English catalog name, "default", or custom stem
    custom_file: str = ""                  # optional explicit .safetensors voice path
    duration_delta: float = 0.0            # Phonon neural rate: -0.5 (faster) .. +0.5 (slower)
    gain_db: float = 0.0                   # optional output gain (-12.0 .. +12.0 dB, -1 dBFS limited)


@dataclass(slots=True, frozen=True, kw_only=True)
class TextConfig:
    max_chars: int = 10_000_000            # 10 million chars (~2,500 pages); 0 = unlimited
    url_mode: str = "domain"               # domain | placeholder | omit
    url_placeholder: str = "link"
    emoji_mode: str = "strip"              # strip | name
    read_code_blocks: bool = False
    strip_citations: bool = True
    target_segment_chars: int = 350
    max_segment_chars: int = 600
    min_segment_chars: int = 24
    sentence_pause_ms: int = 140
    paragraph_pause_ms: int = 380
    trim_silence: bool = True


@dataclass(slots=True, frozen=True, kw_only=True)
class PlaybackConfig:
    mpv_binary: str = "mpv"
    mpv_speed: float = 1.0                 # pitch-preserving scaletempo2 (0.5 .. 2.0)
    window: bool = True
    window_geometry: str = "420x96"
    window_title: str = "Phonon TTS"
    audio_device: str = ""
    audio_buffer_s: float = 0.15           # mpv --audio-buffer (seconds)
    volume: int = 100
    cache_max_mb: int = 512
    use_user_mpv_config: bool = True
    extra_args: tuple[str, ...] = ()
    prefetch_chunks: int = 32              # 32 x 80 ms ~= 2.56 s buffered ahead
    write_stall_timeout_s: float = 0.0


@dataclass(slots=True, frozen=True, kw_only=True)
class ArchiveConfig:
    enabled: bool = True
    dir: str = ""
    max_files: int = 32
    bit_depth: int = 16


@dataclass(slots=True, frozen=True, kw_only=True)
class DaemonConfig:
    socket_path: str = ""
    default_mode: str = "interrupt"        # interrupt | enqueue
    dedup_window_s: float = 2.0
    max_queue: int = 8
    process_idle_timeout_s: float = 30.0
    exit_when_idle: bool = True
    desktop_notifications: bool = True
    request_timeout_s: float = 10.0
    max_request_bytes: int = 64 * 1024 * 1024


@dataclass(slots=True, frozen=True, kw_only=True)
class LoggingConfig:
    level: str = "INFO"
    file: str = ""
    file_max_mb: int = 5


@dataclass(slots=True, frozen=True, kw_only=True)
class Config:
    engine: EngineConfig = field(default_factory=EngineConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    text: TextConfig = field(default_factory=TextConfig)
    playback: PlaybackConfig = field(default_factory=PlaybackConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)


_SECTIONS: Final[dict[str, type]] = {
    "engine": EngineConfig, "voice": VoiceConfig, "text": TextConfig, "playback": PlaybackConfig,
    "archive": ArchiveConfig, "daemon": DaemonConfig, "logging": LoggingConfig,
}
_CHOICES: Final[dict[tuple[str, str], tuple[Any, ...]]] = {
    ("engine", "quant"): ("q8", "f32", "auto"),
    ("engine", "device"): ("cpu", "cuda", "auto"),
    ("text", "url_mode"): ("domain", "placeholder", "omit"),
    ("text", "emoji_mode"): ("strip", "name"),
    ("archive", "bit_depth"): (16, 24),
    ("daemon", "default_mode"): ("interrupt", "enqueue"),
    ("logging", "level"): ("DEBUG", "INFO", "WARNING", "ERROR"),
}
_SIGNED_FIELDS: Final = frozenset({
    ("voice", "duration_delta"),
    ("voice", "gain_db"),
})

DEFAULT_CONFIG_TOML: Final = """# Dusky Phonon TTS - configuration (TOML)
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


def _build_section(cls: type, data: JsonDict, where: str) -> Any:
    valid = {f.name: f for f in fields(cls)}
    hints = get_type_hints(cls)
    kwargs: JsonDict = {}
    for key, value in data.items():
        if key not in valid:
            raise ConfigError(f"{where}: unknown key '{key}' (valid keys: {', '.join(sorted(valid))})")
        if isinstance(value, list):
            value = tuple(value)
        hint = hints[key]
        origin = get_origin(hint)
        expected = origin or hint
        if expected is float:
            valid_type = type(value) in (int, float) and math.isfinite(value)
            if valid_type:
                value = float(value)
        elif expected is int:
            valid_type = type(value) is int
        else:
            valid_type = isinstance(value, expected)
        if not valid_type:
            raise ConfigError(f"{where}: {key} must be {expected.__name__}")
        if origin is tuple:
            element_type = get_args(hint)[0]
            if not all(isinstance(v, element_type) for v in value):
                raise ConfigError(f"{where}: {key} must contain {element_type.__name__} values")
        if origin is dict and not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            raise ConfigError(f"{where}: {key} must map strings to strings")
        kwargs[key] = value
    try:
        return cls(**kwargs)
    except TypeError as exc:
        raise ConfigError(f"{where}: {exc}") from exc


def _validate(cfg: Config) -> None:
    for section in fields(cfg):
        obj = getattr(cfg, section.name)
        for f in fields(obj):
            value = getattr(obj, f.name)
            if type(value) in (int, float):
                if not math.isfinite(value):
                    raise ConfigError(f"[{section.name}] {f.name} must be finite")
                if (section.name, f.name) not in _SIGNED_FIELDS and value < 0:
                    raise ConfigError(f"[{section.name}] {f.name} must be >= 0")
    for (section, key), allowed in _CHOICES.items():
        value = getattr(getattr(cfg, section), key)
        if value not in allowed:
            raise ConfigError(f"[{section}] {key} = {value!r} is invalid (allowed: {allowed})")
    if not cfg.engine.model.strip():
        raise ConfigError("[engine] model must not be empty")
    if not 0.0 <= cfg.engine.temperature <= 2.0:
        raise ConfigError("[engine] temperature must be within 0.0 .. 2.0")
    if cfg.engine.worker_start_timeout_s <= 0 or cfg.daemon.request_timeout_s <= 0:
        raise ConfigError("worker_start_timeout_s and request_timeout_s must be > 0")
    if not cfg.voice.name.strip() and not cfg.voice.custom_file.strip():
        raise ConfigError("[voice] name or custom_file must be set")
    if not -0.5 <= cfg.voice.duration_delta <= 0.5:
        raise ConfigError("[voice] duration_delta must be within -0.5 .. 0.5")
    if not -12.0 <= cfg.voice.gain_db <= 12.0:
        raise ConfigError("[voice] gain_db must be within -12.0 .. 12.0")
    for key in ("target_segment_chars", "max_segment_chars"):
        if getattr(cfg.text, key) < 3:
            raise ConfigError(f"[text] {key} must be >= 3")
    if cfg.text.max_segment_chars < cfg.text.target_segment_chars:
        raise ConfigError("[text] max_segment_chars must be >= target_segment_chars")
    if not 0.5 <= cfg.playback.mpv_speed <= 2.0:
        raise ConfigError("[playback] mpv_speed must be within 0.5 .. 2.0")
    if not 0.02 <= cfg.playback.audio_buffer_s <= 2.0:
        raise ConfigError("[playback] audio_buffer_s must be within 0.02 .. 2.0")
    if cfg.playback.volume > 1000:
        raise ConfigError("[playback] volume must be within 0 .. 1000")
    if cfg.playback.prefetch_chunks < 1 or cfg.daemon.max_queue < 1:
        raise ConfigError("[playback] prefetch_chunks and [daemon] max_queue must be >= 1")
    if cfg.daemon.max_request_bytes < 1024 or cfg.playback.cache_max_mb < 1:
        raise ConfigError("max_request_bytes must be >= 1024 and cache_max_mb must be >= 1")


def load_config(path: Path) -> Config:
    """Defaults <- TOML file <- DUSKY_PHONON_* environment overrides."""
    data: JsonDict = {}
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError) as exc:
            raise ConfigError(f"{path}: {exc}") from exc

    sections: JsonDict = {}
    for name, value in data.items():
        if name not in _SECTIONS:
            raise ConfigError(f"{path}: unknown section [{name}] (valid: {', '.join(_SECTIONS)})")
        if not isinstance(value, dict):
            raise ConfigError(f"{path}: [{name}] must be a table")
        sections[name] = _build_section(_SECTIONS[name], value, f"{path} [{name}]")
    cfg = Config(**sections)

    env = os.environ
    if v := env.get("DUSKY_PHONON_MODEL"):
        cfg = dataclasses.replace(cfg, engine=dataclasses.replace(cfg.engine, model=v))
    if v := env.get("DUSKY_PHONON_QUANT"):
        cfg = dataclasses.replace(cfg, engine=dataclasses.replace(cfg.engine, quant=v))
    if v := env.get("DUSKY_PHONON_DEVICE"):
        cfg = dataclasses.replace(cfg, engine=dataclasses.replace(cfg.engine, device=v))
    if v := env.get("DUSKY_PHONON_VOICE"):
        cfg = dataclasses.replace(cfg, voice=dataclasses.replace(cfg.voice, name=v))
    if v := env.get("DUSKY_PHONON_DURATION_DELTA"):
        try:
            cfg = dataclasses.replace(cfg, voice=dataclasses.replace(cfg.voice, duration_delta=float(v)))
        except ValueError as exc:
            raise ConfigError(f"DUSKY_PHONON_DURATION_DELTA={v!r} is not a number") from exc
    if v := env.get("DUSKY_PHONON_MPV_SPEED"):
        try:
            cfg = dataclasses.replace(cfg, playback=dataclasses.replace(cfg.playback, mpv_speed=float(v)))
        except ValueError as exc:
            raise ConfigError(f"DUSKY_PHONON_MPV_SPEED={v!r} is not a number") from exc
    if v := env.get("DUSKY_PHONON_LOG_LEVEL"):
        cfg = dataclasses.replace(cfg, logging=dataclasses.replace(cfg.logging, level=v.upper()))
    _validate(cfg)
    return cfg


@dataclass(slots=True, frozen=True)
class Paths:
    config_file: Path
    socket: Path
    lock: Path
    models_dir: Path
    voice_catalog_dir: Path
    custom_voices_dir: Path
    archive_dir: Path
    cache_dir: Path


def default_archive_dir(cache: Path) -> Path:
    """Prefer /mnt/zram1/dusky_phonon when mounted and writable, else ~/.cache/dusky_phonon/audio."""
    zram_root = Path("/mnt/zram1")
    if zram_root.is_dir() and os.access(zram_root, os.W_OK | os.X_OK):
        return zram_root / APP_NAME
    return cache / "audio"


def _expand_path(value: str) -> Path:
    return Path(os.path.expandvars(value)).expanduser()


def resolve_paths(cfg: Config, config_file: Path, socket_override: str | None = None) -> Paths:
    models_dir = _expand_path(cfg.engine.models_dir) if cfg.engine.models_dir else APP_DIR / "models"
    voice_catalog_dir = (
        _expand_path(cfg.engine.voice_catalog_dir) if cfg.engine.voice_catalog_dir else models_dir / "voices"
    )
    custom_voices_dir = (
        _expand_path(cfg.engine.custom_voices_dir) if cfg.engine.custom_voices_dir else models_dir / "custom_voices"
    )
    cache = xdg_cache_home() / APP_NAME
    sock = _expand_path(socket_override) if socket_override else (
        _expand_path(cfg.daemon.socket_path) if cfg.daemon.socket_path else default_socket_path()
    )
    archive_dir = _expand_path(cfg.archive.dir) if cfg.archive.dir else default_archive_dir(cache)
    return Paths(
        config_file=config_file,
        socket=sock,
        lock=sock.with_name("daemon.lock"),
        models_dir=models_dir,
        voice_catalog_dir=voice_catalog_dir,
        custom_voices_dir=custom_voices_dir,
        archive_dir=archive_dir,
        cache_dir=cache,
    )


def setup_logging(cfg: LoggingConfig, level_override: str | None = None) -> None:
    level = (level_override or cfg.level).upper()
    under_journal = "JOURNAL_STREAM" in os.environ
    fmt = "%(levelname)s %(name)s: %(message)s" if under_journal else "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if cfg.file:
        path = _expand_path(cfg.file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            path, maxBytes=max(1, cfg.file_max_mb) * 1024 * 1024, backupCount=2, encoding="utf-8"
        ))
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        name = args.thread.name if args.thread else "?"
        log.critical("uncaught exception in thread %s", name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = _thread_hook


# =============================================================================
#  sd_notify (Type=notify) - zero external dependencies
# =============================================================================
def sd_notify(state: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(state.encode())
    except OSError as exc:
        log.debug("sd_notify failed: %s", exc)


# =============================================================================
#  Text normalisation (document structure cleanup; linguistic expansion is
#  delegated to ptts's native Rust `lang="en"` normalizer)
# =============================================================================
_ZERO_WIDTH: Final = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
_TYPOGRAPHY: Final = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u00ab": '"', "\u00bb": '"',
    "\u2013": "-", "\u2014": ", ", "\u2015": ", ", "\u2212": "-", "\u2026": "...",
    "\u00a0": " ", "\u2009": " ", "\u202f": " ", "\u3000": " ", "\t": " ",
})
_KEEP_CHARS: Final = frozenset(".,!?;:'\"()-/%&+=@<>~#\u00b0$€£¥")
_UNICODE_SYMBOLS_EN: Final = {
    "\u00d7": " times ", "\u00f7": " divided by ", "\u00b1": " plus or minus ",
    "\u2248": " approximately ", "\u2265": " greater than or equal to ",
    "\u2264": " less than or equal to ", "\u2260": " not equal to ",
    "\u2192": " to ", "\u2190": " from ", "\u221e": " infinity ",
    "\u2122": " trademark ", "\u00a9": " copyright ", "\u00ae": " registered ",
}

_HTML_TAG_NAMES: Final = (
    "a|abbr|address|article|aside|audio|b|bdi|bdo|blockquote|body|br|button|caption|cite|code|"
    "col|colgroup|data|dd|del|details|dfn|dialog|div|dl|dt|em|figcaption|figure|footer|form|"
    "h[1-6]|head|header|hr|html|i|iframe|img|input|ins|kbd|label|legend|li|link|main|mark|meta|"
    "nav|noscript|ol|option|p|picture|pre|q|rp|rt|ruby|s|samp|script|section|select|small|source|"
    "span|strong|style|sub|summary|sup|svg|table|tbody|td|template|textarea|tfoot|th|thead|time|"
    "title|tr|u|ul|var|video|wbr"
)

_RE_FENCE_LINE = re.compile(r"^[ \t]{0,3}(\x60{3,}|~{3,})([^\n]*)$")
_RE_INLINE_CODE = re.compile(r"\x60([^\x60\n]{1,300})\x60")
_RE_IMAGE = re.compile(r"!\[([^\[\]]*)\]\([^)]*\)")
_RE_LINK = re.compile(r"\[([^\[\]]+)\]\((?:[^)\s]+)(?:\s+\"[^\"]*\")?\)")
_RE_REF_LINK = re.compile(r"\[([^\[\]]+)\]\[[^\[\]]*\]")
_RE_AUTOLINK = re.compile(r"<(https?://[^>\s]+)>")
_RE_HTML_TAG = re.compile(
    rf"<!--[\s\S]{{0,2000}}?-->|"
    rf"</[A-Za-z][A-Za-z0-9:-]*\s*>|"
    rf"<(?:{_HTML_TAG_NAMES})\b[^<>]{{0,160}}>|"
    rf"<[A-Za-z][A-Za-z0-9:-]*\s+[A-Za-z_:][A-Za-z0-9_.:-]*\s*=[^<>]{{0,160}}>|"
    rf"<[A-Za-z][A-Za-z0-9:-]*\s*/>",
    re.I,
)
_RE_HEADER = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t#]*$", re.M)
_RE_HR = re.compile(r"^[ \t]{0,3}(?:(?:[-*_=])[ \t]*){3,}$", re.M)
_RE_BLOCKQUOTE = re.compile(r"^[ \t]{0,3}(?:>[ \t]?)+", re.M)
_RE_BULLET = re.compile(r"^[ \t]*(?:[-*+\u2022\u2023\u25e6\u2043\u2219\u25aa\u25cf]|\d{1,3}[.)]|\(\d{1,3}\))[ \t]+(?=\S)")
_RE_TASK = re.compile(r"^\[[ xX]\][ \t]+")
_RE_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.S)
_RE_EMPH = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])|(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")
_RE_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.S)
_RE_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$", re.M)
_RE_TABLE_ROW = re.compile(r"^[ \t]*\|(.+)\|[ \t]*$", re.M)
_RE_CITATION = re.compile(r"\[\^?\d{1,3}(?:\s*[-–,]\s*\d{1,3})*\]")
_RE_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+", re.I)
_RE_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_RE_SPACES = re.compile(r"[ \t]+")
_RE_SLUG = re.compile(r"[^\w\s-]")

_RE_HTML_STRIP_BLOCK = re.compile(r"<(style|script|head)\b[^>]*>[\s\S]*?</\1>", re.I)
_RE_HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")
_RE_HTML_PARA_BREAK = re.compile(
    r"</?(?:p|div|section|article|aside|header|footer|main|nav|blockquote|pre|h[1-6]|hr)\b[^>]*>", re.I
)
_RE_HTML_LINE_BREAK = re.compile(r"<(?:br|/li|/tr|/dt|/dd)\b[^>]*>", re.I)
_RE_HTML_CELL_BREAK = re.compile(r"</t[dh]\b[^>]*>", re.I)
_RE_ANY_TAG = re.compile(r"<[^>]+>")
_RE_PDF_MID_FORMFEED = re.compile(r"(?<![.!?:;\n])\s*\x0c\s*(?=[a-z0-9,(])")


def _url_replacement(match: re.Match[str], cfg: TextConfig) -> str:
    url = match.group(0)
    tail = ""
    while url and url[-1] in ".,;:!?":
        tail = url[-1] + tail
        url = url[:-1]
    match cfg.url_mode:
        case "omit":
            return " " + tail
        case "placeholder":
            return f" {cfg.url_placeholder} {tail}"
        case _:
            host = urlsplit(url if "://" in url else "https://" + url).hostname or ""
            host = host.removeprefix("www.")
            return f" {host or cfg.url_placeholder} {tail}"


def _email_replacement(match: re.Match[str], cfg: TextConfig) -> str:
    match cfg.url_mode:
        case "omit":
            return " "
        case "placeholder":
            return " email address "
        case _:
            # Pass email intact so ptts lang="en" verbalizes it naturally without double expansion.
            return match.group(0)


def _filter_chars(text: str, cfg: TextConfig) -> str:
    out: list[str] = []
    for ch in text:
        if ch == " " or ch in _KEEP_CHARS:
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] in "LMN" or cat == "Sc":
            out.append(ch)
        elif cat == "Zs":
            out.append(" ")
        elif ch in _UNICODE_SYMBOLS_EN:
            out.append(_UNICODE_SYMBOLS_EN[ch])
        elif cat == "So" and cfg.emoji_mode == "name" and (name := unicodedata.name(ch, "")):
            out.append(f" {name.lower()} ")
        elif ch == "[":
            out.append("(")
        elif ch == "]":
            out.append(")")
        else:
            out.append(" ")
    return _RE_SPACES.sub(" ", "".join(out)).strip()


def _has_speakable_text(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _ensure_terminal(unit: str) -> str:
    return unit if unit[-1] in ".!?:;" else unit + "."


def strip_fenced_code(text: str, read_code: bool) -> str:
    """Linear-time fenced code block scan; handles unclosed blocks and longer closing fences."""
    out: list[str] = []
    opener = ""
    for line in text.splitlines(keepends=True):
        match = _RE_FENCE_LINE.match(line.rstrip("\n"))
        if not opener:
            if match and not (match[1][0] == "`" and "`" in match[2]):
                opener = match[1]
                out.append("\n\n")
            else:
                out.append(line)
        elif match and match[1][0] == opener[0] and len(match[1]) >= len(opener) and not match[2].strip():
            opener = ""
            out.append("\n\n")
        elif read_code:
            out.append(line)
    return "".join(out)


def normalize_text(text: str, cfg: TextConfig) -> list[list[str]]:
    """Return paragraphs, each a list of line-level sentence units."""
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = unicodedata.normalize("NFC", text).translate(_ZERO_WIDTH)
    text = strip_fenced_code(text, cfg.read_code_blocks)
    inline_spans: list[str] = []

    def _stash_inline(m: re.Match[str]) -> str:
        inline_spans.append(m.group(1))
        return f"\x00IC{len(inline_spans) - 1}\x00"

    text = _RE_INLINE_CODE.sub(_stash_inline, text)
    text = _RE_TABLE_SEP.sub("", text)
    text = _RE_TABLE_ROW.sub(lambda m: ", ".join(c.strip() for c in m.group(1).split("|") if c.strip()), text)
    text = _RE_HEADER.sub(lambda m: "\n\n" + m.group(1) + "\n\n", text)
    text = _RE_HR.sub("\n\n", text)
    text = _RE_BLOCKQUOTE.sub("", text)
    text = _RE_IMAGE.sub(r"\1", text)
    text = _RE_LINK.sub(r"\1", text)
    text = _RE_REF_LINK.sub(r"\1", text)
    text = _RE_AUTOLINK.sub(r"\1", text)
    text = _RE_HTML_TAG.sub(" ", text)
    text = html.unescape(text)
    text = _RE_URL.sub(lambda m: _url_replacement(m, cfg), text)
    text = _RE_EMAIL.sub(lambda m: _email_replacement(m, cfg), text)
    text = _RE_STRONG.sub(r"\2", text)
    text = _RE_EMPH.sub(lambda m: m.group(1) or m.group(2) or "", text)
    text = _RE_STRIKE.sub(r"\1", text)
    if cfg.strip_citations:
        text = _RE_CITATION.sub("", text)
    if inline_spans:
        text = re.sub(r"\x00IC(\d+)\x00", lambda m: inline_spans[int(m.group(1))], text)
    text = text.translate(_TYPOGRAPHY)

    paragraphs: list[list[str]] = []
    units: list[str] = []
    buf: list[str] = []
    last_was_item = False

    def flush_buf() -> None:
        if buf:
            units.append(" ".join(buf))
            buf.clear()

    def flush_paragraph() -> None:
        flush_buf()
        if units:
            paragraphs.append(units.copy())
            units.clear()

    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            flush_paragraph()
            last_was_item = False
            continue
        if m := _RE_BULLET.match(raw):
            flush_buf()
            item = _RE_TASK.sub("", raw[m.end():].strip())
            if item:
                units.append(_ensure_terminal(item))
            last_was_item = True
            continue
        if last_was_item and raw[:1] in (" ", "\t") and units:
            units[-1] = _ensure_terminal(units[-1].rstrip(".") + " " + line)
            continue
        last_was_item = False
        if buf and buf[-1].endswith("-") and line[:1].islower():
            buf[-1] = buf[-1][:-1] + line  # hyphenation across a hard wrap
        else:
            buf.append(line)
    flush_paragraph()

    cleaned: list[list[str]] = []
    for group in paragraphs:
        kept = [u for u in (_filter_chars(unit, cfg) for unit in group) if u and _has_speakable_text(u)]
        if kept:
            cleaned.append(kept)
    return cleaned


def flatten_paragraphs(paragraphs: Iterable[Iterable[str]]) -> str:
    return "\n\n".join("\n".join(units) for units in paragraphs)


def make_slug(paragraphs: list[list[str]]) -> str:
    first = paragraphs[0][0] if paragraphs and paragraphs[0] else "speech"
    slug = "_".join(_RE_SLUG.sub("", first).split()[:6]).lower()
    return slug[:48] or "speech"


# =============================================================================
#  Sentence segmentation (abbreviation-safe, linear-time long-paragraph split)
# =============================================================================
@dataclass(slots=True, frozen=True)
class Segment:
    text: str
    pause_ms: int


_ABBREV: Final = frozenset("""
mr mrs ms dr prof sr jr st vs etc e.g i.e no fig figs approx inc ltd co corp mt ft gen col lt sgt capt rev hon
pres gov sen rep dept univ assn bros ph.d u.s u.k u.n a.m p.m jan feb mar apr jun jul aug sep sept oct nov dec
mon tue wed thu fri sat sun vol ch pp ed eds al cf ca sq oz lb lbs pkg est min max misc dist ave blvd rd
""".split())
_ABBREV_NODOT: Final = frozenset(a.replace(".", "") for a in _ABBREV if "." in a)
_RE_SENT_CANDIDATE = re.compile(r"[.!?]+[\"')]*\s+")
_RE_CLAUSE_CUT = re.compile(r"[,;:]\s*")
_RE_SPACE_CUT = re.compile(r"\s+")


def _is_sentence_boundary(text: str, p_start: int, p_end: int) -> bool:
    j = p_start
    while j > 0 and not text[j - 1].isspace():
        j -= 1
    word = text[j:p_start]
    lowered = word.lower().rstrip(".")
    if not lowered:
        return True
    if lowered in _ABBREV or lowered.replace(".", "") in _ABBREV_NODOT:
        return False
    if len(lowered) == 1 and lowered.isalpha() and word[:1].isupper():
        return False  # initials: "J. K. Rowling"
    run = text[p_start:p_end].strip()
    nxt = text[p_end:p_end + 1]
    if run.startswith("...") and nxt.islower():
        return False
    return True


def split_sentences(text: str) -> list[str]:
    out: list[str] = []
    start = 0
    for m in _RE_SENT_CANDIDATE.finditer(text):
        if m.end() >= len(text):
            break
        if m.group(0).lstrip().startswith(".") and not _is_sentence_boundary(text, m.start(), m.end()):
            continue
        piece = text[start:m.end()].strip()
        if piece and _has_speakable_text(piece):
            out.append(piece)
        start = m.end()
    tail = text[start:].strip()
    if tail and _has_speakable_text(tail):
        out.append(tail)
    return out


def _find_cut(text: str, limit: int) -> int:
    window = text[:limit]
    floor = int(len(window) * 0.4)
    for pattern in (_RE_CLAUSE_CUT, _RE_SPACE_CUT):
        best = None
        for m in pattern.finditer(window):
            if m.end() >= floor:
                best = m.end()
        if best:
            return best
    return max(len(window), 1)


def split_long(text: str, limit: int) -> list[str]:
    """Cursor-based O(N) paragraph splitter."""
    parts: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + limit, n)
        if end < n:
            end = start + _find_cut(text[start:end], limit)
        head = text[start:end].strip()
        if head:
            parts.append(head)
        start = end
    return parts


def pack_sentences(sentences: Sequence[str], cfg: TextConfig) -> list[str]:
    packed: list[str] = []
    current = ""
    for sentence in sentences:
        if current and (len(current) + 1 + len(sentence) <= cfg.target_segment_chars or len(current) < cfg.min_segment_chars):
            current = f"{current} {sentence}"
        else:
            if current:
                packed.append(current)
            current = sentence
    if current:
        packed.append(current)
    out: list[str] = []
    for seg in packed:
        out.extend(split_long(seg, cfg.max_segment_chars))
    return out


def segment_text(paragraphs: list[list[str]], cfg: TextConfig) -> list[Segment]:
    segments: list[Segment] = []
    for units in paragraphs:
        sentences: list[str] = []
        for unit in units:
            sentences.extend(split_sentences(unit))
        packed = [seg for seg in pack_sentences(sentences, cfg) if _has_speakable_text(seg)]
        for i, seg in enumerate(packed):
            pause = cfg.paragraph_pause_ms if i == len(packed) - 1 else cfg.sentence_pause_ms
            segments.append(Segment(seg, pause))
    if segments:
        segments[-1] = Segment(segments[-1].text, 0)
    return segments


def prepare_text(text: str, cfg: TextConfig) -> tuple[list[list[str]], list[Segment]]:
    paragraphs = normalize_text(text, cfg)
    return paragraphs, segment_text(paragraphs, cfg)


def _html_to_text(raw: str) -> str:
    cleaned = _RE_HTML_STRIP_BLOCK.sub(" ", raw)
    cleaned = _RE_HTML_COMMENT.sub(" ", cleaned)
    cleaned = _RE_HTML_PARA_BREAK.sub("\n\n", cleaned)
    cleaned = _RE_HTML_LINE_BREAK.sub("\n", cleaned)
    cleaned = _RE_HTML_CELL_BREAK.sub(", ", cleaned)
    cleaned = _RE_ANY_TAG.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _RE_SPACES.sub(" ", cleaned)
    cleaned = re.sub(r"[ \t]*\n[ \t]*", "\n", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _normalize_pdf_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _RE_PDF_MID_FORMFEED.sub(" ", text)
    return text.replace("\x0c", "\n\n").strip()


def extract_text_from_file(file_path: Path | str) -> str:
    """
    Extract readable text from documents, books, and source files:
      - Plain text, Markdown, RST, Org, CSV, JSON, and code files
      - PDF files (system pdftotext or pypdf fallback)
      - EPUB ebooks (zero-dependency zipfile extraction in OPF spine order)
      - HTML/XHTML documents (block-preserving tag stripping)
    """
    path = Path(file_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")
    if not path.is_file():
        raise IsADirectoryError(f"Target is a directory, not a file: {path}")
    if not os.access(path, os.R_OK):
        raise PermissionError(f"Permission denied reading: {path}")

    suffix = path.suffix.lower()

    if suffix == ".pdf":
        if not shutil.which("pdftotext"):
            raise ValueError(f"Could not extract text from PDF: {path.name} (pdftotext/poppler is not installed)")
        try:
            res = subprocess.run(
                ["pdftotext", str(path), "-"],
                capture_output=True, text=True, check=True, errors="replace",
            )
            text = _normalize_pdf_text(res.stdout)
            if text:
                return text
        except Exception as exc:
            raise ValueError(f"pdftotext failed on {path.name}: {exc}") from exc
        raise ValueError(f"Could not extract text from PDF: {path.name} (no selectable text)")

    if suffix == ".epub":
        import posixpath
        import xml.etree.ElementTree as ET
        import zipfile
        from urllib.parse import unquote
        try:
            with zipfile.ZipFile(path, "r") as zf:
                container = ET.fromstring(zf.read("META-INF/container.xml"))
                rootfile = container.find(".//{*}rootfile")
                if rootfile is None or not rootfile.attrib.get("full-path"):
                    raise ValueError("EPUB has no package document")
                opf_name = rootfile.attrib["full-path"]
                package = ET.fromstring(zf.read(opf_name))
                manifest = {
                    item_id: href
                    for item in package.findall("./{*}manifest/{*}item")
                    if item.attrib.get("media-type") in ("application/xhtml+xml", "text/html")
                    and (item_id := item.attrib.get("id"))
                    and (href := item.attrib.get("href"))
                }
                opf_dir = posixpath.dirname(opf_name)
                files_to_read: list[str] = []
                for item in package.findall("./{*}spine/{*}itemref"):
                    if item.attrib.get("linear", "yes") == "no":
                        continue
                    idref = item.attrib.get("idref")
                    if not idref or idref not in manifest:
                        continue
                    raw_href = unquote(manifest[idref].split("#", 1)[0])
                    rel_path = raw_href.lstrip("/") if raw_href.startswith("/") else posixpath.join(opf_dir, raw_href)
                    norm_path = posixpath.normpath(rel_path).lstrip("/")
                    if norm_path and not norm_path.startswith("../"):
                        files_to_read.append(norm_path)
                parts: list[str] = []
                for name in files_to_read:
                    try:
                        raw = zf.read(name).decode("utf-8", "replace")
                        cleaned = _html_to_text(raw)
                        if cleaned:
                            parts.append(cleaned)
                    except (KeyError, OSError) as exc:
                        log.warning("skipping unreadable EPUB chapter %s: %s", name, exc)
                text = "\n\n".join(parts).strip()
                if not text:
                    raise ValueError("EPUB contains no readable text")
                return text
        except Exception as exc:
            raise ValueError(f"Could not read EPUB {path.name}: {exc}") from exc

    if suffix in (".html", ".htm", ".xhtml"):
        return _html_to_text(path.read_text(encoding="utf-8", errors="replace"))

    return path.read_text(encoding="utf-8", errors="replace")


# =============================================================================
#  Audio DSP (worker-side numpy only) & Phonon asset resolution
# =============================================================================
_NP: Any = None
_FADE_IN_RAMP: Any = None
_FADE_OUT_RAMP: Any = None

_CLOSING_WRAPPERS: Final = "\"')]}»”’"
_DANGLING_CLAUSE_SEPS: Final = ",;:-–—"
_TERMINAL_PUNCT: Final = ".!?"


def _stabilize_segment_text(text: str) -> str:
    """Strip dangling clause separators and ensure terminal punctuation while respecting closing wrappers."""
    s = text.strip()
    if not s:
        return s
    end = len(s)
    while end > 0 and s[end - 1] in _CLOSING_WRAPPERS:
        end -= 1
    core = s[:end].rstrip()
    trail = s[end:]
    if not core:
        return s
    trimmed = core.rstrip(_DANGLING_CLAUSE_SEPS + " \t")
    if trimmed:
        core = trimmed
    if core[-1] in _TERMINAL_PUNCT:
        return core + trail
    return f"{core}{trail}."


def _get_np() -> Any:
    global _NP
    if _NP is None:
        import numpy as np
        _NP = np
    return _NP


def _apply_gain_limiter(samples: Any, gain_db: float) -> Any:
    """Apply optional dB gain with soft-knee tanh peak limiting (transparent safety clipper at 0 dB)."""
    np = _get_np()
    if samples.size == 0:
        return samples
    if gain_db == 0.0:
        scaled = samples
        thresh_val = UNITY_LIMITER_THRESHOLD
        ceil_val = UNITY_LIMITER_CEILING
    else:
        scaled = (samples * np.float32(10.0 ** (gain_db / 20.0))).astype(np.float32, copy=False)
        thresh_val = LIMITER_THRESHOLD
        ceil_val = LIMITER_CEILING
    abs_s = np.abs(scaled)
    if float(np.max(abs_s)) <= thresh_val:
        return scaled
    thresh = np.float32(thresh_val)
    headroom = np.float32(ceil_val - thresh_val)
    excess = np.maximum(abs_s - thresh, np.float32(0.0))
    limited = np.copysign(thresh + headroom * np.tanh(excess / headroom), scaled)
    return np.where(abs_s > thresh, limited, scaled).astype(np.float32, copy=False)


def _cosine_fade_in(samples: Any) -> Any:
    """Apply a 3 ms half-cosine fade-in to prevent leading click transients."""
    global _FADE_IN_RAMP
    np = _get_np()
    n = min(FADE_SAMPLES, samples.size)
    if n <= 1:
        return samples
    out = samples.copy()
    if n == FADE_SAMPLES:
        if _FADE_IN_RAMP is None:
            _FADE_IN_RAMP = (
                0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, FADE_SAMPLES, dtype=np.float32)))
            ).astype(np.float32)
        ramp = _FADE_IN_RAMP
    else:
        ramp = (0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, n, dtype=np.float32)))).astype(np.float32)
    out[:n] *= ramp
    return out


def _cosine_fade_out(samples: Any) -> Any:
    """Apply a 3 ms half-cosine fade-out ramp to the trailing waveform samples."""
    global _FADE_OUT_RAMP
    np = _get_np()
    n = min(FADE_SAMPLES, samples.size)
    if n <= 1:
        return samples
    out = samples.copy()
    if n == FADE_SAMPLES:
        if _FADE_OUT_RAMP is None:
            _FADE_OUT_RAMP = (
                0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, FADE_SAMPLES, dtype=np.float32)))
            ).astype(np.float32)
        ramp = _FADE_OUT_RAMP
    else:
        ramp = (0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, n, dtype=np.float32)))).astype(np.float32)
    out[-n:] *= ramp
    return out


def _quantize_pcm(samples: Any, bit_depth: int) -> bytes:
    """Convert float32 samples in [-1, 1] to packed little-endian s16le or s24le."""
    np = _get_np()
    if bit_depth == 24:
        ints = np.clip(samples * 8388607.0, -8388608.0, 8388607.0).astype("<i4")
        return ints.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
    return np.clip(samples * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()


def detect_cuda_lib_dirs(cfg: EngineConfig) -> list[str]:
    """Return existing CUDA runtime shared-library directories for worker LD_LIBRARY_PATH."""
    candidates: list[str] = []
    if cfg.cuda_lib_dir:
        candidates.append(str(_expand_path(cfg.cuda_lib_dir)))
    candidates.extend(DEFAULT_CUDA_LIB_DIRS)
    seen: set[str] = set()
    existing: list[str] = []
    for raw in candidates:
        if raw and raw not in seen and Path(raw).is_dir():
            seen.add(raw)
            existing.append(raw)
    return existing


def _has_local_checkpoint(directory: Path) -> bool:
    return (directory / "config.json").is_file() and (directory / "tokenizer.json").is_file()


def resolve_model_source(cfg: EngineConfig, paths: Paths) -> tuple[str, bool, str | None, str | None]:
    """
    Resolve model source and enforce the strict q8 quantization policy.
    Returns: (model_source, is_local, ptts_quant_arg, warning_message)
    """
    spec = cfg.model.strip()
    local_dir: Path | None = None
    remote_uri: str | None = None

    if spec in MODEL_ALIASES:
        subdir, uri = MODEL_ALIASES[spec]
        cand = paths.models_dir / subdir
        if _has_local_checkpoint(cand):
            local_dir = cand
        elif cfg.offline:
            raise EngineError(f"offline mode enabled, but local checkpoint is missing at {cand}")
        else:
            remote_uri = uri
    elif spec.startswith("hf://"):
        if cfg.offline:
            raise EngineError(f"offline mode enabled, refusing remote model '{spec}'")
        remote_uri = spec
    else:
        cand = _expand_path(spec)
        if cand.is_file() and cand.name == "config.json":
            cand = cand.parent
        if _has_local_checkpoint(cand):
            local_dir = cand
        else:
            raise EngineError(f"model checkpoint not found or incomplete at {cand} (needs config.json and tokenizer.json)")

    warning: str | None = None
    if local_dir is not None:
        has_q8 = (local_dir / "model.q8.gguf").is_file()
        has_f32 = (local_dir / "model.safetensors").is_file()
        match cfg.quant:
            case "q8":
                if not has_q8:
                    hint = " (found model.safetensors; set engine.quant = 'f32' or reinstall q8)" if has_f32 else ""
                    raise EngineError(f"engine.quant = 'q8' requires {local_dir / 'model.q8.gguf'}{hint}")
                return str(local_dir), True, "q8", None
            case "f32":
                if not has_f32:
                    raise EngineError(f"engine.quant = 'f32' requires {local_dir / 'model.safetensors'}")
                return str(local_dir), True, None, None
            case _:  # auto
                if has_q8:
                    return str(local_dir), True, "q8", None
                if has_f32:
                    warning = f"model.q8.gguf missing in {local_dir}; falling back to unquantized model.safetensors (f32)"
                    return str(local_dir), True, None, warning
                raise EngineError(f"no model weights (model.q8.gguf or model.safetensors) found in {local_dir}")

    assert remote_uri is not None
    ptts_quant = "q8" if cfg.quant in ("q8", "auto") else None
    return remote_uri, False, ptts_quant, None


def resolve_voice_catalog(cfg: EngineConfig, paths: Paths) -> tuple[str | None, bool]:
    """Return (catalog_source, is_local) preferring the offline local English catalog."""
    jsonl = paths.voice_catalog_dir / "voices.jsonl"
    if jsonl.is_file():
        return str(paths.voice_catalog_dir), True
    if cfg.offline:
        return None, True
    return None, False  # None lets ptts use its default HF catalog (gradium/phonon-voices)


def discover_custom_voices(directory: Path) -> dict[str, Path]:
    """Scan custom_voices_dir for *.safetensors voice embeddings."""
    if not directory.is_dir():
        return {}
    found: dict[str, Path] = {}
    for entry in sorted(directory.glob("*.safetensors")):
        if entry.is_file():
            found[entry.stem] = entry
    return found


def resolve_voice_request(
    voice_arg: str | None,
    cfg: VoiceConfig,
    custom_voices_dir: Path | None = None,
) -> tuple[str, Path | None]:
    """
    Resolve an utterance's target voice into (voice_name, optional_safetensors_path).
    Accepts catalog names ('Zoey', 'default'), custom stems, or explicit .safetensors paths.
    """
    raw = (voice_arg or "").strip()
    if not raw:
        if cfg.custom_file.strip():
            raw = cfg.custom_file.strip()
        else:
            raw = cfg.name.strip() or "Zoey"

    if raw.endswith(".safetensors") or "/" in raw or raw.startswith("~"):
        path = _expand_path(raw)
        if not path.is_file():
            raise VoiceError(f"custom voice file not found: {path}")
        digest = hashlib.blake2b(str(path.resolve()).encode(), digest_size=4).hexdigest()
        return f"custom_{path.stem}_{digest}", path

    if custom_voices_dir is not None:
        custom = discover_custom_voices(custom_voices_dir)
        if raw in custom:
            return raw, custom[raw]
        raw_lower = raw.lower()
        for stem, path in custom.items():
            if stem.lower() == raw_lower:
                return stem, path
    return raw, None


# =============================================================================
#  WAV archive (pure stdlib wave module; consumes pre-quantized s16le/s24le PCM)
# =============================================================================
class ArchiveWriter:
    def __init__(self, path: Path, bit_depth: int) -> None:
        self.path = path
        self.bit_depth = bit_depth
        self._sampwidth = sample_width_for(bit_depth)
        self.frames = 0
        self._wf = wave.open(str(path), "wb")
        self._wf.setnchannels(1)
        self._wf.setsampwidth(self._sampwidth)
        self._wf.setframerate(SAMPLE_RATE)

    @classmethod
    def create(cls, directory: Path, slug: str, bit_depth: int) -> "ArchiveWriter":
        directory.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        fd, name = tempfile.mkstemp(prefix=f"{stamp}_{slug}_", suffix=".wav", dir=directory)
        os.close(fd)
        return cls(Path(name), bit_depth)

    def write(self, pcm: bytes) -> None:
        if not pcm:
            return
        self._wf.writeframes(pcm)
        self.frames += len(pcm) // self._sampwidth

    def close(self, discard: bool = False, max_files: int = 0) -> None:
        try:
            self._wf.close()
        except OSError, wave.Error, struct.error:
            with contextlib.suppress(OSError):
                self.path.unlink(missing_ok=True)
            raise
        if discard or self.frames == 0:
            self.path.unlink(missing_ok=True)
            return
        if max_files > 0:
            files = sorted(self.path.parent.glob("*.wav"), key=lambda p: p.name)
            for old in files[:-max_files]:
                old.unlink(missing_ok=True)


# =============================================================================
#  mpv player (one Wayland process per utterance; stdin = raw PCM, socketpair = IPC)
# =============================================================================
class MpvPlayer:
    def __init__(
        self,
        cfg: PlaybackConfig,
        env: dict[str, str],
        title: str,
        *,
        bit_depth: int = 16,
        mpv_speed: float | None = None,
        window: bool | None = None,
        streaming: bool = False,
        on_pause_change: Callable[[bool, bool], None] | None = None,
    ) -> None:
        self.cfg = cfg
        # Pure Wayland/Hyprland execution: strip DISPLAY so mpv never probes XWayland.
        self.env = {k: v for k, v in env.items() if k != "DISPLAY"}
        self.title = title
        self.bit_depth = bit_depth
        self.mpv_speed = cfg.mpv_speed if mpv_speed is None else mpv_speed
        self.window = cfg.window if window is None else window
        self.streaming = streaming
        self._on_pause_change = on_pause_change
        self.proc: asyncio.subprocess.Process | None = None
        self.paused = False
        self.paused_for_cache = False
        self.end_reason: str | None = None
        self.stderr_tail: deque[str] = deque(maxlen=8)
        self.eof_reached = False
        self._ipc_reader: asyncio.StreamReader | None = None
        self._ipc_writer: asyncio.StreamWriter | None = None
        self._pending: dict[int, asyncio.Future[JsonDict]] = {}
        self._next_id = 1
        self._tasks: list[asyncio.Task[None]] = []
        self._input_ended = False
        self._stopped = False

    def _command_line(self, ipc_fd: int) -> list[str]:
        c = self.cfg
        cmd = [c.mpv_binary]
        if not c.use_user_mpv_config:
            cmd.append("--no-config")
        cmd += [
            "--no-terminal", "--msg-level=all=warn", "--idle=no", "--keep-open=no", "--loop-file=no",
            "--pause=no", "--ytdl=no", "--no-resume-playback", "--no-save-position-on-quit", "--no-sub",
            "--input-ipc-server=", "--load-auto-profiles=no",
            "--video-sync=audio", "--interpolation=no",
            f"--input-ipc-client=fd://{ipc_fd}",
            "--demuxer=rawaudio", f"--demuxer-rawaudio-rate={SAMPLE_RATE}",
            "--demuxer-rawaudio-channels=1", f"--demuxer-rawaudio-format={pcm_format_for(self.bit_depth)}",
            f"--audio-buffer={c.audio_buffer_s:g}",
            "--cache=yes", f"--demuxer-max-bytes={c.cache_max_mb}MiB", "--demuxer-max-back-bytes=8MiB",
            "--demuxer-readahead-secs=36000", "--cache-secs=36000",
            "--cache-pause-initial=no",
            f"--speed={self.mpv_speed:g}", f"--volume={c.volume}", "--audio-pitch-correction=yes",
            f"--force-media-title={self.title}",
        ]
        if self.streaming:
            cmd += ["--cache-pause=yes", "--cache-pause-wait=0.16"]
        else:
            cmd.append("--cache-pause=no")
        if self.window:
            cmd += [
                "--force-window=yes", f"--geometry={c.window_geometry}",
                f"--title={c.window_title}: {self.title}",
                f"--wayland-app-id={APP_NAME}", "--osd-level=1", "--gpu-context=auto",
            ]
        else:
            cmd += ["--force-window=no", "--vo=null", "--load-scripts=no", "--osc=no", "--osd-level=0"]
        if c.audio_device:
            cmd.append(f"--audio-device={c.audio_device}")
        cmd += list(c.extra_args)
        cmd.append("-")
        return cmd

    async def start(self) -> None:
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self._command_line(theirs.fileno()),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                env=self.env, pass_fds=(theirs.fileno(),),
            )
        except BaseException:
            ours.close()
            raise
        finally:
            theirs.close()
        try:
            self._ipc_reader, self._ipc_writer = await asyncio.open_unix_connection(sock=ours)
        except BaseException:
            ours.close()
            raise
        self._tasks = [
            asyncio.create_task(self._ipc_loop(), name="mpv-ipc"),
            asyncio.create_task(self._stderr_loop(), name="mpv-stderr"),
        ]
        with contextlib.suppress(Exception):
            self._send_nowait("observe_property", 1, "pause")
            self._send_nowait("observe_property", 2, "eof-reached")
            if self.streaming:
                self._send_nowait("observe_property", 3, "paused-for-cache")
            if self._ipc_writer is not None:
                await self._ipc_writer.drain()
        log.info(
            "mpv started (pid %d, %s, speed=%.2fx, window=%s, streaming=%s)",
            self.proc.pid, pcm_format_for(self.bit_depth), self.mpv_speed, self.window, self.streaming,
        )

    def _send_nowait(self, *args: Any) -> None:
        writer = self._ipc_writer
        if writer is not None and not writer.is_closing():
            with contextlib.suppress(OSError):
                writer.write(json.dumps({"command": list(args)}).encode() + b"\n")

    async def is_eof(self) -> bool:
        with contextlib.suppress(Exception):
            return bool(await self.command("get_property", "eof-reached", timeout=0.5))
        return False

    async def command(self, *args: Any, timeout: float = 2.0) -> Any:
        writer = self._ipc_writer
        if writer is None or writer.is_closing():
            raise PlayerClosed("mpv IPC closed")
        rid = self._next_id
        self._next_id += 1
        fut: asyncio.Future[JsonDict] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            writer.write(json.dumps({"command": list(args), "request_id": rid}).encode() + b"\n")
            await writer.drain()
            async with asyncio.timeout(timeout):
                reply = await fut
        except (ConnectionError, BrokenPipeError) as exc:
            raise PlayerClosed("mpv IPC closed") from exc
        finally:
            self._pending.pop(rid, None)
        if reply.get("error") != "success":
            raise PlayerError(f"mpv command {args[0]!r} failed: {reply.get('error')}")
        return reply.get("data")

    async def _ipc_loop(self) -> None:
        reader = self._ipc_reader
        assert reader is not None
        try:
            while line := await reader.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if (rid := msg.get("request_id")) is not None:
                    if (fut := self._pending.get(rid)) is not None and not fut.done():
                        fut.set_result(msg)
                    continue
                match msg.get("event"):
                    case "property-change" if msg.get("name") == "pause":
                        new_paused = bool(msg.get("data"))
                        if new_paused != self.paused:
                            self.paused = new_paused
                            if self._on_pause_change is not None:
                                self._on_pause_change(self.paused, self.paused_for_cache)
                    case "property-change" if msg.get("name") == "paused-for-cache":
                        new_cache_paused = bool(msg.get("data"))
                        if new_cache_paused != self.paused_for_cache:
                            self.paused_for_cache = new_cache_paused
                            if self._on_pause_change is not None:
                                self._on_pause_change(self.paused, self.paused_for_cache)
                    case "property-change" if msg.get("name") == "eof-reached":
                        val = msg.get("data")
                        if val is True:
                            self.eof_reached = True
                            if self._input_ended:
                                self._send_nowait("quit")
                        elif val is False:
                            self.eof_reached = False
                    case "end-file":
                        self.end_reason = msg.get("reason")
                        if self.end_reason == "eof" and self._input_ended:
                            self._send_nowait("quit")
                    case _:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("mpv IPC loop ended: %s", exc)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(PlayerClosed("mpv IPC connection closed"))

    async def _stderr_loop(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        while line := await self.proc.stderr.readline():
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self.stderr_tail.append(text)
                log.warning("mpv: %s", text)

    def _raise_closed(self) -> NoReturn:
        rc = self.proc.returncode if self.proc else None
        if self.end_reason == "error" or (rc not in (None, 0) and self.end_reason != "quit"):
            detail = " | ".join(self.stderr_tail) or f"exit code {rc}"
            raise PlayerError(f"mpv failed: {detail}")
        raise PlayerClosed(self.end_reason or "closed")

    async def _await_exit_context(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(0.25):
                    await proc.wait()
        if self._tasks:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(0.1):
                    await asyncio.gather(*self._tasks, return_exceptions=True)

    async def write(self, pcm: bytes) -> None:
        proc = self.proc
        assert proc is not None and proc.stdin is not None
        if proc.returncode is not None or proc.stdin.is_closing():
            await self._await_exit_context()
            self._raise_closed()
        try:
            proc.stdin.write(pcm)
            if self.cfg.write_stall_timeout_s > 0:
                async with asyncio.timeout(self.cfg.write_stall_timeout_s):
                    await proc.stdin.drain()
            else:
                await proc.stdin.drain()
        except TimeoutError as exc:
            raise PlayerError(f"mpv stopped consuming audio for {self.cfg.write_stall_timeout_s:.0f}s") from exc
        except ConnectionError, BrokenPipeError:
            await self._await_exit_context()
            self._raise_closed()

    async def end_input(self) -> None:
        self._input_ended = True
        proc = self.proc
        if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
            proc.stdin.close()
            with contextlib.suppress(Exception):
                await proc.stdin.wait_closed()

    async def wait(self) -> int:
        assert self.proc is not None
        rc = await self.proc.wait()
        if self._tasks:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(0.25):
                    await asyncio.gather(*self._tasks, return_exceptions=True)
        return rc

    async def toggle_pause(self) -> bool:
        await self.command("cycle", "pause")
        return bool(await self.command("get_property", "pause"))

    async def time_pos(self) -> float | None:
        with contextlib.suppress(Exception):
            value = await self.command("get_property", "time-pos", timeout=0.5)
            return float(value) if value is not None else None
        return None

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        proc = self.proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                await self.command("quit", timeout=0.4)
            try:
                async with asyncio.timeout(1.0):
                    await proc.wait()
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    async with asyncio.timeout(1.0):
                        await proc.wait()
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        await self.end_input()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._ipc_writer is not None:
            self._ipc_writer.close()
            with contextlib.suppress(Exception):
                await self._ipc_writer.wait_closed()


# =============================================================================
#  Inference engine (Gradium Phonon via ptts >= 0.7.1, framed 80 ms streaming)
# =============================================================================
class _AbortedError(Exception):
    """Internal worker sentinel for an intentionally aborted synthesis stream."""


@dataclass(slots=True)
class EngineStats:
    loads: int = 0
    last_load_s: float = 0.0
    segments: int = 0
    chunks: int = 0
    synth_s: float = 0.0
    audio_s: float = 0.0

    @property
    def rtf(self) -> float | None:
        return (self.synth_s / self.audio_s) if self.audio_s > 0 else None


def _effective_threads(cfg: EngineConfig) -> int:
    return cfg.threads if cfg.threads > 0 else min(4, os.process_cpu_count() or 4)


def _write_worker_frame(out: Any, header: JsonDict, pcm: bytes = b"") -> None:
    raw_header = json.dumps(header, ensure_ascii=False).encode("utf-8")
    out.write(struct.pack("<I", len(raw_header)))
    out.write(raw_header)
    if pcm:
        out.write(pcm)
    out.flush()


class Engine:
    _ABORT_DRAIN_TIMEOUT_S: Final = 1.5

    def __init__(self, cfg: Config, paths: Paths, is_worker: bool = False) -> None:
        self.cfg = cfg
        self.paths = paths
        self.is_worker = is_worker
        self._worker_proc: asyncio.subprocess.Process | None = None
        self._abort_w: int | None = None
        self._loaded = False
        self._tts: Any = None
        self._registered_voices: dict[str, str] = {}
        self._active_duration_delta = 0.0
        self._ctor_accepts_conditions = True
        self._stream_accepts_conditions = False
        self._last_segment_synth_s = 0.0
        self._load_lock = asyncio.Lock()
        self._io_lock = asyncio.Lock()
        self._req_id = 0
        self._in_flight_req_id: int | None = None
        self._aborted_req_id = 0
        self._drain_task: asyncio.Task[None] | None = None
        self.reload_pending = False
        self.last_used = time.monotonic()
        self.active_device = "none"
        self.active_quant = "none"
        self.active_model = "none"
        self.degraded = False
        self.warnings: list[str] = []
        self.stats = EngineStats()

    # ---- async facade (daemon side) -----------------------------------------
    @property
    def loaded(self) -> bool:
        if self.is_worker:
            return self._tts is not None
        return self._loaded and self._worker_proc is not None and self._worker_proc.returncode is None

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def _close_abort_pipe(self) -> None:
        fd, self._abort_w = self._abort_w, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    def _signal_abort(self, req_id: int) -> None:
        if req_id <= self._aborted_req_id:
            return
        self._aborted_req_id = req_id
        fd = self._abort_w
        if fd is not None:
            with contextlib.suppress(OSError):
                os.write(fd, struct.pack("<I", req_id))

    async def _await_drain(self) -> None:
        task = self._drain_task
        if task is not None:
            await asyncio.shield(task)

    def _worker_env(self) -> dict[str, str]:
        env = os.environ.copy()
        for key, value in self.cfg.engine.env.items():
            env[key] = str(value)
        env["RAYON_NUM_THREADS"] = str(_effective_threads(self.cfg.engine))
        cuda_dirs = detect_cuda_lib_dirs(self.cfg.engine)
        if cuda_dirs:
            existing = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
            merged = list(existing)
            for d in cuda_dirs:
                if d not in merged:
                    merged.append(d)
            env["LD_LIBRARY_PATH"] = ":".join(merged)
        return env

    async def ensure_loaded(self) -> None:
        await self._await_drain()
        async with self._load_lock:
            if self.is_worker:
                if self.reload_pending and self.loaded:
                    self._unload_sync("configuration reload")
                self.reload_pending = False
                if not self.loaded:
                    self._load_sync()
            else:
                if self.reload_pending and self.loaded:
                    await self._unload_worker("configuration reload")
                self.reload_pending = False
                if not self.loaded:
                    await self._unload_worker("restart failed worker")
                    script_path = str(Path(__file__).resolve())
                    abort_r, abort_w = os.pipe()
                    os.set_blocking(abort_w, False)
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            sys.executable, "-X", "utf8", "-u", script_path, "synth-worker",
                            "--config", str(self.paths.config_file),
                            "--abort-fd", str(abort_r),
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=None,
                            env=self._worker_env(),
                            pass_fds=(abort_r,),
                        )
                    except BaseException:
                        os.close(abort_w)
                        raise
                    finally:
                        os.close(abort_r)
                    self._worker_proc = proc
                    self._abort_w = abort_w
                    self._req_id = 0
                    self._aborted_req_id = 0
                    try:
                        async with asyncio.timeout(self.cfg.engine.worker_start_timeout_s):
                            assert proc.stdin is not None and proc.stdout is not None
                            proc.stdin.write(json.dumps({
                                "config": dataclasses.asdict(self.cfg),
                                "models_dir": str(self.paths.models_dir),
                                "voice_catalog_dir": str(self.paths.voice_catalog_dir),
                                "custom_voices_dir": str(self.paths.custom_voices_dir),
                            }).encode("utf-8") + b"\n")
                            await proc.stdin.drain()
                            line = await proc.stdout.readline()
                            if not line:
                                raise EngineError("synthesis worker failed to start (see daemon logs)")
                            try:
                                ready = json.loads(line)
                            except (ValueError, UnicodeError) as exc:
                                raise EngineError(f"malformed ready signal from synthesis worker: {exc}") from exc
                            if not isinstance(ready, dict) or not ready.get("ok"):
                                error = ready.get("error") if isinstance(ready, dict) else "invalid ready object"
                                raise EngineError(f"synthesis worker error: {error}")
                    except BaseException as exc:
                        await self._unload_worker("worker startup failed")
                        if isinstance(exc, (ConnectionError, TimeoutError)):
                            raise EngineError(f"synthesis worker startup failed: {type(exc).__name__}") from exc
                        raise
                    self.active_device = str(ready.get("device", "none"))
                    self.active_quant = str(ready.get("quant", "none"))
                    self.active_model = str(ready.get("model", "none"))
                    self.degraded = bool(ready.get("degraded", False))
                    self.warnings.extend(ready.get("warnings", []))
                    self.stats.loads += 1
                    self.stats.last_load_s = float(ready.get("load_s", 0.0))
                    self._loaded = True
                    log.info(
                        "Synthesis worker ready (pid %d); model=%s; device=%s; quant=%s; threads=%d",
                        proc.pid, self.active_model, self.active_device, self.active_quant,
                        _effective_threads(self.cfg.engine),
                    )
        self.touch()

    async def _terminate_proc(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        try:
            async with asyncio.timeout(2.0):
                await proc.wait()
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()

    async def _unload_worker(self, reason: str) -> None:
        drain, self._drain_task = self._drain_task, None
        if drain is not None and not drain.done():
            drain.cancel()
            with contextlib.suppress(BaseException):
                await drain
        self._close_abort_pipe()
        proc, self._worker_proc = self._worker_proc, None
        self._loaded = False
        self._in_flight_req_id = None
        if proc is not None:
            await self._terminate_proc(proc)
            log.info("Synthesis worker exited (%s)", reason)
        self.active_device = "none"
        self.active_quant = "none"
        self.active_model = "none"

    async def _kill_if_current(self, proc: asyncio.subprocess.Process, reason: str) -> None:
        if self._worker_proc is proc:
            self._close_abort_pipe()
            self._worker_proc = None
            self._loaded = False
            self.active_device = "none"
            self.active_quant = "none"
            self.active_model = "none"
        await self._terminate_proc(proc)
        log.info("Synthesis worker terminated (%s)", reason)

    async def unload(self, reason: str) -> None:
        async with self._load_lock:
            async with self._io_lock:
                if self.is_worker:
                    if self._tts is not None:
                        self._unload_sync(reason)
                else:
                    await self._unload_worker(reason)

    @staticmethod
    async def _read_frame(proc: asyncio.subprocess.Process) -> tuple[JsonDict, bytes]:
        assert proc.stdout is not None
        (length,) = struct.unpack("<I", await proc.stdout.readexactly(4))
        header = json.loads(await proc.stdout.readexactly(length))
        pcm_bytes = int(header.get("pcm_bytes", 0))
        pcm = await proc.stdout.readexactly(pcm_bytes) if pcm_bytes > 0 else b""
        return header, pcm

    async def _finish_aborted_rpc(
        self,
        proc: asyncio.subprocess.Process,
        req_id: int,
        pending_frame: asyncio.Task[tuple[JsonDict, bytes]] | None,
    ) -> None:
        """Continuously drain worker stdout until the terminal 'done' frame arrives.

        Actively draining prevents the 64 KiB OS pipe from stalling worker writes
        while it breaks out of `with tts.stream(...)`, keeping the worker warm.
        """
        try:
            async with asyncio.timeout(self._ABORT_DRAIN_TIMEOUT_S):
                if pending_frame is not None:
                    header, _pcm = await pending_frame
                    if header.get("type") == "done" and int(header.get("req_id", 0)) == req_id:
                        self._apply_worker_state(header)
                        return
                while True:
                    header, _pcm = await self._read_frame(proc)
                    if header.get("type") == "done" and int(header.get("req_id", 0)) == req_id:
                        self._apply_worker_state(header)
                        return
        except TimeoutError:
            if pending_frame is not None and not pending_frame.done():
                pending_frame.cancel()
                with contextlib.suppress(BaseException):
                    await pending_frame
            await self._kill_if_current(proc, "abort drain timeout")
        except ConnectionError, asyncio.IncompleteReadError:
            await self._kill_if_current(proc, "worker pipe closed during abort")
        except asyncio.CancelledError:
            if pending_frame is not None and not pending_frame.done():
                pending_frame.cancel()
                with contextlib.suppress(BaseException):
                    await pending_frame
            raise
        except Exception as exc:
            log.debug("aborted worker stream ended with error: %s", exc)
            await self._kill_if_current(proc, "worker error during abort")
        finally:
            if self._drain_task is asyncio.current_task():
                self._drain_task = None

    def _apply_worker_state(self, state: JsonDict) -> None:
        self.active_device = str(state.get("device", self.active_device))
        self.active_quant = str(state.get("quant", self.active_quant))
        self.active_model = str(state.get("model", self.active_model))
        self.degraded = bool(state.get("degraded", self.degraded))
        if new_warnings := state.get("warnings"):
            if isinstance(new_warnings, list):
                self.warnings.extend(str(w) for w in new_warnings)

    async def synthesize_stream(
        self,
        text: str,
        voice: str,
        duration_delta: float,
        pause_ms: int,
        emit: Callable[[bytes], Any],
        *,
        voice_file: str | None = None,
        gain_db: float = 0.0,
        bit_depth: int = 16,
        trim_silence: bool | None = None,
    ) -> None:
        if self.is_worker:
            eff_trim = self.cfg.text.trim_silence if trim_silence is None else trim_silence
            for chunk in self._synth_stream_sync(
                text, voice, duration_delta, pause_ms,
                voice_file=voice_file, gain_db=gain_db,
                bit_depth=bit_depth, trim_silence=eff_trim,
            ):
                await emit(chunk)
            return

        sample_width = sample_width_for(bit_depth)
        while True:
            await self._await_drain()
            if not self.loaded:
                await self.ensure_loaded()
            async with self._io_lock:
                if self._drain_task is not None or not self.loaded:
                    continue
                proc = self._worker_proc
                if proc is None or proc.stdin is None or proc.stdout is None:
                    continue
                self._req_id += 1
                req_id = self._req_id
                payload = (json.dumps({
                    "cmd": "synth",
                    "req_id": req_id,
                    "text": text,
                    "voice": voice,
                    "voice_file": voice_file,
                    "duration_delta": duration_delta,
                    "gain_db": gain_db,
                    "pause_ms": pause_ms,
                    "bit_depth": bit_depth,
                    "trim_silence": self.cfg.text.trim_silence if trim_silence is None else trim_silence,
                }, ensure_ascii=False) + "\n").encode("utf-8")
                t0 = time.perf_counter()
                self._in_flight_req_id = req_id
                frame_task: asyncio.Task[tuple[JsonDict, bytes]] | None = None
                try:
                    proc.stdin.write(payload)
                    await proc.stdin.drain()
                    while True:
                        frame_task = asyncio.create_task(self._read_frame(proc), name=f"worker-frame-{req_id}")
                        header, pcm = await asyncio.shield(frame_task)
                        frame_task = None
                        ftype = header.get("type")
                        if ftype == "chunk":
                            if pcm:
                                self.stats.chunks += 1
                                self.stats.audio_s += len(pcm) / (sample_width * SAMPLE_RATE)
                                await emit(pcm)
                            continue
                        if ftype == "done":
                            self._apply_worker_state(header)
                            if header.get("aborted"):
                                raise asyncio.CancelledError("synthesis aborted")
                            if header.get("error"):
                                raise EngineError(str(header["error"]))
                            self.stats.segments += 1
                            seg_synth_s = header.get("synth_s")
                            self.stats.synth_s += (
                                float(seg_synth_s) if seg_synth_s is not None else (time.perf_counter() - t0)
                            )
                            self.touch()
                            return
                        raise EngineError(f"unexpected worker frame type: {ftype!r}")
                except asyncio.CancelledError:
                    self._signal_abort(req_id)
                    self._drain_task = asyncio.create_task(
                        self._finish_aborted_rpc(proc, req_id, frame_task),
                        name=f"worker-drain-{req_id}",
                    )
                    raise
                except (ConnectionError, asyncio.IncompleteReadError) as exc:
                    if frame_task is not None and not frame_task.done():
                        frame_task.cancel()
                        with contextlib.suppress(BaseException):
                            await frame_task
                    await self._kill_if_current(proc, "worker pipe closed")
                    raise EngineError("synthesis worker exited during synthesis (see daemon logs)") from exc
                finally:
                    if self._in_flight_req_id == req_id:
                        self._in_flight_req_id = None

    def interrupt(self) -> None:
        """Signal an in-flight streaming request to stop while keeping the worker warm."""
        if self.is_worker:
            return
        req_id = self._in_flight_req_id
        if req_id is not None:
            self._signal_abort(req_id)

    def pop_warnings(self) -> list[str]:
        out, self.warnings = self.warnings, []
        return out

    async def shutdown(self) -> None:
        with contextlib.suppress(Exception):
            await self.unload("shutdown")

    # ---- synchronous internals (worker process / offline bench) -------------
    @staticmethod
    def _import_ptts() -> Any:
        try:
            import ptts
            return ptts
        except ImportError as exc:
            msg = str(exc)
            if "libcu" in msg or "cuda" in msg.lower():
                raise EngineError(
                    f"ptts CUDA extension failed to load shared CUDA libraries ({msg}). "
                    "Rebuild with: phonon_installer.sh --hw nvidia  (or switch to CPU: phonon_installer.sh --hw cpu)"
                ) from exc
            raise EngineError(f"failed to import ptts: {msg}") from exc

    def _build_tts_kwargs(
        self,
        ptts_mod: Any,
        quant_arg: str | None,
        catalog_source: str | None,
        device: str,
        duration_delta: float = 0.0,
    ) -> tuple[JsonDict, JsonDict]:
        """Return (core_kwargs, optional_kwargs) for ptts.TTS()."""
        core: JsonDict = {"lang": "en"}
        optional: JsonDict = {}
        params: dict[str, inspect.Parameter] = {}
        accepts_var_kw = False
        sig_known = False
        for target in (ptts_mod.TTS, getattr(ptts_mod.TTS, "__new__", None), getattr(ptts_mod.TTS, "__init__", None)):
            if target is None:
                continue
            try:
                sig = inspect.signature(target)
                p = sig.parameters
                if any(name not in ("self", "cls", "args", "kwargs") for name in p):
                    params = dict(p)
                    accepts_var_kw = any(v.kind is inspect.Parameter.VAR_KEYWORD for v in p.values())
                    sig_known = True
                    break
            except TypeError, ValueError:
                continue

        def _set_core(key: str, value: Any) -> None:
            if value is not None and (not sig_known or accepts_var_kw or key in params):
                core[key] = value

        _set_core("quant", quant_arg)
        _set_core("voice_catalog", catalog_source)
        _set_core("device", device)

        opt_candidates: JsonDict = {
            "threads": _effective_threads(self.cfg.engine),
            "temperature": self.cfg.engine.temperature,
            "seed": self.cfg.engine.seed,
        }
        if duration_delta != 0.0:
            opt_candidates["conditions"] = {"duration_delta": duration_delta}
        for key, value in opt_candidates.items():
            if sig_known and not accepts_var_kw:
                if key in params:
                    core[key] = value
                else:
                    log.debug("ptts.TTS() does not accept %r (ignored)", key)
            else:
                optional[key] = value
        return core, optional

    def _register_voice(self, name: str, path: Path) -> None:
        if self._tts is None:
            return
        resolved_path = path.resolve()
        st = resolved_path.stat()
        fingerprint = f"{resolved_path}:{st.st_mtime_ns}:{st.st_size}"
        if self._registered_voices.get(name) == fingerprint:
            return
        add_voice = getattr(self._tts, "add_voice", None)
        if not callable(add_voice):
            raise VoiceError("installed ptts build does not expose tts.add_voice()")
        add_voice(name, str(resolved_path))
        self._registered_voices[name] = fingerprint

    def _local_catalog_has_voice(self, voice: str) -> bool | None:
        jsonl = self.paths.voice_catalog_dir / "voices.jsonl"
        if not jsonl.is_file():
            return None
        target = voice.strip().lower()
        for raw in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            for field_name in ("name", "id", "voice_id", "uid"):
                if str(entry.get(field_name) or "").strip().lower() == target:
                    return True
        return False

    def _register_configured_voices(self) -> None:
        for stem, path in discover_custom_voices(self.paths.custom_voices_dir).items():
            try:
                self._register_voice(stem, path)
            except Exception as exc:
                log.warning("skipping custom voice %s (%s): %s", stem, path, exc)
        if self.cfg.voice.custom_file.strip():
            name, path = resolve_voice_request(self.cfg.voice.custom_file, self.cfg.voice)
            if path is not None:
                self._register_voice(name, path)

    def _load_sync(
        self,
        device_override: str | None = None,
        *,
        duration_delta: float | None = None,
        run_warmup: bool = True,
    ) -> None:
        if self._tts is not None:
            return
        e = self.cfg.engine
        t0 = time.perf_counter()
        os.environ.setdefault("RAYON_NUM_THREADS", str(_effective_threads(e)))
        model_source, model_is_local, quant_arg, quant_warning = resolve_model_source(e, self.paths)
        catalog_source, catalog_is_local = resolve_voice_catalog(e, self.paths)
        if e.offline or (model_is_local and catalog_is_local):
            os.environ["HF_HUB_OFFLINE"] = "1"
        if quant_warning:
            log.warning("%s", quant_warning)
            self.warnings.append(quant_warning)
            self.degraded = True

        ptts_mod = self._import_ptts()
        req_device = device_override or e.device
        eff_delta = min(0.5, max(-0.5, float(self.cfg.voice.duration_delta if duration_delta is None else duration_delta)))
        if e.require_accelerator and req_device == "cpu":
            raise EngineError("engine.require_accelerator = true cannot be combined with engine.device = 'cpu'")

        def _instantiate(dev: str) -> tuple[Any, list[warnings.WarningMessage], bool]:
            core_kw, opt_kw = self._build_tts_kwargs(
                ptts_mod, quant_arg, catalog_source, dev, duration_delta=eff_delta,
            )
            kw = {**core_kw, **opt_kw}
            while True:
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    try:
                        return ptts_mod.TTS(model_source, **kw), caught, ("conditions" in kw)
                    except TypeError as exc:
                        msg = str(exc)
                        rejected = next(
                            (k for k in list(opt_kw) if f"'{k}'" in msg or f'"{k}"' in msg or k in msg),
                            None,
                        )
                        if rejected is not None:
                            opt_kw.pop(rejected)
                            kw.pop(rejected, None)
                            log.debug("ptts.TTS() rejected optional kwarg %r; retrying without it", rejected)
                            continue
                        if opt_kw:
                            log.debug("ptts.TTS() rejected optional kwargs %s; retrying with core kwargs", list(opt_kw))
                            opt_kw.clear()
                            kw = dict(core_kw)
                            continue
                        raise

        tts_obj: Any = None
        used_conditions = False
        actual_device = req_device
        try:
            tts_obj, caught, used_conditions = _instantiate(req_device)
            for w in caught:
                wmsg = str(w.message)
                log.warning("ptts: %s", wmsg)
                if "cpu" in wmsg.lower() and req_device != "cpu":
                    actual_device = "cpu"
                    self.degraded = True
                    self.warnings.append(wmsg)
            if req_device == "auto":
                dev_attr = getattr(tts_obj, "device", None)
                if isinstance(dev_attr, str) and dev_attr:
                    actual_device = dev_attr.lower()
                elif actual_device == "auto":
                    actual_device = "cpu" if self.degraded else "auto"
            if e.require_accelerator and actual_device == "cpu":
                raise EngineError("CUDA accelerator unavailable (refusing CPU fallback: engine.require_accelerator = true)")
        except EngineError:
            raise
        except Exception as exc:
            if req_device == "cpu" or e.require_accelerator:
                raise EngineError(f"failed to initialize Phonon on {req_device}: {exc}") from exc
            msg = f"CUDA initialization failed ({exc}); falling back to CPU"
            log.warning("%s", msg)
            self.warnings.append(msg)
            self.degraded = True
            actual_device = "cpu"
            try:
                tts_obj, _, used_conditions = _instantiate("cpu")
            except Exception as cpu_exc:
                raise EngineError(f"CPU fallback initialization failed: {cpu_exc}") from cpu_exc

        self._tts = tts_obj
        if eff_delta != 0.0:
            self._ctor_accepts_conditions = used_conditions
            self._active_duration_delta = eff_delta if used_conditions else 0.0
        else:
            self._active_duration_delta = 0.0
        try:
            stream_params = inspect.signature(tts_obj.stream).parameters
            self._stream_accepts_conditions = "conditions" in stream_params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in stream_params.values()
            )
        except TypeError, ValueError:
            self._stream_accepts_conditions = False
        self._registered_voices.clear()
        self._register_configured_voices()
        self.active_device = actual_device
        self.active_quant = quant_arg or "f32"
        self.active_model = Path(model_source).name if model_is_local else model_source
        self.stats.loads += 1
        self.stats.last_load_s = time.perf_counter() - t0
        log.info(
            "Phonon ready in %.2fs; model=%s; device=%s; quant=%s; duration_delta=%+.2f; threads=%d",
            self.stats.last_load_s, self.active_model, self.active_device,
            self.active_quant, self._active_duration_delta, _effective_threads(e),
        )

        if run_warmup and e.warmup:
            try:
                vname, vpath = resolve_voice_request(None, self.cfg.voice, self.paths.custom_voices_dir)
                t1 = time.perf_counter()
                for _ in self._synth_stream_sync(
                    "Ready.", vname, eff_delta, 0,
                    voice_file=str(vpath) if vpath else None,
                    gain_db=0.0, bit_depth=16, trim_silence=True,
                ):
                    pass
                log.info("Warm-up pass took %.0f ms", (time.perf_counter() - t1) * 1000)
            except Exception as exc:
                if actual_device != "cpu" and not e.require_accelerator:
                    self.fallback_to_cpu(exc)
                else:
                    self._unload_sync("warmup failed")
                    raise EngineError(f"warmup failed: {exc}") from exc
        self.touch()

    def fallback_to_cpu(self, error: Exception) -> None:
        if self.active_device == "cpu" or self.cfg.engine.require_accelerator:
            raise error
        msg = f"accelerator synthesis failed ({error}); continuing on CPU"
        log.warning("%s", msg)
        prev_delta = getattr(self, "_active_duration_delta", 0.0)
        self._unload_sync("CPU fallback")
        self.cfg = dataclasses.replace(
            self.cfg, engine=dataclasses.replace(self.cfg.engine, device="cpu", warmup=False)
        )
        self._load_sync(device_override="cpu", duration_delta=prev_delta, run_warmup=False)
        self.degraded = True
        self.warnings.append(msg)

    def _unload_sync(self, reason: str) -> None:
        self._tts = None
        self._registered_voices.clear()
        self._active_duration_delta = 0.0
        self._ctor_accepts_conditions = True
        self._stream_accepts_conditions = False
        self.active_device = "none"
        self.active_quant = "none"
        self.active_model = "none"
        gc.collect()
        log.info("Phonon unloaded (%s). Driver contexts release completely on worker exit.", reason)

    def _synth_stream_sync(
        self,
        text: str,
        voice: str,
        duration_delta: float,
        pause_ms: int,
        *,
        voice_file: str | None = None,
        gain_db: float = 0.0,
        bit_depth: int = 16,
        trim_silence: bool = True,
        abort_event: threading.Event | None = None,
    ) -> Iterable[bytes]:
        np = _get_np()

        if self._tts is None:
            raise EngineError("engine not loaded")
        if abort_event is not None and abort_event.is_set():
            raise _AbortedError()

        delta = min(0.5, max(-0.5, float(duration_delta)))
        eff_gain = min(12.0, max(-12.0, float(gain_db)))
        cur_delta = self._active_duration_delta
        accepts_cond = self._stream_accepts_conditions
        if not accepts_cond and self._ctor_accepts_conditions and abs(delta - cur_delta) > 1e-6:
            prev_device = self.active_device
            self._unload_sync(f"duration_delta change {cur_delta:+.2f} -> {delta:+.2f}")
            self._load_sync(
                device_override=prev_device if prev_device not in ("none", "auto") else None,
                duration_delta=delta,
                run_warmup=False,
            )
            if abort_event is not None and abort_event.is_set():
                raise _AbortedError()
            cur_delta = self._active_duration_delta
            accepts_cond = self._stream_accepts_conditions

        tts = self._tts
        if voice_file:
            self._register_voice(voice, Path(voice_file))

        stable_text = _stabilize_segment_text(text)
        stream_kwargs: JsonDict = {"voice": voice}
        if accepts_cond and (delta != 0.0 or abs(cur_delta) > 1e-6):
            stream_kwargs["conditions"] = {"duration_delta": delta}

        compute_s = 0.0
        step_t0 = time.perf_counter()
        raw_samples = 0
        emitted_samples = 0
        emitted_speech = False
        trimmed_frames = 0
        tail_hold: Any = None
        trimmed_cache: list[Any] = []

        def _process_and_hold(raw_arr: Any) -> Any | None:
            nonlocal emitted_speech, tail_hold
            processed = _apply_gain_limiter(raw_arr, eff_gain)
            if not emitted_speech:
                processed = _cosine_fade_in(processed)
                emitted_speech = True
            combined = np.concatenate((tail_hold, processed)) if tail_hold is not None else processed
            if combined.size > FADE_SAMPLES:
                to_emit = combined[:-FADE_SAMPLES]
                tail_hold = combined[-FADE_SAMPLES:].copy()
                return to_emit
            tail_hold = combined.copy()
            return None

        try:
            with tts.stream(stable_text, **stream_kwargs) as audio:
                sr = getattr(audio, "sample_rate", SAMPLE_RATE)
                if sr != SAMPLE_RATE:
                    raise EngineError(f"unexpected Phonon sample rate {sr} (expected {SAMPLE_RATE})")
                for chunk in audio:
                    if abort_event is not None and abort_event.is_set():
                        raise _AbortedError()
                    samples = np.asarray(chunk, dtype=np.float32).reshape(-1)
                    if samples.size == 0:
                        continue
                    if not np.isfinite(samples).all():
                        raise InferenceError("model produced non-finite audio")
                    raw_samples += samples.size
                    if trim_silence and not emitted_speech and trimmed_frames < MAX_TRIM_FRAMES:
                        if float(np.max(np.abs(samples))) < SILENCE_THRESHOLD:
                            trimmed_frames += 1
                            trimmed_cache.append(samples)
                            continue
                    if trimmed_cache:
                        trimmed_cache.clear()
                    to_emit = _process_and_hold(samples)
                    if to_emit is not None:
                        emitted_samples += to_emit.size
                        self.stats.chunks += 1
                        pcm = _quantize_pcm(to_emit, bit_depth)
                        compute_s += time.perf_counter() - step_t0
                        yield pcm
                        step_t0 = time.perf_counter()
        except DuskyError, _AbortedError:
            raise
        except Exception as exc:
            msg_l = str(exc).lower()
            if (
                not emitted_speech
                and not voice_file
                and voice.lower() != "default"
                and self._local_catalog_has_voice(voice) is False
                and ("voice" in msg_l or "not found" in msg_l or "unknown" in msg_l)
            ):
                raise VoiceError(
                    f"voice {voice!r} is not in the local offline catalog ({self.paths.voice_catalog_dir}); "
                    "run 'phonon_installer.sh --all-en-voices' to cache UK & Character voices, "
                    "or 'dusky_phonon --voices' to list installed voices"
                ) from exc
            raise

        if abort_event is not None and abort_event.is_set():
            raise _AbortedError()
        if raw_samples == 0:
            raise InferenceError("model produced empty audio")
        if not emitted_speech and trimmed_cache:
            for samples in trimmed_cache:
                to_emit = _process_and_hold(samples)
                if to_emit is not None:
                    emitted_samples += to_emit.size
                    self.stats.chunks += 1
                    pcm = _quantize_pcm(to_emit, bit_depth)
                    compute_s += time.perf_counter() - step_t0
                    yield pcm
                    step_t0 = time.perf_counter()
            trimmed_cache.clear()

        tail_parts: list[Any] = []
        if tail_hold is not None and tail_hold.size > 0:
            tail_parts.append(_cosine_fade_out(tail_hold))
            tail_hold = None
        if pause_ms > 0:
            tail_parts.append(np.zeros(SAMPLE_RATE * pause_ms // 1000, dtype=np.float32))
        if tail_parts:
            tail = np.concatenate(tail_parts) if len(tail_parts) > 1 else tail_parts[0]
            emitted_samples += tail.size
            self.stats.chunks += 1
            pcm = _quantize_pcm(tail, bit_depth)
            compute_s += time.perf_counter() - step_t0
            yield pcm
            step_t0 = time.perf_counter()

        compute_s += time.perf_counter() - step_t0
        self._last_segment_synth_s = compute_s
        self.stats.segments += 1
        self.stats.synth_s += compute_s
        self.stats.audio_s += emitted_samples / SAMPLE_RATE
        self.touch()
        log.debug(
            "segment: %d chars -> %.2fs audio in %.0f ms (trimmed=%d frames)",
            len(text), emitted_samples / SAMPLE_RATE, compute_s * 1000, trimmed_frames,
        )


# =============================================================================
#  Jobs & Locking
# =============================================================================
@dataclass(slots=True, frozen=True)
class _StreamReady:
    pass


@dataclass(slots=True, frozen=True)
class _BatchMarker:
    seqs: tuple[int, ...]
    start_s: float


type _ChunkItem = bytes | _StreamReady | _BatchMarker | None


@dataclass(slots=True, eq=False)
class Job:
    id: str
    preview: str
    title: str
    digest: str
    segments: list[Segment]
    chars: int
    voice: str
    voice_file: str | None
    duration_delta: float
    mpv_speed: float
    gain_db: float
    mode: str
    env: dict[str, str]
    client: str
    bit_depth: int = 16
    window: bool = True
    streaming: bool = False
    truncated: bool = False
    created: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    finished_at: float | None = None
    state: str = "queued"
    segments_done: int = 0
    chunks_done: int = 0
    audio_s: float = 0.0
    error: str | None = None
    cancel_reason: str | None = None
    cancelling: bool = False
    terminal_emitted: bool = False
    stream_ended: bool = False
    ended_with_silence: bool = False
    player: MpvPlayer | None = None
    stream_queue: asyncio.Queue[tuple[int | None, str] | None] | None = None
    subscribers: list[asyncio.Queue[JsonDict]] = field(default_factory=list)

    @property
    def ttfa_ms(self) -> int | None:
        return round((self.started_at - self.created) * 1000) if self.started_at else None

    def summary(self) -> JsonDict:
        return {
            "id": self.id, "state": self.state, "preview": self.preview, "chars": self.chars,
            "segments": self.segments_done if self.streaming else len(self.segments),
            "segments_done": self.segments_done,
            "chunks_done": self.chunks_done, "audio_s": round(self.audio_s, 2),
            "ttfa_ms": self.ttfa_ms, "voice": self.voice, "voice_file": self.voice_file,
            "duration_delta": self.duration_delta, "mpv_speed": self.mpv_speed, "mode": self.mode,
            "window": self.window, "streaming": self.streaming,
            "error": self.error, "cancel_reason": self.cancel_reason, "truncated": self.truncated,
        }


class InstanceLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self, timeout_s: float = 0.5) -> bool:
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(0.025)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
            self._fd = None


def activation_socket() -> socket.socket | None:
    """systemd socket activation (`sd_listen_fds` semantics, fd 3)."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    count = int(os.environ.get("LISTEN_FDS", "0") or 0)
    if count < 1:
        return None
    if count > 1:
        raise DuskyError(f"expected exactly one activation socket, got {count}")
    sock = socket.socket(fileno=3)
    if sock.family != socket.AF_UNIX or sock.type != socket.SOCK_STREAM:
        raise DuskyError("activation fd 3 is not an AF_UNIX/SOCK_STREAM socket")
    for key in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(key, None)
    return sock


# =============================================================================
#  Daemon
# =============================================================================
class Daemon:
    def __init__(self, cfg: Config, paths: Paths) -> None:
        self.cfg = cfg
        self.paths = paths
        self.engine = Engine(cfg, paths)
        self.jobs: asyncio.Queue[Job] = asyncio.Queue()
        self.server: asyncio.base_events.Server | None = None
        self.current: Job | None = None
        self.last_job: Job | None = None
        self.clients = 0
        self.started = time.monotonic()
        self.last_activity = time.monotonic()
        self.jobs_total = 0
        self._job_task: asyncio.Task[None] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._idle_wakeup = asyncio.Event()
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._shutdown = asyncio.Event()
        self._shutdown_reason = ""
        self._owns_socket = False
        self._last_raw_digest = ""
        self._last_raw_digest_at = 0.0
        self._last_digest = ""
        self._last_digest_at = 0.0
        self._notified_degraded = False
        self._job_counter = 0
        self._prepare_generation = 0
        self._preparing = 0
        self._unload_gate = asyncio.Event()
        self._unload_gate.set()
        self._known_custom_voices = discover_custom_voices(paths.custom_voices_dir)
        self.is_synthesizing = False

    def _poke_idle(self) -> None:
        self._idle_wakeup.set()

    # ---- lifecycle ----------------------------------------------------------
    async def serve(self) -> int:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(self._loop_exception_handler)
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.request_shutdown, sig.name)
        loop.add_signal_handler(signal.SIGHUP, lambda: self._spawn(self._reload_config(), "reload"))

        listen = activation_socket()
        if listen is None:
            listen = self._bind_socket()
            log.info("Listening on %s (standalone)", self.paths.socket)
        else:
            log.info("Listening on inherited socket %s (systemd socket activation)", listen.getsockname())
        self.server = await asyncio.start_unix_server(
            self._handle_client, sock=listen,
            limit=self.cfg.daemon.max_request_bytes,
            cleanup_socket=self._owns_socket,
        )
        self._worker_task = asyncio.create_task(self._worker(), name="worker")
        self._idle_task = asyncio.create_task(self._idle_ticker(), name="idle-ticker")
        with contextlib.suppress(OSError):
            self.paths.socket.with_name("daemon.pid").write_text(f"{os.getpid()}\n")
        sd_notify("READY=1\nSTATUS=Idle (model not loaded)")
        log.info(
            "%s %s ready (pid %d, python %s, free-threading=%s)",
            APP_TITLE, VERSION, os.getpid(), sys.version.split()[0],
            "on" if not sys._is_gil_enabled() else "off",
        )
        await self._shutdown.wait()
        log.info("Shutting down (%s)", self._shutdown_reason)
        await self._graceful_shutdown()
        return 0

    def _bind_socket(self) -> socket.socket:
        path = self.paths.socket
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
        if path.is_socket() or path.exists():
            path.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path))
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        sock.listen(32)
        self._owns_socket = True
        return sock

    def request_shutdown(self, reason: str) -> None:
        if not self._shutdown.is_set():
            self._shutdown_reason = reason
            self._shutdown.set()
            self._poke_idle()

    async def _graceful_shutdown(self) -> None:
        sd_notify("STOPPING=1")
        with contextlib.suppress(OSError):
            self.paths.socket.with_name("daemon.pid").unlink(missing_ok=True)
        if self.server is not None:
            self.server.close()
        for task in list(self._client_tasks):
            task.cancel()
        self._unload_gate.set()
        self.stop_all("shutdown")
        self.jobs.shutdown(immediate=True)
        if self._idle_task is not None:
            self._idle_task.cancel()
        pending = [t for t in (self._worker_task, self._idle_task, self._job_task) if t is not None]
        pending += list(self._client_tasks) + list(self._bg_tasks)
        with contextlib.suppress(Exception):
            async with asyncio.timeout(4.0):
                await asyncio.gather(*pending, return_exceptions=True)
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
        if self.server is not None:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(1.0):
                    await self.server.wait_closed()
        await self.engine.shutdown()
        if self._owns_socket:
            self.paths.socket.unlink(missing_ok=True)

    def _loop_exception_handler(self, loop: asyncio.AbstractEventLoop, context: JsonDict) -> None:
        exc = context.get("exception")
        log.error("asyncio: %s", context.get("message"), exc_info=exc)

    def _spawn(self, coro: Any, name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _set_status(self, text: str) -> None:
        sd_notify(f"STATUS={text}")

    # ---- desktop notifications ----------------------------------------------
    def notify(self, summary: str, body: str, urgency: str = "normal", env: dict[str, str] | None = None) -> None:
        if not self.cfg.daemon.desktop_notifications or shutil.which("notify-send") is None:
            return

        async def _run() -> None:
            with contextlib.suppress(Exception):
                proc = await asyncio.create_subprocess_exec(
                    "notify-send", "-a", APP_TITLE, "-u", urgency, "-t", "5000",
                    "-h", f"string:x-canonical-private-synchronous:{APP_NAME}", summary, body,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    env=self._player_env(env or {}),
                )
                await proc.wait()

        self._spawn(_run(), "notify")

    def _player_env(self, job_env: dict[str, str]) -> dict[str, str]:
        env = os.environ.copy()
        env.update({k: v for k, v in job_env.items() if k in CLIENT_ENV_KEYS and isinstance(v, str)})
        return env

    # ---- control connections ------------------------------------------------
    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        self.clients += 1
        try:
            while not self._shutdown.is_set():
                try:
                    async with asyncio.timeout(self.cfg.daemon.request_timeout_s):
                        line = await reader.readline()
                except TimeoutError:
                    break
                except ValueError, asyncio.LimitOverrunError:
                    await self._send(writer, {"ok": False, "error": "request exceeds daemon.max_request_bytes"})
                    break
                if not line:
                    break
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("request must be a JSON object")
                except ValueError as exc:
                    await self._send(writer, {"ok": False, "error": f"invalid JSON request: {exc}"})
                    continue
                if not await self._dispatch(request, reader, writer):
                    break
        except ConnectionError, BrokenPipeError, asyncio.CancelledError:
            pass
        finally:
            self.clients -= 1
            if task is not None:
                self._client_tasks.discard(task)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            self._poke_idle()

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, message: JsonDict) -> None:
        writer.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        await writer.drain()

    async def _dispatch(self, req: JsonDict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        cmd = req.get("cmd")
        if cmd not in ("ping", "status"):
            self.last_activity = time.monotonic()
        match cmd:
            case "ping":
                await self._send(writer, {"ok": True, "event": "pong", "version": VERSION, "protocol": PROTOCOL, "pid": os.getpid()})
            case "status":
                await self._send(writer, await self._status())
            case "speak":
                await self._cmd_speak(req, writer)
            case "stream_start":
                return await self._cmd_stream_start(req, reader, writer)
            case "stream_chunk" | "stream_end" | "stream_abort":
                await self._send(writer, {"ok": False, "error": f"{cmd} requires an active stream_start session"})
            case "stop":
                had_job = self.current is not None
                flushed = self.stop_all("stop command")
                await self._send(writer, {"ok": True, "event": "stopped", "was_playing": had_job, "flushed": flushed})
            case "pause":
                await self._send(writer, await self._cmd_pause())
            case "unload":
                self._unload_gate.clear()
                try:
                    self.stop_all("unload command")
                    if self._job_task is not None:
                        await asyncio.gather(self._job_task, return_exceptions=True)
                    await self.engine.unload("unload command")
                finally:
                    self._unload_gate.set()
                self._set_status("Idle (model not loaded)")
                self._poke_idle()
                await self._send(writer, {"ok": True, "event": "unloaded"})
            case "reload":
                await self._send(writer, await self._reload_config())
            case "loglevel":
                level = str(req.get("level", "INFO")).upper()
                if level not in _CHOICES[("logging", "level")]:
                    await self._send(writer, {"ok": False, "error": f"invalid level {level}"})
                else:
                    logging.getLogger().setLevel(level)
                    self.cfg = dataclasses.replace(self.cfg, logging=dataclasses.replace(self.cfg.logging, level=level))
                    self.engine.cfg = self.cfg
                    await self._send(writer, {"ok": True, "event": "loglevel", "level": level})
            case "shutdown":
                await self._send(writer, {"ok": True, "event": "shutting_down"})
                self.request_shutdown("shutdown command")
            case _:
                await self._send(writer, {"ok": False, "error": f"unknown command {cmd!r}"})
        return True

    async def _cmd_pause(self) -> JsonDict:
        job = self.current
        if job is None or job.player is None or job.player.proc is None:
            return {"ok": True, "event": "pause", "paused": None, "note": "nothing is playing"}
        try:
            paused = await job.player.toggle_pause()
        except DuskyError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "event": "pause", "paused": paused, "job": job.id}

    def _parse_speak_params(
        self, req: JsonDict,
    ) -> tuple[str, str, str | None, float, float, float, bool, dict[str, str], str]:
        cfg = self.cfg
        mode = str(req.get("mode") or cfg.daemon.default_mode)
        if mode not in ("interrupt", "enqueue"):
            raise ValueError(f"invalid mode {mode!r}")
        voice_name, voice_path = resolve_voice_request(
            req.get("voice"), cfg.voice, self.paths.custom_voices_dir,
        )
        raw_delta = req.get("duration_delta")
        if isinstance(raw_delta, bool):
            raise ValueError("duration_delta must be a number")
        duration_delta = cfg.voice.duration_delta if raw_delta is None else float(raw_delta)
        raw_speed = req.get("mpv_speed")
        if isinstance(raw_speed, bool):
            raise ValueError("speed must be a number")
        mpv_speed = cfg.playback.mpv_speed if raw_speed is None else float(raw_speed)
        raw_gain = req.get("gain_db")
        if isinstance(raw_gain, bool):
            raise ValueError("gain_db must be a number")
        gain_db = cfg.voice.gain_db if raw_gain is None else float(raw_gain)
        raw_window = req.get("window")
        if raw_window is None:
            window = cfg.playback.window
        elif isinstance(raw_window, bool):
            window = raw_window
        else:
            raise ValueError("window must be a boolean")
        if not math.isfinite(duration_delta) or not -0.5 <= duration_delta <= 0.5:
            raise ValueError("duration_delta must be within -0.5 .. 0.5")
        if not math.isfinite(mpv_speed) or not 0.5 <= mpv_speed <= 2.0:
            raise ValueError("speed must be within 0.5 .. 2.0")
        if not math.isfinite(gain_db) or not -12.0 <= gain_db <= 12.0:
            raise ValueError("gain_db must be within -12.0 .. 12.0")
        voice_file = str(voice_path.resolve()) if voice_path is not None else None
        raw_env = req.get("env") if isinstance(req.get("env"), dict) else {}
        env = {k: str(v) for k, v in raw_env.items() if k in CLIENT_ENV_KEYS}
        client = str(req.get("client") or "unknown")
        return mode, voice_name, voice_file, duration_delta, mpv_speed, gain_db, window, env, client

    async def _cmd_speak(self, req: JsonDict, writer: asyncio.StreamWriter) -> None:
        cfg = self.cfg
        text = req.get("text")
        if not isinstance(text, str) or not text.strip():
            await self._send(writer, {"ok": False, "error": "empty text"})
            return
        truncated = False
        if cfg.text.max_chars > 0 and len(text) > cfg.text.max_chars:
            text, truncated = text[:cfg.text.max_chars], True

        try:
            mode, voice_name, voice_file, duration_delta, mpv_speed, gain_db, window, env, client = (
                self._parse_speak_params(req)
            )
        except (VoiceError, ValueError, TypeError) as exc:
            await self._send(writer, {"ok": False, "error": str(exc)})
            return

        if mode == "enqueue" and self.jobs.qsize() >= cfg.daemon.max_queue:
            await self._send(writer, {"ok": False, "error": f"queue full ({cfg.daemon.max_queue})"})
            return

        wait = str(req.get("wait") or "accepted")
        now = time.monotonic()
        raw_digest = hashlib.blake2b(
            json.dumps([text, voice_name, voice_file, duration_delta, mpv_speed, gain_db], ensure_ascii=False).encode(),
            digest_size=16,
        ).hexdigest()
        if raw_digest == self._last_raw_digest and now - self._last_raw_digest_at < cfg.daemon.dedup_window_s:
            self._last_raw_digest_at = now
            await self._send(writer, {"ok": True, "event": "deduplicated", "window_s": cfg.daemon.dedup_window_s})
            return

        prev_raw_digest, prev_raw_digest_at = self._last_raw_digest, self._last_raw_digest_at
        self._last_raw_digest, self._last_raw_digest_at = raw_digest, now

        def _revert_raw_digest() -> None:
            if self._last_raw_digest == raw_digest:
                self._last_raw_digest = prev_raw_digest
                self._last_raw_digest_at = prev_raw_digest_at

        generation = self._prepare_generation
        self.engine.touch()
        self._preparing += 1
        try:
            paragraphs, segments = await asyncio.to_thread(prepare_text, text, cfg.text)
        except BaseException:
            _revert_raw_digest()
            raise
        finally:
            self._preparing -= 1
            self.engine.touch()
            self._poke_idle()
        if generation != self._prepare_generation:
            await self._send(writer, {"ok": True, "event": "cancelled", "reason": "superseded during text preparation"})
            return
        if not segments:
            _revert_raw_digest()
            await self._send(writer, {"ok": False, "error": "nothing readable after normalisation"})
            return

        flat = flatten_paragraphs(paragraphs)
        digest = hashlib.blake2b(
            json.dumps([flat, voice_name, voice_file, duration_delta, mpv_speed, gain_db], ensure_ascii=False).encode(),
            digest_size=16,
        ).hexdigest()
        now = time.monotonic()
        if digest == self._last_digest and now - self._last_digest_at < cfg.daemon.dedup_window_s:
            self._last_raw_digest_at = now
            self._last_digest_at = now
            await self._send(writer, {"ok": True, "event": "deduplicated", "window_s": cfg.daemon.dedup_window_s})
            return

        if mode == "interrupt":
            self.stop_all("superseded by a new request")
        if self.jobs.qsize() >= cfg.daemon.max_queue:
            _revert_raw_digest()
            await self._send(writer, {"ok": False, "error": f"queue full ({cfg.daemon.max_queue})"})
            return

        self._job_counter += 1
        job = Job(
            id=f"{self._job_counter:04d}-{digest[:6]}",
            preview=flat[:80].replace("\n", " "),
            title=make_slug(paragraphs),
            digest=digest,
            segments=segments,
            chars=len(flat),
            voice=voice_name,
            voice_file=voice_file,
            duration_delta=duration_delta,
            mpv_speed=mpv_speed,
            gain_db=gain_db,
            mode=mode,
            env=env,
            client=client,
            bit_depth=cfg.archive.bit_depth,
            window=window,
            truncated=truncated,
        )
        events: asyncio.Queue[JsonDict] | None = None
        if wait == "done":
            events = asyncio.Queue()
            job.subscribers.append(events)
        queued_ahead = self.jobs.qsize() + (1 if self.current else 0)
        self.jobs.put_nowait(job)
        self._last_raw_digest, self._last_raw_digest_at = raw_digest, now
        self._last_digest, self._last_digest_at = digest, now
        self.jobs_total += 1
        self.last_activity = now
        self._poke_idle()
        log.info(
            "job %s accepted: %d chars, %d segments, voice=%s, duration_delta=%+.2f, mpv_speed=%.2fx, mode=%s, window=%s, client=%s",
            job.id, job.chars, len(segments), voice_name, duration_delta, mpv_speed, mode, window, job.client,
        )
        await self._send(writer, {
            "ok": True, "event": "accepted", "job": job.id, "chars": job.chars, "segments": len(segments),
            "paragraphs": len(paragraphs), "queued_ahead": queued_ahead, "mode": mode, "voice": voice_name,
            "duration_delta": duration_delta, "mpv_speed": mpv_speed, "window": window, "truncated": truncated,
            "engine_loaded": self.engine.loaded,
        })
        if events is None:
            return
        try:
            while True:
                message = await events.get()
                await self._send(writer, message)
                if message.get("event") in TERMINAL_EVENTS:
                    break
        finally:
            with contextlib.suppress(ValueError):
                job.subscribers.remove(events)

    async def _cmd_stream_start(
        self, req: JsonDict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> bool:
        cfg = self.cfg
        try:
            mode, voice_name, voice_file, duration_delta, mpv_speed, gain_db, window, env, client = (
                self._parse_speak_params(req)
            )
        except (VoiceError, ValueError, TypeError) as exc:
            await self._send(writer, {"ok": False, "error": str(exc)})
            return True

        if mode == "enqueue" and self.jobs.qsize() >= cfg.daemon.max_queue:
            await self._send(writer, {"ok": False, "error": f"queue full ({cfg.daemon.max_queue})"})
            return True

        if mode == "interrupt":
            self.stop_all("superseded by a new request")
        if self.jobs.qsize() >= cfg.daemon.max_queue:
            await self._send(writer, {"ok": False, "error": f"queue full ({cfg.daemon.max_queue})"})
            return True

        self._job_counter += 1
        stream_queue: asyncio.Queue[tuple[int | None, str] | None] = asyncio.Queue()
        events: asyncio.Queue[JsonDict] = asyncio.Queue()
        job = Job(
            id=f"{self._job_counter:04d}-stream",
            preview="",
            title="stream",
            digest="",
            segments=[],
            chars=0,
            voice=voice_name,
            voice_file=voice_file,
            duration_delta=duration_delta,
            mpv_speed=mpv_speed,
            gain_db=gain_db,
            mode=mode,
            env=env,
            client=client,
            bit_depth=cfg.archive.bit_depth,
            window=window,
            streaming=True,
            stream_queue=stream_queue,
            subscribers=[events],
        )
        queued_ahead = self.jobs.qsize() + (1 if self.current else 0)
        self.jobs.put_nowait(job)
        self.jobs_total += 1
        self.last_activity = time.monotonic()
        self._poke_idle()
        log.info(
            "stream job %s accepted: voice=%s, duration_delta=%+.2f, mpv_speed=%.2fx, mode=%s, window=%s, client=%s",
            job.id, voice_name, duration_delta, mpv_speed, mode, window, job.client,
        )
        try:
            await self._send(writer, {
                "ok": True, "event": "accepted", "job": job.id, "queued_ahead": queued_ahead, "mode": mode,
                "voice": voice_name, "duration_delta": duration_delta, "mpv_speed": mpv_speed,
                "window": window, "streaming": True, "engine_loaded": self.engine.loaded,
            })
        except BaseException:
            with contextlib.suppress(ValueError):
                job.subscribers.remove(events)
            self.cancel_job(job, "client disconnected")
            raise
        await self._serve_stream_session(job, reader, writer, events)
        return False

    async def _serve_stream_session(
        self,
        job: Job,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        events: asyncio.Queue[JsonDict],
    ) -> None:
        stream_queue = job.stream_queue
        assert stream_queue is not None
        cfg = self.cfg
        raw_chars = 0

        async def _read_cmds() -> None:
            nonlocal raw_chars
            while not self._shutdown.is_set():
                try:
                    line = await reader.readline()
                except ValueError, asyncio.LimitOverrunError:
                    events.put_nowait({"ok": False, "error": "request exceeds daemon.max_request_bytes"})
                    self.cancel_job(job, "request too large")
                    return
                except ConnectionError, BrokenPipeError:
                    if not job.stream_ended:
                        self.cancel_job(job, "client disconnected")
                    return
                if not line:
                    if not job.stream_ended:
                        self.cancel_job(job, "client disconnected")
                    return
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError("request must be a JSON object")
                except ValueError as exc:
                    events.put_nowait({"ok": False, "error": f"invalid JSON request: {exc}"})
                    continue
                cmd = msg.get("cmd")
                match cmd:
                    case "stream_chunk":
                        if job.stream_ended:
                            events.put_nowait({"ok": False, "error": "stream_chunk received after stream_end"})
                            continue
                        text = msg.get("text")
                        if not isinstance(text, str):
                            events.put_nowait({"ok": False, "error": "stream_chunk text must be a string"})
                            continue
                        raw_seq = msg.get("seq")
                        if raw_seq is not None and (isinstance(raw_seq, bool) or not isinstance(raw_seq, int)):
                            events.put_nowait({"ok": False, "error": "stream_chunk seq must be an integer"})
                            continue
                        if not text.strip():
                            continue
                        if cfg.text.max_chars > 0:
                            remaining = cfg.text.max_chars - raw_chars
                            if remaining <= 0:
                                job.truncated = True
                                continue
                            if len(text) > remaining:
                                text = text[:remaining]
                                job.truncated = True
                        raw_chars += len(text)
                        self.last_activity = time.monotonic()
                        stream_queue.put_nowait((raw_seq, text))
                    case "stream_end":
                        if not job.stream_ended:
                            job.stream_ended = True
                            self.last_activity = time.monotonic()
                            stream_queue.put_nowait(None)
                    case "stream_abort":
                        self.cancel_job(job, "stream aborted")
                        return
                    case _:
                        events.put_nowait({"ok": False, "error": f"unknown stream command {cmd!r}"})

        async def _write_events() -> None:
            try:
                while True:
                    message = await events.get()
                    await self._send(writer, message)
                    if message.get("event") in TERMINAL_EVENTS:
                        return
            except ConnectionError, BrokenPipeError:
                self.cancel_job(job, "client disconnected")

        read_task = asyncio.create_task(_read_cmds(), name=f"stream-read-{job.id}")
        write_task = asyncio.create_task(_write_events(), name=f"stream-write-{job.id}")
        try:
            await write_task
        finally:
            if not read_task.done():
                read_task.cancel()
            if not write_task.done():
                write_task.cancel()
            await asyncio.gather(read_task, write_task, return_exceptions=True)
            with contextlib.suppress(ValueError):
                job.subscribers.remove(events)
            if not job.terminal_emitted and not job.stream_ended:
                self.cancel_job(job, "client disconnected")

    async def _status(self) -> JsonDict:
        job = self.current
        current: JsonDict | None = None
        if job is not None:
            current = job.summary()
            if job.player is not None:
                current["paused"] = job.player.paused
                current["paused_for_cache"] = job.player.paused_for_cache
                current["time_pos"] = await job.player.time_pos()
        st = self.engine.stats
        return {
            "ok": True, "event": "status", "version": VERSION, "protocol": PROTOCOL, "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - self.started, 1),
            "python": sys.version.split()[0], "free_threading": not sys._is_gil_enabled(),
            "socket": str(self.paths.socket), "socket_activated": not self._owns_socket,
            "config": str(self.paths.config_file),
            "engine": {
                "loaded": self.engine.loaded,
                "requested_model": self.cfg.engine.model,
                "requested_device": self.cfg.engine.device,
                "requested_quant": self.cfg.engine.quant,
                "active_model": self.engine.active_model,
                "active_device": self.engine.active_device,
                "active_quant": self.engine.active_quant,
                "degraded": self.engine.degraded,
                "threads": _effective_threads(self.cfg.engine),
                "idle_s": round(time.monotonic() - self.engine.last_used, 1),
                "model_idle_timeout_s": self.cfg.engine.model_idle_timeout_s,
                "stats": {
                    "loads": st.loads, "last_load_s": round(st.last_load_s, 3),
                    "segments": st.segments, "chunks": st.chunks,
                    "synth_s": round(st.synth_s, 3), "audio_s": round(st.audio_s, 3),
                    "rtf": round(st.rtf, 4) if st.rtf is not None else None,
                },
            },
            "voice": {
                "name": self.cfg.voice.name,
                "custom_file": self.cfg.voice.custom_file,
                "duration_delta": self.cfg.voice.duration_delta,
                "gain_db": self.cfg.voice.gain_db,
            },
            "playback": {"mpv_speed": self.cfg.playback.mpv_speed, "audio_buffer_s": self.cfg.playback.audio_buffer_s},
            "queue": {"depth": self.jobs.qsize(), "max": self.cfg.daemon.max_queue, "total_jobs": self.jobs_total},
            "current": current,
            "last_job": self.last_job.summary() if self.last_job else None,
            "clients": self.clients,
            "rss_mb": round(_rss_bytes() / (1024 * 1024), 1),
        }

    async def _reload_config(self) -> JsonDict:
        try:
            new_cfg = load_config(self.paths.config_file)
        except ConfigError as exc:
            log.error("config reload failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        engine_changed = new_cfg.engine != self.cfg.engine
        self.cfg = new_cfg
        self.paths = resolve_paths(new_cfg, self.paths.config_file, str(self.paths.socket))
        self.engine.cfg = new_cfg
        self.engine.paths = self.paths
        logging.getLogger().setLevel(new_cfg.logging.level)
        new_custom = discover_custom_voices(self.paths.custom_voices_dir)
        removed_custom = set(self._known_custom_voices) - set(new_custom)
        self._known_custom_voices = new_custom
        if engine_changed or removed_custom:
            self._notified_degraded = False
            self.engine.reload_pending = True
            if self.current is None:
                await self.engine.unload("configuration reload")
        self._poke_idle()
        log.info(
            "configuration reloaded from %s (engine_changed=%s, custom_voices=%d)",
            self.paths.config_file, engine_changed, len(new_custom),
        )
        return {
            "ok": True, "event": "reloaded",
            "engine_changed": engine_changed, "custom_voices": len(new_custom),
        }

    # ---- job control --------------------------------------------------------
    def cancel_job(self, job: Job, reason: str) -> bool:
        """Cancel a single specific job without disturbing newer queued or active jobs."""
        if job.terminal_emitted or job.cancelling:
            return False
        if job is self.current:
            job.cancelling = True
            job.cancel_reason = reason
            self.engine.interrupt()
            if self._job_task is not None and not self._job_task.done():
                self._job_task.cancel()
            return True
        if job.cancel_reason is not None:
            return False
        job.cancel_reason = reason
        job.state = "cancelled"
        if job.stream_queue is not None:
            with contextlib.suppress(asyncio.QueueFull):
                job.stream_queue.put_nowait(None)
        self._emit(job, "cancelled", reason=reason)
        return True

    def stop_all(self, reason: str) -> int:
        self._prepare_generation += 1
        self._last_raw_digest = ""
        self._last_raw_digest_at = 0.0
        self._last_digest = ""
        self._last_digest_at = 0.0
        flushed = self._clear_queue(reason)
        job = self.current
        if job is not None:
            self.cancel_job(job, reason)
        return flushed

    def _clear_queue(self, reason: str) -> int:
        flushed = 0
        while True:
            try:
                job = self.jobs.get_nowait()
            except asyncio.QueueEmpty, asyncio.QueueShutDown:
                break
            if not job.terminal_emitted:
                job.cancel_reason = job.cancel_reason or reason
                job.state = "cancelled"
                self._emit(job, "cancelled", reason=job.cancel_reason)
                flushed += 1
            self.jobs.task_done()
        return flushed

    def _emit(self, job: Job, event: str, **fields_: Any) -> None:
        if event in TERMINAL_EVENTS:
            if job.terminal_emitted:
                return
            job.terminal_emitted = True
        message = {"ok": event != "error", "event": event, "job": job.id, **fields_}
        for queue in job.subscribers:
            queue.put_nowait(message)
        if event in ("chunk_started", "paused"):
            log.debug("job %s %s %s", job.id, event, json.dumps(fields_, ensure_ascii=False) if fields_ else "")
        elif event != "started":
            log.info("job %s %s %s", job.id, event, json.dumps(fields_, ensure_ascii=False) if fields_ else "")

    def _notify_degraded_warnings(self, env: dict[str, str]) -> None:
        for warning in self.engine.pop_warnings():
            if not self._notified_degraded:
                self._notified_degraded = True
                self.notify(f"{APP_TITLE}: running degraded", warning, "normal", env)

    async def _worker(self) -> None:
        while True:
            try:
                job = await self.jobs.get()
            except asyncio.QueueShutDown:
                return
            await self._unload_gate.wait()
            if job.cancel_reason:
                self._emit(job, "cancelled", reason=job.cancel_reason)
                self.jobs.task_done()
                continue
            self.current = job
            self._job_task = asyncio.create_task(self._run_job(job), name=f"job-{job.id}")
            try:
                await asyncio.wait({self._job_task})
                if not self._job_task.cancelled() and (exc := self._job_task.exception()) is not None:
                    log.error("job %s cleanup raised", job.id, exc_info=exc)
            finally:
                self.current = None
                self._job_task = None
                self.last_job = job
                self.jobs.task_done()
                self.last_activity = time.monotonic()
                self._set_status("Idle (model loaded)" if self.engine.loaded else "Idle (model not loaded)")
                self._poke_idle()

    async def _produce(self, job: Job, chunks: asyncio.Queue[_ChunkItem]) -> None:
        sample_width = sample_width_for(job.bit_depth)
        trim_silence = self.cfg.text.trim_silence

        async def _emit_chunk(pcm: bytes) -> None:
            job.chunks_done += 1
            job.audio_s += len(pcm) / (sample_width * SAMPLE_RATE)
            await chunks.put(pcm)

        try:
            for index, segment in enumerate(job.segments):
                await self.engine.synthesize_stream(
                    segment.text, job.voice, job.duration_delta, segment.pause_ms,
                    _emit_chunk,
                    voice_file=job.voice_file,
                    gain_db=job.gain_db,
                    bit_depth=job.bit_depth,
                    trim_silence=trim_silence,
                )
                job.ended_with_silence = segment.pause_ms > 0
                job.segments_done = index + 1
                self._notify_degraded_warnings(job.env)
        except asyncio.CancelledError:
            with contextlib.suppress(asyncio.QueueFull):
                chunks.put_nowait(None)
            raise
        except Exception as exc:
            job.error = f"{type(exc).__name__}: {exc}"
            await chunks.put(None)
            raise
        else:
            await chunks.put(None)

    async def _produce_stream(self, job: Job, chunks: asyncio.Queue[_ChunkItem]) -> None:
        stream_queue = job.stream_queue
        assert stream_queue is not None
        cfg = self.cfg
        sample_width = sample_width_for(job.bit_depth)
        trim_silence = cfg.text.trim_silence
        stream_ready_sent = False
        is_first_batch = True
        eof_reached = False
        lookahead: tuple[int | None, str] | None = None

        try:
            while not eof_reached:
                if lookahead is not None:
                    first_item: tuple[int | None, str] | None = lookahead
                    lookahead = None
                else:
                    first_item = await stream_queue.get()
                if first_item is None:
                    break

                batch_seqs: list[int] = []
                batch_texts: list[str] = []
                seq0, text0 = first_item
                if seq0 is not None:
                    batch_seqs.append(seq0)
                batch_texts.append(text0)
                batch_len = len(text0)

                # Synthesize chunk 0 immediately for minimum TTFA; coalesce queued chunks 1+ up to
                # target_segment_chars while peeking for an already-queued stream_end sentinel.
                while True:
                    try:
                        nxt = stream_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if nxt is None:
                        eof_reached = True
                        break
                    nseq, ntext = nxt
                    if is_first_batch or (batch_len + 1 + len(ntext) > cfg.text.target_segment_chars):
                        lookahead = (nseq, ntext)
                        break
                    if nseq is not None:
                        batch_seqs.append(nseq)
                    batch_texts.append(ntext)
                    batch_len += 1 + len(ntext)

                combined_text = " ".join(batch_texts)
                paragraphs, segments = await asyncio.to_thread(prepare_text, combined_text, cfg.text)
                if not segments:
                    continue

                # Non-final streaming batches append sentence_pause_ms (140 ms) so mpv always drains
                # into silence on mid-stream pauses and clears --cache-pause-wait=0.16 on resume.
                is_final_batch = eof_reached and lookahead is None
                if not is_final_batch and cfg.text.sentence_pause_ms > 0:
                    segments[-1] = Segment(segments[-1].text, cfg.text.sentence_pause_ms)

                flat = flatten_paragraphs(paragraphs)
                job.chars += len(flat)
                if not stream_ready_sent:
                    job.title = make_slug(paragraphs)
                    job.preview = flat[:80].replace("\n", " ")
                    stream_ready_sent = True
                    await chunks.put(_StreamReady())

                batch_start_s = job.audio_s
                marker_emitted = False

                async def _emit_chunk(pcm: bytes) -> None:
                    nonlocal marker_emitted
                    if not marker_emitted and batch_seqs:
                        marker_emitted = True
                        await chunks.put(_BatchMarker(seqs=tuple(batch_seqs), start_s=batch_start_s))
                    job.chunks_done += 1
                    job.audio_s += len(pcm) / (sample_width * SAMPLE_RATE)
                    await chunks.put(pcm)

                for segment in segments:
                    await self.engine.synthesize_stream(
                        segment.text, job.voice, job.duration_delta, segment.pause_ms,
                        _emit_chunk,
                        voice_file=job.voice_file,
                        gain_db=job.gain_db,
                        bit_depth=job.bit_depth,
                        trim_silence=trim_silence,
                    )
                    job.ended_with_silence = segment.pause_ms > 0
                    job.segments_done += 1
                    self._notify_degraded_warnings(job.env)
                is_first_batch = False
        except asyncio.CancelledError:
            with contextlib.suppress(asyncio.QueueFull):
                chunks.put_nowait(None)
            raise
        except Exception as exc:
            job.error = f"{type(exc).__name__}: {exc}"
            await chunks.put(None)
            raise
        else:
            await chunks.put(None)

    async def _run_job(self, job: Job) -> None:
        cfg = self.cfg
        player: MpvPlayer | None = None
        producer: asyncio.Task[None] | None = None
        archive: ArchiveWriter | None = None
        archive_buf = bytearray()
        outcome = "error"
        detail: JsonDict = {}

        def _on_pause_change(paused: bool, paused_for_cache: bool) -> None:
            self._emit(
                job,
                "paused",
                paused=paused,
                paused_for_cache=paused_for_cache,
                effective_paused=paused or paused_for_cache,
            )

        async def _launch_player_and_archive() -> None:
            nonlocal player, archive
            player = MpvPlayer(
                cfg.playback, self._player_env(job.env), job.title,
                bit_depth=job.bit_depth, mpv_speed=job.mpv_speed,
                window=job.window, streaming=job.streaming,
                on_pause_change=_on_pause_change,
            )
            job.player = player
            if cfg.archive.enabled:
                try:
                    archive = await asyncio.to_thread(
                        ArchiveWriter.create, self.paths.archive_dir, job.title, job.bit_depth,
                    )
                except OSError as exc:
                    log.warning("archive disabled for this job: %s", exc)
            await player.start()

        async def _flush_archive() -> None:
            nonlocal archive
            if archive is None or not archive_buf:
                return
            data = bytes(archive_buf)
            archive_buf.clear()
            try:
                await asyncio.to_thread(archive.write, data)
            except (OSError, wave.Error, struct.error) as exc:
                log.warning("archive failed; continuing playback: %s", exc)
                with contextlib.suppress(OSError, wave.Error, struct.error):
                    await asyncio.to_thread(archive.close, True)
                archive = None

        try:
            job.state = "loading"
            self._set_status(f"Loading model ({job.id})")
            await self.engine.ensure_loaded()
            self._notify_degraded_warnings(job.env)

            job.state = "synthesizing"
            chunks: asyncio.Queue[_ChunkItem] = asyncio.Queue(maxsize=cfg.playback.prefetch_chunks)
            self.is_synthesizing = True
            prod_coro = self._produce_stream(job, chunks) if job.streaming else self._produce(job, chunks)
            producer = asyncio.create_task(prod_coro, name=f"synth-{job.id}")
            first = True
            pending_markers: list[_BatchMarker] = []
            try:
                # Static jobs start mpv concurrently with first-frame synthesis; streaming jobs launch
                # lazily on _StreamReady (also concurrently with chunk-0 synthesis) so empty streams never flash mpv.
                if not job.streaming:
                    await _launch_player_and_archive()
                while (item := await chunks.get()) is not None:
                    if isinstance(item, _StreamReady):
                        if player is None:
                            await _launch_player_and_archive()
                        continue
                    if isinstance(item, _BatchMarker):
                        if first:
                            pending_markers.append(item)
                        else:
                            self._emit(job, "chunk_started", seqs=list(item.seqs), start_s=round(item.start_s, 3))
                        continue
                    assert player is not None
                    if first:
                        first = False
                        job.started_at = time.monotonic()
                        job.state = "playing"
                        self._emit(
                            job, "started", ttfa_ms=job.ttfa_ms,
                            device=self.engine.active_device, quant=self.engine.active_quant,
                            mpv_speed=job.mpv_speed,
                            paused=player.paused, paused_for_cache=player.paused_for_cache,
                        )
                        for marker in pending_markers:
                            self._emit(job, "chunk_started", seqs=list(marker.seqs), start_s=round(marker.start_s, 3))
                        pending_markers.clear()
                        seg_label = "streaming" if job.streaming else f"{len(job.segments)} segments"
                        self._set_status(f"Speaking ({job.id}, {seg_label})")
                        log.info("job %s first audio after %d ms", job.id, job.ttfa_ms or 0)
                    await player.write(item)
                    if archive is not None:
                        archive_buf.extend(item)
                        if len(archive_buf) >= ARCHIVE_COALESCE_BYTES:
                            await _flush_archive()
                await _flush_archive()
                await producer
            finally:
                self.is_synthesizing = False
                self.engine.touch()
                self._poke_idle()

            if first:
                if job.streaming:
                    outcome = "finished"
                    return
                raise EngineError("no audio produced")

            assert player is not None
            if not job.ended_with_silence and MPV_FLUSH_SILENCE_MS > 0:
                flush_samples = SAMPLE_RATE * MPV_FLUSH_SILENCE_MS // 1000
                await player.write(b"\x00" * (flush_samples * sample_width_for(job.bit_depth)))

            if self.jobs.empty() and self.cfg.engine.model_idle_timeout_s == 0.0:
                await self.engine.unload("synthesis complete (model_idle_timeout_s = 0)")

            await player.end_input()
            if cfg.playback.use_user_mpv_config or cfg.playback.extra_args:
                with contextlib.suppress(Exception):
                    await player.command("set_property", "keep-open", "no", timeout=0.5)
                if player.eof_reached or await player.is_eof():
                    player.eof_reached = True
                    player._send_nowait("quit")
            rc = await player.wait()
            if rc != 0 or player.end_reason == "error":
                player._raise_closed()
            if player.end_reason == "quit" and not player.eof_reached:
                outcome = "cancelled"
                job.cancel_reason = "player closed by user"
                self._clear_queue("player closed by user")
            else:
                outcome = "finished"
        except asyncio.CancelledError:
            outcome = "cancelled"
            job.cancel_reason = job.cancel_reason or "interrupted"
            raise
        except PlayerClosed as exc:
            outcome = "cancelled"
            job.cancel_reason = f"player closed ({exc})"
            self._clear_queue("player closed by user")
        except Exception as exc:
            outcome = "error"
            job.error = job.error or f"{type(exc).__name__}: {exc}"
            log.error("job %s failed: %s", job.id, job.error, exc_info=not isinstance(exc, DuskyError))
            self.notify(f"{APP_TITLE} error", job.error, "critical", job.env)
        finally:
            if producer is not None and not producer.done():
                self.engine.interrupt()
                producer.cancel()
                with contextlib.suppress(BaseException):
                    await producer
            if player is not None:
                await player.stop()
            if archive is not None:
                if outcome != "error" and archive_buf:
                    with contextlib.suppress(OSError, wave.Error, struct.error):
                        await asyncio.to_thread(archive.write, bytes(archive_buf))
                archive_buf.clear()
                try:
                    await asyncio.to_thread(archive.close, outcome == "error", cfg.archive.max_files)
                except (OSError, wave.Error, struct.error) as exc:
                    log.warning("archive finalization failed: %s", exc)
                    archive = None
            job.finished_at = time.monotonic()
            job.state = outcome
            job.player = None
            job.stream_queue = None
            match outcome:
                case "finished":
                    detail = {
                        "audio_s": round(job.audio_s, 2), "segments": job.segments_done,
                        "chunks": job.chunks_done, "ttfa_ms": job.ttfa_ms,
                        "wall_s": round(job.finished_at - job.created, 2),
                        "archive": str(archive.path) if archive is not None else None,
                    }
                case "cancelled":
                    detail = {"reason": job.cancel_reason, "segments_done": job.segments_done}
                case _:
                    if job.digest and self._last_digest == job.digest:
                        self._last_raw_digest = ""
                        self._last_raw_digest_at = 0.0
                        self._last_digest = ""
                        self._last_digest_at = 0.0
                    detail = {"error": job.error}
            self._emit(job, outcome, **detail)
            self.engine.touch()
            self._poke_idle()

    async def _idle_ticker(self) -> None:
        """Event-driven idle manager: zero timer wakeups while active or permanently idle."""
        while not self._shutdown.is_set():
            self._idle_wakeup.clear()
            now = time.monotonic()
            engine_busy = (
                (self.current is not None and self.current.state in ("loading", "synthesizing"))
                or self.is_synthesizing
                or self._preparing > 0
                or not self.jobs.empty()
            )
            if self.engine.loaded and not engine_busy and now - self.engine.last_used >= self.cfg.engine.model_idle_timeout_s:
                await self.engine.unload(f"idle for {self.cfg.engine.model_idle_timeout_s:.0f}s")
                if not self.engine.loaded:
                    if self.current is not None and self.current.state == "playing":
                        self._set_status(f"Speaking (model unloaded: {self.current.id})")
                    elif self.current is None:
                        self._set_status("Idle (model not loaded)")
                continue

            busy = self.current is not None or self._preparing > 0 or not self.jobs.empty()
            if (
                not busy
                and self.cfg.daemon.exit_when_idle
                and not self.engine.loaded
                and self.clients == 0
                and now - self.last_activity >= self.cfg.daemon.process_idle_timeout_s
            ):
                log.info(
                    "Process idle for %.0fs - exiting; socket activation / trigger.sh relaunches on demand",
                    self.cfg.daemon.process_idle_timeout_s,
                )
                self.request_shutdown("idle timeout")
                return

            wait_s: float | None = None
            if self.engine.loaded and not engine_busy:
                wait_s = max(0.05, self.cfg.engine.model_idle_timeout_s - (now - self.engine.last_used))
            if not busy and self.cfg.daemon.exit_when_idle and not self.engine.loaded and self.clients == 0:
                proc_rem = max(0.05, self.cfg.daemon.process_idle_timeout_s - (now - self.last_activity))
                wait_s = proc_rem if wait_s is None else min(wait_s, proc_rem)

            if wait_s is None:
                await self._idle_wakeup.wait()
            else:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(wait_s):
                        await self._idle_wakeup.wait()


def _rss_bytes() -> int:
    try:
        with open("/proc/self/statm", "rb") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError, ValueError, IndexError:
        return 0


# =============================================================================
#  Control client (pure stdlib)
# =============================================================================
def client_request(
    socket_path: Path,
    payload: JsonDict,
    *,
    timeout: float,
    stream: bool,
    on_message: Callable[[JsonDict], None],
) -> JsonDict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(min(timeout, 5.0))
            sock.connect(str(socket_path))
            sock.settimeout(timeout)
            sock.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            sock.shutdown(socket.SHUT_WR)
            last: JsonDict | None = None
            with sock.makefile("rb") as stream_in:
                for raw in stream_in:
                    try:
                        message = json.loads(raw)
                    except ValueError as exc:
                        raise ClientError(f"malformed reply from daemon: {exc}", 3) from exc
                    on_message(message)
                    last = message
                    if stream:
                        sock.settimeout(None)
                    if not stream or message.get("event") in TERMINAL_EVENTS or not message.get("ok", True):
                        break
            if last is None:
                raise ClientError("daemon closed the connection without replying", 3)
            return last
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise ClientError(f"daemon not reachable at {socket_path} ({exc.strerror or exc})", 2) from exc
    except (BrokenPipeError, ConnectionResetError) as exc:
        raise ClientError(f"daemon connection closed: {exc}", 3) from exc
    except TimeoutError as exc:
        raise ClientError(f"timed out after {timeout:.0f}s waiting for the daemon", 4) from exc


def _kv_lines(message: JsonDict, prefix: str = "") -> Iterable[str]:
    for key, value in message.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            yield from _kv_lines(value, name + ".")
        elif isinstance(value, bool):
            yield f"{name}={'true' if value else 'false'}"
        elif value is None:
            yield f"{name}="
        elif isinstance(value, (list, tuple)):
            yield f"{name}={json.dumps(value, ensure_ascii=False)}"
        else:
            yield f"{name}={str(value).replace(chr(10), ' ')}"


def _print_message(message: JsonDict, fmt: str) -> None:
    if fmt == "kv":
        for line in _kv_lines(message):
            print(line)
    elif fmt == "pretty":
        print(json.dumps(message, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(message, ensure_ascii=False))
    sys.stdout.flush()


def run_client(args: argparse.Namespace) -> int:
    override = args.socket or os.environ.get("DUSKY_PHONON_SOCKET")
    if override:
        socket_path = _expand_path(override)
    else:
        config_file = _expand_path(args.config) if args.config else default_config_path()
        try:
            data = tomllib.loads(config_file.read_text(encoding="utf-8")) if config_file.is_file() else {}
            configured = data.get("daemon", {}).get("socket_path", "")
            socket_path = _expand_path(configured) if configured else default_socket_path()
        except (OSError, tomllib.TOMLDecodeError, TypeError, AttributeError) as exc:
            raise ConfigError(f"{config_file}: cannot resolve control socket: {exc}") from exc

    payload: JsonDict = {"cmd": args.command, "client": "cli", "protocol": PROTOCOL}
    stream = False
    match args.command:
        case "speak":
            if args.file:
                try:
                    text = extract_text_from_file(args.file)
                except Exception as exc:
                    print(f"speak: error reading {args.file}: {exc}", file=sys.stderr)
                    return 66
            elif (args.text is not None or getattr(args, "text_flag", None) is not None) and not args.stdin:
                candidate = args.text if args.text is not None else args.text_flag
                cand_path = Path(candidate).expanduser() if candidate and args.text is not None else None
                try:
                    is_file = cand_path is not None and cand_path.is_file()
                except OSError:
                    is_file = False
                if is_file:
                    try:
                        text = extract_text_from_file(cand_path)
                    except Exception as exc:
                        print(f"speak: error reading {candidate}: {exc}", file=sys.stderr)
                        return 66
                else:
                    text = candidate
            else:
                if sys.stdin.isatty() and not args.stdin:
                    print("speak: provide TEXT, [FILE], --file PATH or --stdin", file=sys.stderr)
                    return 64
                text = sys.stdin.buffer.read().decode("utf-8", "replace")

            if not text or not text.strip():
                print("speak: text/file is empty (nothing to speak)", file=sys.stderr)
                return 0

            payload.update({
                "text": text, "mode": args.mode, "voice": args.voice,
                "duration_delta": args.duration_delta, "mpv_speed": args.speed,
                "wait": "done" if args.wait else "accepted",
                "env": {k: os.environ[k] for k in CLIENT_ENV_KEYS if k in os.environ},
                "client": args.client,
            })
            stream = bool(args.wait)
        case "loglevel":
            payload["level"] = args.level
        case _:
            pass

    try:
        last = client_request(
            socket_path, payload, timeout=args.timeout, stream=stream,
            on_message=lambda m: _print_message(m, args.format),
        )
    except ClientError as exc:
        _print_message({"ok": False, "error": str(exc), "exit_code": exc.exit_code}, args.format)
        return exc.exit_code
    return 0 if last.get("ok", False) else 1


# =============================================================================
#  Diagnostics: doctor / synth / voices / normalize / config
# =============================================================================
def _cli_config(args: argparse.Namespace) -> tuple[Config, Path]:
    config_file = _expand_path(args.config) if getattr(args, "config", None) else default_config_path()
    return load_config(config_file), config_file


def _apply_engine_env(cfg: Config) -> None:
    for key, value in cfg.engine.env.items():
        os.environ[key] = str(value)
    os.environ["RAYON_NUM_THREADS"] = str(_effective_threads(cfg.engine))


def _cpu_isa_flags() -> set[str]:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("flags"):
                return set(line.split(":", 1)[1].split())
    except OSError:
        pass
    return set()


def _detect_ptts_cuda_linkage(ptts_mod: Any) -> str:
    pkg_dir = Path(getattr(ptts_mod, "__file__", "")).resolve().parent
    so_files = list(pkg_dir.glob("*.so"))
    if not so_files or shutil.which("ldd") is None:
        return "unknown"
    try:
        res = subprocess.run(["ldd", str(so_files[0])], capture_output=True, text=True, check=False)
        libs = [line.strip() for line in res.stdout.splitlines() if "libcu" in line or "libnv" in line]
        return "linked (" + ", ".join(line.split()[0] for line in libs) + ")" if libs else "cpu-only wheel"
    except OSError:
        return "unknown"


def run_doctor(args: argparse.Namespace) -> int:
    cfg, config_file = _cli_config(args)
    paths = resolve_paths(cfg, config_file, args.socket)
    _apply_engine_env(cfg)
    ok = True

    def row(label: str, value: Any) -> None:
        print(f"  {label:<18} {value}")

    print(f"{APP_TITLE} {VERSION} - doctor")
    free_threaded = not sys._is_gil_enabled()
    row("python", f"{sys.version.split()[0]}  ({sys.executable})  free-threading={'on' if free_threaded else 'off'}")
    flags = _cpu_isa_flags()
    v3_missing = [f for f in ("avx2", "fma", "f16c") if f not in flags]
    row("cpu isa", "x86-64-v3 ok (avx2, fma, f16c)" if not v3_missing else f"missing: {', '.join(v3_missing)}")
    row("config", f"{config_file}  ({'found' if config_file.is_file() else 'defaults'})")
    row("socket", f"{paths.socket}  ({'present' if paths.socket.exists() else 'absent'})")
    row("models dir", paths.models_dir)
    for alias, (subdir, _uri) in MODEL_ALIASES.items():
        d = paths.models_dir / subdir
        if _has_local_checkpoint(d):
            q8 = d / "model.q8.gguf"
            f32 = d / "model.safetensors"
            parts = []
            if q8.is_file():
                parts.append(f"q8={q8.stat().st_size:,}B")
            if f32.is_file():
                parts.append(f"f32={f32.stat().st_size:,}B")
            row(f"  model {alias}", ", ".join(parts) or "incomplete weights")
        else:
            row(f"  model {alias}", "not cached locally")

    jsonl = paths.voice_catalog_dir / "voices.jsonl"
    if jsonl.is_file():
        count = sum(1 for ln in jsonl.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())
        row("voice catalog", f"{count} local voices ({paths.voice_catalog_dir})")
    else:
        row("voice catalog", f"remote Hub fallback (no local {jsonl})")

    custom = discover_custom_voices(paths.custom_voices_dir)
    row("custom voices", f"{len(custom)} file(s) ({paths.custom_voices_dir})")
    row("cuda lib dirs", ", ".join(detect_cuda_lib_dirs(cfg.engine)) or "-")

    for tool in (cfg.playback.mpv_binary, "notify-send", "wl-paste", "pdftotext", "systemctl"):
        row(f"tool {tool}", shutil.which(tool) or "-")

    try:
        model_source, is_local, quant_arg, qwarn = resolve_model_source(cfg.engine, paths)
        row("resolved model", f"{model_source} ({'local' if is_local else 'remote'}, quant={quant_arg or 'f32'})")
        if qwarn:
            row("quant warning", qwarn)
    except EngineError as exc:
        ok = False
        row("resolved model", f"ERROR: {exc}")

    try:
        from importlib.metadata import version as pkg_version
        import numpy
        ptts_mod = Engine._import_ptts()
        row("numpy", numpy.__version__)
        row("ptts", f"{pkg_version('ptts')}  build={_detect_ptts_cuda_linkage(ptts_mod)}")
        row("rayon threads", _effective_threads(cfg.engine))
    except Exception as exc:
        ok = False
        row("runtime", f"IMPORT FAILED: {type(exc).__name__}: {exc}")

    if args.synth:
        synth_rc = run_synth(args, cfg=cfg, config_file=config_file, check_pacing=True)
        return synth_rc if ok else 1
    print("  result             " + ("OK" if ok else "PROBLEMS FOUND"))
    return 0 if ok else 1


def run_synth(
    args: argparse.Namespace,
    cfg: Config | None = None,
    config_file: Path | None = None,
    *,
    check_pacing: bool = False,
) -> int:
    if cfg is None or config_file is None:
        cfg, config_file = _cli_config(args)
    paths = resolve_paths(cfg, config_file, args.socket)
    _apply_engine_env(cfg)
    text = args.text or (
        "The quick brown fox jumps over the lazy dog. Dusky Phonon is ready, "
        "and this sentence measures streaming latency and real-time throughput."
    )
    voice_name, voice_path = resolve_voice_request(args.voice, cfg.voice, paths.custom_voices_dir)
    voice_file = str(voice_path.resolve()) if voice_path else None
    duration_delta = cfg.voice.duration_delta if args.duration_delta is None else args.duration_delta
    if not -0.5 <= duration_delta <= 0.5:
        raise ConfigError("duration_delta must be within -0.5 .. 0.5")

    bit_depth = cfg.archive.bit_depth
    sample_width = sample_width_for(bit_depth)
    engine = Engine(cfg, paths, is_worker=True)
    report: JsonDict = {
        "model_requested": cfg.engine.model,
        "device_requested": cfg.engine.device,
        "quant_requested": cfg.engine.quant,
        "voice": voice_name,
        "duration_delta": duration_delta,
    }
    writer: ArchiveWriter | None = None
    writer_closed = False
    temp_out: Path | None = None
    try:
        t0 = time.perf_counter()
        engine._load_sync(duration_delta=duration_delta)
        report["load_s"] = round(time.perf_counter() - t0, 3)
        report["active_model"] = engine.active_model
        report["active_device"] = engine.active_device
        report["active_quant"] = engine.active_quant
        report["degraded"] = engine.degraded

        segments = segment_text(normalize_text(text, cfg.text), cfg.text)
        report["segments"] = len(segments)
        if args.out:
            out = _expand_path(args.out)
        else:
            fd, tmp_name = tempfile.mkstemp(prefix="dusky_phonon_synth_", suffix=".wav")
            os.close(fd)
            out = Path(tmp_name)
            temp_out = out
        writer = ArchiveWriter(out, bit_depth)
        audio_bytes = 0
        chunks = 0
        t1 = time.perf_counter()
        first_chunk_ms: float | None = None
        for seg in segments:
            for pcm in engine._synth_stream_sync(
                seg.text, voice_name, duration_delta, seg.pause_ms,
                voice_file=voice_file, gain_db=cfg.voice.gain_db,
                bit_depth=bit_depth, trim_silence=cfg.text.trim_silence,
            ):
                if first_chunk_ms is None:
                    first_chunk_ms = (time.perf_counter() - t1) * 1000
                writer.write(pcm)
                audio_bytes += len(pcm)
                chunks += 1
        synth_s = time.perf_counter() - t1
        audio_s = audio_bytes / (sample_width * SAMPLE_RATE)
        report.update({
            "chunks": chunks,
            "first_chunk_ms": round(first_chunk_ms or 0.0, 1),
            "synth_s": round(synth_s, 3),
            "audio_s": round(audio_s, 3),
            "rtf": round(synth_s / audio_s, 4) if audio_s > 0 else None,
        })
        writer.close()
        writer_closed = True
        if temp_out is None:
            report["wav"] = str(out)

        if check_pacing:
            probe = "Testing the speaking rate control of the Phonon engine."
            normal_bytes = sum(len(c) for c in engine._synth_stream_sync(
                probe, voice_name, 0.0, 0, voice_file=voice_file, bit_depth=bit_depth, trim_silence=True,
            ))
            faster_bytes = sum(len(c) for c in engine._synth_stream_sync(
                probe, voice_name, -0.3, 0, voice_file=voice_file, bit_depth=bit_depth, trim_silence=True,
            ))
            ratio = normal_bytes / faster_bytes if faster_bytes else 0.0
            report["duration_delta_ratio_0_over_neg0p3"] = round(ratio, 3)
            report["duration_delta_effective"] = ratio > 1.05
        for warning in engine.pop_warnings():
            report.setdefault("warnings", []).append(warning)
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(report, indent=2))
        return 1
    finally:
        with contextlib.suppress(Exception):
            engine._unload_sync("synth done")
        if writer is not None and not writer_closed:
            with contextlib.suppress(OSError, wave.Error, struct.error):
                writer.close(discard="error" in report)
        if temp_out is not None:
            with contextlib.suppress(OSError):
                temp_out.unlink(missing_ok=True)

    print(json.dumps(report, indent=2))
    passed = report.get("audio_s", 0) > 0 and (not check_pacing or bool(report.get("duration_delta_effective")))
    return 0 if passed else 1


def run_voices(args: argparse.Namespace) -> int:
    cfg, config_file = _cli_config(args)
    paths = resolve_paths(cfg, config_file, None)
    jsonl = paths.voice_catalog_dir / "voices.jsonl"
    groups: dict[str, list[str]] = {"builtin": ["default"]}

    if jsonl.is_file():
        for raw in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            locale = str(entry.get("locale") or entry.get("language") or "en").lower()
            groups.setdefault(locale, []).append(name)
    elif cfg.engine.offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
    else:
        ptts_mod = Engine._import_ptts()
        catalog_fn = getattr(ptts_mod, "catalog_voices", None)
        if callable(catalog_fn):
            for entry in catalog_fn():
                if isinstance(entry, dict):
                    lang = str(entry.get("language") or entry.get("locale") or "").lower()
                    if lang and not lang.startswith("en"):
                        continue
                    name = str(entry.get("name") or "").strip()
                    if name:
                        groups.setdefault(lang or "en", []).append(name)
                elif isinstance(entry, str):
                    groups.setdefault("catalog", []).append(entry)

    custom = discover_custom_voices(paths.custom_voices_dir)
    if custom:
        groups["custom"] = sorted(custom)

    total = 0
    for group, members in sorted(groups.items()):
        uniq = sorted(set(members), key=str.lower)
        total += len(uniq)
        print(f"{group:<10} {', '.join(uniq)}")
    print(f"# {total} voices available; pass --voice Zoey or --voice /path/to/voice.safetensors")
    return 0


def run_normalize(args: argparse.Namespace) -> int:
    cfg, _ = _cli_config(args)
    text = args.text if args.text is not None else getattr(args, "text_flag", None)
    if text is None:
        text = sys.stdin.buffer.read().decode("utf-8", "replace")
    paragraphs = normalize_text(text, cfg.text)
    segments = segment_text(paragraphs, cfg.text)
    ptts_norm = None
    with contextlib.suppress(Exception):
        ptts_mod = Engine._import_ptts()
        fn = getattr(ptts_mod, "normalize", None)
        if callable(fn):
            ptts_norm = fn
    print(f"# {len(paragraphs)} paragraphs, {len(segments)} segments, {len(flatten_paragraphs(paragraphs))} chars")
    for i, seg in enumerate(segments, 1):
        print(f"[{i:03d}] len={len(seg.text):<4} pause={seg.pause_ms:<4} {seg.text}")
        if ptts_norm is not None:
            with contextlib.suppress(Exception):
                print(f"      ptts(en): {ptts_norm(seg.text, lang='en')}")
    return 0


def run_config(args: argparse.Namespace) -> int:
    if args.write:
        target = Path(args.write)
        if target.exists() and not args.force:
            print(f"refusing to overwrite {target} (use --force)", file=sys.stderr)
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
        print(f"wrote {target}")
        return 0
    cfg, config_file = _cli_config(args)
    paths = resolve_paths(cfg, config_file, args.socket)
    print(json.dumps({
        "config_file": str(config_file),
        "paths": {f.name: str(getattr(paths, f.name)) for f in fields(paths)},
        "config": dataclasses.asdict(cfg),
    }, indent=2, default=str))
    return 0


# =============================================================================
#  Daemon & worker entry points
# =============================================================================
def run_daemon(args: argparse.Namespace) -> int:
    config_file = _expand_path(args.config) if args.config else default_config_path()
    try:
        cfg = load_config(config_file)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 78
    if args.log_level:
        cfg = dataclasses.replace(cfg, logging=dataclasses.replace(cfg.logging, level=args.log_level))
    setup_logging(cfg.logging)
    log.info("%s %s starting; config=%s (%s)", APP_TITLE, VERSION, config_file, "loaded" if config_file.is_file() else "defaults")
    paths = resolve_paths(cfg, config_file, args.socket)
    paths.socket.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(paths.socket.parent, 0o700)
    lock = InstanceLock(paths.lock)
    if not lock.acquire():
        log.error("another daemon instance holds %s - exiting", paths.lock)
        return 3
    try:
        daemon = Daemon(cfg, paths)
        return asyncio.run(daemon.serve())
    except DuskyError as exc:
        log.critical("%s", exc)
        return 1
    finally:
        lock.release()


def run_synth_worker(args: argparse.Namespace) -> int:
    # Duplicate fd 1 for binary protocol framing and redirect fd 1 -> stderr so stray prints cannot corrupt frames.
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = os.fdopen(proto_fd, "wb")
    try:
        raw_initial = sys.stdin.buffer.readline()
        if not raw_initial:
            return 1
        initial = json.loads(raw_initial)
        cfg = Config(**{
            name: _build_section(_SECTIONS[name], data, name)
            for name, data in initial["config"].items()
        })
        _validate(cfg)
        setup_logging(cfg.logging)
        _apply_engine_env(cfg)
        config_file = _expand_path(args.config) if args.config else default_config_path()
        paths = dataclasses.replace(
            resolve_paths(cfg, config_file),
            models_dir=Path(initial["models_dir"]),
            voice_catalog_dir=Path(initial["voice_catalog_dir"]),
            custom_voices_dir=Path(initial["custom_voices_dir"]),
        )
        engine = Engine(cfg, paths, is_worker=True)

        abort_lock = threading.Lock()
        abort_event = threading.Event()
        current_req_id = 0
        aborted_req_id = 0

        def _watch_abort(fd: int) -> None:
            nonlocal aborted_req_id
            buf = bytearray()
            try:
                while chunk := os.read(fd, 64):
                    buf.extend(chunk)
                    while len(buf) >= 4:
                        (target_id,) = struct.unpack("<I", buf[:4])
                        del buf[:4]
                        with abort_lock:
                            if target_id > aborted_req_id:
                                aborted_req_id = target_id
                            if target_id == current_req_id:
                                abort_event.set()
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)

        if args.abort_fd is not None:
            threading.Thread(target=_watch_abort, args=(args.abort_fd,), name="abort-watcher", daemon=True).start()

        try:
            engine._load_sync()
        except Exception as exc:
            proto_out.write((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
            proto_out.flush()
            return 1

        proto_out.write((json.dumps({
            "ok": True,
            "device": engine.active_device,
            "quant": engine.active_quant,
            "model": engine.active_model,
            "degraded": engine.degraded,
            "warnings": engine.pop_warnings(),
            "load_s": engine.stats.last_load_s,
        }) + "\n").encode("utf-8"))
        proto_out.flush()

        try:
            while line := sys.stdin.buffer.readline():
                req = json.loads(line)
                if req.get("cmd") == "quit":
                    break
                req_id = int(req.get("req_id", 0))
                with abort_lock:
                    current_req_id = req_id
                    already_aborted = req_id > 0 and aborted_req_id >= req_id
                    if already_aborted:
                        abort_event.set()
                    else:
                        abort_event.clear()

                error: str | None = None
                aborted = False
                emitted_any = False
                seg_synth_s = 0.0
                bit_depth = int(req.get("bit_depth", cfg.archive.bit_depth))
                trim_silence = bool(req.get("trim_silence", cfg.text.trim_silence))
                duration_delta = float(req.get("duration_delta", cfg.voice.duration_delta))
                gain_db = float(req.get("gain_db", cfg.voice.gain_db))
                voice_file = req.get("voice_file")

                def _run_once() -> None:
                    nonlocal emitted_any, seg_synth_s
                    for pcm in engine._synth_stream_sync(
                        req["text"], req["voice"], duration_delta, int(req["pause_ms"]),
                        voice_file=voice_file, gain_db=gain_db,
                        bit_depth=bit_depth, trim_silence=trim_silence,
                        abort_event=abort_event,
                    ):
                        emitted_any = True
                        _write_worker_frame(proto_out, {"type": "chunk", "req_id": req_id, "pcm_bytes": len(pcm)}, pcm)
                    seg_synth_s = engine._last_segment_synth_s

                try:
                    if already_aborted:
                        raise _AbortedError()
                    try:
                        _run_once()
                    except _AbortedError, BrokenPipeError:
                        raise
                    except Exception as exc:
                        if abort_event.is_set():
                            raise _AbortedError() from None
                        if (
                            emitted_any
                            or engine.active_device == "cpu"
                            or cfg.engine.require_accelerator
                            or isinstance(exc, VoiceError)
                        ):
                            raise
                        engine.fallback_to_cpu(exc)
                        if abort_event.is_set():
                            raise _AbortedError() from None
                        _run_once()
                except BrokenPipeError:
                    log.debug("worker stdout pipe closed by daemon; exiting")
                    break
                except _AbortedError:
                    aborted = True
                except Exception as exc:
                    log.exception("worker synthesis failed")
                    error = f"{type(exc).__name__}: {exc}"
                finally:
                    with abort_lock:
                        current_req_id = 0
                        abort_event.clear()

                try:
                    _write_worker_frame(proto_out, {
                        "type": "done",
                        "req_id": req_id,
                        "pcm_bytes": 0,
                        "aborted": aborted,
                        "error": error,
                        "synth_s": round(seg_synth_s, 6),
                        "device": engine.active_device,
                        "quant": engine.active_quant,
                        "model": engine.active_model,
                        "degraded": engine.degraded,
                        "warnings": engine.pop_warnings(),
                    })
                except BrokenPipeError:
                    log.debug("worker stdout pipe closed before done frame; exiting")
                    break
        finally:
            engine._unload_sync("worker shutdown")
        return 0
    finally:
        with contextlib.suppress(OSError):
            proto_out.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dusky_main.py", description=f"{APP_TITLE} TTS {VERSION}")
    parser.add_argument("--config", help="config.toml path (default: XDG_CONFIG_HOME/dusky_phonon/config.toml)")
    parser.add_argument("--socket", help="control socket path (default: XDG_RUNTIME_DIR/dusky_phonon/control.sock)")
    sub = parser.add_subparsers(dest="command", required=True)

    d = sub.add_parser("daemon", help="run the daemon in the foreground (systemd / trigger.sh supervise it)")
    d.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"))

    def client_parser(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        p.add_argument("--format", choices=("json", "kv", "pretty"), default="json")
        p.add_argument("--timeout", type=float, default=90.0, help="seconds to wait for reply (covers cold start)")
        return p

    s = client_parser("speak", "send text or a book/document to be spoken aloud")
    s.add_argument("text", nargs="?", help="text to speak, or path to a file (txt, md, pdf, epub, html)")
    s.add_argument("--text", dest="text_flag", help="text to speak (alternative to positional text)")
    s.add_argument("--stdin", action="store_true", help="read text from standard input")
    s.add_argument("--file", help="path to a text, markdown, epub, html, or pdf file to speak")
    s.add_argument("--mode", choices=("interrupt", "enqueue"), help="interrupt playback or queue behind existing jobs")
    s.add_argument("--voice", help="voice name (e.g. Zoey, Easton, default) or path to a .safetensors voice file")
    s.add_argument("--duration-delta", type=float, help="Phonon neural rate (-0.50 faster .. +0.50 slower)")
    s.add_argument("--speed", type=float, help="mpv pitch-preserving playback tempo (0.50 .. 2.00)")
    s.add_argument("--wait", action="store_true", help="stream started/finished/cancelled/error events")
    s.add_argument("--client", default="cli")

    for name, help_ in (
        ("stop", "stop playback and flush the queue"),
        ("pause", "toggle pause"),
        ("status", "daemon status"),
        ("ping", "liveness probe"),
        ("unload", "unload the model now"),
        ("reload", "re-read config.toml"),
        ("shutdown", "stop the daemon"),
    ):
        client_parser(name, help_)
    ll = client_parser("loglevel", "change the daemon log level at runtime")
    ll.add_argument("level", choices=("DEBUG", "INFO", "WARNING", "ERROR"))

    doc = sub.add_parser("doctor", help="environment / runtime / model / voice diagnostics")
    doc.add_argument("--synth", action="store_true", help="also run an offline synthesis benchmark")
    for p in (doc, sub.add_parser("synth", help="offline synthesis benchmark (no mpv, writes a WAV)")):
        p.add_argument("--text")
        p.add_argument("--voice")
        p.add_argument("--duration-delta", type=float)
        p.add_argument("--out")

    sub.add_parser("voices", help="list available local English catalog and custom .safetensors voices")
    n = sub.add_parser("normalize", help="show document cleanup, segmentation, and ptts(en) normalization")
    n.add_argument("text", nargs="?")
    n.add_argument("--text", dest="text_flag", help="text to normalise")
    c = sub.add_parser("config", help="print effective configuration or write the default template")
    c.add_argument("--write", metavar="PATH")
    c.add_argument("--force", action="store_true")
    w = sub.add_parser("synth-worker", help="internal synthesis worker subprocess")
    w.add_argument("--config", help="path to config.toml")
    w.add_argument("--abort-fd", type=int, default=None, help="inherited pipe fd for in-flight abort tokens")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        match args.command:
            case "daemon":
                return run_daemon(args)
            case "synth-worker":
                return run_synth_worker(args)
            case "doctor":
                return run_doctor(args)
            case "synth":
                return run_synth(args)
            case "voices":
                return run_voices(args)
            case "normalize":
                return run_normalize(args)
            case "config":
                return run_config(args)
            case _:
                return run_client(args)
    except DuskyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
