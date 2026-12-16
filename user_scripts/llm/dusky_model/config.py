#!/usr/bin/env python3
"""Configuration schema, validation, atomic TOML updates, XDG paths, OFD locks, and passive hardware discovery.

Python 3.15+ stdlib only. Zero hardcoded usernames, home directories, or machine identifiers.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time
import tomllib
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_SYSTEM_PROMPT = (
    "You are a concise, helpful local voice assistant. "
    "Respond in natural spoken sentences without markdown formatting, bullet lists, "
    "code blocks, or emojis. Keep answers direct and conversational."
)

GGUF_MAGIC = b"GGUF"

_VENDOR_NAMES = {
    "0x10de": "nvidia",
    "0x1002": "amd",
    "0x8086": "intel",
}

_SW_VULKAN_ICDS = ("lvp", "lavapipe", "swiftshader", "virtio")
_VULKAN_ICD_DIRS = (Path("/etc/vulkan/icd.d"), Path("/usr/share/vulkan/icd.d"))
_LLAMA_BIN_NAMES = frozenset({"llama-server", "llama-cli", "llama-bench"})

_VALID_BACKENDS = frozenset({"auto", "gpu", "cpu"})
_VALID_FLASH_ATTN = frozenset({"auto", "on", "off"})
_VALID_KV_TYPES = frozenset({"f16", "q8_0", "q4_0"})
_VALID_LOAD_MODES = frozenset({"auto", "none", "mmap", "mlock", "mmap+mlock", "dio"})
_VALID_REASONING = frozenset({"none", "low", "medium", "high"})
_VALID_DUPLEX = frozenset({"auto", "full", "half"})
_VALID_LISTEN_MODES = frozenset({"vad", "ptt"})
_VALID_VAD_ENGINES = frozenset({"auto", "silero", "energy"})
_VALID_TTS_DELIVERY = frozenset({"streaming", "full"})
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})

# Linux LP64 (x86_64 / aarch64) struct flock:
# short l_type, short l_whence, [4B pad], int64 l_start, int64 l_len, int32 l_pid, [4B tail pad] = 32 bytes.
_FLOCK_FMT = "hhqqi0q"


# === Runtime XDG & Application Path Discovery ===


def app_dir() -> Path:
    return Path(__file__).resolve().parent


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()


def xdg_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share")).expanduser()


def xdg_state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local/state")).expanduser()


def xdg_bin_home() -> Path:
    return Path(os.environ.get("XDG_BIN_HOME") or (Path.home() / ".local/bin")).expanduser()


def xdg_runtime_dir() -> Path:
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if not rt:
        raise RuntimeError("XDG_RUNTIME_DIR is unset.")
    return Path(rt)


def config_path(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    env_cfg = os.environ.get("DUSKY_MODEL_CONFIG")
    if env_cfg:
        return Path(env_cfg).expanduser()
    return xdg_config_home() / "dusky_model" / "config.toml"


def data_dir() -> Path:
    return xdg_data_home() / "dusky_model"


def state_dir() -> Path:
    return xdg_state_home() / "dusky_model"


def runtime_dir() -> Path:
    return xdg_runtime_dir() / "dusky_model"


def control_socket_path() -> Path:
    return runtime_dir() / "control.sock"


def daemon_lock_path() -> Path:
    return runtime_dir() / "daemon.lock"


def turns_dir() -> Path:
    return runtime_dir() / "turns"


def runtime_log_path() -> Path:
    return state_dir() / "runtime.log"


def llama_log_path() -> Path:
    return state_dir() / "llama-server.log"


def sessions_dir() -> Path:
    return state_dir() / "sessions"


def local_llama_server_bin() -> Path:
    return data_dir() / "bin" / "llama-server"


def llama_build_stamp_path() -> Path:
    return data_dir() / ".llama_build_stamp"


def silero_model_path() -> Path:
    return data_dir() / "models" / "silero_vad.onnx"


def vad_shim_path() -> Path:
    return data_dir() / "lib" / "libdusky_vad.so"


# === Peer terminal_llm_setup & Shared llama-server Discovery (Read-Only) ===


def terminal_llm_data_dir() -> Path:
    if env_dir := os.environ.get("LLM_DATA_DIR"):
        return Path(env_dir).expanduser()
    return xdg_data_home() / "terminal_llm_setup"


def terminal_llm_runtime_bin_dir() -> Path:
    if env_dir := os.environ.get("LLM_RUNTIME_BIN_DIR"):
        return Path(env_dir).expanduser()
    return terminal_llm_data_dir() / "bin"


def terminal_llm_server_bin() -> Path:
    if env_bin := os.environ.get("LLM_SERVER_BIN"):
        return Path(env_bin).expanduser()
    return terminal_llm_runtime_bin_dir() / "llama-server"


def terminal_llm_build_info_path() -> Path:
    return terminal_llm_data_dir() / "build-info.env"


@dataclass(slots=True, frozen=True)
class LlamaBinaryInfo:
    path: Path
    source: str
    has_cuda: bool | None
    has_vulkan: bool | None
    is_portable: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "source": self.source,
            "has_cuda": self.has_cuda,
            "has_vulkan": self.has_vulkan,
        }


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _is_within_dir(path: Path, directory: Path) -> bool:
    try:
        return path.resolve().is_relative_to(directory.resolve())
    except OSError:
        return False


def _parse_llama_build_stamp(stamp_path: Path) -> tuple[bool | None, bool | None, bool | None]:
    try:
        text = stamp_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None, None, None
    has_cuda: bool | None = None
    has_vulkan: bool | None = None
    is_portable: bool | None = None
    for part in text.split("|"):
        k, sep, v = part.partition("=")
        if not sep:
            continue
        if k == "cuda" and v in {"0", "1"}:
            has_cuda = v == "1"
        elif k == "vulkan" and v in {"0", "1"}:
            has_vulkan = v == "1"
        elif k == "portable" and v in {"0", "1"}:
            is_portable = v == "1"
    return has_cuda, has_vulkan, is_portable


def _parse_shell_kv_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, rhs = line.partition("=")
        key = key.strip()
        if not key:
            continue
        rhs = rhs.strip()
        if not rhs:
            values[key] = ""
            continue
        try:
            tokens = shlex.split(rhs, comments=False, posix=True)
            values[key] = tokens[0] if tokens else ""
        except ValueError:
            values[key] = rhs.strip("'\"")
    return values


def _parse_terminal_llm_build_info(info_path: Path) -> tuple[bool | None, bool | None]:
    kv = _parse_shell_kv_file(info_path)
    if not kv:
        return None, None
    backend = kv.get("LLM_BUILD_BACKEND", "").strip().lower()
    cuda_archs = kv.get("LLM_BUILD_CUDA_ARCHS", "").strip()
    if not backend and cuda_archs:
        backend = "cuda"
    if backend == "cuda":
        # terminal_llm_setup always builds with -DGGML_VULKAN=OFF.
        return True, False
    if backend == "cpu":
        return False, False
    return None, None


def resolve_llama_server_binary() -> LlamaBinaryInfo:
    """Resolve the active llama-server binary and its compiled backend capabilities.

    Non-destructive precedence:
      1. DUSKY_LLAMA_SERVER_BIN explicit override
      2. Specialized local build under dusky_model/bin (vulkan=1 or portable=1)
      3. Shared terminal_llm_setup/bin/llama-server (paired with build-info.env)
      4. Standard local build under dusky_model/bin (standalone ISO / fallback)
    """
    env_bin = os.environ.get("DUSKY_LLAMA_SERVER_BIN")
    if env_bin:
        explicit = Path(env_bin).expanduser()
        if _is_within_dir(explicit, terminal_llm_runtime_bin_dir()):
            has_cuda, has_vulkan = _parse_terminal_llm_build_info(terminal_llm_build_info_path())
            return LlamaBinaryInfo(explicit, "env_override", has_cuda, has_vulkan, False)
        if _is_within_dir(explicit, data_dir() / "bin"):
            has_cuda, has_vulkan, is_portable = _parse_llama_build_stamp(llama_build_stamp_path())
            return LlamaBinaryInfo(explicit, "env_override", has_cuda, has_vulkan, is_portable)
        return LlamaBinaryInfo(explicit, "env_override", None, None, None)

    local_bin = local_llama_server_bin()
    local_cuda, local_vulkan, local_portable = _parse_llama_build_stamp(llama_build_stamp_path())
    local_ready = _is_executable_file(local_bin)
    if local_ready and (local_vulkan is True or local_portable is True):
        return LlamaBinaryInfo(local_bin, "local_specialized", local_cuda, local_vulkan, local_portable)

    shared_bin = terminal_llm_server_bin()
    if _is_executable_file(shared_bin):
        shared_cuda, shared_vulkan = _parse_terminal_llm_build_info(terminal_llm_build_info_path())
        if local_ready and local_cuda is True and shared_cuda is False:
            return LlamaBinaryInfo(local_bin, "local_specialized", local_cuda, local_vulkan, local_portable)
        return LlamaBinaryInfo(shared_bin, "shared_terminal_llm_setup", shared_cuda, shared_vulkan, False)

    return LlamaBinaryInfo(local_bin, "local", local_cuda, local_vulkan, local_portable)


def llama_server_bin() -> Path:
    return resolve_llama_server_binary().path


# === Peer Dusky Service Paths (Read-Only Discovery) ===


def granite_socket_path() -> Path:
    return xdg_runtime_dir() / "dusky_stt" / "control.sock"


def granite_config_path() -> Path:
    if env_cfg := os.environ.get("DUSKY_CONFIG"):
        return Path(env_cfg).expanduser()
    base = Path(os.environ.get("DUSKY_APP_DIR") or (Path.home() / "contained_apps/uv/dusky_stt")).expanduser()
    return base / "config.json"


def granite_state_dir() -> Path:
    try:
        raw = json.loads(granite_config_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("state_dir"), str) and raw["state_dir"].strip():
            return Path(raw["state_dir"]).expanduser()
    except (OSError, ValueError):
        pass
    return xdg_state_home() / "dusky_stt"


def phonon_socket_path() -> Path:
    return xdg_runtime_dir() / "dusky_phonon" / "control.sock"


# === Linux Open File Description (OFD) Daemon Lock & Lock-Free Probe ===


def acquire_daemon_lock(lock_file: Path | None = None) -> int:
    """Acquire an exclusive F_OFD_SETLK write lock on daemon.lock and record our PID."""
    target = daemon_lock_path() if lock_file is None else lock_file
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(target, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    flock_req = struct.pack(_FLOCK_FMT, fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
    try:
        fcntl.fcntl(fd, fcntl.F_OFD_SETLK, flock_req)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EAGAIN, errno.EACCES):
            raise RuntimeError(f"Another dusky_model daemon already holds {target}") from None
        raise
    try:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        os.close(fd)
        raise
    return fd


def release_daemon_lock(fd: int | None) -> None:
    """Release and close the OFD lock fd without unlinking daemon.lock (avoids inode races)."""
    if fd is None:
        return
    try:
        unlock_req = struct.pack(_FLOCK_FMT, fcntl.F_UNLCK, os.SEEK_SET, 0, 0, 0)
        fcntl.fcntl(fd, fcntl.F_OFD_SETLK, unlock_req)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def probe_daemon_lock(lock_file: Path | None = None) -> tuple[bool, int | None]:
    """Query daemon liveness via lock-free F_OFD_GETLK (never acquires a lock or wakes control.sock)."""
    target = daemon_lock_path() if lock_file is None else lock_file
    try:
        fd = os.open(target, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return False, None
    try:
        query = struct.pack(_FLOCK_FMT, fcntl.F_RDLCK, os.SEEK_SET, 0, 0, 0)
        res = fcntl.fcntl(fd, fcntl.F_OFD_GETLK, query)
        l_type, _, _, _, _ = struct.unpack(_FLOCK_FMT, res)
        if l_type == fcntl.F_UNLCK:
            return False, None
        try:
            raw = os.pread(fd, 32, 0).decode("ascii", errors="replace").strip()
            pid = int(raw) if raw.isdigit() else None
        except OSError:
            pid = None
        return True, pid
    except OSError:
        return False, None
    finally:
        os.close(fd)


# === File Utilities & GGUF Verification ===


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _find_unmounted_media_ancestor(path: Path) -> Path | None:
    """Return an unmounted empty mountpoint candidate under /mnt or /run/media if present."""
    parts = path.parts
    candidate: Path | None = None
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "mnt":
        candidate = Path("/") / "mnt" / parts[2]
    elif len(parts) >= 5 and parts[0] == "/" and parts[1] == "run" and parts[2] == "media":
        candidate = Path("/") / "run" / "media" / parts[3] / parts[4]
    if candidate is None or not candidate.is_dir() or os.path.ismount(candidate):
        return None
    try:
        if next(candidate.iterdir(), None) is None:
            return candidate
    except OSError:
        return None
    return None


def verify_gguf_file(path: str | Path, label: str = "Model") -> Path:
    resolved = Path(path).expanduser()
    if not resolved.exists() or not resolved.is_file():
        unmounted = _find_unmounted_media_ancestor(resolved)
        if unmounted is not None:
            raise FileNotFoundError(
                f"{label} not accessible because {unmounted} appears unmounted: {resolved}"
            )
        raise FileNotFoundError(f"{label} not found: {resolved}")
    if not os.access(resolved, os.R_OK):
        raise PermissionError(f"{label} is not readable: {resolved}")
    size = resolved.stat().st_size
    if size <= 4:
        raise ValueError(f"{label} is empty or truncated ({size} bytes): {resolved}")
    with resolved.open("rb") as fh:
        magic = fh.read(4)
    if magic != GGUF_MAGIC:
        raise ValueError(f"{label} does not have a valid GGUF header (got {magic!r}): {resolved}")
    return resolved.resolve()


# === Saved Session Discovery, Parsing & Resolution ===


@dataclass(slots=True, frozen=True)
class SessionSummary:
    path: Path
    session_id: str
    turn_count: int
    malformed_lines: int
    updated_at: str
    mtime_ns: int
    last_user: str


def new_session_path(base_dir: Path | None = None) -> Path:
    """Return a collision-free session_YYYYMMDD_HHMMSS.jsonl path in sessions_dir()."""
    sdir = sessions_dir() if base_dir is None else base_dir
    sdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = sdir / f"session_{stamp}.jsonl"
    if not candidate.exists():
        return candidate
    suffix = 1
    while True:
        alt = sdir / f"session_{stamp}_{suffix}.jsonl"
        if not alt.exists():
            return alt
        suffix += 1


def ensure_jsonl_newline_boundary(path: Path) -> None:
    """Ensure a non-empty JSONL file ends with a newline before appending new records."""
    try:
        with path.open("r+b") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() <= 0:
                return
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
                fh.flush()
    except OSError:
        pass


def load_session_turns(path: Path) -> tuple[list[tuple[str, str]], dict[str, Any]]:
    """Parse a saved session JSONL file into valid (user, assistant) turn pairs and metadata."""
    resolved = Path(path).expanduser()
    if not resolved.is_file():
        raise FileNotFoundError(f"Session file not found: {resolved}")

    turns: list[tuple[str, str]] = []
    malformed_lines = 0
    updated_at = ""
    last_user = ""

    with resolved.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                malformed_lines += 1
                continue
            if not isinstance(rec, dict):
                malformed_lines += 1
                continue
            u_raw = rec.get("user")
            a_raw = rec.get("assistant")
            if not isinstance(u_raw, str) or not isinstance(a_raw, str):
                malformed_lines += 1
                continue
            u_text = u_raw.strip()
            a_text = a_raw.strip()
            if not u_text or not a_text:
                malformed_lines += 1
                continue
            turns.append((u_text, a_text))
            last_user = u_text
            ts = rec.get("timestamp")
            if isinstance(ts, str) and ts.strip():
                updated_at = ts.strip()

    if not updated_at:
        try:
            updated_at = datetime.fromtimestamp(resolved.stat().st_mtime).isoformat(timespec="seconds")
        except OSError:
            updated_at = ""

    return turns, {
        "malformed_lines": malformed_lines,
        "updated_at": updated_at,
        "last_user": last_user,
    }


def list_sessions(limit: int | None = None, base_dir: Path | None = None) -> list[SessionSummary]:
    """List non-empty saved JSONL sessions ordered by (mtime_ns, filename) descending."""
    sdir = sessions_dir() if base_dir is None else base_dir
    if not sdir.is_dir():
        return []

    candidates: list[tuple[int, str, Path]] = []
    try:
        with os.scandir(sdir) as it:
            for entry in it:
                if not entry.name.endswith(".jsonl"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=True)
                except OSError:
                    continue
                if not entry.is_file(follow_symlinks=True) or st.st_size <= 0:
                    continue
                candidates.append((st.st_mtime_ns, entry.name, Path(entry.path)))
    except OSError:
        return []

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    max_items = None if (limit is None or limit <= 0) else limit

    summaries: list[SessionSummary] = []
    for mtime_ns, _, path in candidates:
        try:
            turns, meta = load_session_turns(path)
        except OSError:
            continue
        if not turns:
            continue
        summaries.append(
            SessionSummary(
                path=path.resolve(),
                session_id=path.stem,
                turn_count=len(turns),
                malformed_lines=int(meta["malformed_lines"]),
                updated_at=str(meta["updated_at"]),
                mtime_ns=mtime_ns,
                last_user=str(meta["last_user"]),
            )
        )
        if max_items is not None and len(summaries) >= max_items:
            break
    return summaries


def resolve_session_target(target: str | None = None, base_dir: Path | None = None) -> Path:
    """Resolve a session selector ('latest', 1-based index, path, filename, ID, or unique prefix/substring)."""
    sdir = sessions_dir() if base_dir is None else base_dir
    cleaned = (target or "").strip()

    if not cleaned or cleaned.casefold() in {"latest", "last"}:
        sessions = list_sessions(limit=1, base_dir=sdir)
        if not sessions:
            raise FileNotFoundError(f"No saved sessions found in {sdir}")
        return sessions[0].path

    if cleaned.isdigit() and len(cleaned) <= 5:
        idx = int(cleaned)
        if idx < 1:
            raise ValueError("Session index must be >= 1")
        sessions = list_sessions(limit=idx, base_dir=sdir)
        if len(sessions) < idx:
            if not sessions:
                raise FileNotFoundError(f"No saved sessions found in {sdir}")
            raise FileNotFoundError(f"Session index #{idx} out of range (only {len(sessions)} saved)")
        return sessions[idx - 1].path

    explicit = Path(cleaned).expanduser()
    if explicit.is_file():
        return explicit.resolve()
    if "/" in cleaned or cleaned.startswith("~"):
        raise FileNotFoundError(f"Session file not found: {explicit}")

    for candidate in (sdir / cleaned, sdir / f"{cleaned}.jsonl", sdir / f"session_{cleaned}.jsonl"):
        if candidate.is_file():
            return candidate.resolve()

    q = cleaned.casefold()
    all_sessions = list_sessions(limit=None, base_dir=sdir)
    prefix_matches = [
        s
        for s in all_sessions
        if s.session_id.casefold().startswith(q)
        or s.session_id.removeprefix("session_").casefold().startswith(q)
    ]
    if len(prefix_matches) == 1:
        return prefix_matches[0].path
    if len(prefix_matches) > 1:
        names = ", ".join(m.session_id for m in prefix_matches[:5])
        raise ValueError(f"Ambiguous session target {cleaned!r}; matches: {names}")

    sub_matches = [s for s in all_sessions if q in s.session_id.casefold()]
    if len(sub_matches) == 1:
        return sub_matches[0].path
    if len(sub_matches) > 1:
        names = ", ".join(m.session_id for m in sub_matches[:5])
        raise ValueError(f"Ambiguous session target {cleaned!r}; matches: {names}")

    raise FileNotFoundError(f"No saved session matching {cleaned!r} in {sdir}")


# === Configuration Schema ===


@dataclass(slots=True)
class ModelConfig:
    path: str = ""
    lora_path: str = ""


@dataclass(slots=True)
class LlamaConfig:
    backend: str = "auto"
    gpu_device: str = "auto"
    n_gpu_layers: int | str = "auto"
    override_tensors: str = ""
    vram_reserve_mib: int = 1280
    ctx_size: int = 32768
    batch_size: int = 512
    ubatch_size: int = 256
    flash_attn: str = "auto"
    kv_cache_type: str = "q8_0"
    load_mode: str = "auto"
    host: str = "127.0.0.1"
    port: int = 0
    extra_args: tuple[str, ...] = ()


@dataclass(slots=True)
class GenerationConfig:
    temperature: float = 0.7
    top_p: float = 0.9
    min_p: float = 0.05
    repeat_penalty: float = 1.08
    presence_penalty: float = 0.0
    max_tokens: int = 30000
    reasoning_effort: str = "none"
    max_history_turns: int = 12
    keep_interrupted_prefix: bool = True


@dataclass(slots=True)
class PromptConfig:
    system_prompt: str = DEFAULT_SYSTEM_PROMPT


@dataclass(slots=True)
class AudioConfig:
    capture_source: str = "default"
    sample_rate: int = 16000
    latency_ms: int = 32
    duplex_mode: str = "auto"
    listen_mode: str = "vad"
    ptt_indicator: bool = True
    post_playback_guard_ms: int = 350


@dataclass(slots=True)
class VADConfig:
    engine: str = "auto"
    model_path: str = ""
    threshold: float = 0.55
    confident_threshold: float = 0.90
    min_speech_ms: int = 256
    min_speech_continuation_ms: int = 160
    min_silence_ms: int = 600
    speech_pad_ms: int = 64
    barge_in_ms: int = 384
    barge_in_min_confident_speech_ms: int = 192
    speculative_reopen_ms: int = 500
    short_segment_merge_ms: int = 350
    max_speech_ms: int = 60000


@dataclass(slots=True)
class STTConfig:
    trigger_bin: str = "dusky_trigger"
    timeout_s: float = 60.0
    busy_wait_s: float = 15.0


@dataclass(slots=True)
class TTSConfig:
    delivery_mode: str = "full"
    mpv_window: bool = True
    first_chunk_min_chars: int = 32
    max_chunk_chars: int = 220
    lookahead_chunks: int = 2


@dataclass(slots=True)
class TimeoutsConfig:
    llm_idle_timeout_s: int = 60
    daemon_idle_timeout_s: int = 120
    session_idle_timeout_s: int = 0


@dataclass(slots=True)
class LoggingConfig:
    level: str = "INFO"
    save_transcripts: bool = True
    show_thinking: bool = True


@dataclass(slots=True)
class DuskyConfig:
    model: ModelConfig = field(default_factory=ModelConfig)
    llama: LlamaConfig = field(default_factory=LlamaConfig)
    generation: GenerationConfig = field(default_factory=GenerationConfig)
    prompt: PromptConfig = field(default_factory=PromptConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    vad: VADConfig = field(default_factory=VADConfig)
    stt: STTConfig = field(default_factory=STTConfig)
    tts: TTSConfig = field(default_factory=TTSConfig)
    timeouts: TimeoutsConfig = field(default_factory=TimeoutsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    source_path: Path = field(default_factory=config_path)

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["source_path"] = str(self.source_path)
        raw["llama"]["extra_args"] = list(self.llama.extra_args)
        return raw

    def llama_restart_fingerprint(self) -> tuple[Any, ...]:
        """Fields whose change requires restarting a running llama-server."""
        return (
            self.model.path,
            self.model.lora_path,
            self.llama.backend,
            self.llama.gpu_device,
            self.llama.n_gpu_layers,
            self.llama.override_tensors,
            self.llama.vram_reserve_mib,
            self.llama.ctx_size,
            self.llama.batch_size,
            self.llama.ubatch_size,
            self.llama.flash_attn,
            self.llama.kv_cache_type,
            self.llama.load_mode,
            self.llama.host,
            self.llama.port,
            self.llama.extra_args,
            self.generation.reasoning_effort,
        )


def _as_int(val: Any, name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer, got {val!r}")
    if minimum is not None and val < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {val}")
    if maximum is not None and val > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {val}")
    return val


def _as_float(val: Any, name: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be numeric, got {val!r}")
    out = float(val)
    if minimum is not None and out < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {out}")
    if maximum is not None and out > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {out}")
    return out


def _as_bool(val: Any, name: str) -> bool:
    if not isinstance(val, bool):
        raise ValueError(f"{name} must be a boolean, got {val!r}")
    return val


def _as_str(val: Any, name: str) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string, got {val!r}")
    return val


def _as_choice(val: Any, name: str, choices: frozenset[str], *, upper: bool = False) -> str:
    s = _as_str(val, name).strip()
    s = s.upper() if upper else s.lower()
    if s not in choices:
        raise ValueError(f"{name} must be one of {sorted(choices)}, got {val!r}")
    return s


def _section_dict(raw: dict[str, Any], name: str) -> dict[str, Any]:
    val = raw.get(name)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"[{name}] must be a TOML table")
    return val


def parse_config_dict(raw: dict[str, Any], *, source_path: Path, apply_env: bool = True) -> DuskyConfig:
    """Validate a parsed TOML dict into a typed DuskyConfig without touching disk."""
    sec_model = _section_dict(raw, "model")
    sec_llama = _section_dict(raw, "llama")
    sec_gen = _section_dict(raw, "generation")
    sec_prompt = _section_dict(raw, "prompt")
    sec_audio = _section_dict(raw, "audio")
    sec_vad = _section_dict(raw, "vad")
    sec_stt = _section_dict(raw, "stt")
    sec_tts = _section_dict(raw, "tts")
    sec_timeouts = _section_dict(raw, "timeouts")
    sec_log = _section_dict(raw, "logging")

    ngl_raw = sec_llama.get("n_gpu_layers", "auto")
    if isinstance(ngl_raw, str):
        if ngl_raw.strip().lower() != "auto":
            raise ValueError(f"llama.n_gpu_layers must be 'auto' or an integer >= 0, got {ngl_raw!r}")
        ngl_val: int | str = "auto"
    else:
        ngl_val = _as_int(ngl_raw, "llama.n_gpu_layers", minimum=0)

    fa_raw = sec_llama.get("flash_attn", "auto")
    if isinstance(fa_raw, bool):
        fa_val = "on" if fa_raw else "off"
    else:
        fa_val = _as_choice(fa_raw, "llama.flash_attn", _VALID_FLASH_ATTN)

    extra_raw = sec_llama.get("extra_args", [])
    if not isinstance(extra_raw, list) or not all(isinstance(x, str) for x in extra_raw):
        raise ValueError("llama.extra_args must be a list of strings")

    model_path = (
        os.environ.get("DUSKY_MODEL_PATH") if apply_env else None
    ) or _as_str(sec_model.get("path", ""), "model.path")
    backend = (
        os.environ.get("DUSKY_MODEL_BACKEND") if apply_env else None
    ) or sec_llama.get("backend", "auto")

    cfg = DuskyConfig(
        model=ModelConfig(
            path=model_path.strip(),
            lora_path=_as_str(sec_model.get("lora_path", ""), "model.lora_path").strip(),
        ),
        llama=LlamaConfig(
            backend=_as_choice(backend, "llama.backend", _VALID_BACKENDS),
            gpu_device=_as_str(sec_llama.get("gpu_device", "auto"), "llama.gpu_device").strip() or "auto",
            n_gpu_layers=ngl_val,
            override_tensors=_as_str(sec_llama.get("override_tensors", ""), "llama.override_tensors").strip(),
            vram_reserve_mib=_as_int(sec_llama.get("vram_reserve_mib", 1280), "llama.vram_reserve_mib", minimum=0),
            ctx_size=_as_int(sec_llama.get("ctx_size", 32768), "llama.ctx_size", minimum=512),
            batch_size=_as_int(sec_llama.get("batch_size", 512), "llama.batch_size", minimum=32),
            ubatch_size=_as_int(sec_llama.get("ubatch_size", 256), "llama.ubatch_size", minimum=16),
            flash_attn=fa_val,
            kv_cache_type=_as_choice(sec_llama.get("kv_cache_type", "q8_0"), "llama.kv_cache_type", _VALID_KV_TYPES),
            load_mode=_as_choice(sec_llama.get("load_mode", "auto"), "llama.load_mode", _VALID_LOAD_MODES),
            host=_as_str(sec_llama.get("host", "127.0.0.1"), "llama.host").strip() or "127.0.0.1",
            port=_as_int(sec_llama.get("port", 0), "llama.port", minimum=0, maximum=65535),
            extra_args=tuple(extra_raw),
        ),
        generation=GenerationConfig(
            temperature=_as_float(sec_gen.get("temperature", 0.7), "generation.temperature", minimum=0.0, maximum=2.0),
            top_p=_as_float(sec_gen.get("top_p", 0.9), "generation.top_p", minimum=0.0, maximum=1.0),
            min_p=_as_float(sec_gen.get("min_p", 0.05), "generation.min_p", minimum=0.0, maximum=1.0),
            repeat_penalty=_as_float(
                sec_gen.get("repeat_penalty", 1.08), "generation.repeat_penalty", minimum=0.0, maximum=3.0
            ),
            presence_penalty=_as_float(
                sec_gen.get("presence_penalty", 0.0), "generation.presence_penalty", minimum=-2.0, maximum=2.0
            ),
            max_tokens=_as_int(sec_gen.get("max_tokens", 30000), "generation.max_tokens", minimum=1),
            reasoning_effort=_as_choice(
                sec_gen.get("reasoning_effort", "none"), "generation.reasoning_effort", _VALID_REASONING
            ),
            max_history_turns=_as_int(sec_gen.get("max_history_turns", 12), "generation.max_history_turns", minimum=0),
            keep_interrupted_prefix=_as_bool(
                sec_gen.get("keep_interrupted_prefix", True), "generation.keep_interrupted_prefix"
            ),
        ),
        prompt=PromptConfig(
            system_prompt=_as_str(sec_prompt.get("system_prompt", DEFAULT_SYSTEM_PROMPT), "prompt.system_prompt"),
        ),
        audio=AudioConfig(
            capture_source=_as_str(sec_audio.get("capture_source", "default"), "audio.capture_source").strip()
            or "default",
            sample_rate=_as_int(sec_audio.get("sample_rate", 16000), "audio.sample_rate", minimum=8000, maximum=48000),
            latency_ms=_as_int(sec_audio.get("latency_ms", 32), "audio.latency_ms", minimum=8, maximum=250),
            duplex_mode=_as_choice(sec_audio.get("duplex_mode", "auto"), "audio.duplex_mode", _VALID_DUPLEX),
            listen_mode=_as_choice(sec_audio.get("listen_mode", "vad"), "audio.listen_mode", _VALID_LISTEN_MODES),
            ptt_indicator=_as_bool(sec_audio.get("ptt_indicator", True), "audio.ptt_indicator"),
            post_playback_guard_ms=_as_int(
                sec_audio.get("post_playback_guard_ms", 350), "audio.post_playback_guard_ms", minimum=0
            ),
        ),
        vad=VADConfig(
            engine=_as_choice(sec_vad.get("engine", "auto"), "vad.engine", _VALID_VAD_ENGINES),
            model_path=_as_str(sec_vad.get("model_path", ""), "vad.model_path").strip(),
            threshold=_as_float(sec_vad.get("threshold", 0.55), "vad.threshold", minimum=0.05, maximum=0.99),
            confident_threshold=_as_float(
                sec_vad.get("confident_threshold", 0.90), "vad.confident_threshold", minimum=0.1, maximum=1.0
            ),
            min_speech_ms=_as_int(sec_vad.get("min_speech_ms", 256), "vad.min_speech_ms", minimum=32),
            min_speech_continuation_ms=_as_int(
                sec_vad.get("min_speech_continuation_ms", 160), "vad.min_speech_continuation_ms", minimum=32
            ),
            min_silence_ms=_as_int(sec_vad.get("min_silence_ms", 600), "vad.min_silence_ms", minimum=64),
            speech_pad_ms=_as_int(sec_vad.get("speech_pad_ms", 64), "vad.speech_pad_ms", minimum=0),
            barge_in_ms=_as_int(sec_vad.get("barge_in_ms", 384), "vad.barge_in_ms", minimum=32),
            barge_in_min_confident_speech_ms=_as_int(
                sec_vad.get("barge_in_min_confident_speech_ms", 192),
                "vad.barge_in_min_confident_speech_ms",
                minimum=0,
            ),
            speculative_reopen_ms=_as_int(
                sec_vad.get("speculative_reopen_ms", 500), "vad.speculative_reopen_ms", minimum=0
            ),
            short_segment_merge_ms=_as_int(
                sec_vad.get("short_segment_merge_ms", 350), "vad.short_segment_merge_ms", minimum=0
            ),
            max_speech_ms=_as_int(sec_vad.get("max_speech_ms", 60000), "vad.max_speech_ms", minimum=2000),
        ),
        stt=STTConfig(
            trigger_bin=_as_str(sec_stt.get("trigger_bin", "dusky_trigger"), "stt.trigger_bin").strip()
            or "dusky_trigger",
            timeout_s=_as_float(sec_stt.get("timeout_s", 60.0), "stt.timeout_s", minimum=1.0),
            busy_wait_s=_as_float(sec_stt.get("busy_wait_s", 15.0), "stt.busy_wait_s", minimum=0.5),
        ),
        tts=TTSConfig(
            delivery_mode=_as_choice(sec_tts.get("delivery_mode", "full"), "tts.delivery_mode", _VALID_TTS_DELIVERY),
            mpv_window=_as_bool(sec_tts.get("mpv_window", True), "tts.mpv_window"),
            first_chunk_min_chars=_as_int(
                sec_tts.get("first_chunk_min_chars", 32), "tts.first_chunk_min_chars", minimum=8
            ),
            max_chunk_chars=_as_int(sec_tts.get("max_chunk_chars", 220), "tts.max_chunk_chars", minimum=40),
            lookahead_chunks=_as_int(sec_tts.get("lookahead_chunks", 2), "tts.lookahead_chunks", minimum=1, maximum=4),
        ),
        timeouts=TimeoutsConfig(
            llm_idle_timeout_s=_as_int(
                sec_timeouts.get("llm_idle_timeout_s", 60), "timeouts.llm_idle_timeout_s", minimum=0
            ),
            daemon_idle_timeout_s=_as_int(
                sec_timeouts.get("daemon_idle_timeout_s", 120), "timeouts.daemon_idle_timeout_s", minimum=0
            ),
            session_idle_timeout_s=_as_int(
                sec_timeouts.get("session_idle_timeout_s", 0), "timeouts.session_idle_timeout_s", minimum=0
            ),
        ),
        logging=LoggingConfig(
            level=_as_choice(sec_log.get("level", "INFO"), "logging.level", _VALID_LOG_LEVELS, upper=True),
            save_transcripts=_as_bool(sec_log.get("save_transcripts", True), "logging.save_transcripts"),
            show_thinking=_as_bool(sec_log.get("show_thinking", True), "logging.show_thinking"),
        ),
        source_path=source_path,
    )

    if cfg.audio.sample_rate != 16000:
        raise ValueError("audio.sample_rate must be 16000 to match Silero VAD and dusky_granite")
    if cfg.tts.first_chunk_min_chars > cfg.tts.max_chunk_chars:
        raise ValueError("tts.first_chunk_min_chars cannot exceed tts.max_chunk_chars")
    if cfg.llama.ubatch_size > cfg.llama.batch_size:
        raise ValueError("llama.ubatch_size cannot exceed llama.batch_size")
    if cfg.llama.batch_size > cfg.llama.ctx_size:
        raise ValueError("llama.batch_size cannot exceed llama.ctx_size")
    if cfg.vad.threshold > cfg.vad.confident_threshold:
        raise ValueError("vad.threshold cannot exceed vad.confident_threshold")
    return cfg


def load_config(path: str | Path | None = None) -> DuskyConfig:
    cfg_file = config_path(path)
    raw: dict[str, Any] = {}
    if cfg_file.is_file():
        with cfg_file.open("rb") as fh:
            parsed = tomllib.load(fh)
        if not isinstance(parsed, dict):
            raise ValueError(f"Invalid TOML root in {cfg_file}")
        raw = parsed
    return parse_config_dict(raw, source_path=cfg_file, apply_env=True)


# === TOML Formatting & Atomic In-Place Updater ===


def _toml_literal(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        escaped = (
            val.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_toml_literal(item) for item in val) + "]"
    raise TypeError(f"Unsupported TOML value type: {type(val).__name__}")


def render_default_toml(model_path: str = "") -> str:
    return f"""# dusky_model configuration
