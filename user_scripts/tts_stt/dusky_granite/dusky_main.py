#!/usr/bin/env python3
"""Clipboard-only English dictation over native Granite worker.

Capture first; transcribe after stop; retain warm worker for a configurable
grace period, then evict VRAM/RAM completely and exit so a dGPU returns to D3.
"""

import argparse
import collections
import fcntl
import html
import json
import logging
import math
import os
import selectors
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from dusky_hardware import (
    gpu_runtime_status,
    has_vulkan_gpu,
    normalize_gpu_device_pref,
    resolve_worker_target,
)

MIN_PYTHON = (3, 15)
SCHEMA_VERSION = 4
SAMPLE_RATE = 16000
BYTES_PER_SAMPLE = 2
MAX_PACKET = 65536
STARTUP_IDLE_SECONDS = 10.0

if sys.version_info < MIN_PYTHON:
    raise SystemExit("Dusky STT requires CPython 3.15+")
_gil = getattr(sys, "_is_gil_enabled", None)
if _gil is None or not _gil():
    raise SystemExit("Dusky STT requires GIL-enabled CPython")

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s dusky[%(process)d]: %(message)s",
)
LOG = logging.getLogger("dusky")


def _log_thread_exception(args: threading.ExceptHookArgs) -> None:
    if issubclass(args.exc_type, SystemExit):
        return
    name = args.thread.name if args.thread else "?"
    LOG.critical(
        "Unhandled exception in thread %s",
        name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


threading.excepthook = _log_thread_exception

APP_DIR = Path(os.environ.get("DUSKY_APP_DIR", Path(__file__).resolve().parent))
CONFIG_PATH = Path(os.environ.get("DUSKY_CONFIG", APP_DIR / "config.json"))

type JsonObject = dict[str, Any]

GPU_MAP_TOKENS = (
    "libvulkan",
    "libcuda",
    "libcudart",
    "libcublas",
    "libcudnn",
    "libnvrtc",
    "libnvidia",
    "libggml-vulkan",
    "libggml-cuda",
)


def gpu_maps() -> list[str]:
    try:
        text = Path("/proc/self/maps").read_text(encoding="utf-8", errors="replace").casefold()
    except OSError:
        return []
    return sorted({tok for tok in GPU_MAP_TOKENS if tok in text})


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


def pcm_rms_level(raw: bytes) -> float:
    """Fast stdlib RMS level over strided 16-bit signed mono PCM."""
    samples = memoryview(raw).cast("h")[::4]
    if not samples:
        return 0.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    return min(1.0, math.sqrt(mean_sq) / 6000.0)


class WorkerManager:
    def __init__(self, config: JsonObject, config_path: Path | None = None) -> None:
        self.config = config
        self.config_path = config_path or APP_DIR / "config.json"
        self.progress = 0.0
        self._cv = threading.Condition(threading.RLock())
        self._selection_lock = threading.RLock()
        self.ready = False
        self._resident_requested = False
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._gen = 0
        self._spawns = 0
        self._inflight: dict[str, int] = {}
        self._results: dict[str, JsonObject] = {}
        self._discarded: set[str] = set()
        self._intentional_exits: set[int] = set()
        self.backend = "cpu"
        self.actual_backend = "cpu"
        self.device_info: JsonObject = {}
        self.target_gpu: JsonObject | None = None
        self.vk_driver_files: str | None = None
        self.target_reason = ""
        self.fallback_reason = ""
        self._select_backend()

    def _select_backend(self) -> None:
        preference = str(self.config.get("backend", "auto") or "auto").strip().casefold()
        if preference not in ("auto", "gpu", "cpu"):
            raise ValueError("backend must be auto, gpu, or cpu")
        self.backend = "cpu"
        self.actual_backend = "cpu"
        self.device_info = {}
        self.target_gpu = None
        self.vk_driver_files = None
        self.target_reason = ""
        self.fallback_reason = ""
        if preference == "cpu":
            self.target_reason = "CPU mode configured"
            return
        pinned = normalize_gpu_device_pref(self.config.get("gpu_device"))
        if preference == "auto" and pinned is None and not has_vulkan_gpu():
            self.fallback_reason = "No Vulkan-capable hardware GPU detected"
            self.target_reason = self.fallback_reason
            return
        effective_backend, target_gpu, vk_files, reason = resolve_worker_target(self.config)
        self.backend = effective_backend
        self.actual_backend = "vulkan" if effective_backend == "gpu" else "cpu"
        self.target_gpu = target_gpu
        self.vk_driver_files = vk_files
        self.target_reason = reason
        if effective_backend == "cpu":
            self.fallback_reason = reason

    def _fallback_cpu(self, reason: str) -> None:
        self.backend = "cpu"
        self.actual_backend = "cpu"
        self.device_info = {}
        self.target_gpu = None
        self.vk_driver_files = None
        self.target_reason = reason
        self.fallback_reason = reason
        LOG.warning("Vulkan GPU unavailable; falling back to CPU worker: %s", reason)

    def set_backend(self, preference: str, gpu_device: Any = ..., *, update_gpu_device: bool = False) -> None:
        with self._selection_lock:
            self._stop_worker()
            self.config["backend"] = preference
            if update_gpu_device:
                self.config["gpu_device"] = normalize_gpu_device_pref(gpu_device) or "auto"
            self._select_backend()

    @property
    def pid(self) -> int | None:
        with self._cv:
            return self._proc.pid if self._proc and self._proc.poll() is None else None

    def _spawn_locked(self) -> None:
        if self._proc and self._proc.poll() is None and self._sock:
            return
        if self._proc is not None and self._proc.poll() is not None:
            try:
                self._proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    self._proc.kill()
                except OSError:
                    pass
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._proc = None
            self._sock = None

        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        for sock in (parent, child):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
            except OSError:
                pass
        child.set_inheritable(True)

        worker_bin = APP_DIR / str(self.config.get("worker_binary", "dusky_worker"))
        cmd = [
            str(worker_bin),
            "--config",
            str(self.config_path),
            "--fd",
            str(child.fileno()),
            "--backend",
            self.backend,
            "--ppid",
            str(os.getpid()),
        ]
        gpu_device = (
            self.target_gpu.get("pci_id")
            if self.target_gpu
            else normalize_gpu_device_pref(self.config.get("gpu_device"))
        )
        if self.backend == "gpu" and gpu_device:
            cmd.extend(["--gpu-device", str(gpu_device)])
        max_chunk = self.config.get("max_chunk_seconds")
        if max_chunk is not None:
            cmd.extend(["--max-chunk-seconds", str(int(max_chunk))])
        module_dir = self.config.get("module_dir")
        if module_dir:
            cmd.extend(["--module-dir", str(module_dir)])

        worker_env = dict(os.environ)
        worker_env.pop("VK_ICD_FILENAMES", None)
        if self.backend == "gpu" and self.vk_driver_files:
            worker_env["VK_DRIVER_FILES"] = self.vk_driver_files

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=APP_DIR,
                env=worker_env,
                close_fds=True,
                pass_fds=(child.fileno(),),
            )
        except BaseException as exc:
            parent.close()
            if isinstance(exc, OSError) and self.backend == "gpu":
                self._fallback_cpu(f"GPU worker could not start: {exc}")
            raise
        finally:
            child.close()

        self._gen += 1
        self._spawns += 1
        self._proc = proc
        self._sock = parent
        self.ready = False
        self.actual_backend = "vulkan" if self.backend == "gpu" else "cpu"
        self.device_info = {}
        threading.Thread(
            target=self._reader_loop,
            args=(self._gen, proc, parent, self.backend),
            name=f"dusky_worker_{self._gen}",
            daemon=True,
        ).start()
        LOG.info("Spawned native worker PID=%d gen=%d backend=%s", proc.pid, self._gen, self.backend)

    def _fail_generation(self, gen: int, reason: str) -> None:
        with self._cv:
            for req_id, g in list(self._inflight.items()):
                if g == gen and req_id not in self._results:
                    if req_id in self._discarded:
                        self._discarded.discard(req_id)
                    else:
                        self._results[req_id] = {"ok": False, "request_id": req_id, "error": reason}
                    self._inflight.pop(req_id, None)
            self._cv.notify_all()

    def _handle_message(
        self,
        gen: int,
        proc: subprocess.Popen[bytes],
        backend: str,
        resp: JsonObject,
    ) -> tuple[bool, bool, bool]:
        """Process one NDJSON line. Returns (should_break, ready_flag_changed_to_true, triggered_fallback)."""
        req_id = resp.get("request_id")
        with self._cv:
            event = resp.get("event")
            if event == "ready":
                ok = resp.get("ok") is True
                if gen == self._gen:
                    self.ready = ok
                    if ok:
                        raw_backend = str(
                            resp.get("backend", "vulkan" if backend == "gpu" else "cpu")
                        ).casefold()
                        if raw_backend.startswith("vulkan"):
                            self.actual_backend = "vulkan"
                        elif raw_backend.startswith("cpu"):
                            self.actual_backend = "cpu"
                        else:
                            self.actual_backend = raw_backend
                        self.device_info = {
                            "device": resp.get("device", ""),
                            "device_type": resp.get("device_type", ""),
                            "device_id": resp.get("device_id", ""),
                            "device_uuid": resp.get("device_uuid", ""),
                            "memory_total_mib": resp.get("memory_total_mib", 0),
                            "arch": resp.get("arch", ""),
                            "variant": resp.get("variant", ""),
                        }
                    self._cv.notify_all()
                if not ok and backend == "gpu" and gen == self._gen:
                    self._fallback_cpu(str(resp.get("error", "GPU initialization failed")))
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    return True, False, True
                return False, ok, False

            if event == "progress":
                if self._inflight.get(req_id) == gen:
                    self.progress = float(resp.get("fraction", 0.0))
                return False, False, False

            if resp.get("ok") is False and backend == "gpu" and gen == self._gen:
                self._fallback_cpu(str(resp.get("error", "GPU inference failed")))
                try:
                    proc.kill()
                except OSError:
                    pass
                return True, False, True

            self._inflight.pop(req_id, None)
            if req_id in self._discarded:
                self._discarded.discard(req_id)
            elif req_id:
                self._results[req_id] = resp
            self._cv.notify_all()
            return False, False, False

    def _reader_loop(
        self,
        gen: int,
        proc: subprocess.Popen[bytes],
        sock: socket.socket,
        backend: str = "cpu",
    ) -> None:
        ready = False
        fallback = False
        buf = bytearray()
        try:
            while True:
                try:
                    chunk = sock.recv(MAX_PACKET)
                except OSError as exc:
                    LOG.debug("Worker recv failed: %s", exc)
                    break
                if not chunk:
                    if buf:
                        try:
                            resp = json.loads(buf.decode("utf-8"))
                            if isinstance(resp, dict):
                                stop_loop, got_ready, got_fb = self._handle_message(gen, proc, backend, resp)
                                ready = ready or got_ready
                                fallback = fallback or got_fb
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            pass
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    raw_line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    if not raw_line:
                        continue
                    try:
                        resp = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(resp, dict):
                        continue
                    stop_loop, got_ready, got_fb = self._handle_message(gen, proc, backend, resp)
                    ready = ready or got_ready
                    fallback = fallback or got_fb
                    if stop_loop:
                        return
        except Exception as exc:
            LOG.debug("Worker channel closed: %s", exc)
        finally:
            # Reap completely before releasing pending requests so retries never
            # overlap a retiring GPU context.
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
            with self._cv:
                if gen == self._gen:
                    pending = any(
                        g == gen and req not in self._discarded
                        for req, g in self._inflight.items()
                    )
                    if backend == "gpu" and gen not in self._intentional_exits and (pending or not ready):
                        if not fallback:
                            self._fallback_cpu("GPU worker exited unexpectedly")
                        fallback = True
                    self._proc = None
                    self._sock = None
                    self.ready = False
                    self.device_info = {}
                self._intentional_exits.discard(gen)
                self._fail_generation(gen, "worker exited")
            try:
                sock.close()
            except OSError:
                pass
            with self._cv:
                if fallback and self._resident_requested:
                    try:
                        self._spawn_locked()
                    except Exception as exc:
                        LOG.warning("CPU fallback prewarm failed: %s", exc)

    def submit_fd(self, fd: int, samples: int, meta: JsonObject) -> str:
        deadline = time.monotonic() + float(self.config.get("finalize_timeout_seconds", 120.0))
        with self._cv:
            if self._proc is not None and self._gen in self._intentional_exits:
                self._stop_worker()
            while len(self._inflight) >= 1:
                if time.monotonic() >= deadline:
                    if self._proc is not None and self._proc.poll() is None:
                        try:
                            self._proc.kill()
                        except OSError:
                            pass
                    raise TimeoutError("Worker request queue did not drain")
                self._cv.wait(0.1)
            self._spawn_locked()
            self._resident_requested = True
            assert self._sock is not None
            req_id = uuid.uuid4().hex
            self.progress = 0.0
            payload = (
                json.dumps(
                    {
                        "op": "recognize",
                        "request_id": req_id,
                        "samples": samples,
                        "encoding": "s16le",
                        **meta,
                    }
                )
                + "\n"
            ).encode("utf-8")
            try:
                self._inflight[req_id] = self._gen
                sent = self._sock.sendmsg(
                    [payload],
                    [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", fd))],
                )
                if sent < len(payload):
                    self._sock.sendall(payload[sent:])
            except OSError:
                self._inflight.pop(req_id, None)
                try:
                    self._sock.close()
                except OSError:
                    pass
                if self._proc is not None and self._proc.poll() is None:
                    try:
                        self._proc.kill()
                    except OSError:
                        pass
                self._proc = None
                self._sock = None
                self.ready = False
                self._cv.notify_all()
                raise
            return req_id

    def wait_result(
        self,
        req_id: str,
        timeout: float,
        stop: threading.Event | None = None,
    ) -> JsonObject | None:
        deadline = time.monotonic() + timeout
        with self._cv:
            while req_id not in self._results:
                if stop is not None and stop.is_set():
                    self._intentional_exits.add(self._gen)
                    self._discarded.add(req_id)
                    if len(self._discarded) > 128:
                        self._discarded.pop()
                    if self._proc is not None and self._proc.poll() is None:
                        try:
                            self._proc.kill()
                        except OSError:
                            pass
                    return None
                rem = deadline - time.monotonic()
                if rem <= 0:
                    if self.backend == "gpu":
                        self._fallback_cpu("GPU request timed out")
                    self._discarded.add(req_id)
                    if len(self._discarded) > 128:
                        self._discarded.pop()
                    if self._proc is not None and self._proc.poll() is None:
                        LOG.warning("Worker request timed out; terminating worker.")
                        try:
                            self._proc.kill()
                        except OSError:
                            pass
                    return None
                self._cv.wait(min(rem, 0.2))
            self._inflight.pop(req_id, None)
            return self._results.pop(req_id)

    def prewarm(self) -> None:
        """Load in the background at recording start (no-op if already warm)."""
        with self._selection_lock:
            with self._cv:
                retiring = self._proc is not None and self._gen in self._intentional_exits
            if retiring:
                self._stop_worker()
            with self._cv:
                self._resident_requested = True
                self._spawn_locked()

    def stop(self) -> None:
        with self._selection_lock:
            self._stop_worker()

    def _stop_worker(self) -> None:
        with self._cv:
            self._resident_requested = False
            sock = self._sock
            proc = self._proc
            if proc is not None:
                self._intentional_exits.add(self._gen)
        if sock:
            try:
                sock.sendall(b'{"op":"shutdown"}\n')
            except OSError:
                pass
        if proc:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        with self._cv:
            if self._proc is proc:
                self._proc = None
                self._sock = None
                self.ready = False
                self.device_info = {}
        if sock:
            try:
                sock.close()
            except OSError:
                pass


def decode_file_to_pcm(path: Path, chunk_seconds: float) -> collections.abc.Iterator[bytes]:
    """Stream-decode any ffmpeg-readable file into raw 16 kHz mono s16le byte chunks."""
    per_samples = max(1, int(chunk_seconds * SAMPLE_RATE))
    per_bytes = per_samples * BYTES_PER_SAMPLE
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "s16le",
        "-c:a",
        "pcm_s16le",
        "-",
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout and proc.stderr
    errs: collections.deque[bytes] = collections.deque(maxlen=4)

    def drain() -> None:
        try:
            while block := proc.stderr.read(4096):
                errs.append(block)
        except OSError:
            pass

    err_thread = threading.Thread(target=drain, daemon=True)
    err_thread.start()
    exhausted = False
    try:
        carry = bytearray()
        while True:
            buf = proc.stdout.read(max(per_bytes - len(carry), 4096))
            if not buf:
                break
            carry.extend(buf)
            while len(carry) >= per_bytes:
                piece = bytes(carry[:per_bytes])
                del carry[:per_bytes]
                yield piece
        if carry:
            even = len(carry) & ~1
            if even:
                yield bytes(carry[:even])
        exhausted = True
    finally:
        try:
            if not exhausted and proc.poll() is None:
                proc.kill()
        except OSError:
            pass
        err_thread.join(timeout=10)
        try:
            rc = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            rc = proc.wait(timeout=30)
        proc.stdout.close()
        err_thread.join(timeout=1)
        proc.stderr.close()
        if exhausted and rc != 0:
            raise RuntimeError(
                f"ffmpeg failed ({rc}): {b''.join(errs)[-1000:].decode(errors='replace')}"
            )


class RecordingSession:
    def __init__(self, daemon: "DuskyDaemon") -> None:
        self.daemon = daemon
        self.config = daemon.config
        self.session_id = uuid.uuid4().hex
        self.stop_event = threading.Event()
        self.cancel_event = threading.Event()
        self.paused = threading.Event()
        self.ready = threading.Event()
        self.errors: list[str] = []
        self.transcript_path: str | None = None
        self._indicator: subprocess.Popen[bytes] | None = None
        self.samples = 0
        self.level = 0.0
        self.processing_started = 0.0
        self.dropped_samples = 0
        self.state_dir = Path(self.config["state_dir"]).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def _notify(self, title: str, text: str) -> None:
        if self.config.get("notifications", True):
            try:
                subprocess.run(
                    [
                        "notify-send",
                        "-a",
                        "Dusky STT",
                        "-t",
                        "3500",
                        "-h",
                        "string:x-canonical-private-synchronous:dusky_stt",
                        "--",
                        title,
                        html.escape(text[:220]),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=5,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                LOG.warning("Notification failed: %s", exc)

    def _publish(self, text: str, *, complete: bool = True) -> str:
        out_dir = self.state_dir / "transcripts"
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / f"capture_{datetime.now():%Y%m%d_%H%M%S}_{self.session_id}.txt"
        atomic_write_text(target, text + "\n")
        self.transcript_path = str(target)
        if not text:
            self._notify(
                "Nothing transcribed" if complete else "Transcription failed",
                "No speech detected." if complete else "; ".join(self.errors),
            )
            return text
        try:
            subprocess.run(
                ["wl-copy", "--type", "text/plain;charset=utf-8"],
                input=text.encode("utf-8"),
                check=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.errors.append(f"Clipboard failed; transcript saved to {target}")
            LOG.error("Clipboard failed: %s", exc)
            self._notify("Transcript saved; clipboard failed", str(target))
            return text
        self._notify(
            "Copied transcription" if complete else "Copied partial transcription",
            text,
        )
        return text

    def _capture_loop(self, spool) -> None:
        command = [
            "pw-record",
            "--raw",
            "--rate",
            str(SAMPLE_RATE),
            "--channels",
            "1",
            "--format",
            "s16",
            "--latency",
            "20ms",
        ]
        target = str(self.config.get("capture_target") or "").strip()
        if target:
            command.extend(["--target", target])
        command.append("-")

        with tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            os.set_blocking(fd, False)
            selector = selectors.DefaultSelector()
            selector.register(fd, selectors.EVENT_READ)
            pending = b""
            startup_deadline = time.monotonic() + 10.0
            stopping = False
            stop_deadline = 0.0
            try:
                while True:
                    if self.stop_event.is_set() and not stopping:
                        stopping = True
                        stop_deadline = time.monotonic() + 3.0
                        proc.terminate()
                    if not selector.select(timeout=0.02):
                        if stopping and time.monotonic() >= stop_deadline:
                            raise TimeoutError("PipeWire capture did not stop")
                        if not self.ready.is_set() and time.monotonic() >= startup_deadline:
                            raise TimeoutError("PipeWire microphone produced no audio for 10 seconds")
                        continue
                    try:
                        raw = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    if not raw:
                        break
                    raw = pending + raw
                    length = len(raw) & ~1
                    pending = raw[length:]
                    raw = raw[:length]
                    if not raw:
                        continue
                    self.ready.set()
                    if self.paused.is_set():
                        self.level = 0.0
                        continue
                    spool.write(raw)
                    self.samples += len(raw) // BYTES_PER_SAMPLE
                    self.level = pcm_rms_level(raw)
                rc = proc.wait(timeout=3)
                if not stopping:
                    errors.seek(0)
                    detail = errors.read(2000).decode(errors="replace").strip()
                    raise RuntimeError(f"PipeWire capture ended unexpectedly ({rc}): {detail}")
                if pending:
                    raise RuntimeError("PipeWire capture ended with an incomplete sample")
            finally:
                selector.close()
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                proc.stdout.close()

    def _recognize(self, spool, cancel: threading.Event) -> str:
        spool.flush()
        self.processing_started = time.monotonic()
        if not self.samples:
            return ""
        timeout = max(
            float(self.config.get("finalize_timeout_seconds", 120.0)),
            self.samples / SAMPLE_RATE * 2.0,
        )
        res = None
        for attempt in (1, 2):
            if cancel.is_set():
                raise RuntimeError("Transcription cancelled")
            try:
                req = self.daemon.worker.submit_fd(spool.fileno(), self.samples, {})
                res = self.daemon.worker.wait_result(req, timeout, stop=cancel)
            except (OSError, TimeoutError) as exc:
                LOG.warning("Worker submit attempt %d failed: %s", attempt, exc)
                res = None
            if res and res.get("ok") is True:
                LOG.info(
                    "Recognized %.2fs audio in %.1fms (%s)",
                    self.samples / SAMPLE_RATE,
                    res.get("latency_ms", 0.0),
                    self.daemon.worker.actual_backend,
                )
                return str(res.get("text", "")).strip()
            LOG.warning("Recognition attempt %d failed: %s", attempt, res)
        raise RuntimeError(
            "Transcription cancelled" if cancel.is_set() else f"Recognition failed: {res}"
        )

    def run(self) -> str:
        with tempfile.TemporaryFile(dir=self.state_dir, prefix="audio_", mode="w+b") as spool:
            try:
                self._capture_loop(spool)
            except Exception as exc:
                self.errors.append(f"Capture failed: {exc}")
            finally:
                self.ready.set()
                self.level = 0.0
                with self.daemon._lock:
                    self.daemon.state = "finalizing"
            try:
                text = self._recognize(spool, self.cancel_event)
            except Exception as exc:
                self.errors.append(str(exc))
                self._publish("", complete=False)
                raise
            result = self._publish(text, complete=not self.errors)
            if self.errors:
                raise RuntimeError("; ".join(self.errors))
            return result

    def run_file(self, path: Path) -> str:
        with tempfile.TemporaryFile(dir=self.state_dir, prefix="audio_", mode="w+b") as spool:
            for chunk in decode_file_to_pcm(path, 20.0):
                if self.stop_event.is_set():
                    raise RuntimeError("Transcription cancelled")
                spool.write(chunk)
                self.samples += len(chunk) // BYTES_PER_SAMPLE
            text = self._recognize(spool, self.stop_event)
            result = self._publish(text)
            if self.errors:
                raise RuntimeError("; ".join(self.errors))
            return result


def _kill_indicator(sess: RecordingSession) -> None:
    """Close and reap the pill after completion, failure, or daemon shutdown."""
    proc = sess._indicator
    sess._indicator = None
    if proc is not None:
        try:
            proc.terminate()
        except OSError:
            pass

        def reap() -> None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait()
                except OSError:
                    pass
            except OSError:
                pass

        threading.Thread(target=reap, daemon=True).start()


class DuskyDaemon:
    @staticmethod
    def _load_validated_config(config_path: Path) -> JsonObject:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise RuntimeError("config.json must contain a JSON object")
        if cfg.get("schema_version") != SCHEMA_VERSION:
            raise RuntimeError(f"config schema_version must be {SCHEMA_VERSION}")
        backend = str(cfg.get("backend", "auto") or "auto").strip().casefold()
        if backend not in ("auto", "gpu", "cpu"):
            raise RuntimeError("backend must be auto, gpu, or cpu")
        cfg["backend"] = backend
        if "gpu_device" in cfg:
            cfg["gpu_device"] = normalize_gpu_device_pref(cfg.get("gpu_device")) or "auto"
        finalize_timeout = float(cfg.get("finalize_timeout_seconds", 120.0))
        if not math.isfinite(finalize_timeout) or finalize_timeout <= 0:
            raise RuntimeError("finalize_timeout_seconds must be finite and positive")
        idle_timeout = float(cfg.get("idle_timeout_seconds", 30.0))
        if not math.isfinite(idle_timeout) or idle_timeout < 0:
            raise RuntimeError("idle_timeout_seconds must be finite and non-negative")
        return cfg

    @staticmethod
    def _read_config_stamp(config_path: Path | None) -> tuple[int, int] | None:
        if config_path is None:
            return None
        try:
            st = config_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @staticmethod
    def _worker_config_key(cfg: JsonObject) -> tuple[Any, ...]:
        return (
            str(cfg.get("backend", "auto") or "auto").strip().casefold(),
            normalize_gpu_device_pref(cfg.get("gpu_device")),
            cfg.get("model_path"),
            cfg.get("module_dir"),
            cfg.get("max_chunk_seconds"),
            cfg.get("worker_binary"),
        )

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config = self._load_validated_config(config_path)
        self._config_stamp = self._read_config_stamp(config_path)
        self.idle_timeout = float(self.config.get("idle_timeout_seconds", 30.0))
        self.worker = WorkerManager(self.config, config_path)
        self.state = "idle"
        self._lock = threading.RLock()
        self._session: RecordingSession | None = None
        self._session_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._start_time = time.monotonic()
        self._grace_deadline: float | None = None
        self._jobs_completed = 0

        rt = os.environ.get("XDG_RUNTIME_DIR")
        if not rt:
            raise RuntimeError("XDG_RUNTIME_DIR unset")
        self.control_path = Path(rt) / "dusky_stt" / "control.sock"
        self.control_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_fd = os.open(
            self.control_path.parent / "instance.lock",
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC,
            0o600,
        )
        self._instance_lock = os.fdopen(lock_fd, "r+b")
        try:
            fcntl.flock(self._instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._instance_lock.close()
            raise RuntimeError("A recording process is already running")
        self._instance_lock.seek(0)
        self._instance_lock.truncate(0)
        self._instance_lock.write(f"{os.getpid()}\n".encode("ascii"))
        self._instance_lock.flush()
        self._listener = self._bind_socket()

    def refresh_config_if_stale(self, *, force: bool = False) -> tuple[bool, bool]:
        """Reload on-disk config edits while idle; return (changed, worker_evicted)."""
        with self._lock:
            if self.state != "idle":
                return False, False
            cfg_path = getattr(self, "config_path", None) or getattr(self.worker, "config_path", None)
            new_stamp = self._read_config_stamp(cfg_path)
            if new_stamp is None:
                return False, False
            old_stamp = getattr(self, "_config_stamp", None)
            if not force and old_stamp is not None and new_stamp == old_stamp:
                return False, False
            new_cfg = self._load_validated_config(cfg_path)
            old_worker_key = self._worker_config_key(self.config)
            new_worker_key = self._worker_config_key(new_cfg)
            self._config_stamp = new_stamp
            self.config = new_cfg
            self.idle_timeout = float(new_cfg.get("idle_timeout_seconds", 30.0))
            if self._grace_deadline is not None:
                if self.idle_timeout == 0:
                    self._grace_deadline = time.monotonic()
                else:
                    self._grace_deadline = min(self._grace_deadline, time.monotonic() + self.idle_timeout)
            if old_worker_key != new_worker_key:
                had_worker = self.worker.pid is not None
                self.worker.config = new_cfg
                self.worker.set_backend(
                    new_cfg["backend"],
                    new_cfg.get("gpu_device"),
                    update_gpu_device=True,
                )
                return True, had_worker
            self.worker.config = new_cfg
            return old_stamp != new_stamp, False

    def _bind_socket(self) -> socket.socket:
        self.control_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.control_path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC)
        sock.bind(str(self.control_path))
        sock.listen(16)
        sock.setblocking(False)
        return sock

    def status(self) -> JsonObject:
        with self._lock:
            sess = self._session
            state = self.state
            if sess is not None and sess.stop_event.is_set() and state in ("recording", "transcribing"):
                state = "finalizing"
            grace_remaining = 0.0
            if state == "idle" and self._grace_deadline is not None:
                grace_remaining = round(max(0.0, self._grace_deadline - time.monotonic()), 1)
            target_gpu = getattr(self.worker, "target_gpu", None) or {}
            resolved_device = (
                self.worker.device_info.get("device")
                or target_gpu.get("device_name")
                or ("CPU" if self.worker.backend == "cpu" else "auto")
            )
            return {
                "ok": True,
                "state": state,
                "running": True,
                "pid": os.getpid(),
                "worker_pid": self.worker.pid,
                "hardware": self.worker.backend,
                "backend": self.worker.actual_backend,
                "backend_preference": self.config.get("backend", "auto"),
                "gpu_device": normalize_gpu_device_pref(self.config.get("gpu_device")) or "auto",
                "resolved_backend": self.worker.backend,
                "resolved_gpu": target_gpu.get("pci_id"),
                "resolved_device": resolved_device,
                "device": self.worker.device_info.get("device", ""),
                "device_type": self.worker.device_info.get("device_type", ""),
                "fallback_reason": self.worker.fallback_reason,
                "worker_ready": self.worker.ready,
                "capture_ready": bool(sess and sess.ready.is_set()),
                "session": sess.session_id[:8] if sess is not None else None,
                "paused": bool(sess.paused.is_set()) if sess is not None else False,
                "uptime_seconds": round(time.monotonic() - self._start_time, 1),
                "idle_timeout_seconds": self.idle_timeout,
                "grace_remaining_seconds": grace_remaining,
                "gpu_runtime_status": gpu_runtime_status(),
                "rss_kib": self._rss(),
                "gpu_maps": gpu_maps(),
                "dropped_samples": sess.dropped_samples if sess else 0,
                "recorded_seconds": sess.samples / SAMPLE_RATE if sess else 0.0,
                "level": sess.level if sess else 0.0,
                "progress": self.worker.progress if sess and sess.processing_started else 0.0,
                "processing_seconds": (
                    round(time.monotonic() - sess.processing_started, 1)
                    if sess and sess.processing_started
                    else 0.0
                ),
            }

    @staticmethod
    def _rss() -> int:
        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        except OSError:
            pass
        return 0

    def _check_idle_expiry(self) -> None:
        with self._lock:
            if self.state != "idle" or self._session is not None:
                return
            now = time.monotonic()
            if self._grace_deadline is not None:
                if now >= self._grace_deadline:
                    LOG.info("Warm grace period expired; evicting worker and exiting.")
                    self._grace_deadline = None
                    self._maybe_self_stop()
            elif self._jobs_completed == 0 and now - self._start_time >= STARTUP_IDLE_SECONDS:
                self._maybe_self_stop()

    def run(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self._stop.set())
        signal.signal(signal.SIGINT, lambda *_: self._stop.set())
        sel = selectors.DefaultSelector()
        sel.register(self._listener, selectors.EVENT_READ)
        try:
            while not self._stop.is_set():
                for key, _ in sel.select(timeout=0.1):
                    if key.fileobj is self._listener:
                        try:
                            conn, _ = self._listener.accept()
                        except (BlockingIOError, OSError):
                            continue
                        threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()
                self._check_idle_expiry()
        finally:
            sel.close()
            self._listener.close()
            self.control_path.unlink(missing_ok=True)
            with self._lock:
                self.state = "stopping"
                if self._session:
                    self._session.cancel_event.set()
                    self._session.stop_event.set()
                    _kill_indicator(self._session)
            if self._session_thread:
                self._session_thread.join(timeout=5)
            self.worker.stop()
            self._instance_lock.close()
        return 0

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            try:
                conn.settimeout(5)
                data, _, flags, _ = conn.recvmsg(MAX_PACKET)
                if flags & getattr(socket, "MSG_TRUNC", 0x20):
                    return
                if not data:
                    return
                req = json.loads(data.decode("utf-8"))
                if not isinstance(req, dict):
                    conn.sendmsg([b'{"ok":false,"error":"request must be an object"}'])
                    return
            except (OSError, ValueError):
                return

            cmd = req.get("command")
            owner = req.get("session")
            if owner and cmd != "status":
                with self._lock:
                    if self._session is None or self._session.session_id != owner:
                        conn.sendmsg([b'{"ok":false,"error":"session ended"}'])
                        return

            resp: JsonObject = {"ok": False, "error": f"unknown command {cmd!r}"}
            retire = False
            try:
                with self._lock:
                    if self._stop.is_set():
                        resp = {"ok": False, "error": "recording process stopping", "retry": True}
                    elif cmd == "shutdown":
                        self.state = "stopping"
                        self._grace_deadline = None
                        if self._session:
                            self._session.cancel_event.set()
                            self._session.stop_event.set()
                        retire = True
                        resp = {"ok": True, "event": "stopping"}
                    elif cmd == "status":
                        resp = self.status()
                    elif cmd == "reload":
                        if self.state != "idle":
                            resp = {"ok": False, "error": "busy", "state": self.state}
                        else:
                            changed, evicted = self.refresh_config_if_stale(force=True)
                            if evicted or self.worker.pid is None:
                                self._grace_deadline = None
                                retire = True
                            resp = {
                                **self.status(),
                                "event": "reloaded",
                                "changed": changed,
                                "evicted": evicted,
                            }
                    elif cmd == "backend":
                        preference = req.get("backend")
                        has_gpu_dev = "gpu_device" in req
                        if self.state != "idle":
                            resp = {"ok": False, "error": "busy", "state": self.state}
                        elif preference not in ("auto", "gpu", "cpu"):
                            resp = {"ok": False, "error": "backend must be auto, gpu, or cpu"}
                        else:
                            self._grace_deadline = None
                            self.worker.set_backend(
                                preference,
                                req.get("gpu_device"),
                                update_gpu_device=has_gpu_dev,
                            )
                            atomic_write_text(
                                self.worker.config_path,
                                json.dumps(self.config, indent=2) + "\n",
                            )
                            self._config_stamp = self._read_config_stamp(self.worker.config_path)
                            resp = self.status()
                            retire = True
                    elif cmd in ("start", "toggle"):
                        if self.state == "idle":
                            self.refresh_config_if_stale()
                            self._grace_deadline = None
                            self._session = RecordingSession(self)
                            self.state = "recording"
                            self._session_thread = threading.Thread(
                                target=self._run_session,
                                args=(self._session, False, None),
                                daemon=True,
                            )
                            self._session_thread.start()
                            resp = {"ok": True, "state": "recording", "job": self._session.session_id}
                        elif cmd == "toggle" and self._session:
                            if self._session.stop_event.is_set():
                                resp = {
                                    "ok": False,
                                    "error": "Transcription in progress",
                                    "state": "finalizing",
                                }
                            else:
                                self._session.stop_event.set()
                                resp = {"ok": True, "state": "finalizing", "job": self._session.session_id}
                        else:
                            resp = {"ok": False, "error": "already recording", "state": self.state}
                    elif cmd == "stop":
                        if self._session:
                            if self.state == "finalizing" or self._session.stop_event.is_set():
                                self._session.cancel_event.set()
                            self._session.stop_event.set()
                            resp = {"ok": True, "state": "finalizing", "job": self._session.session_id}
                        else:
                            resp = {"ok": False, "error": "not recording", "state": self.state}
                    elif cmd == "pause":
                        sess = self._session
                        if sess is not None and self.state == "recording" and not sess.stop_event.is_set():
                            if sess.paused.is_set():
                                sess.paused.clear()
                                resp = {"ok": True, "event": "resumed", "state": self.state}
                            else:
                                sess.paused.set()
                                resp = {"ok": True, "event": "paused", "state": self.state}
                        else:
                            resp = {"ok": False, "error": "not recording", "state": self.state}
                    elif cmd == "unload":
                        if self.state == "idle":
                            self._grace_deadline = None
                            self.worker.stop()
                            resp = {"ok": True, "event": "unloaded", "worker_pid": None}
                            retire = True
                        else:
                            resp = {"ok": False, "error": "busy", "state": self.state}
                    elif cmd == "file":
                        if self.state == "idle":
                            try:
                                src = Path(str(req.get("path", ""))).expanduser()
                                if not src.is_file():
                                    resp = {"ok": False, "error": f"file not found: {src}"}
                                else:
                                    self.refresh_config_if_stale()
                                    self._grace_deadline = None
                                    self._session = RecordingSession(self)
                                    self.state = "transcribing"
                                    self._session_thread = threading.Thread(
                                        target=self._run_session,
                                        args=(self._session, True, src),
                                        daemon=True,
                                    )
                                    self._session_thread.start()
                                    resp = {
                                        "ok": True,
                                        "state": "transcribing",
                                        "job": self._session.session_id,
                                    }
                            except (OSError, ValueError) as exc:
                                resp = {"ok": False, "error": str(exc)}
                        else:
                            resp = {"ok": False, "error": "busy", "state": self.state}
            except Exception as exc:
                LOG.error("Command %s failed: %s", cmd, exc)
                resp = {"ok": False, "error": str(exc)}

            try:
                raw = json.dumps(resp).encode("utf-8")
                if len(raw) > MAX_PACKET:
                    raw = json.dumps({"ok": False, "error": "response too large"}).encode("utf-8")
                conn.sendmsg([raw])
            except OSError:
                pass
            finally:
                if retire:
                    with self._lock:
                        if self.state == "stopping":
                            self._stop.set()
                        else:
                            self._maybe_self_stop()

    def _prewarm_worker(self) -> None:
        if self._stop.is_set():
            return
        try:
            self.worker.prewarm()
        except Exception as exc:
            LOG.warning("Worker prewarm failed (on-demand respawn still works): %s", exc)

    def _maybe_self_stop(self) -> None:
        """Exit when idle and grace expired (or unloaded); next trigger launches fresh."""
        with self._lock:
            if self.state == "idle" and self._session is None:
                self.state = "stopping"
                self._stop.set()

    def _run_session(self, sess: RecordingSession, is_file: bool, path: Path | None) -> None:
        self.state = "transcribing" if is_file else "recording"
        error: str | None = None
        if not is_file:
            with self._lock:
                if not sess.stop_event.is_set():
                    sess._indicator = self._spawn_indicator(sess)

        def prepare_worker() -> None:
            if not is_file:
                sess.ready.wait()
                with self._lock:
                    if self.state != "recording" or sess.stop_event.is_set():
                        return
            self._prewarm_worker()

        preload = threading.Thread(target=prepare_worker, daemon=True, name="dusky_session_preload")
        preload.start()
        try:
            sess.run_file(path) if (is_file and path) else sess.run()
        except Exception as exc:
            error = str(exc)
            LOG.error("Session failed: %s", exc)
            if not sess.transcript_path:
                sess._notify("Transcription failed", str(exc))
        finally:
            sess.ready.set()
            preload.join()
            indicator = sess._indicator
            _kill_indicator(sess)
            if indicator is not None:
                try:
                    indicator.wait(timeout=2.0)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        indicator.kill()
                    except OSError:
                        pass

            cancelled = sess.stop_event.is_set() if is_file else sess.cancel_event.is_set()
            keep_warm = (
                error is None
                and not cancelled
                and self.idle_timeout > 0
                and self.worker.pid is not None
                and not self._stop.is_set()
            )
            if not keep_warm:
                try:
                    self.worker.stop()
                except Exception as exc:
                    LOG.warning("Worker release after session failed: %s", exc)

            with self._lock:
                self.state = "idle"
                self._session = None
                self._jobs_completed += 1
                self._grace_deadline = (
                    time.monotonic() + self.idle_timeout if keep_warm else None
                )
                try:
                    results = (
                        Path(str(self.config.get("state_dir", "~/.local/state/dusky_stt"))).expanduser()
                        / "jobs"
                    )
                    results.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(
                        results / f"{sess.session_id}.json",
                        json.dumps(
                            {
                                "ok": error is None and not cancelled,
                                "job": sess.session_id,
                                "event": "error" if error else "transcribed",
                                "path": sess.transcript_path,
                                "error": error,
                            }
                        )
                        + "\n",
                    )
                except OSError as exc:
                    LOG.error("Cannot save job result: %s", exc)
                if not keep_warm:
                    self._maybe_self_stop()

    @staticmethod
    def _spawn_indicator(sess: RecordingSession) -> subprocess.Popen[bytes] | None:
        """Show the on-screen recording pill (best effort, never fatal)."""
        try:
            binary = APP_DIR / "dusky_rec_indicator"
            if not binary.is_file():
                return None
            return subprocess.Popen(
                [str(binary), sess.session_id],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            LOG.warning("Recording indicator unavailable: %s", exc)
            return None


def main() -> int:
    global APP_DIR, CONFIG_PATH
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, default=CONFIG_PATH)
    ap.add_argument("--check-cpu-isolation", action="store_true")
    args = ap.parse_args()
    CONFIG_PATH = args.config
    APP_DIR = Path(
        os.environ.get(
            "DUSKY_APP_DIR",
            args.config.parent if args.config.name == "config.json" else APP_DIR,
        )
    )
    if args.check_cpu_isolation:
        maps = gpu_maps()
        assert not maps, f"Unexpected GPU libraries in the capture process: {maps}"
        print(json.dumps({"ok": True, "isolation": "clean", "gpu_maps": maps}))
        return 0
    return DuskyDaemon(CONFIG_PATH).run()


if __name__ == "__main__":
    sys.exit(main())
