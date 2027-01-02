"""speech.cpp v0.21.0 worker lifecycle and protocol v4 JSON Lines client.

Targets GIL-enabled CPython 3.15+. Manages isolated Vulkan/CPU binaries,
per-generation staged vk_icd manifests, concurrent stdout/stderr pumping,
chunk-boundary cancellation, dynamic timeouts, and auto-mode fallback.
"""

import base64
import collections
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict

from dusky_hardware import (
    detect_gpus,
    is_same_vendor_multi_gpu,
    ordered_fallback_gpus,
    prepare_vk_driver_files,
    resolve_worker_target,
    same_vendor_ordinal,
)

MIN_PYTHON = (3, 15)
if sys.version_info < MIN_PYTHON:
    raise SystemExit("dusky_worker requires CPython 3.15+")
_gil = getattr(sys, "_is_gil_enabled", None)
if _gil is None or not _gil():
    raise SystemExit("dusky_worker requires GIL-enabled CPython 3.15+")

LOG = logging.getLogger("dusky_enhance.worker")

SPEECH_PROTOCOL_VERSION = 4
PCM_BYTES_PER_SAMPLE = 2
STREAM_CHUNK_BYTES = 131_072  # 128 KiB (65,536 mono s16le samples; exact even alignment)
OUT_FLUSH_BYTES = 65_536
STARTUP_TIMEOUT_S = 60.0
STARTUP_WARMUP_TIMEOUT_S = 120.0
CANCEL_GRACE_S = 10.0

MODEL_FILES: frozendict[str, str] = frozendict({
    "re-use": "NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf",
    "re-use-laughter": "NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf",
})

MODEL_SHA256: frozendict[str, str] = frozendict({
    "re-use": "827faf209c6988b9cfd07b08ee7f212a7b2eeb7870a25380df671d55338b3879",
    "re-use-laughter": "15715fbb45e1ba3ae45da52c3018f60ef32f4fd48ff278cb14b402f9e12a32bf",
})

INPUT_ERROR_CODES = frozenset({"invalid_argument", "out_of_range", "unsupported"})

type JsonObject = dict[str, Any]
type ProgressCallback = Callable[[float], None]
type LogCallback = Callable[[str], None]


class EnhanceOptions(TypedDict, closed=True):
    sample_rate: int
    chunk_size_in_seconds: float
    hop_length_portion: float
    bwe: int | None


class EnhanceStats(TypedDict, closed=True):
    input_samples: int
    output_samples: int
    input_sample_rate: int
    output_sample_rate: int
    latency_ms: float
    backend: str
    device: str
    model_variant: str


