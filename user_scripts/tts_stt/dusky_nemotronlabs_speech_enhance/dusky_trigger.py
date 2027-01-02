#!/usr/bin/env python3
"""Control CLI for Dusky NemotronLabs RE-USE speech enhancement (CPython 3.15+ stdlib).

Zero-argument invocation prints concise help and exits 0. Passive queries
(--status, --gpus, --logs, --unload/--reload when stopped) never spawn the
daemon or wake a D3-suspended discrete GPU.
"""

import argparse
import fcntl
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

lazy import selectors
lazy import signal
lazy import urllib.parse
lazy from datetime import datetime

lazy from dusky_hardware import (
    default_state_dir,
    detect_gpus,
    gpu_runtime_status,
    normalize_gpu_device_pref,
    resolve_gpu_identifier,
    resolve_worker_target,
    select_preferred_gpu,
)

MIN_PYTHON = (3, 15)
if sys.version_info < MIN_PYTHON:
    raise SystemExit("dusky_enhance requires CPython 3.15+")
_gil = getattr(sys, "_is_gil_enabled", None)
if _gil is None or not _gil():
    raise SystemExit("dusky_enhance requires GIL-enabled CPython 3.15+")

MAX_PACKET = 65536
MANIFEST_THRESHOLD_BYTES = 48 * 1024
DEFAULT_TIMEOUT = 10.0
WAIT_DEADLINE_S = 6 * 3600
UNREACHABLE_LIMIT_S = 30.0
UNSET = sentinel("UNSET")

MODEL_FILES: frozendict[str, str] = frozendict({
    "re-use": "NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf",
    "re-use-laughter": "NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf",
})

type JsonObject = dict[str, Any]


def app_dir() -> Path:
    return Path(
        os.environ.get("DUSKY_ENHANCE_APP_DIR", Path.home() / "contained_apps/uv/dusky_enhance")
    ).expanduser()


def app_config_path() -> Path:
    return Path(
        os.environ.get("DUSKY_ENHANCE_CONFIG", str(app_dir() / "config.json"))
    ).expanduser()


def read_config() -> JsonObject:
    try:
        data = json.loads(app_config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def state_dir() -> Path:
    raw = str(read_config().get("state_dir") or "").strip()
    return Path(raw).expanduser() if raw else default_state_dir()


def runtime_dir() -> Path:
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if not rt:
        raise RuntimeError("XDG_RUNTIME_DIR is unset.")
    return Path(rt) / "dusky_enhance"


def control_path() -> Path:
    return runtime_dir() / "control.sock"


def runtime_log() -> Path:
    return state_dir() / "runtime.log"


def jobs_dir() -> Path:
    return state_dir() / "jobs"


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _daemon_pid_alive(pid: int) -> bool:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_text.rfind(")")
        if rparen < 0:
            return False
        if stat_text[rparen + 2 : rparen + 3] == "Z":
            return False
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"dusky_main.py" in cmdline and (
        b"dusky_enhance" in cmdline or os.fsencode(str(app_dir())) in cmdline
    )


def active_daemon_pid() -> int | None:
    try:
        lock_path = runtime_dir() / "instance.lock"
    except RuntimeError:
        return None
    try:
        pid = int(lock_path.read_text(encoding="utf-8", errors="replace").strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and _daemon_pid_alive(pid) else None


def runtime_available() -> bool:
    sock_path = control_path()
    if not sock_path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC) as sock:
            sock.settimeout(1.0)
            sock.connect(str(sock_path))
            sock.sendmsg([b'{"command":"status"}'])
            response = json.loads(sock.recv(MAX_PACKET).decode("utf-8"))
        return response.get("ok") is True and response.get("state") != "stopping"
    except (OSError, ValueError):
        return False


def rotate_runtime_log(log: Path, max_bytes: int = 2 * 1024 * 1024) -> None:
    try:
        if log.stat().st_size > max_bytes:
            os.replace(log, log.with_name(f"{log.name}.1"))
    except OSError:
        pass


def ensure_running() -> None:
    if runtime_available():
        return
    directory = runtime_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
    os.chmod(directory, 0o700)
    deadline = time.monotonic() + 20.0
    with open(directory / "launch.lock", "a+b") as launch_lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX)
        child: subprocess.Popen[bytes] | None = None
        while time.monotonic() < deadline:
            if runtime_available():
                return
            with open(directory / "instance.lock", "a+b") as instance_lock:
                try:
                    fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(0.02)
                    continue
                if child is None:
                    config = app_config_path()
                    app = app_dir()
                    log = runtime_log()
                    log.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
                    rotate_runtime_log(log)
                    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
                    env.pop("NOTIFY_SOCKET", None)
                    env.pop("WATCHDOG_USEC", None)
                    with log.open("ab") as output:
                        child = subprocess.Popen(
                            [
                                str(app / ".venv/bin/python"),
                                "-B",
                                "-s",
                                "-S",
                                "-X",
                                "utf8",
                                "-u",
                                str(app / "dusky_main.py"),
                                "--config",
                                str(config),
                            ],
                            cwd=app,
                            env=env,
                            stdin=subprocess.DEVNULL,
                            stdout=output,
                            stderr=output,
                            start_new_session=True,
                            close_fds=True,
                        )
            if child is not None and child.poll() is not None:
                raise RuntimeError(f"Enhancement daemon exited ({child.returncode}); see {runtime_log()}")
            time.sleep(0.02)
    raise TimeoutError(f"Enhancement daemon did not become ready; see {runtime_log()}")