# Precedence: CLI flags > environment (DUSKY_MODEL_PATH, DUSKY_MODEL_BACKEND) > config.toml > defaults

[model]
path = {_toml_literal(model_path)}
lora_path = ""

[llama]
# Hardware target: "auto" (VRAM-budgeted --fit), "gpu", or "cpu" (zero-wake dGPU isolation)
backend = "auto"
gpu_device = "auto"
# "auto" uses llama-server --fit; integer >= 0 uses --fit off -ngl <N>
n_gpu_layers = "auto"
override_tensors = ""
# Soft VRAM headroom reserved for dusky_granite & dusky_phonon (--fit-target)
vram_reserve_mib = 1280
ctx_size = 32768
batch_size = 512
ubatch_size = 256
# "auto" | "on" | "off"
flash_attn = "auto"
# "f16" | "q8_0" | "q4_0"
kv_cache_type = "q8_0"
# "auto" | "none" | "mmap" | "mlock" | "mmap+mlock" | "dio"
load_mode = "auto"
host = "127.0.0.1"
# 0 selects an ephemeral loopback port automatically
port = 0
extra_args = []

[generation]
temperature = 0.7
top_p = 0.9
min_p = 0.05
repeat_penalty = 1.08
presence_penalty = 0.0
max_tokens = 30000
# "none" passes --reasoning off for minimum time-to-first-audio
reasoning_effort = "none"
max_history_turns = 12
keep_interrupted_prefix = true