class WorkerError(RuntimeError):
    """Base error for speech.cpp worker failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        option: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.option = option


class WorkerStartError(WorkerError):
    """Worker failed during launch or startup handshake."""


class WorkerInputError(WorkerError):
    """Worker rejected request parameters (healthy worker; do not fallback)."""


class WorkerCrashError(WorkerError):
    """Worker exited unexpectedly, corrupted stdout, or returned incomplete samples."""


class WorkerTimeoutError(WorkerError):
    """Worker stalled or exceeded dynamic job deadline."""


class WorkerCancelledError(WorkerError):
    """Enhancement request was cancelled cleanly."""


def resolve_model_path(models_dir: Path, variant: str) -> Path:
    filename = MODEL_FILES.get(variant)
    if filename is None:
        raise WorkerInputError(
            f"Unknown model variant {variant!r}; expected one of: {', '.join(MODEL_FILES)}",
            code="invalid_argument",
            option="model_variant",
        )
    return models_dir.expanduser() / filename


def resolve_speech_binary(app_dir: Path, backend: str) -> tuple[Path, list[Path]]:
    """Return (speech_binary_path, shared_lib_dirs) for the chosen isolated backend."""
    subdir = "vulkan" if backend == "gpu" else "cpu"
    base = app_dir / "native" / subdir
    binary = base / "speech"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise WorkerStartError(f"speech.cpp {subdir} binary missing or not executable: {binary}")
    lib_dirs: list[Path] = []
    for cand in (base, base / "lib"):
        if cand.is_dir() and any(".so" in p.name for p in cand.iterdir()):
            lib_dirs.append(cand)
    return binary, lib_dirs


def _is_vram_oom_text(text: str) -> bool:
    lower = text.casefold()
    return any(
        tok in lower
        for tok in (
            "out of device memory",
            "vk_error_out_of_device_memory",
            "vk_error_device_lost",
            "failed to allocate",
            "bad_alloc",
            "out of memory",
        )
    )


class _ActiveRequest:
    __slots__ = (
        "req_id",
        "out_file",
        "expected_out_samples",
        "progress_cb",
        "stop_sending",
        "done",
        "last_activity",
        "received_samples",
        "terminal_type",
        "terminal_payload",
        "out_buffer",
    )

    def __init__(
        self,
        req_id: str,
        out_file: Any,
        expected_out_samples: int,
        progress_cb: ProgressCallback | None,
    ) -> None:
        self.req_id = req_id
        self.out_file = out_file
        self.expected_out_samples = max(1, expected_out_samples)
        self.progress_cb = progress_cb
        self.stop_sending = threading.Event()
        self.done = threading.Event()
        self.last_activity = time.monotonic()
        self.received_samples = 0
        self.terminal_type: str | None = None
        self.terminal_payload: JsonObject = {}
        self.out_buffer = bytearray()

    def flush_buffer(self) -> None:
        if self.out_buffer:
            self.out_file.write(self.out_buffer.take_bytes())


class _WorkerProcess:
    """Single running speech.cpp worker subprocess with strict generation ownership."""

    def __init__(
        self,
        *,
        generation: int,
        app_dir: Path,
        runtime_dir: Path,
        backend: str,
        model_variant: str,
        model_path: Path,
        target_gpu: JsonObject | None,
        icd_paths: list[str],
        device_arg: str | None,
        threads: int,
        warmup: bool,
        stderr_cb: LogCallback | None = None,
    ) -> None:
        self.generation = generation
        self.app_dir = app_dir
        self.runtime_dir = runtime_dir
        self.backend = backend
        self.model_variant = model_variant
        self.model_path = model_path
        self.target_gpu = target_gpu
        self.icd_paths = list(icd_paths)
        self.device_arg = device_arg
        self.threads = int(threads)
        self.warmup = bool(warmup)
        self._stderr_cb = stderr_cb

        self._lock = threading.RLock()
        self._stdin_lock = threading.Lock()
        self._ready_event = threading.Event()
        self._ready_ok = False
        self._ready_error: JsonObject | None = None
        self._active: _ActiveRequest | None = None
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=64)
        self._staged_files: list[Path] = []
        self._closed = False

        self.proc: subprocess.Popen[bytes] | None = None
        self.protocol_version: int = 0
        self.speech_version: str = ""
        self.model_info: frozendict[str, Any] = frozendict()
        self.defaults: frozendict[str, Any] = frozendict()
        self.device_name: str = ""
        self.actual_backend: str = "vulkan" if backend == "gpu" else "cpu"

        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    @property
    def pid(self) -> int | None:
        proc = self.proc
        return proc.pid if proc is not None and proc.poll() is None else None

    @property
    def alive(self) -> bool:
        proc = self.proc
        return proc is not None and proc.poll() is None and self._ready_ok and not self._closed

    def stderr_summary(self) -> str:
        with self._lock:
            lines = [ln for ln in self._stderr_tail if ln]
        return " | ".join(lines[-8:])

    def start(self) -> None:
        speech_bin, lib_dirs = resolve_speech_binary(self.app_dir, self.backend)
        cmd = [str(speech_bin), "worker", str(self.model_path)]
        if self.backend == "gpu" and self.device_arg:
            cmd.extend(["--device", self.device_arg])
        if self.threads > 0:
            cmd.extend(["--threads", str(self.threads)])
        if not self.warmup:
            cmd.append("--no-warmup")

        env = dict(os.environ)
        env.pop("VK_ICD_FILENAMES", None)
        env.pop("VK_ADD_DRIVER_FILES", None)
        if self.backend == "gpu":
            self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
            vk_files, staged = prepare_vk_driver_files(
                self.icd_paths,
                self.runtime_dir,
                f"gen_{self.generation}_{os.getpid()}",
            )
            self._staged_files = staged
            if vk_files:
                env["VK_DRIVER_FILES"] = vk_files
            else:
                env.pop("VK_DRIVER_FILES", None)
        else:
            env.pop("VK_DRIVER_FILES", None)

        if lib_dirs:
            existing_ld = env.get("LD_LIBRARY_PATH", "")
            prefix = os.pathsep.join(str(d) for d in lib_dirs)
            env["LD_LIBRARY_PATH"] = f"{prefix}{os.pathsep}{existing_ld}" if existing_ld else prefix

        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.app_dir,
                env=env,
                close_fds=True,
            )
        except BaseException as exc:
            self.close(force=True)
            raise WorkerStartError(f"Failed to launch speech worker ({self.backend}): {exc}") from exc

        assert self.proc.stdout is not None and self.proc.stderr is not None
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            name=f"speech_stderr_{self.generation}",
            daemon=True,
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            name=f"speech_stdout_{self.generation}",
            daemon=True,
        )
        self._stderr_thread.start()
        self._stdout_thread.start()

        timeout = STARTUP_WARMUP_TIMEOUT_S if self.warmup else STARTUP_TIMEOUT_S
        if not self._ready_event.wait(timeout=timeout):
            tail = self.stderr_summary()
            self.close(force=True)
            raise WorkerStartError(
                f"speech worker ({self.backend}) did not emit ready within {timeout:g}s"
                + (f": {tail}" if tail else "")
            )

        if not self._ready_ok:
            err = self._ready_error or {}
            code = err.get("code")
            option = err.get("option")
            msg = str(err.get("message") or "worker startup failed")
            rc = self.proc.poll() if self.proc is not None else None
            tail = self.stderr_summary()
            self.close(force=True)
            detail = f"{msg}"
            if rc is not None:
                detail += f" (exit {rc})"
            if tail and tail not in detail:
                detail += f" [{tail}]"
            raise WorkerStartError(detail, code=code, option=option)

        LOG.info(
            "speech worker ready: pid=%s gen=%d backend=%s device=%s model=%s speech=%s",
            self.pid,
            self.generation,
            self.actual_backend,
            self.device_name or "unknown",
            self.model_variant,
            self.speech_version or "unknown",
        )

    def _drain_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            while raw := proc.stderr.readline():
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                with self._lock:
                    self._stderr_tail.append(line)
                if self._stderr_cb is not None:
                    try:
                        self._stderr_cb(line)
                    except Exception:
                        pass
                LOG.debug("speech[%d]: %s", self.generation, line)
        except OSError:
            pass

    def _fail_startup(self, code: str, message: str, option: str | None = None) -> None:
        with self._lock:
            if not self._ready_event.is_set():
                self._ready_ok = False
                self._ready_error = {"code": code, "option": option, "message": message}
                self._ready_event.set()

    def _terminate_active(self, term_type: str, payload: JsonObject) -> None:
        with self._lock:
            req = self._active
            if req is not None and not req.done.is_set():
                try:
                    req.flush_buffer()
                except OSError:
                    pass
                req.terminal_type = term_type
                req.terminal_payload = payload
                req.stop_sending.set()
                req.done.set()

    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            while raw := proc.stdout.readline():
                line = raw.decode("utf-8", errors="strict").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError as exc:
                    err_msg = f"Invalid JSON on worker stdout: {exc}: {line[:200]!r}"
                    self._fail_startup("protocol_error", err_msg)
                    self._terminate_active("protocol_error", {"message": err_msg})
                    return
                if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
                    err_msg = f"Malformed worker stdout message: {line[:200]!r}"
                    self._fail_startup("protocol_error", err_msg)
                    self._terminate_active("protocol_error", {"message": err_msg})
                    return
                if not self._dispatch_message(msg):
                    return
        except UnicodeDecodeError as exc:
            err_msg = f"Non-UTF-8 bytes on worker stdout: {exc}"
            self._fail_startup("protocol_error", err_msg)
            self._terminate_active("protocol_error", {"message": err_msg})
        except OSError as exc:
            err_msg = f"Worker stdout read failed: {exc}"
            self._fail_startup("io_error", err_msg)
            self._terminate_active("eof", {"message": err_msg})
        finally:
            self._fail_startup("eof", "speech worker closed stdout before ready")
            self._terminate_active("eof", {"message": "speech worker exited unexpectedly"})

    def _dispatch_message(self, msg: JsonObject) -> bool:
        mtype = msg["type"]

        if mtype == "ready":
            proto = msg.get("protocol")
            if proto != SPEECH_PROTOCOL_VERSION:
                self._fail_startup(
                    "protocol_mismatch",
                    f"Expected speech worker protocol {SPEECH_PROTOCOL_VERSION}, got {proto!r}",
                )
                return False
            model_raw = msg.get("model") if isinstance(msg.get("model"), dict) else {}
            defaults_raw = msg.get("defaults") if isinstance(msg.get("defaults"), dict) else {}
            device = str(model_raw.get("device") or "")
            if not device and self.target_gpu is not None:
                device = str(self.target_gpu.get("device_name") or "")
            if not device and self.backend == "cpu":
                device = "CPU"
            actual = "cpu" if self.backend == "cpu" or device.casefold() == "cpu" else "vulkan"
            with self._lock:
                self.protocol_version = proto
                self.speech_version = str(msg.get("version") or "")
                self.model_info = frozendict(model_raw)
                self.defaults = frozendict(defaults_raw)
                self.device_name = device
                self.actual_backend = actual
                self._ready_ok = True
                self._ready_event.set()
            return True

        if mtype == "fatal":
            err = msg.get("error") if isinstance(msg.get("error"), dict) else {}
            self._fail_startup(
                str(err.get("code") or "fatal"),
                str(err.get("message") or "worker fatal error"),
                err.get("option"),
            )
            return False

        with self._lock:
            req = self._active
        if req is None:
            return True

        msg_id = msg.get("id")
        if mtype == "error":
            if msg_id is not None and msg_id != req.req_id:
                return True
        elif msg_id != req.req_id:
            return True

        if mtype == "chunk":
            pcm_b64 = msg.get("pcm")
            if not isinstance(pcm_b64, str):
                self._terminate_active("protocol_error", {"message": "chunk missing string pcm"})
                return False
            try:
                pcm_bytes = base64.b64decode(pcm_b64.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError) as exc:
                self._terminate_active("protocol_error", {"message": f"invalid base64 pcm: {exc}"})
                return False
            if len(pcm_bytes) % PCM_BYTES_PER_SAMPLE != 0:
                self._terminate_active(
                    "protocol_error",
                    {"message": f"unaligned s16le chunk length: {len(pcm_bytes)}"},
                )
                return False
            if pcm_bytes:
                req.out_buffer.extend(pcm_bytes)
                req.received_samples += len(pcm_bytes) // PCM_BYTES_PER_SAMPLE
                if len(req.out_buffer) >= OUT_FLUSH_BYTES:
                    req.flush_buffer()
            req.last_activity = time.monotonic()
            if req.progress_cb is not None:
                frac = min(0.99, req.received_samples / req.expected_out_samples)
                try:
                    req.progress_cb(frac)
                except Exception:
                    pass
            return True

        if mtype == "progress":
            req.last_activity = time.monotonic()
            done_val = msg.get("done")
            if req.progress_cb is not None and isinstance(done_val, (int, float)):
                try:
                    req.progress_cb(max(0.0, min(0.99, float(done_val))))
                except Exception:
                    pass
            return True

        if mtype == "end":
            self._terminate_active("end", msg)
            return True

        if mtype == "cancelled":
            self._terminate_active("cancelled", msg)
            return True

        if mtype == "error":
            self._terminate_active("error", msg)
            return True

        return True

    def _send_json_line(self, payload: JsonObject) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise WorkerCrashError("speech worker stdin is closed")
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._stdin_lock:
            if proc.stdin.closed:
                raise WorkerCrashError("speech worker stdin is closed")
            proc.stdin.write(encoded)
            proc.stdin.flush()

    def _try_send_cancel(self, req_id: str) -> bool:
        try:
            self._send_json_line({"type": "cancel", "id": req_id})
            return True
        except (OSError, WorkerError):
            return False

    def enhance(
        self,
        in_path: Path,
        out_path: Path,
        options: EnhanceOptions,
        *,
        job_timeout_seconds: float,
        cancel_event: threading.Event | None = None,
        progress_cb: ProgressCallback | None = None,
    ) -> EnhanceStats:
        in_size = in_path.stat().st_size
        if in_size <= 0 or (in_size % PCM_BYTES_PER_SAMPLE) != 0:
            raise WorkerInputError(
                f"Invalid mono s16le PCM input size ({in_size} bytes): {in_path}",
                code="invalid_argument",
                option="audio",
            )
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerCancelledError("Enhancement cancelled")

        in_samples = in_size // PCM_BYTES_PER_SAMPLE
        in_sr = int(options["sample_rate"])
        bwe_val = options["bwe"]
        out_sr = int(bwe_val) if bwe_val is not None else in_sr
        expected_out_samples = max(1, round(in_samples * out_sr / in_sr))
        chunk_s = float(options["chunk_size_in_seconds"])
        hop_p = float(options["hop_length_portion"])

        req_id = uuid.uuid4().hex
        start_time = time.monotonic()
        cancel_sent = False
        cancel_deadline = 0.0

        with out_path.open("wb") as out_file:
            req = _ActiveRequest(req_id, out_file, expected_out_samples, progress_cb)
            with self._lock:
                if self._active is not None:
                    raise WorkerError("Worker already has an active request")
                self._active = req
            try:
                # Stream mono s16le PCM chunks sequentially; halt immediately on cancel or worker abort.
                seq = 0
                with in_path.open("rb") as in_file:
                    while not req.stop_sending.is_set() and not req.done.is_set():
                        if cancel_event is not None and cancel_event.is_set():
                            req.stop_sending.set()
                            if seq == 0:
                                raise WorkerCancelledError("Enhancement cancelled")
                            if not cancel_sent:
                                self._try_send_cancel(req_id)
                                cancel_sent = True
                                cancel_deadline = time.monotonic() + CANCEL_GRACE_S
                            break
                        raw = in_file.read(STREAM_CHUNK_BYTES)
                        if not raw:
                            break
                        try:
                            self._send_json_line({
                                "type": "chunk",
                                "id": req_id,
                                "seq": seq,
                                "pcm": base64.b64encode(raw).decode("ascii"),
                            })
                        except OSError:
                            # Reader thread will populate exact worker error/EOF state.
                            req.stop_sending.set()
                            break
                        seq += 1
                        req.last_activity = time.monotonic()

                if not req.stop_sending.is_set() and not req.done.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        req.stop_sending.set()
                        if seq == 0:
                            raise WorkerCancelledError("Enhancement cancelled")
                        self._try_send_cancel(req_id)
                        cancel_sent = True
                        cancel_deadline = time.monotonic() + CANCEL_GRACE_S
                    else:
                        enhance_msg: JsonObject = {
                            "type": "enhance",
                            "id": req_id,
                            "sample_rate": in_sr,
                            "chunk_size_in_seconds": chunk_s,
                            "hop_length_portion": hop_p,
                        }
                        if bwe_val is not None:
                            enhance_msg["bwe"] = int(bwe_val)
                        try:
                            self._send_json_line(enhance_msg)
                        except OSError:
                            req.stop_sending.set()
                        req.last_activity = time.monotonic()

                inactivity_limit = (
                    max(90.0, chunk_s * 15.0)
                    if self.actual_backend == "vulkan"
                    else max(240.0, chunk_s * 90.0)
                )
                in_duration_s = in_samples / in_sr
                factor = 4.0 if self.actual_backend == "vulkan" else 30.0
                overall_limit = max(float(job_timeout_seconds), in_duration_s * factor + 60.0)

                while not req.done.wait(timeout=0.1):
                    now = time.monotonic()
                    if cancel_event is not None and cancel_event.is_set() and not cancel_sent:
                        req.stop_sending.set()
                        self._try_send_cancel(req_id)
                        cancel_sent = True
                        cancel_deadline = now + CANCEL_GRACE_S
                    if cancel_sent and now >= cancel_deadline:
                        self.close(force=True)
                        raise WorkerCancelledError("Enhancement cancelled (worker terminated)")
                    if now - req.last_activity >= inactivity_limit:
                        tail = self.stderr_summary()
                        self.close(force=True)
                        raise WorkerTimeoutError(
                            f"speech worker stalled for {inactivity_limit:g}s"
                            + (f" [{tail}]" if tail else "")
                        )
                    if now - start_time >= overall_limit:
                        tail = self.stderr_summary()
                        self.close(force=True)
                        raise WorkerTimeoutError(
                            f"speech worker exceeded deadline ({overall_limit:g}s)"
                            + (f" [{tail}]" if tail else "")
                        )

                req.flush_buffer()
                out_file.flush()

                term = req.terminal_type
                payload = req.terminal_payload
                if term == "cancelled":
                    raise WorkerCancelledError("Enhancement cancelled")
                if term == "error":
                    err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                    code = str(err.get("code") or "worker_error")
                    opt = err.get("option")
                    msg = str(err.get("message") or payload.get("message") or "worker error")
                    if code in INPUT_ERROR_CODES:
                        raise WorkerInputError(msg, code=code, option=opt)
                    tail = self.stderr_summary()
                    detail = f"{msg} [{tail}]" if tail and tail not in msg else msg
                    raise WorkerError(detail, code=code, option=opt)
                if term != "end":
                    tail = self.stderr_summary()
                    msg = str(payload.get("message") or f"worker terminated ({term})")
                    raise WorkerCrashError(f"{msg} [{tail}]" if tail else msg)

                end_samples = payload.get("samples")
                if not isinstance(end_samples, int) or end_samples != req.received_samples:
                    raise WorkerCrashError(
                        f"Output sample count mismatch: received {req.received_samples}, "
                        f"worker reported {end_samples!r}"
                    )
                stop_reason = str(payload.get("stop") or "")
                if stop_reason and stop_reason != "complete":
                    LOG.warning("Unexpected speech worker stop reason: %s", stop_reason)

                if progress_cb is not None:
                    try:
                        progress_cb(1.0)
                    except Exception:
                        pass

                return {
                    "input_samples": in_samples,
                    "output_samples": req.received_samples,
                    "input_sample_rate": in_sr,
                    "output_sample_rate": out_sr,
                    "latency_ms": round((time.monotonic() - start_time) * 1000.0, 1),
                    "backend": self.actual_backend,
                    "device": self.device_name,
                    "model_variant": self.model_variant,
                }
            finally:
                with self._lock:
                    if self._active is req:
                        self._active = None

    def close(self, *, force: bool = False) -> None:
        with self._lock:
            if self._closed and self.proc is None and not self._staged_files:
                return
            self._closed = True
            proc = self.proc
            staged = list(self._staged_files)
            self._staged_files.clear()

        if proc is not None:
            # Close stdin first so speech worker can perform clean EOF shutdown (exit 0).
            if proc.stdin is not None:
                try:
                    with self._stdin_lock:
                        if not proc.stdin.closed:
                            proc.stdin.close()
                except OSError:
                    pass
            if force and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.5 if force else 5.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except (subprocess.TimeoutExpired, OSError):
                        try:
                            proc.kill()
                            proc.wait(timeout=3.0)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
            else:
                try:
                    proc.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass

            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)

        # Unlink generation-owned staged manifests ONLY after proc.wait() finishes reaping.
        for path in staged:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

        with self._lock:
            self.proc = None
            self._ready_ok = False


class WorkerManager:
    """Manages warm speech.cpp worker residency, model switches, and auto fallback."""

    def __init__(
        self,
        config: JsonObject,
        app_dir: Path,
        runtime_dir: Path,
        *,
        stderr_cb: LogCallback | None = None,
    ) -> None:
        self.config = dict(config)
        self.app_dir = app_dir
        self.runtime_dir = runtime_dir
        self._stderr_cb = stderr_cb
        self._lock = threading.RLock()
        self._worker: _WorkerProcess | None = None
        self._gen = 0

        self.backend = "cpu"
        self.actual_backend = "cpu"
        self.target_gpu: JsonObject | None = None
        self.target_icds: list[str] = []
        self.target_reason = ""
        self.fallback_reason = ""
        self.device_name = ""
        self.loaded_model_variant: str | None = None
        self.refresh_target()

    def refresh_target(self) -> None:
        with self._lock:
            gpus = detect_gpus()
            eff_backend, target_gpu, icds, reason = resolve_worker_target(self.config, gpus=gpus)
            self.backend = eff_backend
            self.actual_backend = "vulkan" if eff_backend == "gpu" else "cpu"
            self.target_gpu = target_gpu
            self.target_icds = icds
            self.target_reason = reason
            self.fallback_reason = "" if eff_backend == "gpu" else (
                reason if str(self.config.get("backend", "auto")).casefold() == "auto" else ""
            )

    @property
    def pid(self) -> int | None:
        with self._lock:
            return self._worker.pid if self._worker is not None else None

    @property
    def ready(self) -> bool:
        with self._lock:
            return bool(self._worker is not None and self._worker.alive)

    def status_info(self) -> JsonObject:
        with self._lock:
            w = self._worker
            target_gpu = self.target_gpu or {}
            resolved_device = (
                (w.device_name if w and w.alive else "")
                or self.device_name
                or target_gpu.get("device_name")
                or ("CPU" if self.backend == "cpu" else "auto")
            )
            return {
                "worker_pid": w.pid if w is not None else None,
                "worker_ready": bool(w is not None and w.alive),
                "hardware": self.backend,
                "backend": w.actual_backend if w and w.alive else self.actual_backend,
                "device": w.device_name if w and w.alive else self.device_name,
                "resolved_backend": self.backend,
                "resolved_gpu": target_gpu.get("pci_id"),
                "resolved_device": resolved_device,
                "target_reason": self.target_reason,
                "fallback_reason": self.fallback_reason,
                "loaded_model_variant": w.model_variant if w and w.alive else None,
                "speech_version": w.speech_version if w and w.alive else "",
                "protocol_version": w.protocol_version if w and w.alive else 0,
            }

    def update_config(self, new_config: JsonObject, *, force_stop: bool = False) -> bool:
        """Apply updated config; stops warm worker if worker-affecting keys changed."""
        with self._lock:
            worker_keys = (
                "backend",
                "gpu_device",
                "model_variant",
                "models_dir",
                "threads",
                "warmup",
            )
            changed = force_stop or any(self.config.get(k) != new_config.get(k) for k in worker_keys)
            self.config = dict(new_config)
            evicted = False
            if changed:
                evicted = self.pid is not None
                self.stop()
                self.refresh_target()
            return evicted

    def stop(self, *, force: bool = False) -> None:
        with self._lock:
            worker = self._worker
            self._worker = None
            self.loaded_model_variant = None
            self.device_name = ""
        if worker is not None:
            worker.close(force=force)

    def _build_candidates(self) -> list[tuple[str, JsonObject | None, list[str], str | None]]:
        pref = str(self.config.get("backend", "auto") or "auto").strip().casefold()
        gpus = detect_gpus()
        eff_backend, target_gpu, icds, reason = resolve_worker_target(self.config, gpus=gpus)
        self.backend = eff_backend
        self.target_gpu = target_gpu
        self.target_icds = icds
        self.target_reason = reason

        if eff_backend == "cpu":
            return [("cpu", None, [], None)]

        if target_gpu is None:
            if pref == "gpu":
                raise WorkerStartError(reason or "No Vulkan-capable GPU detected")
            return [("cpu", None, [], None)]

        def _device_arg_for(card: JsonObject) -> str | None:
            if is_same_vendor_multi_gpu(gpus, card):
                return f"Vulkan{same_vendor_ordinal(gpus, card)}"
            return None

        candidates: list[tuple[str, JsonObject | None, list[str], str | None]] = [
            ("gpu", target_gpu, icds, _device_arg_for(target_gpu)),
        ]
        if pref == "auto":
            for alt in ordered_fallback_gpus(gpus, exclude_pci=target_gpu["pci_id"]):
                alt_icds = list(alt.get("icd_paths") or ())
                if alt_icds:
                    candidates.append(("gpu", alt, alt_icds, _device_arg_for(alt)))
            candidates.append(("cpu", None, [], None))
        return candidates

    def _spawn_candidate(
        self,
        *,
        backend: str,
        target_gpu: JsonObject | None,
        icd_paths: list[str],
        device_arg: str | None,
        model_variant: str,
        model_path: Path,
    ) -> _WorkerProcess:
        threads = int(self.config.get("threads", 0) or 0)
        warmup = bool(self.config.get("warmup", False))

        def _launch(dev_arg: str | None) -> _WorkerProcess:
            with self._lock:
                self._gen += 1
                gen = self._gen
            proc = _WorkerProcess(
                generation=gen,
                app_dir=self.app_dir,
                runtime_dir=self.runtime_dir,
                backend=backend,
                model_variant=model_variant,
                model_path=model_path,
                target_gpu=target_gpu,
                icd_paths=icd_paths,
                device_arg=dev_arg,
                threads=threads,
                warmup=warmup,
                stderr_cb=self._stderr_cb,
            )
            proc.start()
            return proc

        try:
            return _launch(device_arg)
        except WorkerStartError as exc:
            if device_arg is not None and "(exit 2)" in str(exc):
                LOG.warning(
                    "speech worker rejected --device %s; retrying with ICD-scoped default device",
                    device_arg,
                )
                return _launch(None)
            raise

    def enhance_pcm_file(
        self,
        in_path: Path,
        out_path: Path,
        options: EnhanceOptions,
        *,
        model_variant: str | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: ProgressCallback | None = None,
    ) -> EnhanceStats:
        variant = str(model_variant or self.config.get("model_variant") or "re-use").strip()
        models_dir = Path(str(self.config.get("models_dir", "~/.local/share/dusky_enhance/models"))).expanduser()
        model_path = resolve_model_path(models_dir, variant)
        if not model_path.is_file():
            raise WorkerInputError(
                f"Model file not found for variant {variant!r}: {model_path}",
                code="model_file",
                option="model_variant",
            )

        job_timeout = float(self.config.get("job_timeout_seconds", 180.0))
        pref = str(self.config.get("backend", "auto") or "auto").strip().casefold()

        # Fast path: reuse an already-warm worker if model variant matches.
        with self._lock:
            warm = self._worker
            if warm is not None and (not warm.alive or warm.model_variant != variant):
                self._worker = None
                self.loaded_model_variant = None
                self.device_name = ""
            else:
                warm = None
        if warm is not None:
            warm.close()

        with self._lock:
            active_worker = self._worker

        if active_worker is not None and active_worker.alive and active_worker.model_variant == variant:
            try:
                return active_worker.enhance(
                    in_path,
                    out_path,
                    options,
                    job_timeout_seconds=job_timeout,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                )
            except (WorkerCancelledError, WorkerInputError):
                raise
            except WorkerError as exc:
                LOG.warning("Warm worker failed mid-job; recycling: %s", exc)
                self.stop(force=True)
                if pref == "gpu":
                    raise self._enrich_gpu_error(exc, options) from exc

        candidates = self._build_candidates()
        last_exc: WorkerError | None = None

        for idx, (cand_backend, cand_gpu, cand_icds, cand_dev_arg) in enumerate(candidates):
            if cancel_event is not None and cancel_event.is_set():
                raise WorkerCancelledError("Enhancement cancelled")
            try:
                worker = self._spawn_candidate(
                    backend=cand_backend,
                    target_gpu=cand_gpu,
                    icd_paths=cand_icds,
                    device_arg=cand_dev_arg,
                    model_variant=variant,
                    model_path=model_path,
                )
                with self._lock:
                    self._worker = worker
                    self.backend = cand_backend
                    self.actual_backend = worker.actual_backend
                    self.target_gpu = cand_gpu
                    self.target_icds = cand_icds
                    self.device_name = worker.device_name
                    self.loaded_model_variant = variant
                    if idx > 0 and last_exc is not None:
                        self.fallback_reason = str(last_exc)
                return worker.enhance(
                    in_path,
                    out_path,
                    options,
                    job_timeout_seconds=job_timeout,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                )
            except (WorkerCancelledError, WorkerInputError):
                raise
            except WorkerError as exc:
                last_exc = exc
                self.stop(force=True)
                has_more = idx + 1 < len(candidates)
                if has_more:
                    next_backend = candidates[idx + 1][0]
                    LOG.warning(
                        "Worker candidate %s failed (%s); falling back to %s",
                        cand_gpu["device_name"] if cand_gpu else cand_backend,
                        exc,
                        next_backend,
                    )
                    continue
                if pref == "gpu":
                    raise self._enrich_gpu_error(exc, options) from exc
                raise

        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _enrich_gpu_error(exc: WorkerError, options: EnhanceOptions) -> WorkerError:
        text = str(exc)
        sr = options["bwe"] if options["bwe"] is not None else options["sample_rate"]
        chunk_s = options["chunk_size_in_seconds"]
        if _is_vram_oom_text(text) or (sr >= 44100 and chunk_s > 5.0):
            hint = (
                f" (hint: Vulkan VRAM scales with sample rate and chunk_size_in_seconds; "
                f"try --chunk-seconds 2.5 or --backend cpu; current rate={sr} Hz, chunk={chunk_s:g}s)"
            )
            return type(exc)(text + hint, code=exc.code, option=exc.option)
        return exc

    def self_test(
        self,
        *,
        backend: str,
        model_variant: str | None = None,
        gpu_device: str | None = None,
        duration_s: float = 1.0,
        sample_rate: int = 16000,
    ) -> JsonObject:
        """Run an isolated synthetic PCM round-trip self-test without mutating live worker state."""
        import math
        import struct

        test_cfg = dict(self.config)
        test_cfg["backend"] = backend
        if gpu_device is not None:
            test_cfg["gpu_device"] = gpu_device
        if model_variant is not None:
            test_cfg["model_variant"] = model_variant

        variant = str(test_cfg.get("model_variant") or "re-use")
        models_dir = Path(str(test_cfg.get("models_dir", "~/.local/share/dusky_enhance/models"))).expanduser()
        model_path = resolve_model_path(models_dir, variant)
        if not model_path.is_file():
            raise WorkerStartError(f"Model file missing: {model_path}")

        gpus = detect_gpus()
        eff_backend, target_gpu, icds, reason = resolve_worker_target(test_cfg, gpus=gpus)
        if backend == "gpu" and (eff_backend != "gpu" or target_gpu is None):
            raise WorkerStartError(reason or "No Vulkan GPU available for self-test")

        dev_arg = (
            f"Vulkan{same_vendor_ordinal(gpus, target_gpu)}"
            if eff_backend == "gpu" and target_gpu is not None and is_same_vendor_multi_gpu(gpus, target_gpu)
            else None
        )

        n_samples = max(1600, int(round(duration_s * sample_rate)))
        pcm = bytearray(n_samples * PCM_BYTES_PER_SAMPLE)
        for i in range(n_samples):
            val = int(round(0.2 * 32767.0 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)))
            struct.pack_into("<h", pcm, i * 2, val)

        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
        with tempfile.TemporaryDirectory(prefix="selftest_", dir=self.runtime_dir) as tmpdir:
            tmp = Path(tmpdir)
            in_pcm = tmp / "in.pcm"
            out_pcm = tmp / "out.pcm"
            in_pcm.write_bytes(pcm.take_bytes())

            worker = _WorkerProcess(
                generation=900_000 + (os.getpid() % 90_000),
                app_dir=self.app_dir,
                runtime_dir=self.runtime_dir,
                backend=eff_backend,
                model_variant=variant,
                model_path=model_path,
                target_gpu=target_gpu,
                icd_paths=icds,
                device_arg=dev_arg,
                threads=int(test_cfg.get("threads", 0) or 0),
                warmup=False,
                stderr_cb=self._stderr_cb,
            )
            try:
                worker.start()
                opts: EnhanceOptions = {
                    "sample_rate": sample_rate,
                    "chunk_size_in_seconds": float(test_cfg.get("chunk_size_in_seconds", 5.0)),
                    "hop_length_portion": float(test_cfg.get("hop_length_portion", 0.5)),
                    "bwe": None,
                }
                stats = worker.enhance(in_pcm, out_pcm, opts, job_timeout_seconds=180.0)
                return {
                    "ok": True,
                    "backend": stats["backend"],
                    "device": stats["device"],
                    "pci_id": target_gpu["pci_id"] if target_gpu else None,
                    "model_variant": variant,
                    "speech_version": worker.speech_version,
                    "protocol": worker.protocol_version,
                    "input_samples": stats["input_samples"],
                    "output_samples": stats["output_samples"],
                    "latency_ms": stats["latency_ms"],
                }
            finally:
                worker.close()
