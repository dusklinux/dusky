#!/usr/bin/env python3
"""Lifecycle supervisor for hardware-tuned llama-server subprocesses.

Builds host-specific launch arguments (VRAM-aware --fit, zero-wake CPU/GPU/Vulkan ICD isolation,
ambient LLAMA_ARG_*/OMP/LD_LIBRARY_PATH sanitization, P-core/physical-core affinity masks,
flash attention, KV cache quantization, offline/no-webui, clean reasoning control), resolves
external GPU VRAM conflicts cleanly, polls /health without holding state locks, enforces
PR_SET_PDEATHSIG via a daemon-lifetime spawner thread, and supports idle VRAM eviction for
dGPU D3 sleep etiquette.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from queue import Queue
from typing import Any

from config import (
    DuskyConfig,
    detect_cpu_topology,
    detect_gpus,
    discover_external_llama_processes,
    gpu_runtime_status,
    llama_log_path,
    proc_is_alive_non_zombie,
    resolve_llama_backend,
    resolve_llama_server_binary,
    verify_gguf_file,
)

logger = logging.getLogger("dusky_model.llama")

_MAX_LOG_BYTES = 2 * 1024 * 1024
_ORIGIN_BINARY_SOURCES = frozenset({"shared_terminal_llm_setup", "local", "local_specialized"})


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
    binary_path: str
    binary_source: str
    reason: str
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


def _format_external_conflict(proc: dict[str, Any]) -> str:
    vram = f"{proc['vram_mib']} MiB VRAM" if isinstance(proc.get("vram_mib"), int) and proc["vram_mib"] > 0 else "GPU VRAM"
    ep = f" on {proc['endpoint']}" if proc.get("endpoint") else ""
    return f"PID {proc['pid']} [{proc['owner']}] ({proc['name']}{ep}, {vram})"


def _terminate_external_pid(pid: int, *, grace_s: float = 4.5) -> bool:
    if not proc_is_alive_non_zombie(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False

    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if not proc_is_alive_non_zombie(pid):
            return True
        time.sleep(0.1)

    logger.warning("External llama-server pid=%d ignored SIGTERM; sending SIGKILL", pid)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return False

    kill_deadline = time.monotonic() + 1.5
    while time.monotonic() < kill_deadline:
        if not proc_is_alive_non_zombie(pid):
            return True
        time.sleep(0.1)
    return not proc_is_alive_non_zombie(pid)


def validate_launch_prereqs(cfg: DuskyConfig) -> tuple[Path, Path, Path | None]:
    """Validate llama-server binary and configured GGUF files without probing hardware or ports."""
    bin_info = resolve_llama_server_binary()
    server_bin = bin_info.path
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
    return server_bin, model_resolved, lora_resolved


def build_launch_plan(
    cfg: DuskyConfig,
    *,
    gpus: list[dict[str, Any]] | None = None,
) -> LlamaLaunchPlan:
    """Resolve host hardware, validate GGUF files, and construct the llama-server command."""
    bin_info = resolve_llama_server_binary()
    server_bin, model_resolved, lora_resolved = validate_launch_prereqs(cfg)

    detected_gpus = detect_gpus(query_vram=False) if gpus is None else gpus
    target = resolve_llama_backend(cfg, gpus=detected_gpus)
    resolved_backend = str(target["backend"])
    accelerator = str(target.get("accelerator", "cpu")) if resolved_backend != "cpu" else "cpu"
    reason = str(target.get("reason", ""))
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
    # Scrub ambient llama.cpp / OpenMP / LD_LIBRARY_PATH variables so managed $ORIGIN
    # launches are deterministic and never mutated by shell defaults.
    for key in [k for k in env if k.startswith("LLAMA_ARG_")]:
        env.pop(key, None)
    for key in ("OMP_NUM_THREADS", "OMP_PROC_BIND", "OMP_PLACES"):
        env.pop(key, None)
    if bin_info.source in _ORIGIN_BINARY_SOURCES:
        env.pop("LD_LIBRARY_PATH", None)

    # Hardware backend, strict Vulkan ICD pinning, and zero-wake dGPU isolation
    if resolved_backend == "cpu":
        env["CUDA_VISIBLE_DEVICES"] = ""
        env["GGML_VK_VISIBLE_DEVICES"] = ""
        env["VK_LOADER_DRIVERS_DISABLE"] = "*"
        env.pop("VK_DRIVER_FILES", None)
        env.pop("VK_ICD_FILENAMES", None)
        env["HIP_VISIBLE_DEVICES"] = ""
        env["ROCR_VISIBLE_DEVICES"] = ""
        args.extend(["--device", "none", "-ngl", "0", "--fit", "off"])
    else:
        if accelerator == "cuda":
            # Disable Vulkan loader entirely so CUDA sessions never enumerate/probe other ICDs,
            # and disable CUDA unified memory to prevent silent PCIe spillover on 4 GiB GPUs.
            env["GGML_VK_VISIBLE_DEVICES"] = ""
            env["VK_LOADER_DRIVERS_DISABLE"] = "*"
            env.pop("VK_DRIVER_FILES", None)
            env.pop("VK_ICD_FILENAMES", None)
            env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
            env["GGML_CUDA_ENABLE_UNIFIED_MEMORY"] = "0"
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
            # Isolate CUDA and restrict Vulkan loader strictly to the target vendor's ICD(s)
            # so a suspended NVIDIA dGPU is never woken during vkEnumeratePhysicalDevices.
            env["CUDA_VISIBLE_DEVICES"] = ""
            env.pop("VK_LOADER_DRIVERS_DISABLE", None)
            env.pop("VK_ICD_FILENAMES", None)
            icd_files = gpu_info.get("vulkan_icd_files") if isinstance(gpu_info, dict) else None
            if isinstance(icd_files, list) and icd_files:
                env["VK_DRIVER_FILES"] = os.pathsep.join(str(p) for p in icd_files)
            else:
                env.pop("VK_DRIVER_FILES", None)

            same_vendor_vk = (
                sorted(
                    (
                        g
                        for g in detected_gpus
                        if g["vulkan_capable"] and g["vendor"] == gpu_info["vendor"]
                    ),
                    key=lambda g: g["pci_full"],
                )
                if isinstance(gpu_info, dict)
                else []
            )
            if gpu_pci_full is not None and len(same_vendor_vk) > 1:
                for idx, item in enumerate(same_vendor_vk):
                    if item["pci_full"] == gpu_pci_full:
                        env["GGML_VK_VISIBLE_DEVICES"] = str(idx)
                        break
            else:
                env.pop("GGML_VK_VISIBLE_DEVICES", None)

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

    # Context, batching, single-slot voice memory economy, mmap loading, and offline/headless mode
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
            "--no-webui",
            "--offline",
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
        args.extend(["--reasoning", "off", "--reasoning-budget", "0"])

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
        binary_path=str(server_bin),
        binary_source=bin_info.source,
        reason=reason,
        fingerprint=cfg.llama_restart_fingerprint(),
    )


class LlamaServerManager:
    """Thread-safe supervisor owning a single local llama-server child process."""

    def __init__(self, cfg: DuskyConfig) -> None:
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._shutdown_event = threading.Event()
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
    def owned_pid(self) -> int | None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc.pid
            return None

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
            if self._shutdown_event.is_set():
                raise LlamaServerError("LlamaServerManager is shutting down")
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

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes], *, reason: str, grace_s: float = 5.0) -> bool:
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

    def resolve_external_gpu_conflicts(
        self,
        *,
        cfg: DuskyConfig | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Detect and handle external GPU-bound llama.cpp processes before acquiring 4 GiB VRAM.

        Default policy ('evict_servers'):
          - Coexist with CPU-only external processes (0 VRAM).
          - Skip entirely when dusky_model itself resolves to CPU.
          - Refuse to terminate interactive/benchmark workloads (llama-cli, llama-bench, bench --live).
          - Cleanly hand off background external llama-server processes (SIGTERM -> SIGKILL + 0.15s settle).
        Override via DUSKY_EXTERNAL_LLAMA_POLICY=evict_servers|fail|ignore.
        """
        policy = os.environ.get("DUSKY_EXTERNAL_LLAMA_POLICY", "evict_servers").strip().lower()
        if policy == "ignore":
            return []

        with self._lock:
            cfg_snap = self._cfg if cfg is None else cfg
            own_pid = self._proc.pid if (self._proc is not None and self._proc.poll() is None) else None

        detected = detect_gpus(query_vram=False)
        target = resolve_llama_backend(cfg_snap, gpus=detected)
        if target["backend"] == "cpu":
            return []

        exclude = (own_pid,) if own_pid is not None else ()
        external = discover_external_llama_processes(exclude_pids=exclude, gpus=detected)
        gpu_conflicts = [p for p in external if p.get("gpu_bound")]
        if not gpu_conflicts:
            return []

        protected = [
            p
            for p in gpu_conflicts
            if p.get("session_kind") in {"chat", "bench"} or p.get("name") in {"llama-cli", "llama-bench"}
        ]
        evictable = [p for p in gpu_conflicts if p not in protected]

        if policy == "fail":
            summary = "; ".join(_format_external_conflict(p) for p in gpu_conflicts)
            raise LlamaServerError(
                f"External GPU llama.cpp process(es) active ({summary}). "
                "Stop them first (e.g. 'llm stop') or switch dusky_model to CPU."
            )

        if protected:
            summary = "; ".join(_format_external_conflict(p) for p in protected)
            raise LlamaServerError(
                f"Refusing to interrupt active interactive/benchmark GPU session: {summary}. "
                "Finish or stop it first, or run 'dusky_model backend cpu'."
            )

        evicted: list[dict[str, Any]] = []
        for proc in evictable:
            pid = int(proc["pid"])
            logger.info("Coordinating GPU VRAM handoff: stopping external %s", _format_external_conflict(proc))
            if not _terminate_external_pid(pid):
                raise LlamaServerError(
                    f"Failed to stop conflicting external llama-server: {_format_external_conflict(proc)}"
                )
            evicted.append(proc)

        if evicted:
            # Allow NVIDIA kernel driver to finish releasing 4 GiB VRAM pages before GraniteSTT / llama-server load.
            if any(g["vendor"] == "nvidia" and g["runtime_status"] == "active" for g in detected):
                time.sleep(0.15)
            if on_event is not None:
                on_event({"event": "external_llama_evicted", "ts": time.time(), "evicted": evicted})

        return evicted

    def update_config(self, cfg: DuskyConfig) -> bool:
        """Apply updated config; evict running llama-server outside _lock if launch parameters changed."""
        with self._lock:
            old_fp = self._plan.fingerprint if self._plan is not None else self._cfg.llama_restart_fingerprint()
            self._cfg = cfg
            new_fp = cfg.llama_restart_fingerprint()
            should_stop = old_fp != new_fp and self._proc is not None and self._proc.poll() is None

        if should_stop:
            logger.info("llama-server config fingerprint changed; evicting running instance")
            self.stop(reason="config_changed")
            return True
        return False

    def mark_activity(self) -> None:
        with self._lock:
            self._last_activity_at = time.monotonic()

    def _idle_remaining_locked(self, *, session_active: bool) -> float | None:
        if self._proc is None or self._proc.poll() is not None:
            return None
        timeout_s = self._cfg.timeouts.llm_idle_timeout_s
        if timeout_s <= 0 or session_active:
            return float(timeout_s) if timeout_s > 0 else None
        elapsed = time.monotonic() - self._last_activity_at
        return max(0.0, timeout_s - elapsed)

    def idle_remaining_s(self, *, session_active: bool = False) -> float | None:
        with self._lock:
            return self._idle_remaining_locked(session_active=session_active)

    def check_idle(self, *, session_active: bool = False) -> bool:
        """Evict llama-server when idle timeout has elapsed and no session is active."""
        timeout_s = 0
        should_evict = False
        with self._lock:
            if not session_active and self._proc is not None and self._proc.poll() is None:
                timeout_s = self._cfg.timeouts.llm_idle_timeout_s
                if timeout_s > 0 and (time.monotonic() - self._last_activity_at) >= timeout_s:
                    should_evict = True

        if should_evict:
            logger.info(
                "llama-server idle for %ds; evicting to release VRAM and allow dGPU D3 sleep",
                timeout_s,
            )
            return self.stop(reason="idle_timeout")
        return False

    def ensure_running(
        self,
        *,
        timeout_s: float = 120.0,
        stop_event: threading.Event | None = None,
    ) -> tuple[str, int]:
        """Ensure llama-server is running and passing /health, returning (host, port)."""
        def _is_aborted() -> bool:
            return self._shutdown_event.is_set() or (stop_event is not None and stop_event.is_set())

        with self._start_lock:
            if _is_aborted():
                raise LlamaServerError("llama-server startup aborted by daemon shutdown")

            with self._lock:
                existing_proc = self._proc if (self._proc is not None and self._proc.poll() is None) else None
                existing_plan = self._plan if existing_proc is not None else None

            if existing_proc is not None and existing_plan is not None:
                if self._check_health_once(existing_plan.host, existing_plan.port, timeout=1.0):
                    with self._lock:
                        if self._proc is existing_proc and existing_proc.poll() is None:
                            self._ready = True
                            self._last_activity_at = time.monotonic()
                            return existing_plan.host, existing_plan.port
                else:
                    logger.warning("Existing llama-server failed health check; restarting")
                    self.stop(reason="unhealthy")

            if _is_aborted():
                raise LlamaServerError("llama-server startup aborted by daemon shutdown")

            with self._lock:
                cfg_snap = self._cfg

            # Re-verify no external GPU llama.cpp workload conflicts right before launch
            # (covers respawns after idle eviction).
            self.resolve_external_gpu_conflicts(cfg=cfg_snap)

            plan = build_launch_plan(cfg_snap)
            log_file = llama_log_path()
            log_file.parent.mkdir(parents=True, exist_ok=True)
            _rotate_log(log_file)

            logger.info(
                "Launching llama-server (%s/%s, bin=%s[%s], model=%s, bind=%s:%d): %s",
                plan.resolved_backend,
                plan.accelerator,
                plan.binary_path,
                plan.binary_source,
                Path(plan.model_path).name,
                plan.host,
                plan.port,
                plan.reason,
            )
            logger.debug("llama-server cmd: %s", " ".join(plan.cmd))

            proc = self._spawn_process(plan.cmd, plan.env, log_file)
            aborted_post_spawn = False
            with self._lock:
                if _is_aborted():
                    aborted_post_spawn = True
                else:
                    self._proc = proc
                    self._plan = plan
                    self._ready = False
                    self._started_at = time.monotonic()
                    self._last_activity_at = self._started_at

            if aborted_post_spawn:
                self._terminate_proc(proc, reason="aborted_startup")
                raise LlamaServerError("llama-server startup aborted by daemon shutdown")

            # Poll /health while holding _start_lock (serializing concurrent callers)
            # but releasing _lock (so status/stop commands never block during model load).
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if _is_aborted():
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
        """Gracefully stop llama-server (SIGTERM -> SIGKILL) outside _lock to release VRAM immediately."""
        with self._lock:
            proc = self._proc
            self._proc = None
            self._plan = None
            self._ready = False
            self._started_at = None

        if proc is None:
            return False
        return self._terminate_proc(proc, reason=reason, grace_s=grace_s)

    def shutdown(self) -> None:
        """Stop llama-server and cleanly shut down the daemon-lifetime spawner thread."""
        self._shutdown_event.set()
        self.stop(reason="daemon_shutdown")
        with self._launcher_lock:
            thread = self._launcher_thread
            self._launcher_thread = None
            if thread is not None and thread.is_alive():
                self._launcher_q.put(None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def status(
        self,
        *,
        session_active: bool = False,
        gpus: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        detected = detect_gpus(query_vram=False) if gpus is None else gpus
        bin_info = resolve_llama_server_binary()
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
            idle_rem = self._idle_remaining_locked(session_active=session_active)
            cfg_snap = self._cfg

        target = resolve_llama_backend(cfg_snap, gpus=detected)
        return {
            "running": running,
            "ready": ready,
            "pid": pid,
            "url": f"http://{plan.host}:{plan.port}" if plan is not None else None,
            "model_path": plan.model_path if plan is not None else cfg_snap.model.path,
            "binary_path": plan.binary_path if plan is not None else str(bin_info.path),
            "binary_source": plan.binary_source if plan is not None else bin_info.source,
            "configured_backend": cfg_snap.llama.backend,
            "resolved_backend": plan.resolved_backend if plan is not None else target["backend"],
            "accelerator": plan.accelerator if plan is not None else target.get("accelerator", "cpu"),
            "gpu_pci_id": plan.gpu_pci_id if plan is not None else (
                target["gpu"]["pci_id"] if isinstance(target.get("gpu"), dict) else None
            ),
            "uptime_s": uptime_s,
            "idle_remaining_s": round(idle_rem, 1) if idle_rem is not None else None,
            "gpu_runtime_status": gpu_runtime_status(detected),
        }
