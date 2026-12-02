#!/usr/bin/env python3
"""Lifecycle supervisor for hardware-tuned llama-server subprocesses.

Builds host-specific launch arguments (VRAM-aware --fit, zero-wake CPU/GPU isolation,
P-core/physical-core affinity masks, flash attention, KV cache quantization, clean
reasoning control), polls /health for readiness, enforces PR_SET_PDEATHSIG(SIGTERM)
via a dedicated daemon-lifetime launcher thread, and supports idle VRAM eviction
for dGPU D3 sleep etiquette.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from queue import Queue
from typing import Any

from config import (
    DuskyConfig,
    detect_cpu_topology,
    detect_gpus,
    gpu_runtime_status,
    llama_log_path,
    llama_server_bin,
    resolve_llama_backend,
    verify_gguf_file,
)

logger = logging.getLogger("dusky_model.llama")

_MAX_LOG_BYTES = 2 * 1024 * 1024


class LlamaServerError(RuntimeError):
    """Raised when llama-server cannot be configured, launched, or made healthy."""


@dataclass(slots=True, frozen=True)
class LlamaLaunchPlan:
    cmd: tuple[str, ...]
    env: dict[str, str]
    host: str
    port: int
    resolved_backend: str
    accelerator: str
    gpu_pci_id: str | None
    model_path: str
    fingerprint: tuple[Any, ...]


def _rotate_log(path: Path, max_bytes: int = _MAX_LOG_BYTES) -> None:
    try:
        if path.is_file() and path.stat().st_size > max_bytes:
            os.replace(path, path.with_name(f"{path.name}.1"))
    except OSError:
        pass


def _allocate_loopback_port(host: str) -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _tail_log_excerpt(path: Path, max_lines: int = 12) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    if not lines:
        return ""
    return "\n".join(lines[-max_lines:])


def build_launch_plan(
    cfg: DuskyConfig,
    *,
    gpus: list[dict[str, Any]] | None = None,
) -> LlamaLaunchPlan:
    """Resolve host hardware, validate GGUF files, and construct the llama-server command."""
    server_bin = llama_server_bin()
    if not server_bin.is_file() or not os.access(server_bin, os.X_OK):
        raise LlamaServerError(
            f"llama-server binary not found or not executable: {server_bin}. Run setup.sh first."
        )

    if not cfg.model.path:
        raise LlamaServerError(
            "No GGUF model configured. Set one with: dusky_model model /path/to/model.gguf"
        )
    model_resolved = verify_gguf_file(cfg.model.path, "GGUF model")

    lora_resolved: Path | None = None
    if cfg.model.lora_path:
        lora_resolved = verify_gguf_file(cfg.model.lora_path, "LoRA adapter")

    detected_gpus = detect_gpus() if gpus is None else gpus
    target = resolve_llama_backend(cfg, gpus=detected_gpus)
    resolved_backend = str(target["backend"])
    accelerator = str(target.get("accelerator", "cpu")) if resolved_backend != "cpu" else "cpu"
    gpu_info = target.get("gpu")
    gpu_pci_id = str(gpu_info["pci_id"]) if isinstance(gpu_info, dict) else None
    gpu_pci_full = str(gpu_info["pci_full"]) if isinstance(gpu_info, dict) else None

    host = cfg.llama.host or "127.0.0.1"
    port = cfg.llama.port if cfg.llama.port > 0 else _allocate_loopback_port(host)

    args: list[str] = [
        str(server_bin),
        "-m",
        str(model_resolved),
    ]
    if lora_resolved is not None:
        args.extend(["--lora", str(lora_resolved)])

    env = dict(os.environ)

    # Hardware backend, multi-GPU pinning, and zero-wake dGPU isolation
    if resolved_backend == "cpu":
        env["CUDA_VISIBLE_DEVICES"] = ""
        env["GGML_VK_VISIBLE_DEVICES"] = ""
        env["HIP_VISIBLE_DEVICES"] = ""
        env["ROCR_VISIBLE_DEVICES"] = ""
        args.extend(["--device", "none", "-ngl", "0", "--fit", "off"])
    else:
        if accelerator == "cuda":
            # Prevent redundant Vulkan probing when running CUDA.
            env["GGML_VK_VISIBLE_DEVICES"] = ""
            env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
            cuda_gpus = sorted(
                (g for g in detected_gpus if g["cuda_capable"]),
                key=lambda g: g["pci_full"],
            )
            if gpu_pci_full is not None and (cfg.llama.gpu_device != "auto" or len(cuda_gpus) > 1):
                for idx, item in enumerate(cuda_gpus):
                    if item["pci_full"] == gpu_pci_full:
                        env["CUDA_VISIBLE_DEVICES"] = str(idx)
                        break
        elif accelerator == "vulkan":
            # Never wake or probe a suspended NVIDIA dGPU from a dual-backend binary.
            env["CUDA_VISIBLE_DEVICES"] = ""
            vk_gpus = sorted(
                (g for g in detected_gpus if g["vulkan_capable"]),
                key=lambda g: g["pci_full"],
            )
            if gpu_pci_full is not None and (cfg.llama.gpu_device != "auto" or len(vk_gpus) > 1):
                for idx, item in enumerate(vk_gpus):
                    if item["pci_full"] == gpu_pci_full:
                        env["GGML_VK_VISIBLE_DEVICES"] = str(idx)
                        break

        has_custom_ot = bool(cfg.llama.override_tensors)
        if cfg.llama.n_gpu_layers == "auto" and not has_custom_ot:
            args.extend(["--fit", "on"])
            if cfg.llama.vram_reserve_mib > 0:
                args.extend(["--fit-target", str(cfg.llama.vram_reserve_mib)])
        else:
            ngl = 99 if cfg.llama.n_gpu_layers == "auto" else int(cfg.llama.n_gpu_layers)
            args.extend(["--fit", "off", "-ngl", str(ngl)])
            if has_custom_ot:
                args.extend(["-ot", cfg.llama.override_tensors])

    # Flash attention & KV cache quantization
    kv_type = cfg.llama.kv_cache_type
    fa_mode = cfg.llama.flash_attn
    if fa_mode == "auto" and kv_type != "f16":
        fa_mode = "on"
    args.extend(["-fa", fa_mode, "-ctk", kv_type, "-ctv", kv_type])

    # Context, batching, single-slot voice memory economy, and mmap loading
    args.extend(
        [
            "-c",
            str(cfg.llama.ctx_size),
            "-b",
            str(cfg.llama.batch_size),
            "-ub",
            str(cfg.llama.ubatch_size),
            "-np",
            "1",
            "--load-mode",
            cfg.llama.load_mode,
        ]
    )

    # CPU topology-aware threads & masks; reserve --cpu-strict for CPU-only execution so
    # GPU-offloaded voice sessions never starve PipeWire/VAD threads.
    topo = detect_cpu_topology()
    if topo.decode_mask and topo.prefill_mask:
        args.extend(
            [
                "-t",
                str(topo.decode_threads),
                "-C",
                topo.decode_mask,
                "-tb",
                str(topo.prefill_threads),
                "-Cb",
                topo.prefill_mask,
            ]
        )
        if resolved_backend == "cpu":
            args.extend(["--cpu-strict", "1", "--cpu-strict-batch", "1"])
    else:
        args.extend(["-t", str(topo.decode_threads), "-tb", str(topo.prefill_threads)])

    # Reasoning control: auto-detect model reasoning format via Jinja and pass --reasoning off
    # when disabled. Non-"none" reasoning_effort is forwarded per-request by backends.py.
    args.extend(["--jinja", "--reasoning-format", "auto"])
    if cfg.generation.reasoning_effort == "none":
        args.extend(["--reasoning", "off"])

    args.extend(["--host", host, "--port", str(port)])
    if cfg.llama.extra_args:
        args.extend(cfg.llama.extra_args)

    return LlamaLaunchPlan(
        cmd=tuple(args),
        env=env,
        host=host,
        port=port,
        resolved_backend=resolved_backend,
        accelerator=accelerator,
        gpu_pci_id=gpu_pci_id,
        model_path=str(model_resolved),
        fingerprint=cfg.llama_restart_fingerprint(),
    )


class LlamaServerManager:
    """Thread-safe supervisor owning a single local llama-server child process."""

    def __init__(self, cfg: DuskyConfig) -> None:
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._cfg = cfg
        self._proc: subprocess.Popen[bytes] | None = None
        self._plan: LlamaLaunchPlan | None = None
        self._ready: bool = False
        self._started_at: float | None = None
        self._last_activity_at: float = time.monotonic()

        # Single daemon-lifetime spawner thread so PR_SET_PDEATHSIG(SIGTERM) binds to a
        # thread that lives as long as daemon.py (never a short-lived warmup thread).
        self._launcher_lock = threading.Lock()
        self._launcher_q: Queue[tuple[list[str], dict[str, str], Path, Queue[Any]] | None] = Queue()
        self._launcher_thread: threading.Thread | None = None
        self._setpriv_bin = shutil.which("setpriv")

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._ready and self._proc is not None and self._proc.poll() is None

    @property
    def host(self) -> str:
        with self._lock:
            return self._plan.host if self._plan is not None else self._cfg.llama.host

    @property
    def port(self) -> int:
        with self._lock:
            return self._plan.port if self._plan is not None else self._cfg.llama.port

    @property
    def base_url(self) -> str | None:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._plan is None:
                return None
            return f"http://{self._plan.host}:{self._plan.port}"

    def _launcher_loop(self) -> None:
        while True:
            item = self._launcher_q.get()
            if item is None:
                return
            cmd, env, log_file, reply_q = item
            try:
                spawn_cmd = [self._setpriv_bin, "--pdeathsig", "TERM", *cmd] if self._setpriv_bin else cmd
                with log_file.open("ab") as log_handle:
                    proc = subprocess.Popen(
                        spawn_cmd,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=log_handle,
                        close_fds=True,
                    )
                reply_q.put(proc)
            except BaseException as exc:
                reply_q.put(exc)

    def _spawn_process(
        self,
        cmd: tuple[str, ...],
        env: dict[str, str],
        log_file: Path,
    ) -> subprocess.Popen[bytes]:
        with self._launcher_lock:
            if self._launcher_thread is None or not self._launcher_thread.is_alive():
                self._launcher_thread = threading.Thread(
                    target=self._launcher_loop,
                    name="llama-spawner",
                    daemon=True,
                )
                self._launcher_thread.start()
        reply_q: Queue[Any] = Queue(maxsize=1)
        self._launcher_q.put((list(cmd), env, log_file, reply_q))
        result = reply_q.get()
        if isinstance(result, BaseException):
            raise LlamaServerError(f"Failed to launch llama-server: {result}") from result
        return result

    def update_config(self, cfg: DuskyConfig) -> bool:
        """Apply updated config; evict running llama-server if launch parameters changed."""
        with self._lock:
            old_fp = self._plan.fingerprint if self._plan is not None else self._cfg.llama_restart_fingerprint()
            self._cfg = cfg
            new_fp = cfg.llama_restart_fingerprint()
            if old_fp != new_fp and self.is_running:
                logger.info("llama-server config fingerprint changed; evicting running instance")
                self.stop(reason="config_changed")
                return True
            return False

    def mark_activity(self) -> None:
        with self._lock:
            self._last_activity_at = time.monotonic()

    def idle_remaining_s(self, *, session_active: bool = False) -> float | None:
        with self._lock:
            if not self.is_running:
                return None
            timeout_s = self._cfg.timeouts.llm_idle_timeout_s
            if timeout_s <= 0 or session_active:
                return float(timeout_s) if timeout_s > 0 else None
            elapsed = time.monotonic() - self._last_activity_at
            return max(0.0, timeout_s - elapsed)

    def check_idle(self, *, session_active: bool = False) -> bool:
        """Evict llama-server when idle timeout has elapsed and no session is active."""
        with self._lock:
            if session_active or not self.is_running:
                return False
            timeout_s = self._cfg.timeouts.llm_idle_timeout_s
            if timeout_s <= 0:
                return False
            if (time.monotonic() - self._last_activity_at) >= timeout_s:
                logger.info(
                    "llama-server idle for %ds; evicting to release VRAM and allow dGPU D3 sleep",
                    timeout_s,
                )
                self.stop(reason="idle_timeout")
                return True
            return False

    def ensure_running(
        self,
        *,
        timeout_s: float = 120.0,
        stop_event: threading.Event | None = None,
    ) -> tuple[str, int]:
        """Ensure llama-server is running and passing /health, returning (host, port)."""
        with self._start_lock:
            with self._lock:
                if self._proc is not None and self._proc.poll() is None and self._plan is not None:
                    if self._check_health_once(self._plan.host, self._plan.port, timeout=1.0):
                        self._ready = True
                        self._last_activity_at = time.monotonic()
                        return self._plan.host, self._plan.port
                    logger.warning("Existing llama-server failed health check; restarting")
                    self.stop(reason="unhealthy")

                plan = build_launch_plan(self._cfg)
                log_file = llama_log_path()
                log_file.parent.mkdir(parents=True, exist_ok=True)
                _rotate_log(log_file)

                logger.info(
                    "Launching llama-server (%s/%s, model=%s, bind=%s:%d)",
                    plan.resolved_backend,
                    plan.accelerator,
                    Path(plan.model_path).name,
                    plan.host,
                    plan.port,
                )
                logger.debug("llama-server cmd: %s", " ".join(plan.cmd))

                proc = self._spawn_process(plan.cmd, plan.env, log_file)
                self._proc = proc
                self._plan = plan
                self._ready = False
                self._started_at = time.monotonic()
                self._last_activity_at = self._started_at

            # Poll /health while holding _start_lock (so concurrent callers wait cleanly)
            # but releasing _lock (so status/stop commands never block during model load).
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    self.stop(reason="aborted_startup")
                    raise LlamaServerError("llama-server startup aborted by daemon shutdown")

                with self._lock:
                    still_owned = self._proc is proc
                if not still_owned:
                    raise LlamaServerError("llama-server startup aborted")

                rc = proc.poll()
                if rc is not None:
                    with self._lock:
                        was_owned = self._proc is proc
                        if was_owned:
                            self._proc = None
                            self._plan = None
                            self._ready = False
                            self._started_at = None
                    if not was_owned:
                        raise LlamaServerError("llama-server startup aborted")
                    excerpt = _tail_log_excerpt(log_file)
                    detail = f"\n{excerpt}" if excerpt else ""
                    raise LlamaServerError(
                        f"llama-server exited prematurely with code {rc} (see {log_file}){detail}"
                    )

                if self._check_health_once(plan.host, plan.port, timeout=1.0):
                    with self._lock:
                        if self._proc is not proc:
                            raise LlamaServerError("llama-server startup aborted")
                        self._ready = True
                        self._last_activity_at = time.monotonic()
                        elapsed = time.monotonic() - (self._started_at or time.monotonic())
                    logger.info(
                        "llama-server ready on http://%s:%d in %.2fs (pid=%d)",
                        plan.host,
                        plan.port,
                        elapsed,
                        proc.pid,
                    )
                    return plan.host, plan.port

                time.sleep(0.1)

            self.stop(reason="startup_timeout")
            excerpt = _tail_log_excerpt(log_file)
            detail = f"\n{excerpt}" if excerpt else ""
            raise LlamaServerError(
                f"llama-server did not become healthy within {timeout_s:.0f}s (see {log_file}){detail}"
            )

    @staticmethod
    def _check_health_once(host: str, port: int, *, timeout: float = 1.0) -> bool:
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = resp.read(4096)
            if resp.status != 200:
                return False
            if not body:
                return True
            try:
                data = json.loads(body.decode("utf-8", errors="replace"))
                if isinstance(data, dict) and "status" in data:
                    return data["status"] == "ok"
            except ValueError:
                pass
            return True
        except OSError:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def stop(self, reason: str = "evict", *, grace_s: float = 5.0) -> bool:
        """Gracefully stop llama-server (SIGTERM -> SIGKILL) to release VRAM immediately."""
        with self._lock:
            proc = self._proc
            self._proc = None
            self._plan = None
            self._ready = False
            self._started_at = None

        if proc is None:
            return False

        if proc.poll() is not None:
            return True

        logger.info("Stopping llama-server (pid=%d, reason=%s)", proc.pid, reason)
        try:
            proc.terminate()
        except OSError:
            return True

        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            logger.warning("llama-server pid=%d ignored SIGTERM; sending SIGKILL", proc.pid)
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        return True

    def shutdown(self) -> None:
        """Stop llama-server and cleanly shut down the daemon-lifetime spawner thread."""
        self.stop(reason="daemon_shutdown")
        with self._launcher_lock:
            thread = self._launcher_thread
            self._launcher_thread = None
        if thread is not None and thread.is_alive():
            self._launcher_q.put(None)
            thread.join(timeout=2.0)

    def status(
        self,
        *,
        session_active: bool = False,
        gpus: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        detected = detect_gpus() if gpus is None else gpus
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            ready = self._ready and running
            pid = self._proc.pid if running and self._proc is not None else None
            plan = self._plan if running else None
            uptime_s = (
                round(time.monotonic() - self._started_at, 1)
                if running and self._started_at is not None
                else 0.0
            )
            idle_rem = self.idle_remaining_s(session_active=session_active)
            target = resolve_llama_backend(self._cfg, gpus=detected)

        return {
            "running": running,
            "ready": ready,
            "pid": pid,
            "url": f"http://{plan.host}:{plan.port}" if plan is not None else None,
            "model_path": plan.model_path if plan is not None else self._cfg.model.path,
            "configured_backend": self._cfg.llama.backend,
            "resolved_backend": plan.resolved_backend if plan is not None else target["backend"],
            "accelerator": plan.accelerator if plan is not None else target.get("accelerator", "cpu"),
            "gpu_pci_id": plan.gpu_pci_id if plan is not None else (
                target["gpu"]["pci_id"] if isinstance(target.get("gpu"), dict) else None
            ),
            "uptime_s": uptime_s,
            "idle_remaining_s": round(idle_rem, 1) if idle_rem is not None else None,
            "gpu_runtime_status": gpu_runtime_status(detected),
        }