def wait_for_exit(timeout: float = 20.0, pid: int | None = None) -> None:
    deadline = time.monotonic() + timeout
    target_pid = pid if pid is not None else active_daemon_pid()
    if target_pid is not None:
        while _daemon_pid_alive(target_pid):
            if time.monotonic() >= deadline:
                raise TimeoutError("Enhancement daemon did not exit")
            time.sleep(0.02)
        return
    lock_path = runtime_dir() / "instance.lock"
    if not lock_path.exists():
        return
    with open(lock_path, "a+b") as instance_lock:
        while True:
            try:
                fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if runtime_available():
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("Enhancement daemon did not exit")
                time.sleep(0.02)


def send_command(
    payload: JsonObject,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    start_process: bool = True,
    _retries: int = 2,
) -> JsonObject:
    if start_process:
        ensure_running()
    sock_path = control_path()
    if not sock_path.exists():
        if start_process and _retries:
            return send_command(payload, timeout=timeout, start_process=True, _retries=_retries - 1)
        raise FileNotFoundError(f"Control socket missing: {sock_path}")
    blob = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(blob) > MAX_PACKET:
        raise ValueError("Request too large for SEQPACKET")
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect(str(sock_path))
        except (FileNotFoundError, ConnectionRefusedError):
            if start_process and _retries:
                return send_command(payload, timeout=timeout, start_process=True, _retries=_retries - 1)
            raise
        sock.sendmsg([blob])
        data, _, flags, _ = sock.recvmsg(MAX_PACKET)
        if flags & getattr(socket, "MSG_TRUNC", 0x20):
            raise RuntimeError("Response truncated")
        if not data:
            raise RuntimeError("Daemon closed connection")
    response = json.loads(data.decode("utf-8"))
    if not isinstance(response, dict):
        raise ValueError("Daemon response must be an object")
    if response.get("retry") and start_process and _retries:
        time.sleep(0.05)
        return send_command(payload, timeout=timeout, start_process=True, _retries=_retries - 1)
    return response


def stop_running(timeout: float = 20.0) -> None:
    pid = active_daemon_pid()
    try:
        send_command({"command": "shutdown"}, timeout=timeout, start_process=False)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        pass
    wait_for_exit(timeout, pid=pid)


def unload_running(timeout: float) -> JsonObject:
    pid = active_daemon_pid()
    wait_s = max(timeout, 20.0)
    try:
        resp = send_command({"command": "unload"}, timeout=timeout, start_process=False)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        if pid is not None or active_daemon_pid() is not None:
            wait_for_exit(wait_s, pid=pid)
        return {"ok": True, "event": "already_unloaded", "worker_pid": None, "running": False}
    if resp.get("ok") is True:
        wait_for_exit(wait_s, pid=pid)
        return resp
    if resp.get("retry"):
        wait_for_exit(wait_s, pid=pid)
        return {"ok": True, "event": "already_unloaded", "worker_pid": None, "running": False}
    return resp


def _offline_target_fields(cfg: JsonObject) -> JsonObject:
    try:
        eff_backend, target_gpu, _icds, reason = resolve_worker_target(cfg)
    except Exception:
        eff_backend = str(cfg.get("backend", "auto") or "auto")
        target_gpu = None
        reason = ""
    return {
        "gpu_device": normalize_gpu_device_pref(cfg.get("gpu_device")) or "auto",
        "model_variant": str(cfg.get("model_variant") or "re-use"),
        "resolved_backend": eff_backend,
        "resolved_gpu": target_gpu.get("pci_id") if target_gpu else None,
        "resolved_device": (
            target_gpu.get("device_name")
            if target_gpu
            else ("CPU" if eff_backend == "cpu" else "auto")
        ),
        "target_reason": reason,
    }


