#!/usr/bin/env python3
"""Control client for Dusky STT (Python 3.15 stdlib only).

Defaults to toggling record-then-transcribe dictation with zero arguments.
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

from dusky_hardware import (
    detect_gpus,
    gpu_runtime_status,
    normalize_gpu_device_pref,
    resolve_gpu_identifier,
    resolve_worker_target,
    select_active_gpu,
)

MAX_PACKET = 65536
DEFAULT_TIMEOUT = 10.0
WAIT_DEADLINE_S = 4 * 3600
UNREACHABLE_LIMIT_S = 30.0
_UNSET = object()

type JsonObject = dict[str, Any]


def app_dir() -> Path:
    return Path(
        os.environ.get("DUSKY_APP_DIR", Path.home() / "contained_apps/uv/dusky_stt")
    ).expanduser()


def app_config_path() -> Path:
    return Path(os.environ.get("DUSKY_CONFIG", str(app_dir() / "config.json"))).expanduser()


def read_config() -> JsonObject:
    try:
        data = json.loads(app_config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def transcripts_dir() -> Path:
    state = str(read_config().get("state_dir", "~/.local/state/dusky_stt"))
    return Path(state).expanduser() / "transcripts"


def newest_transcript(after: float | None = None) -> Path | None:
    directory = transcripts_dir()
    try:
        cands = [p for p in directory.glob("capture_*.txt") if p.is_file()]
    except OSError:
        return None
    if after is not None:
        cands = [p for p in cands if p.stat().st_mtime > after]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def control_path() -> Path:
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if not rt:
        raise RuntimeError("XDG_RUNTIME_DIR is unset.")
    return Path(rt) / "dusky_stt" / "control.sock"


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
    return b"dusky_main.py" in cmdline


def active_daemon_pid() -> int | None:
    try:
        lock_path = control_path().parent / "instance.lock"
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
            response = json.loads(sock.recv(MAX_PACKET))
        return response.get("ok") is True and response.get("state") != "stopping"
    except (OSError, ValueError):
        return False


def runtime_log() -> Path:
    state = str(read_config().get("state_dir", "~/.local/state/dusky_stt"))
    return Path(state).expanduser() / "runtime.log"


def rotate_runtime_log(log: Path, max_bytes: int = 2 * 1024 * 1024) -> None:
    """Keep runtime.log bounded by rotating to .log.1 before daemon launch."""
    try:
        if log.stat().st_size > max_bytes:
            os.replace(log, log.with_name(f"{log.name}.1"))
    except OSError:
        pass


def ensure_running() -> None:
    if runtime_available():
        return
    directory = control_path().parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + 20.0
    # Serialize concurrent hotkey clients and wait for an exiting predecessor.
    with open(directory / "launch.lock", "a+b") as launch_lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX)
        child = None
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
                    log.parent.mkdir(parents=True, exist_ok=True)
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
                        )
            if child is not None and child.poll() is not None:
                raise RuntimeError(f"Recording process exited ({child.returncode}); see {runtime_log()}")
            time.sleep(0.02)
    raise TimeoutError(f"Recording process did not become ready; see {runtime_log()}")


def wait_for_exit(timeout: float = 20.0, pid: int | None = None) -> None:
    deadline = time.monotonic() + timeout
    target_pid = pid if pid is not None else active_daemon_pid()
    if target_pid is not None:
        while _daemon_pid_alive(target_pid):
            if time.monotonic() >= deadline:
                raise TimeoutError("Recording process did not exit")
            time.sleep(0.02)
        return
    lock_path = control_path().parent / "instance.lock"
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
                    raise TimeoutError("Recording process did not exit")
                time.sleep(0.02)


def stop_running(timeout: float = 20.0) -> None:
    pid = active_daemon_pid()
    try:
        send_command({"command": "shutdown"}, start_process=False)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        pass
    wait_for_exit(timeout, pid=pid)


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
    blob = json.dumps(payload).encode("utf-8")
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


def unload_running(timeout: float) -> JsonObject:
    """Evict any idle worker and wait cleanly for daemon exit (idempotent while stopping)."""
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
        eff_backend, target_gpu, _vk, reason = resolve_worker_target(cfg)
    except Exception:
        eff_backend = str(cfg.get("backend", "auto") or "auto")
        target_gpu = None
        reason = ""
    return {
        "gpu_device": normalize_gpu_device_pref(cfg.get("gpu_device")) or "auto",
        "resolved_backend": eff_backend,
        "resolved_gpu": target_gpu.get("pci_id") if target_gpu else None,
        "resolved_device": (
            target_gpu.get("device_name")
            if target_gpu
            else ("CPU" if eff_backend == "cpu" else "auto")
        ),
        "target_reason": reason,
    }


def _try_live_backend_switch(payload: JsonObject, wait_s: float, timeout: float) -> JsonObject | None:
    pid = active_daemon_pid()
    try:
        resp = send_command(payload, timeout=max(timeout, 30.0), start_process=False)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        return None
    if resp.get("ok") is True:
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
    gpu_device: Any = _UNSET,
    update_gpu_device: bool = False,
) -> JsonObject:
    """Switch backend (and optionally gpu_device) on an idle daemon or config.json."""
    wait_s = max(timeout, 20.0)
    if preference == "auto" and not update_gpu_device:
        gpu_device = None
        update_gpu_device = True
    payload: JsonObject = {"command": "backend", "backend": preference}
    if update_gpu_device:
        payload["gpu_device"] = normalize_gpu_device_pref(gpu_device) or "auto"

    live = _try_live_backend_switch(payload, wait_s, timeout)
    if live is not None:
        return live

    directory = control_path().parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(directory / "launch.lock", "a+b") as launch_lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX)
        if not runtime_available() and active_daemon_pid() is not None:
            wait_for_exit(wait_s)
        if runtime_available():
            live = _try_live_backend_switch(payload, wait_s, timeout)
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


def reload_running(timeout: float) -> JsonObject:
    """Ask a live idle daemon to reload config.json; zero-wake no-op when stopped."""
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


def print_gpus(as_json: bool) -> int:
    gpus = detect_gpus()
    active, reason = select_active_gpu(gpus)
    cfg = read_config()
    eff_backend, target_gpu, _vk, target_reason = resolve_worker_target(cfg, gpus=gpus)
    active_pci = active["pci_id"] if active else None
    payload = {
        "ok": True,
        "configured_backend": cfg.get("backend", "auto"),
        "configured_gpu_device": normalize_gpu_device_pref(cfg.get("gpu_device")) or "auto",
        "resolved_backend": eff_backend,
        "resolved_gpu": target_gpu["pci_id"] if target_gpu else None,
        "resolved_reason": target_reason,
        "active_auto_gpu": active_pci,
        "active_auto_reason": reason,
        "gpus": [
            {k: v for k, v in gpu.items() if k != "icd_paths"}
            for gpu in gpus
        ],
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
        print("No PCI GPUs detected; Granite will run on CPU.")
        return 0
    print()
    print(f"{'PICK':4} {'PCI ID':13} {'TYPE':5} {'DRIVER':10} {'POWER':12} {'DISPLAYS':20} {'VULKAN':7} DEVICE")
    for gpu in gpus:
        tags: list[str] = []
        if target_gpu and gpu["pci_id"] == target_gpu["pci_id"]:
            tags.append("*")
        if active_pci and gpu["pci_id"] == active_pci:
            tags.append("A")
        mark = "".join(tags) or "-"
        disp = ",".join(gpu.get("connected_connectors") or ()) or "-"
        if gpu.get("compositor_primary"):
            disp = f"{disp} [comp]" if disp != "-" else "[comp]"
        if len(disp) > 20:
            disp = disp[:19] + "…"
        dtype = "dGPU" if gpu["device_type"] == "gpu" else "iGPU"
        vk = "yes" if gpu["vulkan_capable"] else "no"
        print(
            f"{mark:4} {gpu['pci_id']:13} {dtype:5} {gpu['driver'] or '-':10} "
            f"{gpu['runtime_status']:12} {disp:20} {vk:7} {gpu['device_name']}"
        )
    print("\nLegend: * = current resolved target, A = zero-wake auto pick")
    print("Switch: dusky_trigger --device <auto|cpu|gpu|PCI_ID|vendor>  or  dusky_trigger --tui")
    return 0


def wait_for_transcript(baseline: float, job: str | None = None) -> JsonObject:
    """Fast-poll until the job finishes, then print the transcript to stdout."""
    deadline = time.monotonic() + WAIT_DEADLINE_S
    unreachable_since: float | None = None
    poll_interval = 0.1
    try:
        while time.monotonic() < deadline:
            if job:
                result_file = transcripts_dir().parent / "jobs" / f"{job}.json"
                try:
                    result = json.loads(result_file.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    result = None
                if result is not None:
                    if result.get("ok") is not True:
                        return result
                    path = Path(result["path"])
                    text = path.read_text(encoding="utf-8")
                    print(text, end="" if text.endswith("\n") else "\n")
                    return {**result, "chars": len(text), "words": len(text.split())}
            try:
                st = send_command({"command": "status"}, timeout=DEFAULT_TIMEOUT, start_process=False)
                unreachable_since = None
            except (OSError, ValueError, RuntimeError):
                st = None
                if unreachable_since is None:
                    unreachable_since = time.monotonic()
            if st is None:
                if not job and newest_transcript(after=baseline) is not None:
                    break
                if unreachable_since is not None and time.monotonic() - unreachable_since >= UNREACHABLE_LIMIT_S:
                    return {"ok": False, "error": "daemon unreachable for 30s (crashed mid-job?)"}
                time.sleep(poll_interval)
                poll_interval = min(0.5, poll_interval * 1.5)
                continue
            if not job and st.get("state", "idle") == "idle":
                break
            time.sleep(poll_interval)
            poll_interval = min(0.5, poll_interval * 1.5)
        else:
            return {"ok": False, "error": f"timed out after {WAIT_DEADLINE_S // 3600}h waiting for transcription"}
    except KeyboardInterrupt:
        return {"ok": False, "error": "wait interrupted (transcription continues in background)"}

    path = newest_transcript(after=baseline)
    if path is None:
        return {"ok": False, "error": "transcription finished but no transcript file appeared"}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": f"cannot read {path}: {exc}"}
    print(text, end="" if text.endswith("\n") else "\n")
    return {
        "ok": True,
        "event": "transcribed",
        "path": str(path),
        "chars": len(text),
        "words": len(text.split()),
    }


def main() -> int:
    ap = argparse.ArgumentParser(prog="dusky_trigger", usage="%(prog)s [OPTIONS]", add_help=False)
    ap.add_argument("-h", "--help", action="store_true")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--start", action="store_true")
    group.add_argument("--stop", action="store_true")
    group.add_argument("--pause", action="store_true", help="Pause / resume the current capture")
    group.add_argument("--toggle", action="store_true")
    group.add_argument("--status", action="store_true")
    group.add_argument("--file", type=Path, default=None, help="Transcribe audio/video file")
    group.add_argument("--unload", action="store_true", help="Unload worker immediately and release VRAM/RAM")
    group.add_argument("--reload", action="store_true", help="Reload config.json on a live idle daemon")
    group.add_argument("--gpus", action="store_true", help="List detected GPUs and zero-wake active pick")
    group.add_argument("--tui", action="store_true", help="Open interactive Dusky Granite GPU/config TUI")
    group.add_argument("--kill", action="store_true")
    group.add_argument("--logs", action="store_true")
    group.add_argument("--backend", choices=("auto", "gpu", "cpu"), help="Select backend while idle")
    group.add_argument("--device", metavar="TARGET", help="Select auto, cpu, gpu, PCI ID, or vendor while idle")
    ap.add_argument(
        "--wait",
        action="store_true",
        help="With --file: wait for completion, then print the transcript to stdout",
    )
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    args = ap.parse_args()

    if args.help:
        print(
            """Dusky · English clipboard dictation (Granite Speech 5.0 470M TurboCTC)

  Usage  dusky_trigger [OPTIONS]
  Default: record; press again to stop, transcribe and copy