[prompt]
system_prompt = {_toml_literal(DEFAULT_SYSTEM_PROMPT)}

[audio]
# "default" follows WirePlumber live mic hot-swap; "auto" opts into verified echo-cancel-source
capture_source = "default"
sample_rate = 16000
latency_ms = 32
# "auto" (half-duplex on speakers; full-duplex when PipeWire AEC capture is active), "full" (headphones/AEC), or "half"
duplex_mode = "auto"
# "vad" (hands-free voice activity detection) or "ptt" (push-to-talk via ptt-start / ptt-stop / ptt-toggle)
listen_mode = "vad"
# Blinking top-right recording dot indicator (uses dusky-recorder mako styling) while Push-to-Talk is active
ptt_indicator = true
post_playback_guard_ms = 350

[vad]
# "auto" (Silero ONNX via libdusky_vad.so or python-onnxruntime, falling back to stdlib DSP)
engine = "auto"
model_path = ""
threshold = 0.55
confident_threshold = 0.90
min_speech_ms = 256
min_speech_continuation_ms = 160
min_silence_ms = 600
speech_pad_ms = 64
barge_in_ms = 384
barge_in_min_confident_speech_ms = 192
speculative_reopen_ms = 500
short_segment_merge_ms = 350
# Hands-free VAD only; Push-to-Talk records until the key is released.
max_speech_ms = 60000