def _try_live_switch(payload: JsonObject, wait_s: float, timeout: float) -> JsonObject | None:
    pid = active_daemon_pid()
    try:
        resp = send_command(payload, timeout=max(timeout, 30.0), start_process=False)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        return None
    if resp.get("ok") is True:
        if resp.get("evicted", True) or payload.get("command") == "backend":
            wait_for_exit(wait_s, pid=resp.get("pid") or pid)
        return resp
    if not resp.get("retry"):
        return resp
    wait_for_exit(wait_s, pid=pid)
    return None


def set_backend_offline_or_live(
    preference: str,
    timeout: float,
    *,
    gpu_device: Any = UNSET,
    update_gpu_device: bool = False,
) -> JsonObject:
    wait_s = max(timeout, 20.0)
    if preference == "auto" and not update_gpu_device:
        gpu_device = None
        update_gpu_device = True
    payload: JsonObject = {"command": "backend", "backend": preference}
    if update_gpu_device:
        payload["gpu_device"] = normalize_gpu_device_pref(gpu_device) or "auto"

    live = _try_live_switch(payload, wait_s, timeout)
    if live is not None:
        return live

    directory = runtime_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
    with open(directory / "launch.lock", "a+b") as launch_lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX)
        if not runtime_available() and active_daemon_pid() is not None:
            wait_for_exit(wait_s)
        if runtime_available():
            live = _try_live_switch(payload, wait_s, timeout)
            if live is not None:
                return live
        cfg_path = app_config_path()
        if not cfg_path.is_file():
            raise RuntimeError(f"Config not found: {cfg_path}")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["backend"] = preference
        if update_gpu_device:
            cfg["gpu_device"] = normalize_gpu_device_pref(gpu_device) or "auto"
        atomic_write_text(cfg_path, json.dumps(cfg, indent=2) + "\n")
        return {
            "ok": True,
            "state": "idle",
            "running": False,
            "backend_preference": preference,
            **_offline_target_fields(cfg),
            "gpu_runtime_status": gpu_runtime_status(),
        }


def set_device_target(target: str, timeout: float) -> JsonObject:
    cleaned = target.strip()
    lower = cleaned.casefold()
    if lower == "auto":
        return set_backend_offline_or_live("auto", timeout, gpu_device=None, update_gpu_device=True)
    if lower == "cpu":
        return set_backend_offline_or_live("cpu", timeout)
    if lower == "gpu":
        return set_backend_offline_or_live("gpu", timeout, gpu_device=None, update_gpu_device=True)

    gpus = detect_gpus()
    matched = resolve_gpu_identifier(gpus, cleaned)
    if matched is None:
        available = [f"{g['pci_id']} ({g['device_name']})" for g in gpus if g.get("vulkan_capable")]
        return {
            "ok": False,
            "error": f"No Vulkan-capable GPU matched {target!r}",
            "available_gpus": available,
        }
    return set_backend_offline_or_live("gpu", timeout, gpu_device=matched["pci_id"], update_gpu_device=True)


def set_model_offline_or_live(variant: str, timeout: float) -> JsonObject:
    if variant not in MODEL_FILES:
        return {
            "ok": False,
            "error": f"Unknown model variant {variant!r}; choose from: {', '.join(MODEL_FILES)}",
        }
    wait_s = max(timeout, 20.0)
    payload: JsonObject = {"command": "model", "model_variant": variant}
    live = _try_live_switch(payload, wait_s, timeout)
    if live is not None:
        return live

    directory = runtime_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
    with open(directory / "launch.lock", "a+b") as launch_lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX)
        if not runtime_available() and active_daemon_pid() is not None:
            wait_for_exit(wait_s)
        if runtime_available():
            live = _try_live_switch(payload, wait_s, timeout)
            if live is not None:
                return live
        cfg_path = app_config_path()
        if not cfg_path.is_file():
            raise RuntimeError(f"Config not found: {cfg_path}")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        models_dir = Path(str(cfg.get("models_dir", "~/.local/share/dusky_enhance/models"))).expanduser()
        model_path = models_dir / MODEL_FILES[variant]
        if not model_path.is_file():
            return {
                "ok": False,
                "error": f"Model file not installed for {variant!r}: {model_path}",
            }
        cfg["model_variant"] = variant
        atomic_write_text(cfg_path, json.dumps(cfg, indent=2) + "\n")
        return {
            "ok": True,
            "event": "model_updated",
            "state": "idle",
            "running": False,
            "backend_preference": cfg.get("backend", "auto"),
            **_offline_target_fields(cfg),
            "gpu_runtime_status": gpu_runtime_status(),
        }