Capture
  --start               Record, then transcribe to clipboard
  --toggle              Start or stop; default hotkey action
  --stop / --pause      Finalize (or cancel during processing), or toggle pause

Files
  --file PATH --wait    Transcribe and print the exact job's result
  --file PATH           Transcribe in the background

Hardware & TUI
  --gpus                Show detected GPUs, D3 state, and active auto pick
  --device TARGET       Switch to auto, cpu, gpu, PCI ID (e.g. 01:00.0), or vendor
  --backend MODE        auto / gpu / cpu (--backend auto clears pinned GPU)
  --tui                 Open interactive TUI configurator

Control
  --status              Show state and passive dGPU power status (never spawns daemon)
  --reload              Apply config.json edits on live idle daemon (no-op if stopped)
  --unload              Immediately evict worker from VRAM/RAM and exit daemon
  --kill                Cancel and stop the recording process
  --logs                Follow the recording log
  --json                Print structured responses
  --timeout SECONDS     Control request timeout
  -h, --help            Show this help

  Hotkey  bind = SUPER, I, exec, dusky_trigger
  Warm worker stays loaded for 30s between takes, then evicts cleanly for D3 sleep.
""",
            end="",
        )
        return 0

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        ap.error("--timeout must be finite and positive")

    if args.wait and args.file is None:
        print("--wait needs --file", file=sys.stderr)
        return 2

    if args.logs:
        log = runtime_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        log.touch(exist_ok=True)
        os.execvp("tail", ["tail", "-n", "50", "-F", str(log)])

    if args.gpus:
        return print_gpus(args.json)

    if args.tui:
        candidates = (Path(__file__).resolve().parent / "tui_granite.py", app_dir() / "tui_granite.py")
        tui_script = next((p for p in candidates if p.is_file()), None)
        if tui_script is None:
            print("tui_granite.py not found", file=sys.stderr)
            return 1
        venv_bin = str((app_dir() / ".venv/bin").resolve())
        clean_path = os.pathsep.join(
            entry for entry in os.environ.get("PATH", "").split(os.pathsep)
            if entry and str(Path(entry).expanduser().resolve()) != venv_bin
        )
        py_bin = shutil.which("python3", path=clean_path or os.defpath) or sys.executable
        os.execv(py_bin, [py_bin, str(tui_script)])

    if args.kill:
        stop_running()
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
    elif args.device:
        resp = set_device_target(args.device, args.timeout)
    elif args.backend:
        resp = set_backend_offline_or_live(args.backend, args.timeout)
    elif args.reload:
        resp = reload_running(args.timeout)
    elif args.start:
        resp = send_command({"command": "start"}, timeout=args.timeout)
    elif args.stop:
        resp = send_command({"command": "stop"}, timeout=max(args.timeout, 180.0), start_process=False)
    elif args.pause:
        resp = send_command({"command": "pause"}, timeout=args.timeout, start_process=False)
    elif args.file is not None:
        src = args.file.expanduser()
        if not src.is_file():
            print(f"File not found: {src}", file=sys.stderr)
            return 2
        baseline = time.time()
        resp = send_command(
            {"command": "file", "path": str(src.resolve())},
            timeout=max(args.timeout, 300.0),
        )
        if args.wait and resp.get("ok"):
            resp = wait_for_transcript(baseline, resp.get("job"))
    elif args.unload:
        resp = unload_running(args.timeout)
    else:
        resp = send_command({"command": "toggle"}, timeout=max(args.timeout, 180.0))

    if args.wait and resp.get("ok") and "path" in resp:
        print(f"transcribed: {resp['path']} ({resp.get('words', 0)} words)", file=sys.stderr)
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
        print(f"dusky_trigger: {exc}", file=sys.stderr)
        sys.exit(1)