[stt]
trigger_bin = "dusky_trigger"
timeout_s = 60.0
busy_wait_s = 15.0

[tts]
# "full" (wait for full reply) or "streaming" (stream sentence chunks into one persistent mpv per turn for low TTFA)
delivery_mode = "full"
# true = floating Wayland mpv window (space = pause, q = stop); false = headless (--vo=null)
mpv_window = true
first_chunk_min_chars = 32
max_chunk_chars = 220
# Retained for config compatibility; streaming prefetch is managed natively inside dusky_phonon
lookahead_chunks = 2

[timeouts]
# Evict llama-server after session ends to free VRAM and allow dGPU D3 sleep
llm_idle_timeout_s = 60
daemon_idle_timeout_s = 120
session_idle_timeout_s = 0

[logging]
level = "INFO"
save_transcripts = true
# Stream model reasoning/thinking live in watch/chat without speaking it
show_thinking = true
"""


def _find_toml_value_end(lines: list[str], start_idx: int, limit_idx: int) -> int:
    """Return the inclusive last line index belonging to a TOML key = value starting at start_idx."""
    _, _, rhs = lines[start_idx].partition("=")
    rhs = rhs.lstrip()

    # Multiline basic (""") or literal (''') string
    for delim in ('"""', "'''"):
        if rhs.startswith(delim):
            cur = rhs[3:]
            idx = start_idx
            while idx < limit_idx:
                pos = 0
                while pos < len(cur):
                    if delim == '"""' and cur[pos] == "\\":
                        pos += 2
                        continue
                    if cur.startswith(delim, pos):
                        return idx
                    pos += 1
                idx += 1
                if idx < limit_idx:
                    cur = lines[idx]
            return limit_idx - 1

    # Multiline array [...] or inline table {...}
    if rhs.startswith(("[", "{")):
        depth = 0
        in_quote: str | None = None
        escaped = False
        idx = start_idx
        cur = rhs
        while idx < limit_idx:
            for ch in cur:
                if in_quote is not None:
                    if in_quote == '"' and escaped:
                        escaped = False
                    elif in_quote == '"' and ch == "\\":
                        escaped = True
                    elif ch == in_quote:
                        in_quote = None
                    continue
                if ch == "#":
                    break
                if ch in ('"', "'"):
                    in_quote = ch
                elif ch in ("[", "{"):
                    depth += 1
                elif ch in ("]", "}"):
                    depth -= 1
                    if depth <= 0:
                        return idx
            idx += 1
            if idx < limit_idx:
                cur = lines[idx]
        return limit_idx - 1

    return start_idx


def update_config_values(
    updates: dict[tuple[str, str], Any],
    path: str | Path | None = None,
) -> Path:
    """Atomically patch one or more (section, key) entries in config.toml while preserving comments."""
    cfg_file = config_path(path)
    text = cfg_file.read_text(encoding="utf-8") if cfg_file.is_file() else render_default_toml()
    lines = text.splitlines()

    sec_re = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(?:#.*)?$")
    any_key_re = re.compile(r"^\s*[A-Za-z0-9_.-]+\s*=")

    for (section, key), value in updates.items():
        rendered = f"{key} = {_toml_literal(value)}"
        key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")

        sec_start = -1
        sec_end = len(lines)
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            m_sec = sec_re.match(line)
            if m_sec:
                if sec_start >= 0:
                    sec_end = idx
                    break
                if m_sec.group(1) == section:
                    sec_start = idx
                idx += 1
                continue
            if any_key_re.match(line):
                idx = _find_toml_value_end(lines, idx, len(lines)) + 1
                continue
            idx += 1

        match_idx = -1
        if sec_start >= 0:
            idx = sec_start + 1
            while idx < sec_end:
                line = lines[idx]
                if key_re.match(line):
                    match_idx = idx
                    break
                if any_key_re.match(line):
                    idx = _find_toml_value_end(lines, idx, sec_end) + 1
                    continue
                idx += 1

        if match_idx >= 0:
            end_idx = _find_toml_value_end(lines, match_idx, sec_end)
            lines[match_idx : end_idx + 1] = [rendered]
        elif sec_start >= 0:
            insert_at = sec_end
            while insert_at > sec_start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, rendered)
        else:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"[{section}]")
            lines.append(rendered)

    new_text = "\n".join(lines) + "\n"
    # Validate TOML syntax and full schema BEFORE replacing config.toml on disk.
    parsed = tomllib.loads(new_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Updated TOML root is invalid for {cfg_file}")
    parse_config_dict(parsed, source_path=cfg_file, apply_env=False)
    atomic_write_text(cfg_file, new_text, mode=0o600)
    return cfg_file


# === Passive Hardware & CPU Topology Discovery (Zero dGPU Wake) ===


@dataclass(slots=True, frozen=True)
class CpuTopology:
    logical_count: int
    decode_cpus: tuple[int, ...]
    decode_threads: int
    decode_mask: str
    prefill_cpus: tuple[int, ...]
    prefill_threads: int
    prefill_mask: str
    hybrid_pcores: bool


def expand_cpu_list(spec: str) -> list[int]:
    cpus: list[int] = []
    for part in spec.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            cpus.extend(range(int(start_s), int(end_s) + 1))
        else:
            cpus.append(int(part))
    return cpus


def build_hex_mask(cpus: Sequence[int]) -> str:
    if not cpus:
        return ""
    present = set(cpus)
    max_cpu = max(present)
    top_nibble = max_cpu // 4
    digits = "0123456789ABCDEF"
    nibbles: list[str] = []
    for n in range(top_nibble, -1, -1):
        base = n * 4
        val = 0
        for bit in range(4):
            if (base + bit) in present:
                val |= 1 << bit
        nibbles.append(digits[val])
    return "0x" + "".join(nibbles)


def detect_cpu_topology() -> CpuTopology:
    online_path = Path("/sys/devices/system/cpu/online")
    if not online_path.is_file():
        n = max(1, os.cpu_count() or 1)
        all_cpus = tuple(range(n))
        mask = build_hex_mask(all_cpus)
        return CpuTopology(
            logical_count=n,
            decode_cpus=all_cpus,
            decode_threads=n,
            decode_mask=mask,
            prefill_cpus=all_cpus,
            prefill_threads=n,
            prefill_mask=mask,
            hybrid_pcores=False,
        )

    online = expand_cpu_list(online_path.read_text(encoding="utf-8"))
    online_set = set(online)

    phys: list[int] = []
    for cpu in online:
        topo = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/core_cpus_list")
        if topo.is_file():
            sibs = [s for s in expand_cpu_list(topo.read_text(encoding="utf-8")) if s in online_set]
            if sibs and cpu == min(sibs):
                phys.append(cpu)
        else:
            phys.append(cpu)

    pcore_path = Path("/sys/devices/cpu_core/cpus")
    decode: list[int] = []
    hybrid = False
    if pcore_path.is_file():
        pcores = [c for c in expand_cpu_list(pcore_path.read_text(encoding="utf-8")) if c in online_set]
        if pcores:
            # Prefer physical P-cores for decode to avoid SMT contention.
            phys_set = set(phys)
            decode = [c for c in pcores if c in phys_set] or pcores
            hybrid = True

    if not decode:
        decode = phys or online
    prefill = phys or online

    return CpuTopology(
        logical_count=len(online),
        decode_cpus=tuple(decode),
        decode_threads=len(decode),
        decode_mask=build_hex_mask(decode),
        prefill_cpus=tuple(prefill),
        prefill_threads=len(prefill),
        prefill_mask=build_hex_mask(prefill),
        hybrid_pcores=hybrid,
    )


def _read_sysfs_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_active_nvidia_vram_mib(pci_id: str) -> int | None:
    """Query nvidia-smi ONLY when explicitly requested and the GPU is already awake."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                f"--id=0000:{pci_id}" if len(pci_id.split(":")) == 2 else f"--id={pci_id}",
                "--query-gpu=memory.total",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        ).strip()
        val = int(out.splitlines()[0].strip())
        return val if val > 0 else None
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _discover_hardware_vulkan_icds() -> list[Path]:
    """Return 64-bit hardware Vulkan ICD JSON files, honoring /etc over /usr/share precedence."""
    by_name: dict[str, Path] = {}
    for directory in _VULKAN_ICD_DIRS:
        if not directory.is_dir():
            continue
        for entry in sorted(directory.glob("*.json")):
            low = entry.name.lower()
            if any(sw in low for sw in _SW_VULKAN_ICDS):
                continue
            # Exclude 32-bit multilib ICD manifests on 64-bit Arch Linux.
            if ".i686." in low or low.endswith("i686.json"):
                continue
            by_name.setdefault(low, entry)
    return [by_name[k] for k in sorted(by_name)]


def _match_vulkan_icds(vendor: str, driver: str, icds: Sequence[Path]) -> list[str]:
    if not driver or driver == "vfio-pci":
        return []
    if vendor == "nvidia":
        if driver != "nvidia":
            return []
        return [str(p) for p in icds if "nvidia" in p.name.lower()]
    if vendor == "intel":
        if driver not in {"i915", "xe"}:
            return []
        return [str(p) for p in icds if "intel" in p.name.lower()]
    if vendor == "amd":
        if driver not in {"amdgpu", "radeon"}:
            return []
        return [str(p) for p in icds if "radeon" in p.name.lower() or "amd" in p.name.lower()]
    return [str(p) for p in icds if vendor in p.name.lower()]


def detect_gpus(*, query_vram: bool = False) -> list[dict[str, Any]]:
    """Passively enumerate PCI GPUs from sysfs without waking suspended dGPUs."""
    pci_root = Path("/sys/bus/pci/devices")
    if not pci_root.is_dir():
        return []

    has_cuda_runtime = any(
        Path(p).is_file()
        for p in ("/usr/lib/libcuda.so.1", "/usr/lib64/libcuda.so.1")
    )
    vk_icds = _discover_hardware_vulkan_icds()

    gpus: list[dict[str, Any]] = []
    for dev in sorted(pci_root.iterdir()):
        cls = _read_sysfs_text(dev / "class")
        if not (cls.startswith("0x0300") or cls.startswith("0x0302")):
            continue
        vendor_hex = _read_sysfs_text(dev / "vendor").lower()
        device_hex = _read_sysfs_text(dev / "device").lower()
        vendor = _VENDOR_NAMES.get(vendor_hex, vendor_hex)
        driver = ""
        drv_link = dev / "driver"
        if drv_link.is_symlink():
            driver = drv_link.resolve().name
        rt_status = _read_sysfs_text(dev / "power/runtime_status") or "unknown"
        boot_vga = _read_sysfs_text(dev / "boot_vga") == "1"
        pci_full = dev.name
        pci_short = pci_full[5:] if pci_full.startswith("0000:") else pci_full

        vram_mib: int | None = None
        vram_sysfs = _read_sysfs_text(dev / "mem_info_vram_total")
        if vram_sysfs.isdigit():
            vram_mib = int(vram_sysfs) // (1024 * 1024)
        elif query_vram and vendor == "nvidia" and rt_status == "active":
            vram_mib = _read_active_nvidia_vram_mib(pci_full)

        # Discrete vs integrated classification:
        # - 3D controllers (0x0302) and NVIDIA GPUs are discrete.
        # - Intel iGPUs always reside on bus 00 (00:02.0); Arc dGPUs sit behind a PCIe bridge.
        # - AMD dGPUs are either non-boot VGA or expose >= 4 GiB dedicated VRAM in sysfs.
        is_dgpu = (
            cls.startswith("0x0302")
            or vendor == "nvidia"
            or (vendor == "intel" and (not boot_vga or not pci_short.startswith("00:")))
            or (vendor == "amd" and (not boot_vga or (vram_mib is not None and vram_mib >= 4096)))
        )

        cuda_capable = vendor == "nvidia" and driver == "nvidia" and has_cuda_runtime
        matched_vk_icds = _match_vulkan_icds(vendor, driver, vk_icds)

        gpus.append(
            {
                "pci_id": pci_short,
                "pci_full": pci_full,
                "vendor": vendor,
                "device_id": device_hex,
                "driver": driver,
                "device_type": "dGPU" if is_dgpu else "iGPU",
                "boot_vga": boot_vga,
                "runtime_status": rt_status,
                "vram_mib": vram_mib,
                "cuda_capable": cuda_capable,
                "vulkan_capable": bool(matched_vk_icds),
                "vulkan_icd_files": matched_vk_icds,
            }
        )
    return gpus


def read_llama_build_capabilities() -> tuple[bool | None, bool | None]:
    """Passively inspect compiled (cuda, vulkan) support for the active llama-server binary."""
    info = resolve_llama_server_binary()
    return info.has_cuda, info.has_vulkan


def gpu_runtime_status(gpus: list[dict[str, Any]] | None = None) -> str:
    items = detect_gpus(query_vram=False) if gpus is None else gpus
    dgpus = [g for g in items if g["device_type"] == "dGPU"]
    if not dgpus:
        return "no_dgpu"
    statuses = [f"{g['pci_id']}:{g['runtime_status']}" for g in dgpus]
    return ",".join(statuses)


def match_gpu(gpus: list[dict[str, Any]], pref: str) -> dict[str, Any] | None:
    cleaned = pref.strip().casefold()
    if not cleaned or cleaned == "auto":
        return None
    for gpu in gpus:
        if cleaned in {
            gpu["pci_id"].casefold(),
            gpu["pci_full"].casefold(),
            gpu["vendor"].casefold(),
            gpu["driver"].casefold(),
        }:
            return gpu
    return None


def resolve_llama_backend(
    cfg: DuskyConfig,
    *,
    gpus: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve effective llama-server hardware target passively without waking dGPUs."""
    detected = detect_gpus(query_vram=False) if gpus is None else gpus
    pref = cfg.llama.backend
    gpu_pref = cfg.llama.gpu_device

    if pref == "cpu" or cfg.llama.n_gpu_layers == 0:
        return {
            "backend": "cpu",
            "accelerator": "cpu",
            "gpu": None,
            "reason": "configured for CPU-only execution (zero-wake dGPU isolation)",
        }

    built_cuda, built_vulkan = read_llama_build_capabilities()

    def can_cuda(g: dict[str, Any]) -> bool:
        return bool(g["cuda_capable"]) and built_cuda is not False

    def can_vulkan(g: dict[str, Any]) -> bool:
        return bool(g["vulkan_capable"]) and built_vulkan is not False

    target = match_gpu(detected, gpu_pref)
    if gpu_pref != "auto" and target is None:
        return {
            "backend": "cpu",
            "accelerator": "cpu",
            "gpu": None,
            "reason": f"pinned gpu_device={gpu_pref!r} not found; falling back to CPU",
        }

    if target is None:
        # Prefer CUDA dGPU, then Vulkan dGPU, then Vulkan iGPU.
        for pred in (
            lambda g: g["device_type"] == "dGPU" and can_cuda(g),
            lambda g: g["device_type"] == "dGPU" and can_vulkan(g),
            lambda g: can_vulkan(g),
        ):
            target = next((g for g in detected if pred(g)), None)
            if target is not None:
                break

    if target is None:
        if detected and (built_cuda is False or built_vulkan is False):
            return {
                "backend": "cpu",
                "accelerator": "cpu",
                "gpu": None,
                "reason": "no GPU matches compiled llama-server backend(s); using CPU",
            }
        return {
            "backend": "cpu",
            "accelerator": "cpu",
            "gpu": None,
            "reason": "no CUDA or Vulkan-capable GPU detected; using CPU",
        }

    accel = "cuda" if can_cuda(target) else ("vulkan" if can_vulkan(target) else "cpu")
    if accel == "cpu":
        return {
            "backend": "cpu",
            "accelerator": "cpu",
            "gpu": None,
            "reason": f"GPU {target['pci_id']} lacks matching CUDA/Vulkan runtime or build support; using CPU",
        }

    return {
        "backend": "gpu" if pref == "gpu" else "auto",
        "accelerator": accel,
        "gpu": target,
        "reason": f"resolved {accel.upper()} on {target['vendor']} {target['device_type']} [{target['pci_id']}]",
    }


# === Passive External llama.cpp Process Discovery (Zero dGPU Wake) ===


def _read_proc_stat_state_and_ppid(pid: int) -> tuple[str, int | None] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    idx = raw.rfind(b")")
    if idx == -1:
        return None
    parts = raw[idx + 1 :].split(None, 2)
    if len(parts) < 2:
        return None
    state = parts[0].decode("ascii", errors="replace")
    try:
        ppid = int(parts[1])
    except ValueError:
        ppid = None
    return state, ppid


def proc_is_alive_non_zombie(pid: int) -> bool:
    info = _read_proc_stat_state_and_ppid(pid)
    if info is None:
        return False
    state, _ = info
    return bool(state) and state not in {"Z", "X", "x"}


def _read_proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]


