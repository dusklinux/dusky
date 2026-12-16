#!/usr/bin/env python3
"""Socket-activated Python 3.15+ local voice-to-voice orchestrator daemon for Arch/Hyprland.

Owns:
  - systemd Type=notify readiness + SD_LISTEN_FDS Unix SOCK_STREAM JSON control plane
  - Exclusive Linux OFD daemon.lock (acquired before logging; enables lock-free F_OFD_GETLK CLI probes)
  - Queue-coupled 5-thread voice pipeline: PipeWireCapture -> VAD/PTT -> GraniteSTT -> LlamaLLM -> PhononTTS
  - Single-owner VAD/PTT thread safety via unified AudioChannel
  - Coordinated GPU VRAM handoff with external llama.cpp processes and peer STT/TTS services
  - Session lifecycle (idle / active / paused), Push-to-Talk, barge-in cancellation, and VRAM/D3 idle eviction
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from types import FrameType
from typing import Any

from audio_vad import (
    AudioChannel,
    AudioControl,
    CancelScope,
    PipeWireCapture,
    SpeculativeTurnTracker,
    VADAudio,
    VADProcessor,
)
from backends import (
    PIPELINE_END,
    ConversationHistory,
    EndOfResponse,
    GraniteSTTClient,
    LlamaLLMClient,
    PhononTTSClient,
    ResetResponse,
    Transcription,
    TTSChunk,
    drain_latest_vad_audio,
    sweep_stale_turns_dir,
    unload_granite,
    unload_phonon,
)
from config import (
    DuskyConfig,
    acquire_daemon_lock,
    config_path,
    control_socket_path,
    detect_gpus,
    discover_external_llama_processes,
    ensure_jsonl_newline_boundary,
    gpu_runtime_status,
    load_config,
    load_session_turns,
    new_session_path,
    release_daemon_lock,
    resolve_llama_server_binary,
    resolve_session_target,
    runtime_log_path,
    update_config_values,
    verify_gguf_file,
)
from llama_server import LlamaServerError, LlamaServerManager, validate_launch_prereqs

logger = logging.getLogger("dusky_model.daemon")

_MAX_LOG_BYTES = 2 * 1024 * 1024
_WAV_SWEEP_INTERVAL_S = 60.0


# === Systemd Notification & Logging Setup ===


def sd_notify(state: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
            sock.sendto(state.encode("utf-8"), addr)
    except OSError:
        pass


def setup_logging(level_name: str) -> None:
    log_file = runtime_log_path()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_file.is_file() and log_file.stat().st_size > _MAX_LOG_BYTES:
            os.replace(log_file, log_file.with_name(f"{log_file.name}.1"))
    except OSError:
        pass

    level = getattr(logging, level_name.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except OSError:
            pass

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)


# === Queue-Coupled Voice Pipeline ===


class _PttIndicator:
    """Blinking top-right recording dot indicator matching dusky_recorder (mako app-name=dusky-recorder)."""

    def __init__(self, *, enabled: bool = True) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._enabled = enabled
        self._active = False
        self._shutdown = False
        self._gen = 0
        self._notif_id = 0
        self._thread: threading.Thread | None = None
        self._notify_send = shutil.which("notify-send")
        self._busctl = shutil.which("busctl")

    def start(self) -> None:
        with self._lock:
            if not self._enabled or self._shutdown or not self._notify_send:
                return
            self._active = True
            self._gen += 1
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="ptt-indicator", daemon=True)
                self._thread.start()
            self._wake.set()

    def stop(self) -> None:
        with self._lock:
            if not self._active and self._notif_id == 0:
                return
            self._active = False
            self._gen += 1
            self._wake.set()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = enabled
            if not enabled:
                self._active = False
                self._gen += 1
                self._wake.set()

    def shutdown(self) -> None:
        with self._lock:
            self._active = False
            self._shutdown = True
            self._gen += 1
            self._wake.set()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def _close_notif(self, notif_id: int) -> None:
        if notif_id <= 0 or not self._busctl:
            return
        try:
            subprocess.run(
                [
                    self._busctl,
                    "--user",
                    "--timeout=1",
                    "call",
                    "org.freedesktop.Notifications",
                    "/org/freedesktop/Notifications",
                    "org.freedesktop.Notifications",
                    "CloseNotification",
                    "u",
                    str(notif_id),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
        except Exception:
            pass

    def _run(self) -> None:
        symbol = ""
        while True:
            with self._lock:
                active = self._active
                shutdown = self._shutdown
                gen = self._gen
                cur_id = self._notif_id

            if not active:
                if cur_id > 0:
                    self._close_notif(cur_id)
                    with self._lock:
                        if self._notif_id == cur_id:
                            self._notif_id = 0
                symbol = ""
                if shutdown:
                    return
                with self._lock:
                    if self._active or self._shutdown or self._gen != gen:
                        continue
                    self._wake.clear()
                self._wake.wait()
                continue

            next_id = 0
            try:
                res = subprocess.run(
                    [
                        self._notify_send,
                        "-p",
                        "-r",
                        str(cur_id),
                        "-a",
                        "dusky-recorder",
                        "-t",
                        "0",
                        symbol,
                        "",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                if res.returncode == 0:
                    raw = res.stdout.strip()
                    if raw.isdigit():
                        parsed = int(raw)
                        if 1 <= parsed <= 9_999_999_999:
                            next_id = parsed
            except Exception:
                next_id = 0

            if next_id <= 0:
                self._wake.wait(timeout=1.0)
                with self._lock:
                    if self._gen == gen:
                        self._wake.clear()
                continue

            stale = False
            with self._lock:
                if not self._active or self._shutdown or self._gen != gen:
                    stale = True
                    if self._notif_id == cur_id:
                        self._notif_id = 0
                else:
                    self._notif_id = next_id
            if stale:
                self._close_notif(next_id)
                continue

            symbol = " " if symbol == "" else ""
            self._wake.wait(timeout=1.0)
            with self._lock:
                if self._gen == gen:
                    self._wake.clear()


class VoicePipeline:
    """Active voice conversation session connecting PipeWire, VAD/PTT, Granite STT, llama-server, and Phonon TTS."""

    def __init__(
        self,
        cfg: DuskyConfig,
        llama_mgr: LlamaServerManager,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        resume_path: Path | None = None,
        resume_turns: Sequence[tuple[str, str]] | None = None,
    ) -> None:
        self._cfg = cfg
        self._llama_mgr = llama_mgr
        self._on_event = on_event
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()
        self._response_playing = threading.Event()
        self._ptt_active = threading.Event()
        self._ptt_indicator = _PttIndicator(enabled=cfg.audio.ptt_indicator)
        self._cancel_scope = CancelScope()
        self._speculative_turns = SpeculativeTurnTracker(
            unanswered_reopen_ms=max(cfg.vad.speculative_reopen_ms, 2000)
        )
        self._history = ConversationHistory(max_history_turns=cfg.generation.max_history_turns)

        self._audio_ch = AudioChannel(max_pcm=128)
        self._vad_q: Queue[Any] = Queue()
        self._stt_q: Queue[Any] = Queue()
        self._tts_q: Queue[Any] = Queue()

        self._vad = VADProcessor(
            cfg,
            cancel_scope=self._cancel_scope,
            speculative_turns=self._speculative_turns,
            response_playing=self._response_playing,
            on_barge_in=self._handle_barge_in,
            on_abort_llm=self._handle_abort_llm,
            on_event=on_event,
        )
        self._capture = PipeWireCapture(
            cfg,
            out_channel=self._audio_ch,
            stop_event=self._stop_event,
            paused_event=self._paused_event,
            response_playing=self._response_playing,
            ptt_active=self._ptt_active,
            on_event=on_event,
        )
        self._stt = GraniteSTTClient(cfg)
        self._llm = LlamaLLMClient(cfg, llama_mgr, self._history)
        self._tts = PhononTTSClient(cfg, response_playing=self._response_playing, history=self._history)

        self._vad_engine_name = self._vad.engine_name
        self._threads: list[threading.Thread] = []
        self._last_activity_at: float = time.monotonic()
        self._started_at: float = self._last_activity_at
        self._transcript_lock = threading.Lock()
        self._transcript_file: Path | None = None
        self._resumed: bool = False
        self._loaded_turns: int = 0
        self._session_id: str = ""
        self._session_path: Path | None = None

        if resume_path is not None:
            resolved_resume = resume_path.expanduser().resolve()
            self._resumed = True
            self._loaded_turns = self._history.load_turns(resume_turns or ())
            self._session_id = resolved_resume.stem
            self._session_path = resolved_resume
            if cfg.logging.save_transcripts:
                if os.access(resolved_resume, os.W_OK):
                    ensure_jsonl_newline_boundary(resolved_resume)
                    self._transcript_file = resolved_resume
                else:
                    fallback = new_session_path()
                    logger.warning(
                        "Resumed session %s is read-only; new turns will be saved to %s",
                        resolved_resume,
                        fallback,
                    )
                    self._transcript_file = fallback
                    self._session_id = fallback.stem
                    self._session_path = fallback
        else:
            if cfg.logging.save_transcripts:
                new_path = new_session_path()
                self._transcript_file = new_path
                self._session_id = new_path.stem
                self._session_path = new_path
            else:
                self._session_id = f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                self._session_path = None

    @property
    def is_paused(self) -> bool:
        return self._paused_event.is_set()

    @property
    def is_playing(self) -> bool:
        return self._response_playing.is_set()

    @property
    def is_ptt_active(self) -> bool:
        return self._ptt_active.is_set()

    @property
    def vad_engine_name(self) -> str:
        return self._vad_engine_name

    @property
    def effective_duplex_mode(self) -> str:
        return self._capture.effective_duplex_mode

    @property
    def turn_count(self) -> int:
        return self._history.turn_count

    @property
    def session_id(self) -> str:
        with self._transcript_lock:
            return self._session_id

    @property
    def session_path(self) -> Path | None:
        with self._transcript_lock:
            return self._session_path

    @property
    def is_resumed(self) -> bool:
        with self._transcript_lock:
            return self._resumed

    @property
    def loaded_turns(self) -> int:
        with self._transcript_lock:
            return self._loaded_turns

    @property
    def last_activity_at(self) -> float:
        return self._last_activity_at

    def touch_activity(self) -> None:
        self._last_activity_at = time.monotonic()

    def start(self) -> None:
        # Warm up llama-server immediately in the background so it is ready by the first utterance.
        self.rewarm_llama()

        workers = [
            ("pw-capture", self._capture.run),
            ("vad-worker", self._vad_loop),
            ("stt-worker", self._stt_loop),
            ("llm-worker", self._llm_loop),
            ("tts-worker", self._tts_loop),
        ]
        for name, target in workers:
            t = threading.Thread(target=target, name=name, daemon=False)
            self._threads.append(t)
            t.start()
        logger.info(
            "Voice pipeline started (session=%s, resumed=%s, loaded_turns=%d/%d, mode=%s, vad=%s, duplex=%s->%s, tts=%s)",
            self.session_id,
            self.is_resumed,
            self.loaded_turns,
            self.turn_count,
            self._cfg.audio.listen_mode,
            self.vad_engine_name,
            self._cfg.audio.duplex_mode,
            self.effective_duplex_mode,
            self._cfg.tts.delivery_mode,
        )

    def rewarm_llama(self) -> None:
        """Asynchronously start or re-warm llama-server in the background."""
        threading.Thread(target=self._warmup_llama, name="llama-warmup", daemon=True).start()

    def _emit(self, event: str, **fields: Any) -> None:
        if self._on_event is not None:
            self._on_event({"event": event, "ts": time.time(), **fields})

    def _warmup_llama(self) -> None:
        try:
            self._llama_mgr.ensure_running(stop_event=self._stop_event)
        except Exception as exc:
            if not self._stop_event.is_set():
                logger.error("Background llama-server warm-up failed: %s", exc)
                self._emit("error", stage="llama", message=str(exc))

    def _handle_barge_in(self, new_gen: int) -> None:
        self.touch_activity()
        self._emit("barge_in", cancel_generation=new_gen, manual=False)
        self._llm.abort_active()
        self._tts.stop_playback()
        self._drain_queue(self._stt_q)
        self._drain_queue(self._tts_q)

    def _handle_abort_llm(self, _new_gen: int) -> None:
        self.touch_activity()
        self._llm.abort_active()
        self._drain_queue(self._stt_q)
        self._drain_queue(self._tts_q)

    def ptt_start(self) -> bool:
        """Begin Push-to-Talk capture, unconditionally interrupting any playing/in-flight turn."""
        if self._ptt_active.is_set():
            return False
        if self._paused_event.is_set():
            self._paused_event.clear()

        gen = self._cancel_scope.cancel()
        self.touch_activity()
        self._llm.abort_active()
        self._tts.stop_playback(force=False)
        self._drain_queue(self._stt_q)
        self._drain_queue(self._tts_q)
        reaped = self._history.abort_all_staged(
            keep_interrupted_prefix=self._cfg.generation.keep_interrupted_prefix
        )
        now_ts = time.time()
        for u_text, a_text in reaped:
            self._log_completed_turn(u_text, a_text, now_ts)

        # Ordering invariant: enqueue AudioControl("ptt_start") BEFORE opening capture gate.
        self._audio_ch.put_control(AudioControl("ptt_start", cancel_generation=gen))
        self._ptt_active.set()
        self._ptt_indicator.start()
        return True

    def ptt_stop(self) -> bool:
        """Finalize Push-to-Talk capture and dispatch recorded PCM directly to STT."""
        if not self._ptt_active.is_set():
            return False
        # Ordering invariant: close capture gate BEFORE enqueueing AudioControl("ptt_stop").
        self._ptt_active.clear()
        self._ptt_indicator.stop()
        self._audio_ch.put_control(AudioControl("ptt_stop"))
        self.touch_activity()
        return True

    def interrupt(self) -> int:
        """Manual hotkey barge-in: advance CancelScope, abort LLM SSE, flush dusky_phonon."""
        gen = self._cancel_scope.cancel()
        self.touch_activity()
        self._emit("barge_in", cancel_generation=gen, manual=True)
        self._llm.abort_active()
        self._tts.stop_playback(force=True)
        self._drain_queue(self._stt_q)
        self._drain_queue(self._tts_q)
        reaped = self._history.abort_all_staged(
            keep_interrupted_prefix=self._cfg.generation.keep_interrupted_prefix
        )
        now_ts = time.time()
        for u_text, a_text in reaped:
            self._log_completed_turn(u_text, a_text, now_ts)
        logger.info("Manual barge-in triggered (gen=%d)", gen)
        return gen

    def toggle_pause(self) -> bool:
        if self._paused_event.is_set():
            self._paused_event.clear()
            self.touch_activity()
            logger.info("Voice session resumed")
            return False
        self._ptt_active.clear()
        self._ptt_indicator.stop()
        self._paused_event.set()
        self._audio_ch.put_control(AudioControl("mute"))
        logger.info("Voice session paused")
        return True

    def reset_conversation(self) -> None:
        self._ptt_active.clear()
        self._ptt_indicator.stop()
        self._cancel_scope.cancel()
        self._llm.abort_active()
        self._tts.stop_playback()
        self._drain_queue(self._vad_q)
        self._drain_queue(self._stt_q)
        self._drain_queue(self._tts_q)
        self._audio_ch.put_control(AudioControl("reset"))
        self._history.reset()
        with self._transcript_lock:
            if self._cfg.logging.save_transcripts:
                if self._resumed or self._transcript_file is None or self._transcript_file.exists():
                    rotated = new_session_path()
                    self._transcript_file = rotated
                    self._session_id = rotated.stem
                    self._session_path = rotated
            else:
                self._transcript_file = None
                self._session_id = f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                self._session_path = None
            self._resumed = False
            self._loaded_turns = 0
        self.touch_activity()
        logger.info("Conversation history and session turn state reset (session=%s)", self.session_id)

    def update_config(self, cfg: DuskyConfig) -> None:
        self._ptt_indicator.set_enabled(cfg.audio.ptt_indicator)
        if cfg.audio.listen_mode != "ptt":
            self._ptt_active.clear()
            self._ptt_indicator.stop()
        self._cfg = cfg
        self._capture.update_config(cfg)
        self._audio_ch.put_control(AudioControl("config", cfg))
        self._stt.update_config(cfg)
        self._llm.update_config(cfg)
        self._tts.update_config(cfg)

    def stop(self) -> None:
        if self._stop_event.is_set():
            return
        logger.info("Stopping voice pipeline...")
        self._ptt_active.clear()
        self._ptt_indicator.shutdown()
        self._stop_event.set()
        self._cancel_scope.cancel()
        self._llm.abort_active()
        self._tts.stop_playback()

        # Close AudioChannel and unblock downstream queues to avoid shutdown deadlocks.
        self._audio_ch.close()
        for q in (self._vad_q, self._stt_q, self._tts_q):
            q.put(PIPELINE_END)

        for t in self._threads:
            if t.is_alive():
                t.join(timeout=4.0)
                if t.is_alive():
                    logger.warning("Worker thread %s did not exit within timeout", t.name)

        reaped = self._history.abort_all_staged(
            keep_interrupted_prefix=self._cfg.generation.keep_interrupted_prefix
        )
        now_ts = time.time()
        for u_text, a_text in reaped:
            self._log_completed_turn(u_text, a_text, now_ts)

        self._tts.close()
        self._stt.cleanup_pending_wavs()
        self._vad.close()
        self._threads.clear()
        logger.info("Voice pipeline stopped")

    @staticmethod
    def _drain_queue(q: Queue[Any]) -> None:
        saw_end = False
        while True:
            try:
                item = q.get_nowait()
            except Empty:
                break
            if item == PIPELINE_END:
                saw_end = True
        if saw_end:
            q.put(PIPELINE_END)

    def _log_completed_turn(self, user_text: str, assistant_text: str, ts: float) -> None:
        self.touch_activity()
        if not self._cfg.logging.save_transcripts:
            return
        record = {
            "timestamp": datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
            "user": user_text,
            "assistant": assistant_text,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._transcript_lock:
            target = self._transcript_file
            if target is None:
                target = new_session_path()
                self._transcript_file = target
                self._session_id = target.stem
                self._session_path = target
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError as exc:
                logger.debug("Failed writing session transcript: %s", exc)

    # === Pipeline Worker Loops ===

    def _vad_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    item = self._audio_ch.get(timeout=0.1)
                except Empty:
                    continue
                if item is None:
                    break
                if isinstance(item, AudioControl):
                    vad_audio = self._vad.handle_control(item)
                else:
                    vad_audio = self._vad.process_frame(item)
                if vad_audio is not None:
                    self.touch_activity()
                    self._vad_q.put(vad_audio)
        except Exception:
            logger.exception("Unhandled error in VAD worker")
        finally:
            self._vad_q.put(PIPELINE_END)

    def _stt_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    item = self._vad_q.get(timeout=0.1)
                except Empty:
                    continue
                if item == PIPELINE_END:
                    break
                if not isinstance(item, VADAudio):
                    continue

                latest, deferred = drain_latest_vad_audio(
                    self._vad_q, item, self._cancel_scope, self._speculative_turns
                )
                if deferred is not None:
                    break
                if latest is None:
                    continue

                self._emit("stt_start", turn_id=latest.turn_id, turn_revision=latest.turn_revision)
                outcome = self._stt.transcribe(
                    latest,
                    cancel_scope=self._cancel_scope,
                    speculative_turns=self._speculative_turns,
                    stop_event=self._stop_event,
                )

                if outcome.status == "aborted":
                    logger.debug(
                        "STT aborted (turn=%s rev=%d, detail=%s)",
                        latest.turn_id,
                        latest.turn_revision,
                        outcome.detail,
                    )
                    self._emit(
                        "stt_aborted",
                        turn_id=latest.turn_id,
                        turn_revision=latest.turn_revision,
                        detail=outcome.detail,
                    )
                    continue

                if outcome.status == "empty":
                    logger.info(
                        "STT returned empty transcript (turn=%s rev=%d, detail=%s)",
                        latest.turn_id,
                        latest.turn_revision,
                        outcome.detail,
                    )
                    self._speculative_turns.abandon(latest.turn_id, latest.turn_revision)
                    self._emit(
                        "stt_empty",
                        turn_id=latest.turn_id,
                        turn_revision=latest.turn_revision,
                        detail=outcome.detail,
                    )
                    continue

                if outcome.status != "ok" or not outcome.text:
                    logger.warning(
                        "STT failed (turn=%s rev=%d): %s",
                        latest.turn_id,
                        latest.turn_revision,
                        outcome.detail,
                    )
                    self._speculative_turns.abandon(latest.turn_id, latest.turn_revision)
                    self._emit("error", stage="stt", message=outcome.detail or "STT failed")
                    continue

                if self._cancel_scope.is_stale(latest.cancel_generation) or not self._speculative_turns.is_latest(
                    latest.turn_id, latest.turn_revision
                ):
                    self._emit(
                        "stt_aborted",
                        turn_id=latest.turn_id,
                        turn_revision=latest.turn_revision,
                        detail="stale_after_stt",
                    )
                    continue

                text = outcome.text
                now = time.perf_counter()
                stt_ms = (now - latest.speech_end_at_s) * 1000.0
                logger.info(
                    "STT completed (turn=%s rev=%d, %.0fms): %r",
                    latest.turn_id,
                    latest.turn_revision,
                    stt_ms,
                    text[:100],
                )
                self._emit(
                    "stt_done",
                    turn_id=latest.turn_id,
                    turn_revision=latest.turn_revision,
                    text=text,
                    elapsed_ms=round(stt_ms, 1),
                )
                self.touch_activity()
                self._stt_q.put(
                    Transcription(
                        text=text,
                        turn_id=latest.turn_id,
                        turn_revision=latest.turn_revision,
                        cancel_generation=latest.cancel_generation,
                        speech_end_at_s=latest.speech_end_at_s,
                        stt_done_at_s=now,
                    )
                )
        except Exception:
            logger.exception("Unhandled error in STT worker")
        finally:
            self._stt_q.put(PIPELINE_END)

    def _llm_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    item = self._stt_q.get(timeout=0.1)
                except Empty:
                    continue
                if item == PIPELINE_END:
                    break
                if not isinstance(item, Transcription):
                    continue
                if self._cancel_scope.is_stale(item.cancel_generation) or not self._speculative_turns.is_latest(
                    item.turn_id, item.turn_revision
                ):
                    continue

                self._emit("llm_start", turn_id=item.turn_id, turn_revision=item.turn_revision)
                for out in self._llm.stream_turn(
                    item,
                    cancel_scope=self._cancel_scope,
                    speculative_turns=self._speculative_turns,
                    stop_event=self._stop_event,
                    on_delta=lambda d, tid=item.turn_id, trev=item.turn_revision: self._emit(
                        "llm_delta", turn_id=tid, turn_revision=trev, text=d
                    ),
                    on_thinking=lambda t, tid=item.turn_id, trev=item.turn_revision: self._emit(
                        "llm_thinking", turn_id=tid, turn_revision=trev, text=t
                    ),
                    on_reset=lambda tid=item.turn_id, trev=item.turn_revision: self._emit(
                        "llm_reset", turn_id=tid, turn_revision=trev
                    ),
                    on_reaped_turn=self._log_completed_turn,
                ):
                    if isinstance(out, EndOfResponse):
                        if out.error:
                            self._emit("error", stage="llm", message=out.error)
                        self._emit(
                            "llm_done",
                            turn_id=out.turn_id,
                            turn_revision=out.turn_revision,
                            text=out.full_text,
                            cancelled=out.cancelled,
                            error=out.error,
                            timings=out.timings,
                            usage=out.usage,
                            ctx_size=out.ctx_size,
                        )
                    self._tts_q.put(out)
        except Exception:
            logger.exception("Unhandled error in LLM worker")
        finally:
            self._tts_q.put(PIPELINE_END)

    def _tts_loop(self) -> None:
        pending_item: Any | None = None
        try:
            while not self._stop_event.is_set():
                if pending_item is not None:
                    item = pending_item
                    pending_item = None
                else:
                    try:
                        item = self._tts_q.get(timeout=0.1)
                    except Empty:
                        continue

                if item == PIPELINE_END:
                    break
                if not isinstance(item, (TTSChunk, ResetResponse, EndOfResponse)):
                    continue

                deferred = self._tts.serve_response(
                    item,
                    queue_in=self._tts_q,
                    cancel_scope=self._cancel_scope,
                    speculative_turns=self._speculative_turns,
                    stop_event=self._stop_event,
                    on_turn_complete=self._log_completed_turn,
                    on_event=self._on_event,
                )
                if deferred is not None:
                    pending_item = deferred
        except Exception:
            logger.exception("Unhandled error in TTS worker")
        finally:
            self._tts.stop_playback()


# === Main Socket-Activated Orchestrator Daemon ===


_MAX_SUB_BUFFER_BYTES = 256 * 1024


@dataclass(slots=True)
class _Subscriber:
    sock: socket.socket
    outbuf: bytearray = field(default_factory=bytearray)
    dead: bool = False


class DuskyModelDaemon:
    """Control-plane server supervising VoicePipeline, LlamaServerManager, and idle eviction."""

    def __init__(self, cfg_file: Path, sock_path: Path) -> None:
        self._cfg_file = cfg_file
        self._sock_path = sock_path
        self._cfg: DuskyConfig = load_config(cfg_file)

        self._llama_mgr = LlamaServerManager(self._cfg)
        self._pipeline: VoicePipeline | None = None
        self._shutdown_requested = False
        self._shutdown_signal: int | None = None
        self._last_busy_at = time.monotonic()
        self._last_wav_sweep_at = self._last_busy_at
        self._lock_fd: int | None = None
        self._listen_sock: socket.socket | None = None
        self._systemd_socket = False
        self._sub_lock = threading.Lock()
        self._subscribers: dict[int, _Subscriber] = {}

    def _publish_event(self, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        with self._sub_lock:
            if not self._subscribers:
                return
            for sub in self._subscribers.values():
                if sub.dead:
                    continue
                if len(sub.outbuf) + len(raw) > _MAX_SUB_BUFFER_BYTES:
                    sub.dead = True
                    continue
                sub.outbuf.extend(raw)
                self._try_flush_sub_locked(sub)

    @staticmethod
    def _try_flush_sub_locked(sub: _Subscriber) -> None:
        while sub.outbuf and not sub.dead:
            try:
                sent = sub.sock.send(sub.outbuf)
            except BlockingIOError:
                return
            except OSError:
                sub.dead = True
                return
            if sent <= 0:
                sub.dead = True
                return
            del sub.outbuf[:sent]

    def _add_subscriber(self, conn: socket.socket, sel: selectors.DefaultSelector) -> None:
        conn.setblocking(False)
        fd = conn.fileno()
        sub = _Subscriber(sock=conn)
        init_payload = {"event": "state", "ts": time.time(), **self._status_payload()}
        sub.outbuf.extend((json.dumps(init_payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8"))
        with self._sub_lock:
            self._try_flush_sub_locked(sub)
            if sub.dead:
                try:
                    conn.close()
                except OSError:
                    pass
                return
            self._subscribers[fd] = sub
        sel.register(conn, selectors.EVENT_READ, data="subscriber")
        logger.debug("Event subscriber connected (fd=%d)", fd)

    def _reap_and_flush_subscribers(self, sel: selectors.DefaultSelector) -> None:
        to_close: list[socket.socket] = []
        with self._sub_lock:
            for fd, sub in list(self._subscribers.items()):
                if not sub.dead and sub.outbuf:
                    self._try_flush_sub_locked(sub)
                if sub.dead:
                    self._subscribers.pop(fd, None)
                    to_close.append(sub.sock)
        for sock in to_close:
            try:
                sel.unregister(sock)
            except (KeyError, ValueError):
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _close_all_subscribers(self, sel: selectors.DefaultSelector) -> None:
        with self._sub_lock:
            subs = list(self._subscribers.values())
            self._subscribers.clear()
        for sub in subs:
            try:
                sel.unregister(sub.sock)
            except (KeyError, ValueError):
                pass
            try:
                sub.sock.close()
            except OSError:
                pass

    @property
    def session_state(self) -> str:
        if self._pipeline is None:
            return "idle"
        return "paused" if self._pipeline.is_paused else "active"

    def _open_control_socket(self) -> socket.socket:
        listen_pid = os.environ.get("LISTEN_PID")
        listen_fds = os.environ.get("LISTEN_FDS")
        if listen_pid == str(os.getpid()) and listen_fds and int(listen_fds) >= 1:
            sock = socket.socket(fileno=3)
            sock.setblocking(False)
            self._systemd_socket = True
            logger.info("Adopted systemd-activated control socket (fd=3)")
            return sock

        self._sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self._sock_path.exists():
            self._sock_path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        sock.bind(str(self._sock_path))
        os.chmod(self._sock_path, 0o600)
        sock.listen(32)
        sock.setblocking(False)
        logger.info("Bound standalone control socket at %s", self._sock_path)
        return sock

    def _start_session(self, *, resume_target: str | None = None) -> dict[str, Any]:
        resume_path: Path | None = None
        resume_turns: list[tuple[str, str]] | None = None
        warnings: list[str] = []

        if resume_target is not None:
            try:
                resume_path = resolve_session_target(resume_target)
                turns, meta = load_session_turns(resume_path)
            except (FileNotFoundError, ValueError, OSError) as exc:
                return {"ok": False, "error": str(exc), "state": self.session_state}
            if not turns:
                return {
                    "ok": False,
                    "error": f"Session has no valid turns to resume: {resume_path}",
                    "state": self.session_state,
                }
            resume_turns = turns
            malformed = int(meta.get("malformed_lines", 0))
            if malformed > 0:
                warnings.append(f"skipped {malformed} malformed line(s) in {resume_path.name}")

        if self._pipeline is not None:
            if resume_path is None:
                if self._pipeline.is_paused:
                    self._pipeline.toggle_pause()
                return self._status_payload(event="already_active")
            cur_path = self._pipeline.session_path
            if cur_path is not None and cur_path.resolve() == resume_path.resolve():
                if self._pipeline.is_paused:
                    self._pipeline.toggle_pause()
                    resp = self._status_payload(event="resumed")
                    self._publish_event({"event": "state", "ts": time.time(), **resp})
                    return resp
                return self._status_payload(event="already_active")

        # Validate llama-server binary, GGUF model, and external GPU VRAM conflicts upfront
        # before starting PipeWire capture or GraniteSTT so interactive chats/benchmarks are
        # never clobbered and background llama-servers hand off VRAM cleanly.
        evicted_external: list[dict[str, Any]] = []
        try:
            new_cfg = load_config(self._cfg_file)
            validate_launch_prereqs(new_cfg)
            evicted_external = self._llama_mgr.resolve_external_gpu_conflicts(
                cfg=new_cfg,
                on_event=self._publish_event,
            )
        except (LlamaServerError, OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc), "state": self.session_state}

        self._cfg = new_cfg
        self._llama_mgr.update_config(self._cfg)

        if resume_path is not None and self._cfg.generation.max_history_turns == 0:
            warnings.append("generation.max_history_turns is 0; resumed session has 0 turns in prompt context")

        old_pipeline = self._pipeline
        if old_pipeline is not None:
            self._pipeline = None
            old_pipeline.stop()
            self._llama_mgr.mark_activity()

        try:
            pipeline = VoicePipeline(
                self._cfg,
                self._llama_mgr,
                on_event=self._publish_event,
                resume_path=resume_path,
                resume_turns=resume_turns,
            )
            pipeline.start()
        except Exception as exc:
            if old_pipeline is not None:
                idle_resp = self._status_payload(event="stopped")
                self._publish_event({"event": "state", "ts": time.time(), **idle_resp})
            return {"ok": False, "error": str(exc), "state": "idle"}

        self._pipeline = pipeline
        self._last_busy_at = time.monotonic()
        event_name = "resumed" if resume_path is not None else "started"
        resp = self._status_payload(event=event_name)
        if evicted_external:
            resp["evicted_external_llama"] = evicted_external
        if warnings:
            resp["warning"] = "; ".join(warnings)
        self._publish_event({"event": "state", "ts": time.time(), **resp})
        return resp

    def _stop_session(self) -> dict[str, Any]:
        if self._pipeline is None:
            return self._status_payload(event="already_stopped")
        pipeline = self._pipeline
        self._pipeline = None
        pipeline.stop()
        self._llama_mgr.mark_activity()
        self._last_busy_at = time.monotonic()
        resp = self._status_payload(event="stopped")
        self._publish_event({"event": "state", "ts": time.time(), **resp})
        return resp

    def _reload_config(self) -> dict[str, Any]:
        new_cfg = load_config(self._cfg_file)
        setup_logging(new_cfg.logging.level)
        self._cfg = new_cfg
        evicted = self._llama_mgr.update_config(new_cfg)
        if self._pipeline is not None:
            self._pipeline.update_config(new_cfg)
            if evicted:
                self._pipeline.rewarm_llama()
        resp = {**self._status_payload(event="reloaded"), "llama_evicted": evicted}
        self._publish_event({"event": "state", "ts": time.time(), **resp})
        return resp

    def _start_ptt(self) -> dict[str, Any]:
        if self._pipeline is None:
            self._cfg = load_config(self._cfg_file)
        if self._cfg.audio.listen_mode != "ptt":
            return {
                "ok": False,
                "error": "listen_mode is 'vad'; switch with: dusky_model mode ptt",
                "state": self.session_state,
            }
        if self._pipeline is None:
            started_resp = self._start_session()
            if not started_resp.get("ok"):
                return started_resp
        assert self._pipeline is not None
        started = self._pipeline.ptt_start()
        return self._status_payload(event="ptt_started" if started else "ptt_already_active")

    def _stop_ptt(self) -> dict[str, Any]:
        if self._pipeline is None:
            return self._status_payload(event="ptt_idle")
        stopped = self._pipeline.ptt_stop()
        return self._status_payload(event="ptt_stopped" if stopped else "ptt_idle")

    def _handle_command(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = str(req.get("cmd") or req.get("command") or "").strip().lower()

        # Read-only status polling (e.g., Waybar, llm status) must NOT defeat daemon_idle_timeout_s.
        if cmd == "status":
            return self._status_payload()

        self._last_busy_at = time.monotonic()

        if cmd == "toggle":
            if self._pipeline is not None:
                return self._stop_session()
            raw_resume = req.get("resume")
            target = str(raw_resume).strip() if isinstance(raw_resume, str) and raw_resume.strip() else None
            return self._start_session(resume_target=target)

        if cmd == "start":
            raw_resume = req.get("resume")
            target = str(raw_resume).strip() if isinstance(raw_resume, str) and raw_resume.strip() else None
            return self._start_session(resume_target=target)

        if cmd == "resume":
            raw_target = req.get("target")
            target = str(raw_target).strip() if isinstance(raw_target, str) and raw_target.strip() else "latest"
            return self._start_session(resume_target=target)

        if cmd == "stop":
            return self._stop_session()

        if cmd == "ptt_start":
            return self._start_ptt()

        if cmd == "ptt_stop":
            return self._stop_ptt()

        if cmd == "ptt_toggle":
            if self._pipeline is not None and self._pipeline.is_ptt_active:
                return self._stop_ptt()
            return self._start_ptt()

        if cmd == "pause":
            if self._pipeline is None:
                return {"ok": False, "error": "No active voice session to pause", "state": "idle"}
            paused = self._pipeline.toggle_pause()
            resp = self._status_payload(event="paused" if paused else "resumed")
            self._publish_event({"event": "state", "ts": time.time(), **resp})
            return resp

        if cmd == "interrupt":
            if self._pipeline is None:
                return self._status_payload(event="idle")
            gen = self._pipeline.interrupt()
            return {**self._status_payload(event="interrupted"), "cancel_generation": gen}

        if cmd == "reset":
            if self._pipeline is None:
                return self._status_payload(event="idle")
            self._pipeline.reset_conversation()
            resp = self._status_payload(event="reset")
            self._publish_event({"event": "state", "ts": time.time(), **resp})
            return resp

        if cmd == "reload":
            return self._reload_config()

        if cmd == "set_listen_mode":
            mode = str(req.get("mode") or "").strip().lower()
            if mode not in {"vad", "ptt"}:
                return {"ok": False, "error": f"Invalid listen_mode: {mode!r} (use vad or ptt)"}
            update_config_values({("audio", "listen_mode"): mode}, path=self._cfg_file)
            return {**self._reload_config(), "event": "listen_mode_updated"}

        if cmd == "set_backend":
            backend = str(req.get("backend") or "").strip().lower()
            if backend not in {"auto", "gpu", "cpu"}:
                return {"ok": False, "error": f"Invalid backend: {backend!r} (use auto, gpu, or cpu)"}
            updates: dict[tuple[str, str], Any] = {("llama", "backend"): backend}
            if "gpu_device" in req and req["gpu_device"] is not None:
                updates[("llama", "gpu_device")] = str(req["gpu_device"]).strip() or "auto"
            elif backend == "auto":
                updates[("llama", "gpu_device")] = "auto"
            update_config_values(updates, path=self._cfg_file)
            resp = {**self._reload_config(), "event": "backend_updated"}
            env_backend = os.environ.get("DUSKY_MODEL_BACKEND")
            if env_backend and env_backend.strip().lower() != backend:
                msg = (
                    f"Saved llama.backend={backend!r} to {self._cfg_file}, "
                    f"but daemon environment DUSKY_MODEL_BACKEND={env_backend!r} overrides it"
                )
                logger.warning("%s", msg)
                resp["warning"] = msg
            return resp

        if cmd == "set_model":
            raw_path = str(req.get("path") or "").strip()
            if not raw_path:
                return {"ok": False, "error": "Missing model path"}
            resolved = verify_gguf_file(raw_path, "GGUF model")
            update_config_values({("model", "path"): str(resolved)}, path=self._cfg_file)
            resp = {**self._reload_config(), "event": "model_updated", "model_path": str(resolved)}
            env_model = os.environ.get("DUSKY_MODEL_PATH")
            if env_model and env_model.strip() != str(resolved):
                msg = (
                    f"Saved model.path={resolved} to {self._cfg_file}, "
                    f"but daemon environment DUSKY_MODEL_PATH={env_model!r} overrides it"
                )
                logger.warning("%s", msg)
                resp["warning"] = msg
            return resp

        if cmd == "unload":
            unload_all = bool(req.get("all", False))
            self._stop_session()
            evicted = self._llama_mgr.stop(reason="manual_unload")
            granite_res: dict[str, Any] | None = None
            phonon_res: dict[str, Any] | None = None
            if unload_all:
                try:
                    granite_res = unload_granite(self._cfg.stt.trigger_bin)
                except Exception as exc:
                    logger.warning("Failed unloading dusky_granite during unload(all=true): %s", exc)
                    granite_res = {"ok": False, "error": str(exc)}
                try:
                    phonon_res = unload_phonon()
                except Exception as exc:
                    logger.warning("Failed unloading dusky_phonon during unload(all=true): %s", exc)
                    phonon_res = {"ok": False, "error": str(exc)}
            self._shutdown_requested = True
            resp = {
                **self._status_payload(event="unloaded"),
                "llama_evicted": evicted,
                "daemon_exiting": True,
            }
            if unload_all:
                resp["dusky_granite"] = granite_res
                resp["dusky_phonon"] = phonon_res
            return resp

        return {"ok": False, "error": f"Unknown command: {cmd!r}"}

    def _status_payload(self, *, event: str | None = None) -> dict[str, Any]:
        session_active = self._pipeline is not None
        gpus = detect_gpus(query_vram=False)
        bin_info = resolve_llama_server_binary()
        own_pid = self._llama_mgr.owned_pid
        exclude = (own_pid,) if own_pid is not None else ()
        external_llama = discover_external_llama_processes(exclude_pids=exclude, gpus=gpus)
        payload: dict[str, Any] = {
            "ok": True,
            "running": True,
            "pid": os.getpid(),
            "state": self.session_state,
            "config_path": str(self._cfg_file),
            "listen_mode": self._cfg.audio.listen_mode,
            "ptt_active": self._pipeline.is_ptt_active if self._pipeline is not None else False,
            "vad_engine": self._pipeline.vad_engine_name if self._pipeline is not None else self._cfg.vad.engine,
            "duplex_mode": self._cfg.audio.duplex_mode,
            "effective_duplex_mode": (
                self._pipeline.effective_duplex_mode if self._pipeline is not None else self._cfg.audio.duplex_mode
            ),
            "tts_delivery_mode": self._cfg.tts.delivery_mode,
            "show_thinking": self._cfg.logging.show_thinking,
            "playing": self._pipeline.is_playing if self._pipeline is not None else False,
            "turn_count": self._pipeline.turn_count if self._pipeline is not None else 0,
            "session_id": self._pipeline.session_id if self._pipeline is not None else None,
            "session_path": (
                str(self._pipeline.session_path)
                if self._pipeline is not None and self._pipeline.session_path is not None
                else None
            ),
            "resumed": self._pipeline.is_resumed if self._pipeline is not None else False,
            "loaded_turns": self._pipeline.loaded_turns if self._pipeline is not None else 0,
            "llama_binary": bin_info.to_dict(),
            "llama": self._llama_mgr.status(session_active=session_active, gpus=gpus),
            "external_llama": external_llama,
            "gpu_runtime_status": gpu_runtime_status(gpus),
        }
        if event is not None:
            payload["event"] = event
        return payload

    def _serve_client(self, conn: socket.socket, sel: selectors.DefaultSelector) -> None:
        close_conn = True
        try:
            conn.settimeout(0.5)
            buf = bytearray()
            while len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
            raw = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
            if not raw:
                return
            try:
                req = json.loads(raw)
                if not isinstance(req, dict):
                    raise ValueError("Request must be a JSON object")
                cmd = str(req.get("cmd") or req.get("command") or "").strip().lower()
                if cmd == "subscribe":
                    self._add_subscriber(conn, sel)
                    close_conn = False
                    return
                resp = self._handle_command(req)
            except Exception as exc:
                logger.warning("Control request error: %s", exc)
                resp = {"ok": False, "error": str(exc)}
            conn.sendall((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            if close_conn:
                try:
                    conn.close()
                except OSError:
                    pass

    def _check_idle_timers(self) -> None:
        now = time.monotonic()

        # 0. Periodically sweep orphan tmpfs WAV files from $XDG_RUNTIME_DIR/dusky_model/turns.
        if (now - self._last_wav_sweep_at) >= _WAV_SWEEP_INTERVAL_S:
            self._last_wav_sweep_at = now
            sweep_stale_turns_dir()

        # 1. Optional prolonged-silence auto-stop for an active session (exempt active PTT holds).
        if self._pipeline is not None:
            if self._pipeline.is_ptt_active:
                self._pipeline.touch_activity()
            self._last_busy_at = max(self._last_busy_at, self._pipeline.last_activity_at)
            sess_timeout = self._cfg.timeouts.session_idle_timeout_s
            if (
                sess_timeout > 0
                and not self._pipeline.is_ptt_active
                and (now - self._pipeline.last_activity_at) >= sess_timeout
            ):
                logger.info("Voice session idle for %ds; auto-stopping", sess_timeout)
                self._stop_session()

        # 2. Evict llama-server after llm_idle_timeout_s once session is idle (allows dGPU D3 sleep).
        self._llama_mgr.check_idle(session_active=(self._pipeline is not None))

        # 3. Exit daemon cleanly after daemon_idle_timeout_s once session, llama-server, and watchers are idle.
        with self._sub_lock:
            has_subs = bool(self._subscribers)
        if self._pipeline is None and not self._llama_mgr.is_running and not has_subs:
            daemon_timeout = self._cfg.timeouts.daemon_idle_timeout_s
            if daemon_timeout > 0 and (now - self._last_busy_at) >= daemon_timeout:
                logger.info("Daemon idle for %ds; exiting cleanly (socket stays armed)", daemon_timeout)
                self._shutdown_requested = True

    def run(self) -> int:
        # Acquire exclusive OFD daemon lock BEFORE rotating/opening runtime.log so a duplicate
        # invocation can never disturb a live daemon's log file.
        self._lock_fd = acquire_daemon_lock()
        setup_logging(self._cfg.logging.level)
        sel = selectors.DefaultSelector()

        def _on_signal(signum: int, _frame: FrameType | None) -> None:
            # Async-signal-safe: never acquire logging locks inside signal context.
            self._shutdown_signal = signum
            self._shutdown_requested = True

        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)

        try:
            self._listen_sock = self._open_control_socket()
            sel.register(self._listen_sock, selectors.EVENT_READ)
            sd_notify("READY=1")
            logger.info("dusky_model daemon ready (pid=%d, config=%s)", os.getpid(), self._cfg_file)

            while not self._shutdown_requested:
                for key, _ in sel.select(timeout=0.1):
                    if key.fileobj is self._listen_sock:
                        try:
                            client, _ = self._listen_sock.accept()
                        except (BlockingIOError, OSError):
                            continue
                        self._serve_client(client, sel)
                        if self._shutdown_requested:
                            break
                    elif key.data == "subscriber":
                        sub_sock = key.fileobj
                        assert isinstance(sub_sock, socket.socket)
                        try:
                            data = sub_sock.recv(256)
                        except BlockingIOError:
                            data = b"."
                        except OSError:
                            data = b""
                        if not data:
                            with self._sub_lock:
                                sub = self._subscribers.get(sub_sock.fileno())
                                if sub is not None:
                                    sub.dead = True
                self._reap_and_flush_subscribers(sel)
                if not self._shutdown_requested:
                    self._check_idle_timers()

            if self._shutdown_signal is not None:
                logger.info("Received signal %d; initiating clean shutdown", self._shutdown_signal)
        finally:
            sd_notify("STOPPING=1")
            self._close_all_subscribers(sel)
            self._stop_session()
            self._llama_mgr.shutdown()
            sel.close()
            if self._listen_sock is not None:
                try:
                    self._listen_sock.close()
                except OSError:
                    pass
                if not self._systemd_socket:
                    try:
                        self._sock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            release_daemon_lock(self._lock_fd)
            self._lock_fd = None
            logger.info("dusky_model daemon exited cleanly")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="dusky_model voice-to-voice orchestrator daemon")
    ap.add_argument("--config", type=Path, default=None, help="Path to config.toml")
    ap.add_argument("--socket", type=Path, default=None, help="Control socket path")
    args = ap.parse_args()

    cfg_file = config_path(args.config)
    sock_file = args.socket.expanduser() if args.socket is not None else control_socket_path()
    daemon = DuskyModelDaemon(cfg_file, sock_file)
    return daemon.run()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"dusky_model daemon fatal error: {exc}", file=sys.stderr)
        sys.exit(1)
