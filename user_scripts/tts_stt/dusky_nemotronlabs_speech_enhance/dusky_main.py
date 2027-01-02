#!/usr/bin/env python3
"""On-demand self-exiting daemon for Dusky NemotronLabs RE-USE speech enhancement.

Runs purely on GIL-enabled CPython 3.15+ stdlib with zero GPU library imports.
Keeps speech.cpp warm during a configurable grace window, then evicts VRAM and
exits completely so discrete GPUs return to PCI D3 sleep.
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
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from dusky_hardware import (
    cleanup_vk_driver_dir,
    default_state_dir,
    gpu_runtime_status,
    normalize_gpu_device_pref,
)
from dusky_media import ItemResult, MediaError, PlannedItem, enhance_media_item, plan_batch
from dusky_worker import (
    MODEL_FILES,
    WorkerCancelledError,
    WorkerError,
    WorkerManager,
    resolve_model_path,
)

MIN_PYTHON = (3, 15)
SCHEMA_VERSION = 1
MAX_PACKET = 65536
STARTUP_IDLE_SECONDS = 15.0

if sys.version_info < MIN_PYTHON:
    raise SystemExit("Dusky Enhance requires CPython 3.15+")
_gil = getattr(sys, "_is_gil_enabled", None)
if _gil is None or not _gil():
    raise SystemExit("Dusky Enhance requires GIL-enabled CPython 3.15+")

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s dusky_enhance[%(process)d]: %(message)s",
)
LOG = logging.getLogger("dusky_enhance")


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

APP_DIR = Path(os.environ.get("DUSKY_ENHANCE_APP_DIR", Path(__file__).resolve().parent)).expanduser()
CONFIG_PATH = Path(os.environ.get("DUSKY_ENHANCE_CONFIG", APP_DIR / "config.json")).expanduser()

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
    "libglx_nvidia",
    "libdrm",
    "libegl",
    "libgles",
)

DEFAULT_CONFIG: frozendict[str, Any] = frozendict({
    "schema_version": SCHEMA_VERSION,
    "backend": "auto",
    "gpu_device": "auto",
    "model_variant": "re-use",
    "models_dir": "~/.local/share/dusky_enhance/models",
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
    "state_dir": str(default_state_dir()),
    "notifications": True,
    "capture_target": "",
    "auto_play": False,
})


def gpu_maps() -> list[str]:
    try:
        text = Path("/proc/self/maps").read_text(encoding="utf-8", errors="replace").casefold()
    except OSError:
        return []
    return sorted({tok for tok in GPU_MAP_TOKENS if tok in text})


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


def validate_config(raw: Any) -> JsonObject:
    if not isinstance(raw, dict):
        raise RuntimeError("config.json must contain a JSON object")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise RuntimeError(f"config schema_version must be {SCHEMA_VERSION}")

    cfg: JsonObject = dict(DEFAULT_CONFIG)
    for key in DEFAULT_CONFIG:
        if key in raw and raw[key] is not None:
            cfg[key] = raw[key]

    backend = str(cfg["backend"]).strip().casefold()
    if backend not in ("auto", "gpu", "cpu"):
        raise RuntimeError("backend must be auto, gpu, or cpu")
    cfg["backend"] = backend

    cfg["gpu_device"] = normalize_gpu_device_pref(cfg.get("gpu_device")) or "auto"

    variant = str(cfg["model_variant"]).strip()
    if variant not in MODEL_FILES:
        raise RuntimeError(f"model_variant must be one of: {', '.join(MODEL_FILES)}")
    cfg["model_variant"] = variant

    cfg["models_dir"] = str(cfg["models_dir"]).strip() or str(DEFAULT_CONFIG["models_dir"])
    cfg["state_dir"] = str(cfg["state_dir"]).strip() or str(DEFAULT_CONFIG["state_dir"])

    chunk_s = float(cfg["chunk_size_in_seconds"])
    if not math.isfinite(chunk_s) or not (0.5 <= chunk_s <= 3600.0):
        raise RuntimeError("chunk_size_in_seconds must be between 0.5 and 3600.0")
    cfg["chunk_size_in_seconds"] = chunk_s

    hop_p = float(cfg["hop_length_portion"])
    if not math.isfinite(hop_p) or not (0.1 <= hop_p <= 1.0):
        raise RuntimeError("hop_length_portion must be between 0.1 and 1.0")
    cfg["hop_length_portion"] = hop_p

    bwe_hz = int(cfg["bwe_hz"])
    if bwe_hz != 0 and not (8000 <= bwe_hz <= 48000):
        raise RuntimeError("bwe_hz must be 0 or between 8000 and 48000")
    cfg["bwe_hz"] = bwe_hz

    channel_mode = str(cfg["channel_mode"]).strip().casefold()
    if channel_mode not in ("preserve", "mono"):
        raise RuntimeError("channel_mode must be preserve or mono")
    cfg["channel_mode"] = channel_mode

    output_format = str(cfg["output_format"]).strip().casefold()
    if output_format not in ("flac", "wav", "match"):
        raise RuntimeError("output_format must be flac, wav, or match")
    cfg["output_format"] = output_format

    output_suffix = str(cfg["output_suffix"])
    if not output_suffix or "/" in output_suffix or "\x00" in output_suffix:
        raise RuntimeError("output_suffix must be non-empty and contain no '/'")
    cfg["output_suffix"] = output_suffix

    threads = int(cfg["threads"])
    if not (0 <= threads <= 128):
        raise RuntimeError("threads must be between 0 and 128")
    cfg["threads"] = threads

    idle_timeout = int(cfg["idle_timeout_seconds"])
    if not (0 <= idle_timeout <= 600):
        raise RuntimeError("idle_timeout_seconds must be between 0 and 600")
    cfg["idle_timeout_seconds"] = idle_timeout

    job_timeout = int(cfg["job_timeout_seconds"])
    if not (30 <= job_timeout <= 7200):
        raise RuntimeError("job_timeout_seconds must be between 30 and 7200")
    cfg["job_timeout_seconds"] = job_timeout

    cfg["overwrite"] = bool(cfg["overwrite"])
    cfg["warmup"] = bool(cfg["warmup"])
    cfg["notifications"] = bool(cfg["notifications"])
    cfg["auto_play"] = bool(cfg["auto_play"])
    cfg["capture_target"] = str(cfg.get("capture_target") or "").strip()
    return cfg


def load_validated_config(config_path: Path) -> JsonObject:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    return validate_config(raw)


def _validate_overrides(overrides: Any) -> JsonObject:
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise RuntimeError("overrides must be a JSON object")
    clean: JsonObject = {}
    if "model_variant" in overrides and overrides["model_variant"] is not None:
        variant = str(overrides["model_variant"]).strip()
        if variant not in MODEL_FILES:
            raise RuntimeError(f"model_variant must be one of: {', '.join(MODEL_FILES)}")
        clean["model_variant"] = variant
    if "chunk_size_in_seconds" in overrides and overrides["chunk_size_in_seconds"] is not None:
        val = float(overrides["chunk_size_in_seconds"])
        if not math.isfinite(val) or not (0.5 <= val <= 3600.0):
            raise RuntimeError("chunk_size_in_seconds must be between 0.5 and 3600.0")
        clean["chunk_size_in_seconds"] = val
    if "hop_length_portion" in overrides and overrides["hop_length_portion"] is not None:
        val = float(overrides["hop_length_portion"])
        if not math.isfinite(val) or not (0.1 <= val <= 1.0):
            raise RuntimeError("hop_length_portion must be between 0.1 and 1.0")
        clean["hop_length_portion"] = val
    if "bwe_hz" in overrides and overrides["bwe_hz"] is not None:
        val = int(overrides["bwe_hz"])
        if val != 0 and not (8000 <= val <= 48000):
            raise RuntimeError("bwe_hz must be 0 or between 8000 and 48000")
        clean["bwe_hz"] = val
    if "channel_mode" in overrides and overrides["channel_mode"] is not None:
        val = str(overrides["channel_mode"]).strip().casefold()
        if val not in ("preserve", "mono"):
            raise RuntimeError("channel_mode must be preserve or mono")
        clean["channel_mode"] = val
    if "output_format" in overrides and overrides["output_format"] is not None:
        val = str(overrides["output_format"]).strip().casefold()
        if val not in ("flac", "wav", "match"):
            raise RuntimeError("output_format must be flac, wav, or match")
        clean["output_format"] = val
    if "output_suffix" in overrides and overrides["output_suffix"] is not None:
        val = str(overrides["output_suffix"])
        if not val or "/" in val or "\x00" in val:
            raise RuntimeError("output_suffix must be non-empty and contain no '/'")
        clean["output_suffix"] = val
    if "overwrite" in overrides and overrides["overwrite"] is not None:
        clean["overwrite"] = bool(overrides["overwrite"])
    if "recursive" in overrides and overrides["recursive"] is not None:
        clean["recursive"] = bool(overrides["recursive"])
    return clean


class _QueuedJob:
    __slots__ = (
        "job_id",
        "items",
        "overrides",
        "notify",
        "source",
        "cancel_event",
        "started_at",
        "completed_items",
        "current_file",
        "current_progress",
    )

    def __init__(
        self,
        job_id: str,
        items: list[PlannedItem],
        overrides: JsonObject,
        *,
        notify: bool,
        source: str,
    ) -> None:
        self.job_id = job_id
        self.items = items
        self.overrides = overrides
        self.notify = notify
        self.source = source
        self.cancel_event = threading.Event()
        self.started_at = 0.0
        self.completed_items = 0
        self.current_file = ""
        self.current_progress = 0.0


class DuskyEnhanceDaemon:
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
    def _rss_kib() -> int:
        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        except OSError:
            pass
        return 0

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config = load_validated_config(config_path)
        self._config_stamp = self._read_config_stamp(config_path)
        self.idle_timeout = float(self.config["idle_timeout_seconds"])

        rt = os.environ.get("XDG_RUNTIME_DIR")
        if not rt:
            raise RuntimeError("XDG_RUNTIME_DIR unset")
        self.runtime_dir = Path(rt) / "dusky_enhance"
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
        os.chmod(self.runtime_dir, 0o700)
        self.control_path = self.runtime_dir / "control.sock"

        lock_fd = os.open(
            self.runtime_dir / "instance.lock",
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC,
            0o600,
        )
        self._instance_lock = os.fdopen(lock_fd, "r+b")
        try:
            fcntl.flock(self._instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._instance_lock.close()
            raise RuntimeError("An enhancement daemon process is already running")
        self._instance_lock.seek(0)
        self._instance_lock.truncate(0)
        self._instance_lock.write(f"{os.getpid()}\n".encode("ascii"))
        self._instance_lock.flush()

        # Sweep any orphaned staged vk_icd manifests from a previous unclean exit.
        cleanup_vk_driver_dir(self.runtime_dir)

        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._stop = threading.Event()
        self.state = "idle"
        self._queue: collections.deque[_QueuedJob] = collections.deque()
        self._active_job: _QueuedJob | None = None
        self._start_time = time.monotonic()
        self._grace_deadline: float | None = None
        self._jobs_completed = 0

        self.worker = WorkerManager(self.config, APP_DIR, self.runtime_dir)
        self._listener = self._bind_socket()
        self._job_thread = threading.Thread(
            target=self._job_loop,
            name="dusky_enhance_jobs",
            daemon=True,
        )
        self._job_thread.start()

    def _bind_socket(self) -> socket.socket:
        self.control_path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC)
        sock.bind(str(self.control_path))
        sock.listen(16)
        sock.setblocking(False)
        return sock

    def _is_busy_locked(self) -> bool:
        return self.state != "idle" or self._active_job is not None or bool(self._queue)

    def _notify(self, title: str, body: str, *, urgency: str = "normal") -> None:
        if not self.config.get("notifications", True):
            return
        try:
            subprocess.run(
                [
                    "notify-send",
                    "-a",
                    "Dusky Enhance",
                    "-u",
                    urgency,
                    "-t",
                    "4000",
                    "-h",
                    "string:x-canonical-private-synchronous:dusky_enhance",
                    "--",
                    title,
                    html.escape(body[:220]),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5.0,
                close_fds=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("Notification failed: %s", exc)

    def refresh_config_if_stale(self, *, force: bool = False) -> tuple[bool, bool]:
        with self._lock:
            if self._is_busy_locked():
                return False, False
            new_stamp = self._read_config_stamp(self.config_path)
            if new_stamp is None:
                return False, False
            if not force and self._config_stamp is not None and new_stamp == self._config_stamp:
                return False, False
            new_cfg = load_validated_config(self.config_path)
            changed = new_cfg != self.config or new_stamp != self._config_stamp
            self._config_stamp = new_stamp
            self.config = new_cfg
            self.idle_timeout = float(new_cfg["idle_timeout_seconds"])
            if self._grace_deadline is not None:
                if self.idle_timeout == 0:
                    self._grace_deadline = time.monotonic()
                else:
                    self._grace_deadline = min(self._grace_deadline, time.monotonic() + self.idle_timeout)
            evicted = self.worker.update_config(new_cfg)
            return changed, evicted

    def status(self) -> JsonObject:
        with self._lock:
            job = self._active_job
            state = self.state
            grace_remaining = 0.0
            if state == "idle" and self._grace_deadline is not None:
                grace_remaining = round(max(0.0, self._grace_deadline - time.monotonic()), 1)
            worker_info = self.worker.status_info()
            progress = 0.0
            if job is not None and job.items:
                progress = round(
                    min(1.0, (job.completed_items + job.current_progress) / len(job.items)),
                    3,
                )
            return {
                "ok": True,
                "state": state,
                "running": True,
                "pid": os.getpid(),
                **worker_info,
                "backend_preference": self.config.get("backend", "auto"),
                "gpu_device": self.config.get("gpu_device", "auto"),
                "model_variant": self.config.get("model_variant", "re-use"),
                "active_job": job.job_id if job is not None else None,
                "queued_jobs": len(self._queue),
                "current_file": job.current_file if job is not None else "",
                "completed_items": job.completed_items if job is not None else 0,
                "total_items": len(job.items) if job is not None else 0,
                "progress": progress,
                "elapsed_seconds": (
                    round(time.monotonic() - job.started_at, 1)
                    if job is not None and job.started_at > 0
                    else 0.0
                ),
                "uptime_seconds": round(time.monotonic() - self._start_time, 1),
                "idle_timeout_seconds": self.idle_timeout,
                "grace_remaining_seconds": grace_remaining,
                "gpu_runtime_status": gpu_runtime_status(),
                "rss_kib": self._rss_kib(),
                "gpu_maps": gpu_maps(),
            }

    def _maybe_self_stop_locked(self) -> None:
        if not self._is_busy_locked() and self.state != "stopping":
            self.state = "stopping"
            self._stop.set()
            self._cv.notify_all()

    def _check_idle_expiry(self) -> None:
        with self._lock:
            if self._is_busy_locked() or self._stop.is_set():
                return
            now = time.monotonic()
            if self._grace_deadline is not None:
                if now >= self._grace_deadline:
                    LOG.info("Warm grace period expired; evicting speech worker and exiting.")
                    self._grace_deadline = None
                    self._maybe_self_stop_locked()
            elif self._jobs_completed == 0 and now - self._start_time >= STARTUP_IDLE_SECONDS:
                self._maybe_self_stop_locked()

    def _write_job_receipt(self, job_id: str, receipt: JsonObject) -> None:
        state_dir = Path(str(self.config["state_dir"])).expanduser()
        jobs_dir = state_dir / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
        atomic_write_text(jobs_dir / f"{job_id}.json", json.dumps(receipt, indent=2) + "\n")

    def _read_and_unlink_manifest(self, manifest_raw: str) -> JsonObject:
        manifest = Path(manifest_raw).expanduser()
        resolved = Path(os.path.realpath(manifest, strict=os.path.ALLOW_MISSING))
        rt_resolved = Path(os.path.realpath(self.runtime_dir))
        if rt_resolved not in resolved.parents:
            raise RuntimeError("manifest_path must reside inside runtime directory")
        try:
            data = json.loads(resolved.read_text(encoding="utf-8"))
        finally:
            try:
                resolved.unlink(missing_ok=True)
            except OSError:
                pass
        if not isinstance(data, dict):
            raise RuntimeError("manifest payload must be a JSON object")
        return data

    def _job_loop(self) -> None:
        while True:
            with self._lock:
                while not self._queue and not self._stop.is_set():
                    self._cv.wait(timeout=0.5)
                if self._stop.is_set():
                    while self._queue:
                        dropped = self._queue.popleft()
                        self._write_cancelled_receipt(dropped)
                    return
                job = self._queue.popleft()
                self._active_job = job
                self.state = "enhancing"
                self._grace_deadline = None
                job.started_at = time.monotonic()

            self._execute_job(job)

    def _write_cancelled_receipt(self, job: _QueuedJob) -> None:
        receipt: JsonObject = {
            "ok": False,
            "job": job.job_id,
            "state": "cancelled",
            "backend": self.worker.actual_backend,
            "device": self.worker.device_name,
            "model_variant": str(job.overrides.get("model_variant") or self.config["model_variant"]),
            "elapsed_seconds": 0.0,
            "total": len(job.items),
            "succeeded": 0,
            "skipped": 0,
            "failed": 0,
            "cancelled": len(job.items),
            "error": "Job cancelled",
            "results": [],
        }
        try:
            self._write_job_receipt(job.job_id, receipt)
        except OSError as exc:
            LOG.error("Failed writing cancelled receipt for %s: %s", job.job_id, exc)

    def _execute_job(self, job: _QueuedJob) -> None:
        results: list[ItemResult] = []
        succeeded = 0
        skipped = 0
        failed = 0
        cancelled_count = 0
        first_error: str | None = None
        last_backend = self.worker.actual_backend
        last_device = self.worker.device_name
        model_variant = str(job.overrides.get("model_variant") or self.config["model_variant"])
        any_fatal_worker_err = False

        for idx, item in enumerate(job.items):
            if job.cancel_event.is_set() or self._stop.is_set():
                cancelled_count += len(job.items) - idx
                break

            with self._lock:
                job.current_file = Path(item["input_path"]).name
                job.current_progress = 0.0

            def _on_progress(frac: float) -> None:
                with self._lock:
                    job.current_progress = max(0.0, min(1.0, float(frac)))

            try:
                res = enhance_media_item(
                    item,
                    self.worker,
                    self.config,
                    job.overrides,
                    cancel_event=job.cancel_event,
                    progress_cb=_on_progress,
                )
            except WorkerCancelledError as exc:
                cancelled_count += len(job.items) - idx
                first_error = first_error or str(exc)
                break
            except (MediaError, WorkerError, OSError, ValueError) as exc:
                if isinstance(exc, WorkerError):
                    any_fatal_worker_err = True
                err_text = str(exc)
                first_error = first_error or err_text
                LOG.error("Enhancement failed for %s: %s", item["input_path"], err_text)
                res = {
                    "ok": False,
                    "status": "failed",
                    "input_path": item["input_path"],
                    "output_path": item["output_path"],
                    "error": err_text,
                    "channels_in": 0,
                    "channels_out": 0,
                    "sample_rate_in": 0,
                    "sample_rate_out": 0,
                    "duration_seconds": 0.0,
                    "latency_ms": 0.0,
                    "backend": self.worker.actual_backend,
                    "device": self.worker.device_name,
                    "model_variant": model_variant,
                    "is_video": False,
                }

            results.append(res)
            if res["status"] == "enhanced":
                succeeded += 1
                last_backend = res["backend"] or last_backend
                last_device = res["device"] or last_device
            elif res["status"] == "skipped":
                skipped += 1
            else:
                failed += 1
                if res["error"] and first_error is None:
                    first_error = res["error"]

            with self._lock:
                job.completed_items = idx + 1
                job.current_progress = 0.0

        elapsed = round(time.monotonic() - job.started_at, 2)
        if cancelled_count > 0:
            job_state = "cancelled"
            ok_flag = False
        elif failed == 0:
            job_state = "completed"
            ok_flag = True
        elif succeeded > 0:
            job_state = "partial"
            ok_flag = False
        else:
            job_state = "failed"
            ok_flag = False

        receipt: JsonObject = {
            "ok": ok_flag,
            "job": job.job_id,
            "state": job_state,
            "source": job.source,
            "backend": last_backend,
            "device": last_device,
            "model_variant": model_variant,
            "elapsed_seconds": elapsed,
            "total": len(job.items),
            "succeeded": succeeded,
            "skipped": skipped,
            "failed": failed,
            "cancelled": cancelled_count,
            "error": first_error,
            "results": results,
        }
        try:
            self._write_job_receipt(job.job_id, receipt)
        except OSError as exc:
            LOG.error("Cannot write job receipt for %s: %s", job.job_id, exc)

        if job.notify:
            if job_state == "completed":
                if succeeded == 1 and len(results) == 1:
                    out_name = Path(results[0]["output_path"]).name
                    self._notify("Enhanced audio ready", f"{out_name} ({elapsed:g}s)")
                else:
                    self._notify(
                        "Batch enhancement complete",
                        f"{succeeded} enhanced, {skipped} skipped ({elapsed:g}s)",
                    )
            elif job_state == "cancelled":
                self._notify("Enhancement cancelled", f"{succeeded}/{len(job.items)} completed", urgency="low")
            else:
                self._notify(
                    "Enhancement failed",
                    first_error or f"{failed} file(s) failed",
                    urgency="critical",
                )

        with self._lock:
            self._active_job = None
            self._jobs_completed += 1
            more_queued = bool(self._queue)
            if more_queued and not self._stop.is_set():
                self.state = "enhancing"
                return

            keep_warm = (
                not self._stop.is_set()
                and cancelled_count == 0
                and not any_fatal_worker_err
                and self.idle_timeout > 0
                and self.worker.pid is not None
            )

        if not keep_warm:
            try:
                self.worker.stop()
            except Exception as exc:
                LOG.warning("Worker cleanup after job failed: %s", exc)

        with self._lock:
            if not self._queue:
                self.state = "idle"
                self._grace_deadline = time.monotonic() + self.idle_timeout if keep_warm else None
                if not keep_warm:
                    self._maybe_self_stop_locked()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            try:
                conn.settimeout(5.0)
                data, _, flags, _ = conn.recvmsg(MAX_PACKET)
                if flags & getattr(socket, "MSG_TRUNC", 0x20):
                    conn.sendmsg([b'{"ok":false,"error":"request truncated"}'])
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
            resp: JsonObject = {"ok": False, "error": f"unknown command {cmd!r}"}
            retire = False
            try:
                with self._lock:
                    if self._stop.is_set():
                        resp = {"ok": False, "error": "daemon stopping", "retry": True}
                    elif cmd == "status":
                        resp = self.status()
                    elif cmd == "shutdown":
                        self.state = "stopping"
                        self._grace_deadline = None
                        if self._active_job is not None:
                            self._active_job.cancel_event.set()
                        for qjob in self._queue:
                            qjob.cancel_event.set()
                        retire = True
                        resp = {"ok": True, "event": "stopping"}
                    elif cmd == "cancel":
                        target_id = req.get("job")
                        cancelled_ids: list[str] = []
                        if self._active_job is not None and (
                            not target_id or self._active_job.job_id == target_id
                        ):
                            self._active_job.cancel_event.set()
                            cancelled_ids.append(self._active_job.job_id)
                        remaining: collections.deque[_QueuedJob] = collections.deque()
                        while self._queue:
                            qjob = self._queue.popleft()
                            if not target_id or qjob.job_id == target_id:
                                qjob.cancel_event.set()
                                self._write_cancelled_receipt(qjob)
                                cancelled_ids.append(qjob.job_id)
                            else:
                                remaining.append(qjob)
                        self._queue = remaining
                        if cancelled_ids:
                            resp = {"ok": True, "event": "cancelling", "cancelled_jobs": cancelled_ids}
                        else:
                            resp = {"ok": True, "event": "idle", "cancelled_jobs": []}
                    elif cmd == "unload":
                        if self._is_busy_locked():
                            resp = {"ok": False, "error": "busy", "state": self.state}
                        else:
                            self._grace_deadline = None
                            self.worker.stop()
                            resp = {"ok": True, "event": "unloaded", "worker_pid": None}
                            retire = True
                    elif cmd == "reload":
                        if self._is_busy_locked():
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
                        if self._is_busy_locked():
                            resp = {"ok": False, "error": "busy", "state": self.state}
                        else:
                            pref = str(req.get("backend") or "").strip().casefold()
                            if pref not in ("auto", "gpu", "cpu"):
                                resp = {"ok": False, "error": "backend must be auto, gpu, or cpu"}
                            else:
                                new_cfg = dict(self.config)
                                new_cfg["backend"] = pref
                                if "gpu_device" in req:
                                    new_cfg["gpu_device"] = normalize_gpu_device_pref(req.get("gpu_device")) or "auto"
                                validated = validate_config(new_cfg)
                                self.config = validated
                                atomic_write_text(self.config_path, json.dumps(validated, indent=2) + "\n")
                                self._config_stamp = self._read_config_stamp(self.config_path)
                                self._grace_deadline = None
                                self.worker.update_config(validated, force_stop=True)
                                resp = self.status()
                                retire = True
                    elif cmd == "model":
                        if self._is_busy_locked():
                            resp = {"ok": False, "error": "busy", "state": self.state}
                        else:
                            variant = str(req.get("model_variant") or "").strip()
                            if variant not in MODEL_FILES:
                                resp = {
                                    "ok": False,
                                    "error": f"model_variant must be one of: {', '.join(MODEL_FILES)}",
                                }
                            else:
                                models_dir = Path(str(self.config["models_dir"])).expanduser()
                                mpath = resolve_model_path(models_dir, variant)
                                if not mpath.is_file():
                                    resp = {
                                        "ok": False,
                                        "error": f"Model file not installed for {variant!r}: {mpath}",
                                    }
                                else:
                                    new_cfg = dict(self.config)
                                    new_cfg["model_variant"] = variant
                                    validated = validate_config(new_cfg)
                                    self.config = validated
                                    atomic_write_text(
                                        self.config_path,
                                        json.dumps(validated, indent=2) + "\n",
                                    )
                                    self._config_stamp = self._read_config_stamp(self.config_path)
                                    evicted = self.worker.update_config(validated)
                                    if evicted or self.worker.pid is None:
                                        self._grace_deadline = None
                                        retire = True
                                    resp = {**self.status(), "event": "model_updated", "evicted": evicted}
                    elif cmd == "enhance":
                        if not self._is_busy_locked():
                            self.refresh_config_if_stale()
                        payload = req
                        if req.get("manifest_path"):
                            payload = self._read_and_unlink_manifest(str(req["manifest_path"]))
                        raw_inputs = payload.get("inputs")
                        if not isinstance(raw_inputs, list) or not raw_inputs:
                            resp = {"ok": False, "error": "inputs must be a non-empty list of paths"}
                        else:
                            overrides = _validate_overrides(payload.get("overrides"))
                            variant = str(overrides.get("model_variant") or self.config["model_variant"])
                            models_dir = Path(str(self.config["models_dir"])).expanduser()
                            mpath = resolve_model_path(models_dir, variant)
                            if not mpath.is_file():
                                resp = {
                                    "ok": False,
                                    "error": f"Model file not found for {variant!r}: {mpath}",
                                }
                            else:
                                planned = plan_batch(
                                    [str(p) for p in raw_inputs],
                                    payload.get("output"),
                                    self.config,
                                    overrides,
                                )
                                job_id = uuid.uuid4().hex
                                qjob = _QueuedJob(
                                    job_id=job_id,
                                    items=planned,
                                    overrides=overrides,
                                    notify=bool(payload.get("notify", True)),
                                    source=str(payload.get("source") or "cli"),
                                )
                                self._grace_deadline = None
                                self._queue.append(qjob)
                                qpos = len(self._queue)
                                if self.state == "idle":
                                    self.state = "enhancing"
                                self._cv.notify_all()
                                resp = {
                                    "ok": True,
                                    "job": job_id,
                                    "state": self.state,
                                    "queued_files": len(planned),
                                    "queue_position": qpos,
                                }
            except (MediaError, WorkerError, OSError, ValueError, RuntimeError) as exc:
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
                            self._cv.notify_all()
                        else:
                            self._maybe_self_stop_locked()

    def run(self) -> int:
        def _handle_sig(_signum: int, _frame: Any) -> None:
            self._stop.set()
            with self._lock:
                if self._active_job is not None:
                    self._active_job.cancel_event.set()
                for qjob in self._queue:
                    qjob.cancel_event.set()
                self._cv.notify_all()

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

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
                        threading.Thread(
                            target=self._handle_conn,
                            args=(conn,),
                            daemon=True,
                            name="dusky_enhance_ipc",
                        ).start()
                self._check_idle_expiry()
        finally:
            sel.close()
            try:
                self._listener.close()
            except OSError:
                pass
            self.control_path.unlink(missing_ok=True)
            with self._lock:
                self.state = "stopping"
                self._stop.set()
                if self._active_job is not None:
                    self._active_job.cancel_event.set()
                for qjob in self._queue:
                    qjob.cancel_event.set()
                self._cv.notify_all()
            self._job_thread.join(timeout=15.0)
            self.worker.stop()
            cleanup_vk_driver_dir(self.runtime_dir)
            try:
                self._instance_lock.close()
            except OSError:
                pass
        return 0


def main() -> int:
    global APP_DIR, CONFIG_PATH
    ap = argparse.ArgumentParser(description="Dusky NemotronLabs RE-USE speech enhancement daemon")
    ap.add_argument("--config", type=Path, default=CONFIG_PATH)
    ap.add_argument("--check-cpu-isolation", action="store_true")
    ap.add_argument("--self-test", choices=("cpu", "gpu"), default=None)
    ap.add_argument("--gpu-device", default=None)
    ap.add_argument("--model-variant", default=None)
    args = ap.parse_args()

    CONFIG_PATH = args.config.expanduser()
    APP_DIR = Path(
        os.environ.get(
            "DUSKY_ENHANCE_APP_DIR",
            CONFIG_PATH.parent if CONFIG_PATH.name == "config.json" else APP_DIR,
        )
    ).expanduser()

    if args.check_cpu_isolation:
        maps = gpu_maps()
        assert not maps, f"Unexpected GPU/DRM/GL libraries mapped in daemon process: {maps}"
        print(json.dumps({"ok": True, "isolation": "clean", "gpu_maps": maps}))
        return 0

    if args.self_test is not None:
        cfg = load_validated_config(CONFIG_PATH)
        rt = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "dusky_enhance"
        wm = WorkerManager(cfg, APP_DIR, rt)
        report = wm.self_test(
            backend=args.self_test,
            model_variant=args.model_variant,
            gpu_device=args.gpu_device,
        )
        print(json.dumps(report))
        return 0

    return DuskyEnhanceDaemon(CONFIG_PATH).run()


if __name__ == "__main__":
    sys.exit(main())