def _read_proc_environ_keys(pid: int, keys: frozenset[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return out
    for entry in raw.split(b"\x00"):
        if b"=" not in entry:
            continue
        k_bytes, _, v_bytes = entry.partition(b"=")
        k = k_bytes.decode("utf-8", errors="replace")
        if k in keys:
            out[k] = v_bytes.decode("utf-8", errors="replace")
    return out


def _cmdline_indicates_cpu_only(argv: Sequence[str], proc_env: dict[str, str]) -> bool:
    effective_ngl: str | None = None
    effective_dev: str | None = None
    expect: str | None = None

    for arg in argv[1:]:
        if expect is not None:
            if expect == "ngl":
                effective_ngl = arg
            elif expect == "dev":
                effective_dev = arg
            expect = None
            continue
        if arg == "--":
            break
        if arg in {"-ngl", "--n-gpu-layers"}:
            expect = "ngl"
        elif arg.startswith("-ngl="):
            effective_ngl = arg[5:]
        elif arg.startswith("--n-gpu-layers="):
            effective_ngl = arg[15:]
        elif arg in {"-dev", "--device"}:
            expect = "dev"
        elif arg.startswith("-dev="):
            effective_dev = arg[5:]
        elif arg.startswith("--device="):
            effective_dev = arg[9:]
        elif arg in {"-p", "--prompt", "-sys", "--system-prompt", "-f", "--file", "-m", "--model", "--lora"}:
            expect = "skip"

    if effective_ngl == "0":
        return True
    if effective_dev is not None and effective_dev.strip().lower() == "none":
        return True

    if "CUDA_VISIBLE_DEVICES" in proc_env:
        cvd = proc_env["CUDA_VISIBLE_DEVICES"].strip()
        if cvd in {"", "-1", "NoDevFiles"}:
            vk_disabled = proc_env.get("VK_LOADER_DRIVERS_DISABLE") == "*" or (
                "GGML_VK_VISIBLE_DEVICES" in proc_env and not proc_env["GGML_VK_VISIBLE_DEVICES"].strip()
            )
            if vk_disabled or "GGML_VK_VISIBLE_DEVICES" not in proc_env:
                return True
    return False


def _extract_endpoint_from_cmdline(argv: Sequence[str]) -> str | None:
    host: str | None = None
    port: str | None = None
    expect: str | None = None
    for arg in argv[1:]:
        if expect is not None:
            if expect == "host":
                host = arg
            elif expect == "port":
                port = arg
            expect = None
            continue
        if arg == "--":
            break
        if arg == "--host":
            expect = "host"
        elif arg.startswith("--host="):
            host = arg[7:]
        elif arg == "--port":
            expect = "port"
        elif arg.startswith("--port="):
            port = arg[7:]
    if not port:
        return None
    h = host or "127.0.0.1"
    if ":" in h and not h.startswith("["):
        h = f"[{h}]"
    return f"{h}:{port}"


def _query_nvidia_compute_apps_vram(gpus: Sequence[dict[str, Any]]) -> dict[int, int] | None:
    """Query per-PID NVIDIA compute VRAM ONLY when at least one NVIDIA GPU is already active."""
    any_nv_active = any(g["vendor"] == "nvidia" and g["runtime_status"] == "active" for g in gpus)
    if not any_nv_active:
        return {}
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=pid,used_gpu_memory", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    vram_by_pid: dict[int, int] = {}
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        mem = int(parts[1]) if parts[1].isdigit() else 0
        vram_by_pid[pid] = vram_by_pid.get(pid, 0) + mem
    return vram_by_pid


def discover_external_llama_processes(
    *,
    exclude_pids: Sequence[int] = (),
    gpus: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Passively discover user-owned external llama.cpp processes without waking suspended dGPUs."""
    my_uid = os.getuid()
    my_pid = os.getpid()
    excluded = set(exclude_pids)
    excluded.add(my_pid)

    raw_candidates: list[tuple[int, str, str, int | None, float]] = []
    try:
        with os.scandir("/proc") as it:
            now_wall = time.time()
            for entry in it:
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid in excluded:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_uid != my_uid:
                    continue
                try:
                    comm = Path(entry.path, "comm").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if comm not in _LLAMA_BIN_NAMES:
                    continue
                stat_info = _read_proc_stat_state_and_ppid(pid)
                if stat_info is None:
                    continue
                state, ppid = stat_info
                if not state or state in {"Z", "X", "x"}:
                    continue
                if ppid is not None and (ppid == my_pid or ppid in excluded):
                    continue
                try:
                    exe_raw = os.readlink(f"/proc/{pid}/exe")
                except OSError:
                    continue
                exe_clean = exe_raw.removesuffix(" (deleted)")
                exe_name = Path(exe_clean).name
                if exe_name not in _LLAMA_BIN_NAMES:
                    continue
                age_s = max(0.0, now_wall - st.st_mtime)
                raw_candidates.append((pid, exe_name, exe_clean, ppid, age_s))
    except OSError:
        return []

    if not raw_candidates:
        return []

    detected_gpus = detect_gpus(query_vram=False) if gpus is None else gpus
    any_nv_present = any(g["vendor"] == "nvidia" and g["driver"] == "nvidia" for g in detected_gpus)
    any_nv_active = any(g["vendor"] == "nvidia" and g["runtime_status"] == "active" for g in detected_gpus)
    any_vk_capable = any(g["vulkan_capable"] for g in detected_gpus)
    vram_map = _query_nvidia_compute_apps_vram(detected_gpus)

    try:
        tllm_bin_prefix = str(terminal_llm_runtime_bin_dir().resolve()) + os.sep
    except OSError:
        tllm_bin_prefix = str(terminal_llm_runtime_bin_dir()) + os.sep
    env_keys = frozenset(
        {"LLM_OWNER", "LLM_SESSION_KIND", "LLM_PROFILE", "CUDA_VISIBLE_DEVICES", "GGML_VK_VISIBLE_DEVICES", "VK_LOADER_DRIVERS_DISABLE"}
    )

    results: list[dict[str, Any]] = []
    for pid, exe_name, exe_clean, ppid, age_s in sorted(raw_candidates, key=lambda item: item[0]):
        argv = _read_proc_cmdline(pid)
        proc_env = _read_proc_environ_keys(pid, env_keys)

        session_kind = proc_env.get("LLM_SESSION_KIND", "").strip().lower()
        if session_kind not in {"server", "chat", "bench"}:
            if exe_name == "llama-cli":
                session_kind = "chat"
            elif exe_name == "llama-bench":
                session_kind = "bench"
            elif exe_name == "llama-server":
                parent_cmd = " ".join(_read_proc_cmdline(ppid)) if ppid is not None else ""
                if "bench.sh" in parent_cmd or "llama-bench" in parent_cmd or " bench " in parent_cmd:
                    session_kind = "bench"
                else:
                    session_kind = "server"
            else:
                session_kind = "unknown"

        profile = proc_env.get("LLM_PROFILE", "").strip()
        if proc_env.get("LLM_OWNER") == "terminal_llm_setup":
            if profile and session_kind != "unknown":
                owner = f"terminal_llm_setup:{profile}-{session_kind}"
            elif profile:
                owner = f"terminal_llm_setup:{profile}"
            else:
                owner = f"terminal_llm_setup:{session_kind}" if session_kind != "unknown" else "terminal_llm_setup"
        elif exe_clean.startswith(tllm_bin_prefix):
            owner = "terminal_llm_setup"
        else:
            owner = "external"

        vram_mib: int | None = None
        if vram_map is not None and pid in vram_map:
            vram_mib = vram_map[pid]
            gpu_bound = True
        elif _cmdline_indicates_cpu_only(argv, proc_env):
            vram_mib = 0
            gpu_bound = False
        elif any_nv_active:
            if vram_map is None:
                gpu_bound = True
            elif age_s < 10.0:
                # Recently spawned process may still be initializing CUDA before nvidia-smi lists it.
                gpu_bound = True
            else:
                vram_mib = 0
                gpu_bound = False
        else:
            vk_blocked = (
                proc_env.get("VK_LOADER_DRIVERS_DISABLE") == "*"
                or proc_env.get("GGML_VK_VISIBLE_DEVICES") == ""
            )
            if any_vk_capable and not vk_blocked and not any_nv_present:
                gpu_bound = True
            elif any_nv_present and age_s < 5.0:
                gpu_bound = True
            else:
                vram_mib = 0
                gpu_bound = False

        results.append(
            {
                "pid": pid,
                "name": exe_name,
                "owner": owner,
                "session_kind": session_kind,
                "profile": profile,
                "gpu_bound": gpu_bound,
                "vram_mib": vram_mib,
                "endpoint": _extract_endpoint_from_cmdline(argv) if exe_name == "llama-server" else None,
                "exe": exe_clean,
            }
        )
    return results


def detect_pipewire_sources() -> dict[str, Any]:
    """Inspect PipeWire audio sources and verified echo-cancel pairs via pw-dump."""
    if not shutil.which("pw-dump"):
        return {"available": False, "sources": [], "aec_pair_ready": False, "aec_source": None}
    try:
        raw = subprocess.check_output(["pw-dump"], stderr=subprocess.DEVNULL, text=True, timeout=3.0)
        nodes = json.loads(raw)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"available": False, "sources": [], "aec_pair_ready": False, "aec_source": None}

    sources: list[dict[str, Any]] = []
    has_aec_sink = False
    aec_source_name: str | None = None
    for obj in nodes:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        props = (obj.get("info") or {}).get("props") or {}
        media_class = props.get("media.class", "")
        name = props.get("node.name", "")
        desc = props.get("node.description") or name
        if media_class == "Audio/Sink" and "echo-cancel" in name.lower():
            has_aec_sink = True
        if media_class == "Audio/Source":
            sources.append({"id": obj.get("id"), "name": name, "description": desc})
            if "echo-cancel" in name.lower() and aec_source_name is None:
                aec_source_name = name

    return {
        "available": True,
        "sources": sources,
        "aec_pair_ready": bool(has_aec_sink and aec_source_name),
        "aec_source": aec_source_name if has_aec_sink else None,
    }


def _cli() -> int:
    ap = argparse.ArgumentParser(description="dusky_model config helper")
    ap.add_argument("--config", type=Path, default=None)
    ap.add_argument("--init-default", metavar="MODEL_PATH", default=None)
    ap.add_argument("--set-model", metavar="MODEL_PATH", default=None)
    ap.add_argument("--dump", action="store_true")
    args = ap.parse_args()

    if args.init_default is not None:
        target = config_path(args.config)
        rendered = render_default_toml(args.init_default)
        parsed = tomllib.loads(rendered)
        parse_config_dict(parsed, source_path=target, apply_env=False)
        atomic_write_text(target, rendered, mode=0o600)
        return 0
    if args.set_model is not None:
        update_config_values({("model", "path"): args.set_model}, path=args.config)
        return 0
    if args.dump:
        print(json.dumps(load_config(args.config).to_dict(), indent=2))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