def reload_running(timeout: float) -> JsonObject:
    pid = active_daemon_pid()
    wait_s = max(timeout, 20.0)
    try:
        resp = send_command({"command": "reload"}, timeout=timeout, start_process=False)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        if pid is not None:
            wait_for_exit(wait_s, pid=pid)
        cfg = read_config()
        return {
            "ok": True,
            "event": "already_idle",
            "running": False,
            "backend_preference": cfg.get("backend", "auto"),
            **_offline_target_fields(cfg),
            "gpu_runtime_status": gpu_runtime_status(),
        }
    if resp.get("ok") is True and resp.get("worker_pid") is None and resp.get("evicted"):
        wait_for_exit(wait_s, pid=pid)
    return resp


def cancel_running(timeout: float) -> JsonObject:
    try:
        return send_command({"command": "cancel"}, timeout=timeout, start_process=False)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        return {"ok": True, "event": "not_running", "cancelled_jobs": []}


def print_gpus(as_json: bool) -> int:
    gpus = detect_gpus()
    preferred, pref_reason = select_preferred_gpu(gpus)
    cfg = read_config()
    eff_backend, target_gpu, _icds, target_reason = resolve_worker_target(cfg, gpus=gpus)
    pref_pci = preferred["pci_id"] if preferred else None
    payload = {
        "ok": True,
        "configured_backend": cfg.get("backend", "auto"),
        "configured_gpu_device": normalize_gpu_device_pref(cfg.get("gpu_device")) or "auto",
        "resolved_backend": eff_backend,
        "resolved_gpu": target_gpu["pci_id"] if target_gpu else None,
        "resolved_reason": target_reason,
        "auto_preferred_gpu": pref_pci,
        "auto_preferred_reason": pref_reason,
        "gpus": [{k: v for k, v in gpu.items() if k != "icd_paths"} for gpu in gpus],
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print(
        f"Configured: backend={payload['configured_backend']}  gpu_device={payload['configured_gpu_device']}  "
        f"->  Resolved: {eff_backend}"
        + (f" ({target_gpu['device_name']} [{target_gpu['pci_id']}])" if target_gpu else " (CPU)")
    )
    print(f"Reason:     {target_reason}")
    if not gpus:
        print("No PCI GPUs detected; RE-USE will run on CPU.")
        return 0
    print()
    print(f"{'PICK':4} {'PCI ID':13} {'TYPE':5} {'DRIVER':10} {'POWER':11} {'ICD':9} {'VULKAN':7} DEVICE")
    for gpu in gpus:
        tags: list[str] = []
        if target_gpu and gpu["pci_id"] == target_gpu["pci_id"]:
            tags.append("*")
        if pref_pci and gpu["pci_id"] == pref_pci:
            tags.append("A")
        mark = "".join(tags) or "-"
        dtype = "dGPU" if gpu["device_type"] == "gpu" else "iGPU"
        vk = "yes" if gpu["vulkan_capable"] else "no"
        icd_state = str(gpu.get("icd_state") or "none")
        print(
            f"{mark:4} {gpu['pci_id']:13} {dtype:5} {gpu['driver'] or '-':10} "
            f"{gpu['runtime_status']:11} {icd_state:9} {vk:7} {gpu['device_name']}"
        )
    print("\nLegend: * = current resolved target, A = dGPU-first auto pick")
    print("Switch: dusky_enhance --device <auto|dgpu|igpu|cpu|PCI_ID|vendor>  or  dusky_enhance --tui")
    return 0


def read_clipboard_paths() -> list[str]:
    """Read local file or directory paths from Wayland clipboard (Wayland-only)."""
    if not os.environ.get("WAYLAND_DISPLAY"):
        raise RuntimeError("WAYLAND_DISPLAY is unset; Wayland session required for --clipboard")
    wl_paste = shutil.which("wl-paste")
    if not wl_paste:
        raise RuntimeError("wl-paste not found (install wl-clipboard)")

    types_res = subprocess.run(
        [wl_paste, "--list-types"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=2.0,
        check=False,
    )
    if types_res.returncode != 0 or not types_res.stdout.strip():
        raise RuntimeError("Wayland clipboard is empty")

    types = [ln.strip() for ln in types_res.stdout.splitlines() if ln.strip()]
    lower_map = {t.casefold(): t for t in types}
    chosen_mime = (
        lower_map.get("text/uri-list")
        or lower_map.get("text/plain;charset=utf-8")
        or lower_map.get("text/plain")
        or next((t for t in types if t.casefold().startswith("text/")), None)
    )
    if not chosen_mime:
        raise RuntimeError("Wayland clipboard does not contain file URIs or text paths")

    data_res = subprocess.run(
        [wl_paste, "--no-newline", "--type", chosen_mime],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=2.0,
        check=False,
    )
    if data_res.returncode != 0 or not data_res.stdout.strip():
        raise RuntimeError("Wayland clipboard returned no text")

    is_uri_list = chosen_mime.casefold() == "text/uri-list"
    paths: list[str] = []
    for raw_line in data_res.stdout.splitlines():
        line = raw_line.strip()
        if not line or (is_uri_list and line.startswith("#")):
            continue
        if len(line) >= 2 and line[0] == line[-1] and line[0] in ("'", '"'):
            line = line[1:-1].strip()
        if line.casefold().startswith("file://"):
            parsed = urllib.parse.urlsplit(line)
            if parsed.netloc and parsed.netloc.casefold() != "localhost":
                continue
            decoded = urllib.parse.unquote(parsed.path)
            if decoded:
                p = Path(decoded)
                if p.exists():
                    paths.append(str(p.resolve()))
            continue
        candidate = Path(line).expanduser()
        if candidate.exists():
            paths.append(str(candidate.resolve()))

    if not paths:
        raise RuntimeError("Wayland clipboard contains no existing local file or directory paths")
    return paths


def record_microphone_wav(duration: float | None) -> Path:
    """Record mono 48 kHz s16 WAV from PipeWire until duration, Enter, or Ctrl-C."""
    pw_record = shutil.which("pw-record")
    if not pw_record:
        raise RuntimeError("pw-record not found (install pipewire)")
    cfg = read_config()
    out_dir = state_dir() / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    target_wav = out_dir / f"record_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}.wav"

    cmd = [
        pw_record,
        "--format",
        "s16",
        "--rate",
        "48000",
        "--channels",
        "1",
    ]
    capture_target = str(cfg.get("capture_target") or "").strip()
    if capture_target:
        cmd.extend(["--target", capture_target])
    cmd.append(str(target_wav))

    if duration is not None:
        print(f"Recording {duration:g}s from PipeWire -> {target_wav.name} ...", file=sys.stderr, flush=True)
    elif sys.stdin.isatty():
        print(f"Recording from PipeWire -> {target_wav.name} (press Enter or Ctrl-C to stop)...", file=sys.stderr, flush=True)
    else:
        print(f"Recording from PipeWire -> {target_wav.name} (send Ctrl-C to stop)...", file=sys.stderr, flush=True)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        close_fds=True,
    )
    deadline = (time.monotonic() + duration) if duration is not None else None
    sel: selectors.BaseSelector | None = None
    if duration is None and sys.stdin.isatty():
        sel = selectors.DefaultSelector()
        try:
            sel.register(sys.stdin, selectors.EVENT_READ)
        except (OSError, ValueError):
            sel.close()
            sel = None

    try:
        while proc.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                break
            if sel is not None:
                events = sel.select(timeout=0.1)
                if events:
                    try:
                        sys.stdin.readline()
                    except OSError:
                        pass
                    break
            else:
                time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        if sel is not None:
            sel.close()
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        err_bytes = proc.stderr.read() if proc.stderr is not None else b""
        if proc.stderr is not None:
            proc.stderr.close()

    if not target_wav.is_file() or target_wav.stat().st_size <= 44:
        target_wav.unlink(missing_ok=True)
        detail = err_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"PipeWire recording produced no audio{f': {detail}' if detail else ''}")
    return target_wav


