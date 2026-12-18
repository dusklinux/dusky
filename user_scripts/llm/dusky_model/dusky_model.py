#!/usr/bin/env python3
"""Lightweight stdlib-only CLI trigger & controller for dusky_model (Python 3.15+).

Uses a lock-free Linux F_OFD_GETLK probe on daemon.lock so read-only/stop/config/ptt-stop commands
never contend with concurrent probes or daemon startup and never wake a socket-activated
idle daemon or dGPU.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Resolve sibling modules even when invoked via ~/.local/bin/dusky_model symlink.
_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from backends import unload_granite, unload_phonon
from config import (
    config_path,
    control_socket_path,
    detect_cpu_topology,
    detect_gpus,
    detect_pipewire_sources,
    discover_external_llama_processes,
    gpu_runtime_status,
    list_sessions,
    llama_log_path,
    load_config,
    load_session_turns,
    match_gpu,
    probe_daemon_lock,
    resolve_llama_backend,
    resolve_llama_server_binary,
    resolve_session_target,
    runtime_log_path,
    sessions_dir,
    update_config_values,
    verify_gguf_file,
)


# === Zero-Wake Liveness Probe & Socket RPC ===


def probe_running_daemon() -> tuple[bool, int | None]:
    """Check if daemon.py is live via lock-free F_OFD_GETLK without touching control.sock."""
    return probe_daemon_lock()


def _spawn_standalone_daemon(cfg_file: Path) -> None:
    """Fallback launcher when systemd user socket activation is unavailable."""
    sock_file = control_socket_path()
    sock_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
    env.pop("NOTIFY_SOCKET", None)
    env.pop("LISTEN_PID", None)
    env.pop("LISTEN_FDS", None)
    subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-u",
            str(_APP_DIR / "daemon.py"),
            "--config",
            str(cfg_file),
            "--socket",
            str(sock_file),
        ],
        cwd=str(_APP_DIR),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        running, _ = probe_running_daemon()
        if running and sock_file.exists():
            return
        time.sleep(0.03)
    raise TimeoutError(f"Standalone daemon failed to become ready (see {runtime_log_path()})")


def send_rpc(
    payload: dict[str, Any],
    *,
    cfg_file: Path,
    wake: bool,
    timeout: float = 15.0,
) -> dict[str, Any]:
    sock_path = control_socket_path()
    raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")

    def _connect_and_exchange() -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as sock:
            sock.settimeout(timeout)
            sock.connect(str(sock_path))
            sock.sendall(raw)
            buf = bytearray()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
        line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            raise RuntimeError("Daemon closed control socket without a reply")
        parsed = json.loads(line)
        if not isinstance(parsed, dict):
            raise ValueError("Daemon reply must be a JSON object")
        return parsed

    try:
        return _connect_and_exchange()
    except (FileNotFoundError, ConnectionRefusedError):
        if not wake:
            raise
        if shutil.which("systemctl") and os.environ.get("XDG_RUNTIME_DIR"):
            subprocess.run(
                ["systemctl", "--user", "start", "dusky_model.socket"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            try:
                return _connect_and_exchange()
            except (FileNotFoundError, ConnectionRefusedError):
                pass
        _spawn_standalone_daemon(cfg_file)
        return _connect_and_exchange()


def _warn_if_config_mismatch(resp: dict[str, Any], cfg_file: Path, *, explicit_config: bool) -> None:
    if not explicit_config:
        return
    daemon_cfg = resp.get("config_path")
    if not isinstance(daemon_cfg, str) or not daemon_cfg:
        return
    try:
        if Path(daemon_cfg).expanduser().resolve() != cfg_file.expanduser().resolve():
            print(
                f"dusky_model: warning: running daemon uses {daemon_cfg}, ignoring --config {cfg_file}",
                file=sys.stderr,
            )
    except OSError:
        pass


def _offline_status(cfg_file: Path) -> dict[str, Any]:
    cfg = load_config(cfg_file)
    gpus = detect_gpus(query_vram=False)
    target = resolve_llama_backend(cfg, gpus=gpus)
    bin_info = resolve_llama_server_binary()
    external_llama = discover_external_llama_processes(gpus=gpus)
    gpu_info = target.get("gpu")
    return {
        "ok": True,
        "running": False,
        "pid": None,
        "state": "idle",
        "config_path": str(cfg_file),
        "listen_mode": cfg.audio.listen_mode,
        "ptt_active": False,
        "vad_engine": cfg.vad.engine,
        "duplex_mode": cfg.audio.duplex_mode,
        "tts_delivery_mode": cfg.tts.delivery_mode,
        "show_thinking": cfg.logging.show_thinking,
        "playing": False,
        "turn_count": 0,
        "session_id": None,
        "session_path": None,
        "resumed": False,
        "loaded_turns": 0,
        "llama_binary": bin_info.to_dict(),
        "llama": {
            "running": False,
            "ready": False,
            "pid": None,
            "url": None,
            "model_path": cfg.model.path,
            "binary_path": str(bin_info.path),
            "binary_source": bin_info.source,
            "configured_backend": cfg.llama.backend,
            "resolved_backend": target["backend"],
            "accelerator": target.get("accelerator", "cpu"),
            "gpu_pci_id": gpu_info["pci_id"] if isinstance(gpu_info, dict) else None,
            "uptime_s": 0.0,
            "idle_remaining_s": None,
            "gpu_runtime_status": gpu_runtime_status(gpus),
        },
        "external_llama": external_llama,
        "gpu_runtime_status": gpu_runtime_status(gpus),
    }


def _format_external_proc_line(proc: dict[str, Any]) -> str:
    ep = f" on {proc['endpoint']}" if proc.get("endpoint") else ""
    if proc.get("gpu_bound"):
        vram = proc.get("vram_mib")
        mem_desc = f"{vram} MiB VRAM" if isinstance(vram, int) and vram > 0 else "GPU VRAM"
        conflict_note = " [VRAM holder]"
    else:
        mem_desc = "CPU-only (0 MiB VRAM)"
        conflict_note = ""
    return f"PID {proc.get('pid')} [{proc.get('owner', 'external')}] ({proc.get('name', 'llama')}{ep}, {mem_desc}){conflict_note}"


def _print_result(resp: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(resp, indent=2))
    else:
        if not resp.get("ok", True):
            print(f"error: {resp.get('error', 'unknown error')}", file=sys.stderr)
            return 1
        for key, value in resp.items():
            if key == "llama" and isinstance(value, dict):
                if value.get("running"):
                    llama_state = "running" if value.get("ready", True) else "starting"
                else:
                    llama_state = "stopped"
                print(
                    f"{'llama':22}: {llama_state} "
                    f"[{value.get('resolved_backend')}/{value.get('accelerator')}] "
                    f"model={Path(value['model_path']).name if value.get('model_path') else '(unset)'}"
                )
                if value.get("url"):
                    print(f"{'llama_url':22}: {value['url']} (pid={value.get('pid')})")
                if value.get("idle_remaining_s") is not None:
                    print(f"{'llama_idle_remaining':22}: {value['idle_remaining_s']}s")
            elif key == "llama_binary" and isinstance(value, dict):
                print(f"{'llama_binary':22}: {value.get('path')} [{value.get('source')}]")
            elif key in {"external_llama", "evicted_external_llama"} and isinstance(value, list):
                if not value:
                    continue
                for idx, proc in enumerate(value):
                    if not isinstance(proc, dict):
                        continue
                    label = key if idx == 0 else ""
                    print(f"{label:22}: {_format_external_proc_line(proc)}")
            else:
                print(f"{key:22}: {value}")
    return 0 if resp.get("ok") else 1


def _cmd_devices(cfg_file: Path, *, as_json: bool) -> int:
    cfg = load_config(cfg_file)
    gpus = detect_gpus(query_vram=True)
    target = resolve_llama_backend(cfg, gpus=gpus)
    bin_info = resolve_llama_server_binary()
    topo = detect_cpu_topology()
    pw = detect_pipewire_sources()

    payload = {
        "ok": True,
        "configured_backend": cfg.llama.backend,
        "configured_gpu_device": cfg.llama.gpu_device,
        "llama_binary": bin_info.to_dict(),
        "resolved": target,
        "gpus": gpus,
        "cpu_topology": {
            "logical_count": topo.logical_count,
            "hybrid_pcores": topo.hybrid_pcores,
            "decode_threads": topo.decode_threads,
            "decode_mask": topo.decode_mask,
            "prefill_threads": topo.prefill_threads,
            "prefill_mask": topo.prefill_mask,
        },
        "pipewire": pw,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Configured : backend={cfg.llama.backend}  gpu_device={cfg.llama.gpu_device}")
    print(f"Binary     : {bin_info.path} [{bin_info.source}] (cuda={bin_info.has_cuda}, vulkan={bin_info.has_vulkan})")
    print(f"Resolved   : {target['backend']} ({target['reason']})")
    print(
        f"CPU        : {topo.logical_count} logical | decode={topo.decode_threads}t ({topo.decode_mask}) "
        f"| prefill={topo.prefill_threads}t ({topo.prefill_mask}) | hybrid_pcores={topo.hybrid_pcores}"
    )
    print("\nGPUs (passive sysfs, zero dGPU wake):")
    if not gpus:
        print("  (none detected)")
    else:
        print(f"  {'PCI ID':10} {'TYPE':5} {'VENDOR':8} {'DRIVER':10} {'POWER':11} {'CUDA':5} {'VK':4} {'VRAM'}")
        for g in gpus:
            vram = f"{g['vram_mib']} MiB" if g["vram_mib"] else "-"
            print(
                f"  {g['pci_id']:10} {g['device_type']:5} {g['vendor']:8} {g['driver'] or '-':10} "
                f"{g['runtime_status']:11} {'yes' if g['cuda_capable'] else 'no':5} "
                f"{'yes' if g['vulkan_capable'] else 'no':4} {vram}"
            )
    print("\nPipeWire capture sources:")
    print(f"  AEC pair ready: {'yes (' + str(pw['aec_source']) + ')' if pw['aec_pair_ready'] else 'no'}")
    for src in pw["sources"]:
        print(f"  [{src['id']}] {src['name']} — {src['description']}")
    return 0


def _truncate_preview(text: str, width: int = 64) -> str:
    single = " ".join(text.split())
    if len(single) <= width:
        return single
    return single[: max(1, width - 1)].rstrip() + "…"


def _resolve_cli_resume_target(target: str) -> Path:
    resolved = resolve_session_target(target)
    turns, _ = load_session_turns(resolved)
    if not turns:
        raise ValueError(f"Session has no valid turns to resume: {resolved}")
    return resolved


def _print_resume_preview(
    session_path: Path,
    *,
    max_turns: int = 3,
    loaded_turns: int | None = None,
    total_turns: int | None = None,
) -> None:
    try:
        turns, _ = load_session_turns(session_path)
    except OSError:
        return
    if not turns:
        return
    total = total_turns if isinstance(total_turns, int) else len(turns)
    loaded = loaded_turns if isinstance(loaded_turns, int) else total
    shown = turns[-max_turns:]
    header = f"── Resumed {session_path.stem} ({loaded}/{total} turns in context; last {len(shown)} shown) ──"
    print(f"\033[2m{header}\033[0m", flush=True)
    for u_text, a_text in shown:
        print(f"\033[2m  You: {_truncate_preview(u_text, 96)}\033[0m", flush=True)
        print(f"\033[2m  Assistant: {_truncate_preview(a_text, 96)}\033[0m", flush=True)


def _cmd_sessions(cfg_file: Path, *, limit: int, as_json: bool) -> int:
    sdir = sessions_dir()
    items = list_sessions(limit=limit if limit > 0 else None, base_dir=sdir)

    active_path: Path | None = None
    running, _ = probe_running_daemon()
    if running:
        try:
            st = send_rpc({"cmd": "status"}, cfg_file=cfg_file, wake=False, timeout=2.0)
            raw_p = st.get("session_path")
            if isinstance(raw_p, str) and raw_p:
                active_path = Path(raw_p).expanduser().resolve()
        except Exception:
            active_path = None

    rows: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        is_active = active_path is not None and item.path == active_path
        rows.append(
            {
                "index": idx,
                "id": item.session_id,
                "path": str(item.path),
                "turn_count": item.turn_count,
                "malformed_lines": item.malformed_lines,
                "updated_at": item.updated_at,
                "last_user": item.last_user,
                "active": is_active,
            }
        )

    if as_json:
        print(
            json.dumps(
                {"ok": True, "sessions_dir": str(sdir), "count": len(rows), "sessions": rows},
                indent=2,
            )
        )
        return 0

    if not rows:
        print(f"No saved sessions found in {sdir}")
        return 0

    print(f"Saved sessions in {sdir} (newest first):")
    print(f"  {'#':>3}  {'SESSION':24} {'TURNS':>5}  {'UPDATED':19}  {'LAST USER'}")
    for r in rows:
        mark = "*" if r["active"] else " "
        preview = _truncate_preview(str(r["last_user"]), 56)
        print(f"{mark} {r['index']:>3}  {r['id']:24} {r['turn_count']:>5}  {r['updated_at'][:19]:19}  {preview}")
    return 0


def _watch_stream(cfg_file: Path, *, as_json: bool, stop_on_exit: bool = False) -> int:
    """Attach to daemon's NDJSON subscribe stream and render live mic, PTT, STT, thinking, LLM, and TTS feedback."""
    is_tty = sys.stdout.isatty() and not as_json
    sock_path = control_socket_path()
    waited_notice = False

    try:
        while True:
            running, _ = probe_running_daemon()
            if not running or not sock_path.exists():
                if stop_on_exit:
                    return 0
                if not waited_notice and not as_json:
                    print("Waiting for dusky_model daemon... (Ctrl+C to exit)", file=sys.stderr, flush=True)
                    waited_notice = True
                time.sleep(0.25)
                continue

            waited_notice = False
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
            try:
                sock.settimeout(5.0)
                sock.connect(str(sock_path))
                sock.sendall(b'{"cmd":"subscribe"}\n')
                sock.settimeout(0.5)
            except OSError:
                sock.close()
                time.sleep(0.25)
                continue

            status_visible = False
            streaming_thinking = False
            streaming_llm = False
            tts_playing = False
            listen_mode = "vad"
            ptt_recording = False
            cur_state = "active"
            cur_phase = "listening"
            buf = bytearray()

            def idle_phase() -> str:
                if cur_state == "paused":
                    return "paused"
                if cur_state != "active":
                    return "idle"
                if ptt_recording:
                    return "PTT RECORDING"
                if tts_playing:
                    return "PLAYING"
                return "PTT READY" if listen_mode == "ptt" else "listening"

            def clear_status() -> None:
                nonlocal status_visible
                if is_tty and status_visible:
                    sys.stdout.write("\r\033[K")
                    sys.stdout.flush()
                    status_visible = False

            def draw_status(line: str) -> None:
                nonlocal status_visible
                if is_tty and not streaming_llm and not streaming_thinking:
                    sys.stdout.write(f"\r\033[K{line}")
                    sys.stdout.flush()
                    status_visible = True

            def close_streams(*, interrupted: bool = False, suffix: str = "") -> None:
                nonlocal streaming_thinking, streaming_llm
                tail_note = suffix or (" [interrupted]" if interrupted else "")
                if streaming_thinking:
                    if tail_note:
                        sys.stdout.write(tail_note)
                    if is_tty:
                        sys.stdout.write("\033[0m")
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    streaming_thinking = False
                if streaming_llm:
                    if tail_note:
                        sys.stdout.write(tail_note)
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    streaming_llm = False

            try:
                while True:
                    try:
                        chunk = sock.recv(4096)
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while b"\n" in buf:
                        raw_line, _, rest = buf.partition(b"\n")
                        buf = bytearray(rest)
                        text_line = raw_line.decode("utf-8", errors="replace").strip()
                        if not text_line:
                            continue
                        if as_json:
                            print(text_line, flush=True)
                            if stop_on_exit:
                                try:
                                    ev_j = json.loads(text_line)
                                    if ev_j.get("event") == "state" and str(ev_j.get("state") or "idle") == "idle":
                                        return 0
                                except ValueError:
                                    pass
                            continue
                        try:
                            ev = json.loads(text_line)
                        except ValueError:
                            continue
                        kind = ev.get("event")

                        if kind == "state":
                            cur_state = str(ev.get("state") or "idle")
                            tts_playing = bool(ev.get("playing", False))
                            if isinstance(ev.get("listen_mode"), str):
                                listen_mode = ev["listen_mode"]
                            ptt_recording = bool(ev.get("ptt_active", False))
                            cur_phase = idle_phase()
                            close_streams()
                            clear_status()
                            vad_name = ev.get("vad_engine", "auto")
                            tts_mode = ev.get("tts_delivery_mode", "full")
                            llama_info = ev.get("llama") or {}
                            model_name = Path(llama_info["model_path"]).name if llama_info.get("model_path") else "unset"
                            sess_id = ev.get("session_id")
                            sess_parts: list[str] = []
                            if isinstance(sess_id, str) and sess_id:
                                sess_parts.append(f"session={sess_id}")
                            if ev.get("resumed"):
                                sess_parts.append(
                                    f"resumed={ev.get('loaded_turns', 0)}/{ev.get('turn_count', 0)}"
                                )
                            elif ev.get("turn_count"):
                                sess_parts.append(f"turns={ev.get('turn_count', 0)}")
                            sess_str = (" " + " ".join(sess_parts)) if sess_parts else ""
                            print(
                                f"[{cur_state}] mode={listen_mode} vad={vad_name} tts={tts_mode} model={model_name}{sess_str} "
                                f"(Ctrl+C to {'stop' if stop_on_exit else 'detach'})",
                                flush=True,
                            )
                            if stop_on_exit and cur_state == "idle":
                                return 0
                            if listen_mode == "ptt" and cur_state == "active":
                                draw_status(f"[{cur_phase:13}] ready")
                        elif kind == "external_llama_evicted":
                            evicted = ev.get("evicted")
                            if isinstance(evicted, list) and evicted:
                                clear_status()
                                items = ", ".join(
                                    _format_external_proc_line(p) for p in evicted if isinstance(p, dict)
                                )
                                if items:
                                    print(f"[vram-handoff] Stopped external llama-server: {items}", flush=True)
                        elif kind == "mic_level":
                            db = float(ev.get("db", -70.0))
                            prob = float(ev.get("prob", 0.0))
                            triggered = bool(ev.get("triggered"))
                            playing = bool(ev.get("playing")) or tts_playing
                            is_ptt_rec = bool(ev.get("ptt_recording")) or ptt_recording
                            norm = max(0.0, min(1.0, (db + 65.0) / 50.0))
                            filled = int(round(norm * 10))
                            bar = "█" * filled + "░" * (10 - filled)
                            if is_ptt_rec:
                                draw_status(f"[PTT RECORDING] mic [{bar}] {db:5.1f} dB")
                            else:
                                label = "SPEAKING" if triggered else ("PLAYING" if playing else cur_phase)
                                draw_status(f"[{label:13}] mic [{bar}] {db:5.1f} dB  vad={prob:.2f}")
                        elif kind == "ptt_start":
                            cur_state = "active"
                            tts_playing = False
                            ptt_recording = True
                            close_streams(interrupted=True)
                            cur_phase = "PTT RECORDING"
                            draw_status("[PTT RECORDING] recording...")
                        elif kind == "ptt_stop":
                            ptt_recording = False
                            cur_phase = "transcribing"
                            draw_status("[transcribing ] running dusky_granite...")
                        elif kind == "ptt_cancelled":
                            ptt_recording = False
                            cur_phase = idle_phase()
                            draw_status(f"[{cur_phase:13}] ready")
                        elif kind == "vad_speech_start":
                            cur_phase = "SPEAKING"
                            if ev.get("barge_in"):
                                tts_playing = False
                                close_streams(interrupted=True)
                                clear_status()
                                print("⚡ Barge-in detected", flush=True)
                            else:
                                draw_status("[SPEAKING     ] listening...")
                        elif kind == "vad_speech_cancelled":
                            cur_phase = idle_phase()
                            draw_status(f"[{cur_phase:13}] ready")
                        elif kind == "stt_start":
                            cur_phase = "transcribing"
                            draw_status("[transcribing ] running dusky_granite...")
                        elif kind == "stt_empty":
                            cur_phase = idle_phase()
                            draw_status(f"[{cur_phase:13}] (no speech recognized)")
                        elif kind == "stt_aborted":
                            if not streaming_llm and not streaming_thinking:
                                cur_phase = idle_phase()
                                draw_status(f"[{cur_phase:13}] ready")
                        elif kind == "stt_done":
                            cur_phase = "thinking"
                            close_streams()
                            clear_status()
                            ms = ev.get("elapsed_ms", 0)
                            print(f"\nYou ({ms:.0f}ms): {ev.get('text', '')}", flush=True)
                        elif kind == "llm_start":
                            cur_phase = "thinking"
                            draw_status("[thinking     ] generating...")
                        elif kind == "llm_thinking":
                            if not streaming_thinking:
                                clear_status()
                                sys.stdout.write("\033[2m[Thinking]: " if is_tty else "[Thinking]: ")
                                streaming_thinking = True
                            sys.stdout.write(str(ev.get("text", "")))
                            sys.stdout.flush()
                        elif kind == "llm_delta":
                            if streaming_thinking:
                                close_streams()
                            if not streaming_llm:
                                clear_status()
                                sys.stdout.write("Assistant: ")
                                streaming_llm = True
                            sys.stdout.write(str(ev.get("text", "")))
                            sys.stdout.flush()
                        elif kind == "llm_reset":
                            if streaming_llm:
                                close_streams(suffix=" [discarded]")
                            elif streaming_thinking:
                                close_streams()
                        elif kind == "llm_done":
                            close_streams(interrupted=bool(ev.get("cancelled")))
                            timings = ev.get("timings")
                            parts: list[str] = []
                            if isinstance(timings, dict):
                                p_tps = timings.get("prompt_per_second")
                                g_tps = timings.get("predicted_per_second")
                                if p_tps is None and timings.get("prompt_ms"):
                                    p_tps = float(timings.get("prompt_n", 0)) / (float(timings["prompt_ms"]) / 1000.0)
                                if g_tps is None and timings.get("predicted_ms"):
                                    g_tps = float(timings.get("predicted_n", 0)) / (float(timings["predicted_ms"]) / 1000.0)
                                if isinstance(p_tps, (int, float)):
                                    parts.append(f"Prompt: {float(p_tps):.1f} t/s")
                                if isinstance(g_tps, (int, float)):
                                    parts.append(f"Generation: {float(g_tps):.1f} t/s")
                            usage = ev.get("usage")
                            ctx_size = ev.get("ctx_size")
                            if isinstance(ctx_size, int) and not isinstance(ctx_size, bool) and ctx_size > 0:
                                total_tok: int | None = None
                                if isinstance(usage, dict):
                                    raw_total = usage.get("total_tokens")
                                    if isinstance(raw_total, int) and not isinstance(raw_total, bool):
                                        total_tok = raw_total
                                    else:
                                        p_tok = usage.get("prompt_tokens")
                                        c_tok = usage.get("completion_tokens")
                                        if (
                                            isinstance(p_tok, int)
                                            and not isinstance(p_tok, bool)
                                            and isinstance(c_tok, int)
                                            and not isinstance(c_tok, bool)
                                        ):
                                            total_tok = p_tok + c_tok
                                if total_tok is None and isinstance(timings, dict):
                                    t_vals = [
                                        timings.get(k)
                                        for k in ("cache_n", "prompt_n", "predicted_n")
                                        if isinstance(timings.get(k), int) and not isinstance(timings.get(k), bool)
                                    ]
                                    if t_vals:
                                        total_tok = sum(t_vals)
                                if total_tok is not None and total_tok >= 0:
                                    pct = (total_tok / ctx_size) * 100.0
                                    parts.append(f"Ctx: {total_tok:,}/{ctx_size:,} ({pct:.1f}%)")
                            if parts:
                                clear_status()
                                speed_line = f"[ {' | '.join(parts)} ]"
                                print(f"\033[2m{speed_line}\033[0m" if is_tty else speed_line, flush=True)
                            cur_phase = idle_phase()
                            if listen_mode == "ptt" and not tts_playing:
                                draw_status(f"[{cur_phase:13}] ready")
                        elif kind == "tts_start":
                            tts_playing = True
                            cur_phase = "PLAYING"
                            ttfa = ev.get("ttfa_ms", 0)
                            draw_status(f"[PLAYING      ] ♪ Speaking (TTFA {ttfa:.0f}ms)...")
                        elif kind == "tts_done":
                            tts_playing = False
                            cur_phase = idle_phase()
                            draw_status(f"[{cur_phase:13}] ready")
                        elif kind == "barge_in" and ev.get("manual"):
                            tts_playing = False
                            close_streams(interrupted=True)
                            clear_status()
                            cur_phase = idle_phase()
                            print("⚡ Manual interrupt", flush=True)
                        elif kind == "error":
                            close_streams()
                            clear_status()
                            cur_phase = idle_phase()
                            print(
                                f"[error:{ev.get('stage', 'daemon')}] {ev.get('message', '')}",
                                file=sys.stderr,
                                flush=True,
                            )
            finally:
                close_streams()
                clear_status()
                sock.close()

            if stop_on_exit:
                return 0
            if not as_json:
                print("[disconnected from daemon]", file=sys.stderr, flush=True)
            time.sleep(0.25)
    except KeyboardInterrupt:
        if is_tty:
            sys.stdout.write("\033[0m\r\033[K")
            sys.stdout.flush()
        if stop_on_exit:
            running, _ = probe_running_daemon()
            if running:
                try:
                    send_rpc({"cmd": "stop"}, cfg_file=cfg_file, wake=False)
                except OSError:
                    pass
            if not as_json:
                print("\nVoice session stopped (llama-server stays warm until idle timeout).", file=sys.stderr)
        elif not as_json:
            print("\nDetached (voice session still running; run 'dusky_model stop' to end).", file=sys.stderr)
        return 0