def launch_mpv_preview(paths: list[str]) -> None:
    if not paths:
        return
    mpv = shutil.which("mpv")
    if not mpv:
        print("dusky_enhance: mpv not found; skipping --play preview", file=sys.stderr)
        return
    try:
        subprocess.Popen(
            [
                mpv,
                "--no-terminal",
                "--force-window=yes",
                "--title=Dusky Enhance",
                "--",
                *paths,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        print(f"dusky_enhance: mpv preview failed: {exc}", file=sys.stderr)


def submit_enhance_job(
    inputs: list[str],
    output: str | None,
    overrides: JsonObject,
    *,
    notify: bool,
    source: str,
    timeout: float,
) -> JsonObject:
    payload: JsonObject = {
        "command": "enhance",
        "inputs": inputs,
        "output": output,
        "overrides": overrides,
        "notify": notify,
        "source": source,
    }
    raw_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(raw_bytes) <= MANIFEST_THRESHOLD_BYTES:
        return send_command(payload, timeout=max(timeout, 30.0), start_process=True)

    directory = runtime_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
    os.chmod(directory, 0o700)
    manifest = directory / f"batch_{os.getpid()}_{uuid.uuid4().hex[:8]}.json"
    atomic_write_text(
        manifest,
        json.dumps(
            {
                "inputs": inputs,
                "output": output,
                "overrides": overrides,
                "notify": notify,
                "source": source,
            },
            separators=(",", ":"),
        ),
        mode=0o600,
    )
    try:
        return send_command(
            {"command": "enhance", "manifest_path": str(manifest)},
            timeout=max(timeout, 30.0),
            start_process=True,
        )
    except BaseException:
        manifest.unlink(missing_ok=True)
        raise


def wait_for_job(job_id: str) -> JsonObject:
    receipt_path = jobs_dir() / f"{job_id}.json"
    deadline = time.monotonic() + WAIT_DEADLINE_S
    unreachable_since: float | None = None
    poll_interval = 0.1
    try:
        while time.monotonic() < deadline:
            if receipt_path.is_file():
                try:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    if isinstance(receipt, dict):
                        return receipt
                except (OSError, ValueError):
                    pass
            try:
                send_command({"command": "status"}, timeout=DEFAULT_TIMEOUT, start_process=False)
                unreachable_since = None
            except (OSError, ValueError, RuntimeError):
                if unreachable_since is None:
                    unreachable_since = time.monotonic()
                elif time.monotonic() - unreachable_since >= UNREACHABLE_LIMIT_S:
                    return {"ok": False, "job": job_id, "error": "daemon unreachable for 30s"}
            time.sleep(poll_interval)
            poll_interval = min(0.5, poll_interval * 1.4)
        return {"ok": False, "job": job_id, "error": f"timed out after {WAIT_DEADLINE_S // 3600}h"}
    except KeyboardInterrupt:
        return {"ok": False, "job": job_id, "error": "wait interrupted (job continues in background)"}


def _resolve_tui_python() -> str:
    venv_bin = str((app_dir() / ".venv/bin").resolve())
    clean_entries = [
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and str(Path(entry).expanduser().resolve()) != venv_bin
    ]
    clean_path = os.pathsep.join(clean_entries) or os.defpath
    candidates: list[str] = []
    for name in ("python3.15", "python3"):
        found = shutil.which(name, path=clean_path)
        if found and found not in candidates:
            candidates.append(found)
    for explicit in ("/usr/local/bin/python3.15", "/usr/local/bin/python3", "/usr/bin/python3"):
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK) and explicit not in candidates:
            candidates.append(explicit)

    for cand in candidates:
        try:
            res = subprocess.run(
                [cand, "-c", "import sys; assert sys.version_info >= (3, 15) and sys._is_gil_enabled()"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            if res.returncode == 0:
                return cand
        except OSError:
            continue
    return candidates[0] if candidates else sys.executable


def print_help() -> None:
    print(
        """Dusky Enhance · Universal Speech Enhancement (NVIDIA NemotronLabs RE-USE)

  Usage  dusky_enhance [INPUTS...] [OPTIONS]
  Zero arguments prints this help and exits 0.

Enhance
  INPUTS...             One or more audio/video files or directories
  -o, --output PATH     Output file (single input) or output directory (batch)
  -r, --recursive       Recurse into subdirectories
  --format FMT          flac | wav | match (audio containers; video stream-copies video)
  --suffix TEXT         Output filename suffix (default: _enhanced)
  --overwrite           Overwrite existing output files
  --mono                Downmix multi-channel audio to mono (2x faster on stereo)
  --preserve-channels   Enhance each channel independently (default)
  --bwe HZ              Bandwidth extension target rate (8000..48000 Hz; 0 disables)
  --chunk-seconds SEC   Chunk duration in seconds (default: 5.0)
  --hop-portion FRAC    Overlap hop portion (default: 0.5)
  --model VARIANT       re-use | re-use-laughter (per-job with inputs; persists if alone)
  --wait                Wait for completion and print per-file results
  --play                Preview enhanced output(s) via mpv (implies --wait)
  --no-notify           Suppress desktop notifications

Wayland & PipeWire
  --clipboard           Enhance local file/directory path(s) from Wayland clipboard
  --record              Capture microphone via pw-record, then enhance
  --duration SEC        Fixed recording length for --record

Hardware & TUI
  --gpus                List PCI GPUs, D3 power state, ICD state, and auto pick
  --device TARGET       Switch to auto, dgpu, igpu, cpu, PCI ID (e.g. 01:00.0), or vendor
  --backend MODE        auto | gpu | cpu (--backend auto clears pinned GPU)
  --tui                 Open interactive Dusky TUI configurator

Control
  --status              Show daemon state and passive dGPU power status (never spawns)
  --reload              Apply config.json edits on live idle daemon (no-op if stopped)
  --unload              Evict speech worker from VRAM/RAM and exit daemon immediately
  --cancel              Cancel active and queued enhancement jobs
  --kill                Stop daemon immediately
  --logs                Follow runtime.log
  --json                Emit structured JSON responses
  --timeout SEC         Control IPC timeout (default: 10)
  -h, --help            Show this help

  Hyprland bind example:
    bind = SUPER SHIFT, E, exec, dusky_enhance --clipboard --play
""",
        end="",
    )


def _print_receipt(receipt: JsonObject, as_json: bool) -> None:
    if as_json:
        print(json.dumps(receipt, indent=2))
        return
    state = receipt.get("state", "unknown")
    elapsed = receipt.get("elapsed_seconds", 0.0)
    backend = receipt.get("backend") or "-"
    device = receipt.get("device") or "-"
    model = receipt.get("model_variant") or "-"
    print(
        f"job={receipt.get('job', '-')[:8]}  state={state}  "
        f"enhanced={receipt.get('succeeded', 0)}  skipped={receipt.get('skipped', 0)}  "
        f"failed={receipt.get('failed', 0)}  elapsed={elapsed}s  "
        f"backend={backend} ({device})  model={model}"
    )
    for item in receipt.get("results") or ():
        st = item.get("status", "?")
        if st == "enhanced":
            print(
                f"  [ok]   {item['output_path']} "
                f"({item['channels_out']}ch, {item['sample_rate_out']} Hz, {item['duration_seconds']}s)"
            )
        elif st == "skipped":
            print(f"  [skip] {item['output_path']} ({item.get('error') or 'skipped'})")
        else:
            print(f"  [fail] {item['input_path']}: {item.get('error') or 'error'}")
    if receipt.get("error") and not (receipt.get("results") or ()):
        print(f"error: {receipt['error']}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    if not raw_args:
        print_help()
        return 0

    ap = argparse.ArgumentParser(prog="dusky_enhance", add_help=False)
    ap.add_argument("-h", "--help", action="store_true")
    ap.add_argument("inputs", nargs="*")

    ap.add_argument("-o", "--output", default=None)
    ap.add_argument("-r", "--recursive", action="store_true")
    ap.add_argument("--format", dest="output_format", choices=("flac", "wav", "match"), default=None)
    ap.add_argument("--suffix", dest="output_suffix", default=None)
    ap.add_argument("--overwrite", action="store_true", default=None)
    ch_group = ap.add_mutually_exclusive_group()
    ch_group.add_argument("--mono", action="store_true")
    ch_group.add_argument("--preserve-channels", action="store_true")
    ap.add_argument("--bwe", type=int, default=None)
    ap.add_argument("--chunk-seconds", type=float, default=None)
    ap.add_argument("--hop-portion", type=float, default=None)
    ap.add_argument("--model", dest="model_variant", choices=tuple(MODEL_FILES.keys()), default=None)

    ap.add_argument("--clipboard", action="store_true")
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--duration", type=float, default=None)
    ap.add_argument("--play", action="store_true")
    ap.add_argument("--wait", action="store_true")
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    ctl_group = ap.add_mutually_exclusive_group()
    ctl_group.add_argument("--status", action="store_true")
    ctl_group.add_argument("--gpus", action="store_true")
    ctl_group.add_argument("--device", metavar="TARGET", default=None)
    ctl_group.add_argument("--backend", choices=("auto", "gpu", "cpu"), default=None)
    ctl_group.add_argument("--reload", action="store_true")
    ctl_group.add_argument("--unload", action="store_true")
    ctl_group.add_argument("--cancel", action="store_true")
    ctl_group.add_argument("--kill", action="store_true")
    ctl_group.add_argument("--logs", action="store_true")
    ctl_group.add_argument("--tui", action="store_true")

    args = ap.parse_args(raw_args)

    if args.help:
        print_help()
        return 0

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        ap.error("--timeout must be finite and positive")

    if args.duration is not None:
        if not args.record:
            print("--duration can only be used with --record", file=sys.stderr)
            return 2
        if not math.isfinite(args.duration) or args.duration <= 0:
            print("--duration must be finite and positive", file=sys.stderr)
            return 2

    if args.clipboard and args.record:
        print("Cannot combine --clipboard and --record", file=sys.stderr)
        return 2

    has_enhance_source = bool(args.inputs or args.clipboard or args.record)
    has_control_action = any((
        args.status,
        args.gpus,
        args.device is not None,
        args.backend is not None,
        args.reload,
        args.unload,
        args.cancel,
        args.kill,
        args.logs,
        args.tui,
    ))
    if has_control_action and has_enhance_source:
        print("Control/hardware flags cannot be combined with enhancement inputs", file=sys.stderr)
        return 2

    if args.logs:
        log = runtime_log()
        log.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
        log.touch(exist_ok=True)
        os.execvp("tail", ["tail", "-n", "50", "-F", str(log)])

    if args.gpus:
        return print_gpus(args.json)

    if args.tui:
        candidates = (Path(__file__).resolve().parent / "tui_enhance.py", app_dir() / "tui_enhance.py")
        tui_script = next((p for p in candidates if p.is_file()), None)
        if tui_script is None:
            print("tui_enhance.py not found", file=sys.stderr)
            return 1
        py_bin = _resolve_tui_python()
        os.execv(py_bin, [py_bin, str(tui_script)])

    if args.kill:
        stop_running(timeout=max(args.timeout, 20.0))
        if args.json:
            print(json.dumps({"ok": True, "event": "stopped"}, indent=2))
        return 0

    if args.status:
        try:
            resp = send_command({"command": "status"}, timeout=args.timeout, start_process=False)
        except (OSError, RuntimeError):
            cfg = read_config()
            tearing_down_pid = active_daemon_pid()
            resp = {
                "ok": True,
                "state": "stopping" if tearing_down_pid is not None else "idle",
                "running": tearing_down_pid is not None,
                "pid": tearing_down_pid,
                "backend_preference": cfg.get("backend", "auto"),
                **_offline_target_fields(cfg),
                "idle_timeout_seconds": cfg.get("idle_timeout_seconds", 30),
                "grace_remaining_seconds": 0.0,
                "gpu_runtime_status": gpu_runtime_status(),
            }
    elif args.device is not None:
        resp = set_device_target(args.device, args.timeout)
    elif args.backend is not None:
        resp = set_backend_offline_or_live(args.backend, args.timeout)
    elif args.reload:
        resp = reload_running(args.timeout)
    elif args.unload:
        resp = unload_running(args.timeout)
    elif args.cancel:
        resp = cancel_running(args.timeout)
    elif args.model_variant is not None and not has_enhance_source:
        resp = set_model_offline_or_live(args.model_variant, args.timeout)
    elif has_enhance_source:
        cfg = read_config()
        source = "cli"
        input_list: list[str] = [str(Path(p).expanduser()) for p in args.inputs]
        if args.clipboard:
            source = "clipboard"
            input_list = [*read_clipboard_paths(), *input_list]
        elif args.record:
            source = "record"
            recorded = record_microphone_wav(args.duration)
            input_list = [str(recorded)]

        overrides: JsonObject = {}
        if args.model_variant is not None:
            overrides["model_variant"] = args.model_variant
        if args.output_format is not None:
            overrides["output_format"] = args.output_format
        if args.output_suffix is not None:
            overrides["output_suffix"] = args.output_suffix
        if args.overwrite is not None:
            overrides["overwrite"] = True
        if args.recursive:
            overrides["recursive"] = True
        if args.mono:
            overrides["channel_mode"] = "mono"
        elif args.preserve_channels:
            overrides["channel_mode"] = "preserve"
        if args.bwe is not None:
            overrides["bwe_hz"] = args.bwe
        if args.chunk_seconds is not None:
            overrides["chunk_size_in_seconds"] = args.chunk_seconds
        if args.hop_portion is not None:
            overrides["hop_length_portion"] = args.hop_portion

        out_arg = str(Path(args.output).expanduser()) if args.output is not None else None
        want_play = bool(args.play or (source in ("clipboard", "record") and cfg.get("auto_play", False)))
        want_wait = bool(args.wait or want_play or source == "record")

        resp = submit_enhance_job(
            input_list,
            out_arg,
            overrides,
            notify=not args.no_notify,
            source=source,
            timeout=args.timeout,
        )
        if want_wait and resp.get("ok") and resp.get("job"):
            receipt = wait_for_job(str(resp["job"]))
            if want_play and receipt.get("results"):
                enhanced_paths = [
                    str(item["output_path"])
                    for item in receipt["results"]
                    if item.get("status") == "enhanced" and item.get("output_path")
                ]
                if enhanced_paths:
                    launch_mpv_preview(enhanced_paths)
            _print_receipt(receipt, args.json)
            return 0 if receipt.get("ok") else 1
    else:
        print_help()
        return 0

    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        for key, value in resp.items():
            print(f"{key:24}: {value}")
    return 0 if resp.get("ok") else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"dusky_enhance: {exc}", file=sys.stderr)
        sys.exit(1)