def _build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("--config", type=Path, default=None, help="Path to config.toml")
    root_common.add_argument("--json", action="store_true", help="Emit structured JSON output")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="Path to config.toml")
    sub_common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit structured JSON output")

    ap = argparse.ArgumentParser(
        prog="dusky_model",
        parents=[root_common],
        description="Dusky Model — Local Arch/Hyprland voice-to-voice orchestrator controller",
    )
    sub = ap.add_subparsers(dest="command")

    p_toggle = sub.add_parser("toggle", parents=[sub_common], help="Start or stop a voice session (default hotkey action)")
    p_toggle.add_argument("-w", "--watch", action="store_true", help="Attach live terminal view when starting")
    p_toggle.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const="latest",
        default=None,
        metavar="TARGET",
        help="When starting from idle, resume a saved session (default: latest)",
    )

    p_start = sub.add_parser("start", parents=[sub_common], help="Start a voice conversation session")
    p_start.add_argument("-w", "--watch", action="store_true", help="Attach live terminal view after starting")
    p_start.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const="latest",
        default=None,
        metavar="TARGET",
        help="Resume a saved session (default: latest, or index / session ID / path)",
    )

    sub.add_parser("watch", parents=[sub_common], help="Stream live mic/VAD/PTT/STT/thinking/LLM/TTS feedback in terminal")

    p_chat = sub.add_parser("chat", parents=[sub_common], help="Start voice session with live terminal view (Ctrl+C stops session)")
    p_chat.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const="latest",
        default=None,
        metavar="TARGET",
        help="Resume a saved session (default: latest, or index / session ID / path)",
    )

    p_resume = sub.add_parser(
        "resume",
        parents=[sub_common],
        help="Resume a saved chat session with live terminal view (Ctrl+C stops session)",
    )
    p_resume.add_argument(
        "target",
        nargs="?",
        default="latest",
        help="Session target: 'latest' (default), 1-based index, session ID/timestamp, or .jsonl path",
    )
    p_resume.add_argument(
        "-d",
        "--detach",
        action="store_true",
        help="Start/switch resumed session without attaching live terminal view",
    )

    p_sessions = sub.add_parser("sessions", parents=[sub_common], help="List saved chat sessions (zero-wake)")
    p_sessions.add_argument(
        "-n",
        "--limit",
        type=int,
        default=20,
        help="Maximum saved sessions to show (default: 20; 0 for all)",
    )
    sub.add_parser("stop", parents=[sub_common], help="Stop the active voice session (zero-wake when idle)")
    sub.add_parser("pause", parents=[sub_common], help="Pause or resume microphone capture")
    sub.add_parser("interrupt", parents=[sub_common], help="Manual barge-in: abort LLM and flush TTS")
    sub.add_parser("reset", parents=[sub_common], help="Clear conversation history for the current session")
    sub.add_parser("status", parents=[sub_common], help="Show daemon, llama-server, external VRAM, and dGPU status (zero-wake)")
    sub.add_parser("reload", parents=[sub_common], help="Reload config.toml (zero-wake no-op when stopped)")
    sub.add_parser("devices", parents=[sub_common], help="Show passive GPU D3 state, CPU topology, and PipeWire sources")

    p_mode = sub.add_parser("mode", parents=[sub_common], help="Switch listening mode (vad | ptt)")
    p_mode.add_argument("listen_mode", choices=("vad", "ptt"))

    sub.add_parser("ptt-start", parents=[sub_common], help="Push-to-Talk press: interrupt playback and begin recording")
    sub.add_parser("ptt-stop", parents=[sub_common], help="Push-to-Talk release: finalize recording and send to STT (zero-wake)")
    sub.add_parser("ptt-toggle", parents=[sub_common], help="Push-to-Talk tap-to-start / tap-to-send toggle")

    p_backend = sub.add_parser("backend", parents=[sub_common], help="Switch llama-server backend (auto | gpu | cpu)")
    p_backend.add_argument("mode", choices=("auto", "gpu", "cpu"))
    p_backend.add_argument("--gpu-device", default=None, help="Optional PCI ID or vendor filter (e.g. 01:00.0, nvidia)")

    p_model = sub.add_parser("model", parents=[sub_common], help="Validate and switch active GGUF model")
    p_model.add_argument("path", type=Path, help="Path to GGUF model file")

    p_unload = sub.add_parser("unload", parents=[sub_common], help="Stop session and immediately evict llama-server VRAM")
    p_unload.add_argument(
        "--all",
        action="store_true",
        help="Also unload dusky_granite (STT) and active dusky_phonon (TTS)",
    )

    p_logs = sub.add_parser("logs", parents=[sub_common], help="Follow runtime logs (tail -F)")
    p_logs.add_argument("--llama", action="store_true", help="Follow llama-server.log instead of runtime.log")

    p_update = sub.add_parser("update", parents=[sub_common], help="Run setup.sh to check/rebuild latest llama.cpp")
    p_update.add_argument("setup_args", nargs=argparse.REMAINDER, help="Arguments forwarded to setup.sh")

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    cmd = args.command or "toggle"
    explicit_config = args.config is not None
    cfg_file = config_path(args.config)
    as_json = bool(args.json)

    if cmd == "devices":
        return _cmd_devices(cfg_file, as_json=as_json)

    if cmd == "sessions":
        return _cmd_sessions(cfg_file, limit=args.limit, as_json=as_json)

    if cmd == "logs":
        log_file = llama_log_path() if args.llama else runtime_log_path()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.touch(exist_ok=True)
        os.execvp("tail", ["tail", "-n", "50", "-F", str(log_file)])

    if cmd == "update":
        setup_script = _APP_DIR / "setup.sh"
        if not setup_script.is_file():
            return _print_result({"ok": False, "error": f"setup.sh not found at {setup_script}"}, as_json=as_json)
        os.execv(str(setup_script), [str(setup_script), *args.setup_args])

    running, _pid = probe_running_daemon()

    if cmd == "status":
        if not running:
            return _print_result(_offline_status(cfg_file), as_json=as_json)
        resp = send_rpc({"cmd": "status"}, cfg_file=cfg_file, wake=False)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        return _print_result(resp, as_json=as_json)

    if cmd == "watch":
        return _watch_stream(cfg_file, as_json=as_json, stop_on_exit=False)

    if cmd == "resume":
        resolved = _resolve_cli_resume_target(args.target)
        resp = send_rpc({"cmd": "resume", "target": str(resolved)}, cfg_file=cfg_file, wake=True)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        if not resp.get("ok"):
            return _print_result(resp, as_json=as_json)
        if args.detach:
            rc = _print_result(resp, as_json=as_json)
            if not as_json and sys.stdout.isatty():
                print("Tip: run 'dusky_model watch' for live mic/transcript feedback.")
            return rc
        if not as_json:
            if resp.get("warning"):
                print(f"dusky_model: warning: {resp['warning']}", file=sys.stderr)
            if sys.stdout.isatty():
                _print_resume_preview(
                    resolved,
                    loaded_turns=resp.get("loaded_turns"),
                    total_turns=resp.get("turn_count"),
                )
        return _watch_stream(cfg_file, as_json=as_json, stop_on_exit=True)

    if cmd == "chat":
        payload: dict[str, Any] = {"cmd": "start"}
        resolved_resume: Path | None = None
        if args.resume is not None:
            resolved_resume = _resolve_cli_resume_target(args.resume)
            payload["resume"] = str(resolved_resume)
        resp = send_rpc(payload, cfg_file=cfg_file, wake=True)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        if not resp.get("ok"):
            return _print_result(resp, as_json=as_json)
        if resolved_resume is not None and not as_json:
            if resp.get("warning"):
                print(f"dusky_model: warning: {resp['warning']}", file=sys.stderr)
            if sys.stdout.isatty():
                _print_resume_preview(
                    resolved_resume,
                    loaded_turns=resp.get("loaded_turns"),
                    total_turns=resp.get("turn_count"),
                )
        return _watch_stream(cfg_file, as_json=as_json, stop_on_exit=True)

    if cmd in {"toggle", "start"}:
        payload = {"cmd": cmd}
        resume_arg = getattr(args, "resume", None)
        if resume_arg is not None:
            if cmd == "toggle" and running:
                payload["resume"] = resume_arg
            else:
                payload["resume"] = str(_resolve_cli_resume_target(resume_arg))
        resp = send_rpc(payload, cfg_file=cfg_file, wake=True)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        if not resp.get("ok"):
            return _print_result(resp, as_json=as_json)
        if getattr(args, "watch", False) and resp.get("state") in {"active", "paused"}:
            if not as_json:
                if resp.get("warning"):
                    print(f"dusky_model: warning: {resp['warning']}", file=sys.stderr)
                sess_path = resp.get("session_path")
                if resp.get("resumed") and isinstance(sess_path, str) and sys.stdout.isatty():
                    _print_resume_preview(
                        Path(sess_path),
                        loaded_turns=resp.get("loaded_turns"),
                        total_turns=resp.get("turn_count"),
                    )
            return _watch_stream(cfg_file, as_json=as_json, stop_on_exit=False)
        rc = _print_result(resp, as_json=as_json)
        if cmd == "start" and not as_json and sys.stdout.isatty():
            print("Tip: run 'dusky_model watch' (or 'dusky_model chat') for live mic/transcript feedback.")
        return rc

    if cmd == "mode":
        if running:
            resp = send_rpc({"cmd": "set_listen_mode", "mode": args.listen_mode}, cfg_file=cfg_file, wake=False)
            _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
            return _print_result(resp, as_json=as_json)
        update_config_values({("audio", "listen_mode"): args.listen_mode}, path=cfg_file)
        return _print_result({**_offline_status(cfg_file), "event": "listen_mode_updated_offline"}, as_json=as_json)

    if cmd == "ptt-stop":
        # Strictly zero-wake so Hyprland bindr releases never wake an idle daemon.
        if not running:
            return _print_result({**_offline_status(cfg_file), "event": "ptt_idle"}, as_json=as_json)
        resp = send_rpc({"cmd": "ptt_stop"}, cfg_file=cfg_file, wake=False)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        return _print_result(resp, as_json=as_json)

    if cmd in {"ptt-start", "ptt-toggle"}:
        def _notify_if_hotkey_error(result: dict[str, Any]) -> None:
            if result.get("ok") or as_json or sys.stdout.isatty():
                return
            notify_bin = shutil.which("notify-send")
            if not notify_bin:
                return
            msg = str(result.get("error") or "Push-to-Talk failed")
            try:
                subprocess.run(
                    [notify_bin, "-u", "normal", "-a", "dusky_model", "Dusky Model PTT", msg],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass

        if not running:
            cfg = load_config(cfg_file)
            if cfg.audio.listen_mode != "ptt":
                err_resp = {
                    "ok": False,
                    "error": "listen_mode is 'vad'; switch with: dusky_model mode ptt",
                    "state": "idle",
                }
                _notify_if_hotkey_error(err_resp)
                return _print_result(err_resp, as_json=as_json)
        rpc_cmd = "ptt_start" if cmd == "ptt-start" else "ptt_toggle"
        resp = send_rpc({"cmd": rpc_cmd}, cfg_file=cfg_file, wake=True)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        _notify_if_hotkey_error(resp)
        return _print_result(resp, as_json=as_json)

    if cmd == "stop":
        if not running:
            return _print_result({**_offline_status(cfg_file), "event": "already_stopped"}, as_json=as_json)
        resp = send_rpc({"cmd": "stop"}, cfg_file=cfg_file, wake=False)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        return _print_result(resp, as_json=as_json)

    if cmd == "pause":
        if not running:
            return _print_result({"ok": False, "error": "No active voice session", "state": "idle"}, as_json=as_json)
        resp = send_rpc({"cmd": "pause"}, cfg_file=cfg_file, wake=False)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        return _print_result(resp, as_json=as_json)

    if cmd in {"interrupt", "reset"}:
        if not running:
            return _print_result({**_offline_status(cfg_file), "event": "not_running"}, as_json=as_json)
        resp = send_rpc({"cmd": cmd}, cfg_file=cfg_file, wake=False)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        return _print_result(resp, as_json=as_json)

    if cmd == "reload":
        load_config(cfg_file)
        if not running:
            return _print_result({**_offline_status(cfg_file), "event": "config_validated_idle"}, as_json=as_json)
        resp = send_rpc({"cmd": "reload"}, cfg_file=cfg_file, wake=False)
        _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
        return _print_result(resp, as_json=as_json)

    if cmd == "backend":
        gpu_dev = args.gpu_device
        if gpu_dev is not None and gpu_dev.lower() != "auto":
            gpus = detect_gpus(query_vram=False)
            matched = match_gpu(gpus, gpu_dev)
            if matched is None:
                return _print_result(
                    {
                        "ok": False,
                        "error": f"No GPU matched {gpu_dev!r}",
                        "available_gpus": [f"{g['pci_id']} ({g['vendor']} {g['device_type']})" for g in gpus],
                    },
                    as_json=as_json,
                )
            gpu_dev = matched["pci_id"]

        if running:
            payload: dict[str, Any] = {"cmd": "set_backend", "backend": args.mode}
            if gpu_dev is not None:
                payload["gpu_device"] = gpu_dev
            resp = send_rpc(payload, cfg_file=cfg_file, wake=False)
            _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
            return _print_result(resp, as_json=as_json)

        updates: dict[tuple[str, str], Any] = {("llama", "backend"): args.mode}
        if gpu_dev is not None:
            updates[("llama", "gpu_device")] = gpu_dev
        elif args.mode == "auto":
            updates[("llama", "gpu_device")] = "auto"
        update_config_values(updates, path=cfg_file)
        return _print_result({**_offline_status(cfg_file), "event": "backend_updated_offline"}, as_json=as_json)

    if cmd == "model":
        resolved = verify_gguf_file(args.path, "GGUF model")
        if running:
            resp = send_rpc({"cmd": "set_model", "path": str(resolved)}, cfg_file=cfg_file, wake=False)
            _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
            return _print_result(resp, as_json=as_json)
        update_config_values({("model", "path"): str(resolved)}, path=cfg_file)
        return _print_result(
            {**_offline_status(cfg_file), "event": "model_updated_offline", "model_path": str(resolved)},
            as_json=as_json,
        )

    if cmd == "unload":
        if running:
            unload_payload: dict[str, Any] = {"cmd": "unload"}
            if args.all:
                unload_payload["all"] = True
            resp = send_rpc(
                unload_payload,
                cfg_file=cfg_file,
                wake=False,
                timeout=35.0 if args.all else 15.0,
            )
            _warn_if_config_mismatch(resp, cfg_file, explicit_config=explicit_config)
            if args.all and "dusky_granite" not in resp:
                cfg = load_config(cfg_file)
                resp["dusky_granite"] = unload_granite(cfg.stt.trigger_bin)
            if args.all and "dusky_phonon" not in resp:
                resp["dusky_phonon"] = unload_phonon()
        else:
            resp = {**_offline_status(cfg_file), "event": "already_unloaded", "llama_evicted": False}
            if args.all:
                cfg = load_config(cfg_file)
                resp["dusky_granite"] = unload_granite(cfg.stt.trigger_bin)
                resp["dusky_phonon"] = unload_phonon()
        return _print_result(resp, as_json=as_json)

    ap.error(f"Unhandled command: {cmd}")
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        if "--json" in sys.argv[1:]:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"dusky_model: {exc}", file=sys.stderr)
        sys.exit(1)
