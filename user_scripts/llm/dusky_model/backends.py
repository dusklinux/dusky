#!/usr/bin/env python3
"""External engine adapters for dusky_model:
  - GraniteSTTClient: dusky_granite SOCK_SEQPACKET IPC (selectors + abortable) + deadlock-free
                      dusky_trigger cold-start + deterministic deferred WAV cleanup + typed STTOutcome
  - LlamaLLMClient: stdlib http.client SSE streaming + race-free SHUT_RDWR barge-in + interruptible
                    503 retry + <think>/reasoning separation (streamed to terminal, isolated from TTS/history) +
                    full/streaming TTS delivery modes + provisional conversation history
  - PhononTTSClient: dusky_phonon single-socket SOCK_STREAM streaming session (shared by streaming/full) +
                     non-blocking outbound buffering + fenced async stop RPC + pause-aware watchdogs +
                     audio-timeline barge-in history + ResetResponse flush + clean mpv window-close handling +
                     strict _active_lock/response_playing invariant + cross-turn preservation
"""

from __future__ import annotations

import errno
import http.client
import json
import logging
import os
import re
import selectors
import shutil
import socket
import subprocess
import threading
import time
import uuid
import wave
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from typing import Any

from audio_vad import SAMPLE_RATE, CancelScope, SpeculativeTurnTracker, VADAudio
from config import (
    DuskyConfig,
    granite_socket_path,
    granite_state_dir,
    phonon_socket_path,
    turns_dir,
    xdg_bin_home,
)
from llama_server import LlamaServerManager

logger = logging.getLogger("dusky_model.backends")

# === Pipeline Sentinels & Typed Messages ===

PIPELINE_END: bytes = b"END"


@dataclass(slots=True, frozen=True)
class STTOutcome:
    """Typed result of GraniteSTTClient.transcribe() so callers distinguish empty/aborted/error."""

    status: str  # "ok" | "empty" | "aborted" | "error"
    text: str = ""
    detail: str = ""


@dataclass(slots=True)
class Transcription:
    text: str
    turn_id: str
    turn_revision: int
    cancel_generation: int
    speech_end_at_s: float
    stt_done_at_s: float


@dataclass(slots=True)
class TTSChunk:
    text: str
    chunk_index: int
    turn_id: str
    turn_revision: int
    cancel_generation: int
    speech_end_at_s: float


@dataclass(slots=True)
class ResetResponse:
    """Mid-turn TTS flush signal emitted when an unopened </think> exposes leaked pre-answer thinking."""

    turn_id: str
    turn_revision: int
    cancel_generation: int


@dataclass(slots=True)
class EndOfResponse:
    turn_id: str
    turn_revision: int
    cancel_generation: int
    full_text: str = ""
    error: str | None = None
    cancelled: bool = False
    timings: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    ctx_size: int = 0


# === Reversible Provisional Conversation History ===


@dataclass(slots=True)
class _StagedTurn:
    user_text: str
    spoken_chunks: list[str] = field(default_factory=list)


class ConversationHistory:
    """Thread-safe rolling conversation history with provisional barge-in rollback/prefix retention."""

    def __init__(self, max_history_turns: int = 12) -> None:
        self._lock = threading.RLock()
        self._max_turns = max(0, max_history_turns)
        self._messages: list[dict[str, str]] = []
        self._staged: dict[tuple[str, int, int], _StagedTurn] = {}
        self._turn_count: int = 0

    @property
    def turn_count(self) -> int:
        with self._lock:
            return self._turn_count

    def set_max_turns(self, max_history_turns: int) -> None:
        with self._lock:
            self._max_turns = max(0, max_history_turns)
            self._trim_locked()

    def _trim_locked(self) -> None:
        if self._max_turns <= 0:
            self._messages.clear()
            return
        max_msgs = self._max_turns * 2
        if len(self._messages) > max_msgs:
            del self._messages[: len(self._messages) - max_msgs]

    def build_messages(self, system_prompt: str, user_text: str) -> list[dict[str, str]]:
        with self._lock:
            msgs: list[dict[str, str]] = []
            if system_prompt.strip():
                msgs.append({"role": "system", "content": system_prompt})
            msgs.extend(dict(m) for m in self._messages)
            msgs.append({"role": "user", "content": user_text})
            return msgs

    def stage_turn(
        self,
        turn_id: str,
        turn_revision: int,
        cancel_generation: int,
        user_text: str,
        *,
        keep_interrupted_prefix: bool = True,
    ) -> list[tuple[str, str]]:
        """Stage a new turn while reaping any superseded unclosed staged turns."""
        reaped: list[tuple[str, str]] = []
        new_key = (turn_id, turn_revision, cancel_generation)
        with self._lock:
            for old_key in list(self._staged.keys()):
                if old_key == new_key:
                    continue
                res = self.abort_turn(*old_key, keep_interrupted_prefix=keep_interrupted_prefix)
                if res is not None:
                    reaped.append(res)
            self._staged[new_key] = _StagedTurn(user_text=user_text)
        return reaped

    def record_spoken_chunk(
        self,
        turn_id: str,
        turn_revision: int,
        cancel_generation: int,
        chunk_text: str,
    ) -> None:
        cleaned = chunk_text.strip()
        if not cleaned:
            return
        with self._lock:
            staged = self._staged.get((turn_id, turn_revision, cancel_generation))
            if staged is not None:
                staged.spoken_chunks.append(cleaned)

    def clear_staged_spoken(
        self,
        turn_id: str,
        turn_revision: int,
        cancel_generation: int,
    ) -> None:
        with self._lock:
            staged = self._staged.get((turn_id, turn_revision, cancel_generation))
            if staged is not None:
                staged.spoken_chunks.clear()

    def commit_turn(
        self,
        turn_id: str,
        turn_revision: int,
        cancel_generation: int,
        full_text: str,
    ) -> tuple[str, str] | None:
        with self._lock:
            staged = self._staged.pop((turn_id, turn_revision, cancel_generation), None)
            if staged is None:
                return None
            assistant_text = full_text.strip() or " ".join(staged.spoken_chunks).strip()
            if not assistant_text:
                return None
            self._messages.append({"role": "user", "content": staged.user_text})
            self._messages.append({"role": "assistant", "content": assistant_text})
            self._turn_count += 1
            self._trim_locked()
            return staged.user_text, assistant_text

    def abort_turn(
        self,
        turn_id: str,
        turn_revision: int,
        cancel_generation: int,
        *,
        keep_interrupted_prefix: bool,
    ) -> tuple[str, str] | None:
        with self._lock:
            staged = self._staged.pop((turn_id, turn_revision, cancel_generation), None)
            if staged is None:
                return None
            if keep_interrupted_prefix and staged.spoken_chunks:
                spoken = " ".join(staged.spoken_chunks).strip()
                assistant_text = f"{spoken} [interrupted]"
                self._messages.append({"role": "user", "content": staged.user_text})
                self._messages.append({"role": "assistant", "content": assistant_text})
                self._turn_count += 1
                self._trim_locked()
                return staged.user_text, assistant_text
            return None

    def abort_all_staged(self, *, keep_interrupted_prefix: bool) -> list[tuple[str, str]]:
        committed: list[tuple[str, str]] = []
        with self._lock:
            for key in list(self._staged.keys()):
                res = self.abort_turn(*key, keep_interrupted_prefix=keep_interrupted_prefix)
                if res is not None:
                    committed.append(res)
        return committed

    def load_turns(self, turns: Sequence[tuple[str, str]]) -> int:
        """Hydrate history from persisted (user, assistant) pairs, respecting max_history_turns."""
        with self._lock:
            self._messages.clear()
            self._staged.clear()
            valid_count = 0
            for user_text, assistant_text in turns:
                u = user_text.strip()
                a = assistant_text.strip()
                if not u or not a:
                    continue
                self._messages.append({"role": "user", "content": u})
                self._messages.append({"role": "assistant", "content": a})
                valid_count += 1
            self._turn_count = valid_count
            self._trim_locked()
            return len(self._messages) // 2

    def reset(self) -> None:
        with self._lock:
            self._messages.clear()
            self._staged.clear()
            self._turn_count = 0


# === Granite STT Client (dusky_granite SOCK_SEQPACKET + jobs/<id>.json) ===


_MAX_SEQPACKET = 65536
_STALE_WAV_SWEEP_AGE_S = 300.0
_MAX_TRIGGER_CAPTURE_BYTES = 256 * 1024


class _STTAborted(Exception):
    def __init__(self, *, handed: bool, detail: str = "aborted") -> None:
        super().__init__(detail)
        self.handed = handed
        self.detail = detail


class _STTTimeout(TimeoutError):
    def __init__(self, message: str, *, handed: bool) -> None:
        super().__init__(message)
        self.handed = handed


def sweep_stale_turns_dir(max_age_s: float = _STALE_WAV_SWEEP_AGE_S) -> int:
    """Unlink aged orphan WAV files from $XDG_RUNTIME_DIR/dusky_model/turns."""
    try:
        tdir = turns_dir()
    except RuntimeError:
        return 0
    if not tdir.is_dir():
        return 0
    cutoff = time.time() - max(30.0, max_age_s)
    removed = 0
    try:
        for wav in tdir.glob("*.wav"):
            try:
                if wav.stat().st_mtime < cutoff:
                    wav.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def _resolve_trigger_executable(trigger_bin: str) -> str:
    found = shutil.which(trigger_bin)
    if found:
        return found
    candidate = xdg_bin_home() / trigger_bin
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return trigger_bin


def drain_latest_vad_audio(
    queue_in: Queue[Any],
    first_item: VADAudio,
    cancel_scope: CancelScope,
    speculative_turns: SpeculativeTurnTracker,
) -> tuple[VADAudio | None, Any | None]:
    """Coalesce queued VADAudio items to the latest non-stale turn, preserving PIPELINE_END."""
    latest: VADAudio | None = (
        first_item
        if not cancel_scope.is_stale(first_item.cancel_generation)
        and speculative_turns.is_latest(first_item.turn_id, first_item.turn_revision)
        else None
    )
    deferred_control: Any | None = None

    while True:
        try:
            nxt = queue_in.get_nowait()
        except Empty:
            break
        if nxt == PIPELINE_END:
            deferred_control = nxt
            latest = None
            break
        if isinstance(nxt, VADAudio):
            if not cancel_scope.is_stale(nxt.cancel_generation) and speculative_turns.is_latest(
                nxt.turn_id, nxt.turn_revision
            ):
                latest = nxt
    return latest, deferred_control


class GraniteSTTClient:
    """Integrates with untouched dusky_granite over SOCK_SEQPACKET + tmpfs WAV + job JSON watch.

    Ownership invariant: once a WAV path has been submitted (or handed to dusky_trigger), it is
    NEVER unlinked until dusky_granite's corresponding jobs/<id>.json appears on disk or a
    conservative retention window elapses, preventing ffmpeg ENOENT errors on reopened/cancelled turns.
    """

    def __init__(self, cfg: DuskyConfig) -> None:
        self._cfg = cfg
        self._wav_lock = threading.Lock()
        # Entries: (wav_path, job_file_or_none, created_monotonic)
        self._pending_wavs: list[tuple[Path, Path | None, float]] = []
        self._swept_stale_dir = False
        self._state_dir: Path = granite_state_dir()

    def update_config(self, cfg: DuskyConfig) -> None:
        self._cfg = cfg
        self._state_dir = granite_state_dir()

    def _sweep_aged_turns_dir_once(self) -> None:
        with self._wav_lock:
            if self._swept_stale_dir:
                return
            self._swept_stale_dir = True
        sweep_stale_turns_dir()

    def _defer_wav_cleanup(self, wav_path: Path, job_file: Path | None) -> None:
        with self._wav_lock:
            self._pending_wavs.append((wav_path, job_file, time.monotonic()))

    def cleanup_pending_wavs(self) -> None:
        """Unlink deferred WAVs only once their dusky_granite job JSON exists or they safely age out."""
        max_age_s = max(self._cfg.stt.timeout_s + 30.0, 120.0)
        now = time.monotonic()
        keep: list[tuple[Path, Path | None, float]] = []
        to_unlink: list[Path] = []

        with self._wav_lock:
            entries = self._pending_wavs
            self._pending_wavs = []

        for wav_path, job_file, created_at in entries:
            done = job_file is not None and job_file.exists()
            aged = (now - created_at) >= max_age_s
            if done or aged or not wav_path.exists():
                to_unlink.append(wav_path)
            else:
                keep.append((wav_path, job_file, created_at))

        if keep:
            with self._wav_lock:
                self._pending_wavs.extend(keep)

        for wav_path in to_unlink:
            try:
                wav_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _write_tmpfs_wav(self, audio: VADAudio) -> Path:
        self._sweep_aged_turns_dir_once()
        out_dir = turns_dir()
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        wav_path = out_dir / f"{audio.turn_id}_r{audio.turn_revision}_{uuid.uuid4().hex[:8]}.wav"
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(audio.pcm)
        return wav_path

    @staticmethod
    def _wait_socket_event(
        sock: socket.socket,
        event_mask: int,
        deadline: float,
        *,
        is_aborted: Callable[[], bool],
        handed: bool,
    ) -> None:
        sel = selectors.DefaultSelector()
        try:
            sel.register(sock, event_mask)
            while True:
                if is_aborted():
                    raise _STTAborted(handed=handed, detail="aborted_during_ipc")
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise _STTTimeout("dusky_granite control socket timed out", handed=handed)
                if sel.select(timeout=min(0.025, remaining)):
                    return
        finally:
            sel.close()

    @classmethod
    def _send_seqpacket(
        cls,
        payload: dict[str, Any],
        *,
        timeout: float,
        is_aborted: Callable[[], bool],
    ) -> dict[str, Any]:
        sock_path = granite_socket_path()
        blob = json.dumps(payload).encode("utf-8")
        if len(blob) > _MAX_SEQPACKET:
            raise ValueError("STT request exceeds SEQPACKET limit")

        deadline = time.monotonic() + timeout
        sent = False
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC) as sock:
            sock.setblocking(False)
            try:
                sock.connect(str(sock_path))
            except BlockingIOError:
                cls._wait_socket_event(sock, selectors.EVENT_WRITE, deadline, is_aborted=is_aborted, handed=False)
                err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if err != 0:
                    raise OSError(err, os.strerror(err))
            except OSError as exc:
                if exc.errno == errno.EINPROGRESS:
                    cls._wait_socket_event(sock, selectors.EVENT_WRITE, deadline, is_aborted=is_aborted, handed=False)
                    err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if err != 0:
                        raise OSError(err, os.strerror(err))
                else:
                    raise

            while True:
                if is_aborted():
                    raise _STTAborted(handed=False, detail="aborted_before_send")
                try:
                    sock.sendmsg([blob])
                    sent = True
                    break
                except BlockingIOError:
                    cls._wait_socket_event(sock, selectors.EVENT_WRITE, deadline, is_aborted=is_aborted, handed=False)

            while True:
                cls._wait_socket_event(sock, selectors.EVENT_READ, deadline, is_aborted=is_aborted, handed=sent)
                try:
                    data, _, flags, _ = sock.recvmsg(_MAX_SEQPACKET)
                    break
                except BlockingIOError:
                    continue

        if flags & getattr(socket, "MSG_TRUNC", 0x20):
            raise RuntimeError("dusky_granite response truncated")
        if not data:
            raise RuntimeError("dusky_granite closed control socket")
        resp = json.loads(data.decode("utf-8"))
        if not isinstance(resp, dict):
            raise ValueError("dusky_granite response was not a JSON object")
        return resp

    def _bootstrap_via_trigger(
        self,
        wav_path: Path,
        *,
        is_aborted: Callable[[], bool],
        stop_event: threading.Event,
        timeout: float = 30.0,
    ) -> tuple[str, dict[str, Any]]:
        """Wake cold-stopped dusky_granite via dusky_trigger with non-blocking pipe draining."""
        trigger = _resolve_trigger_executable(self._cfg.stt.trigger_bin)
        try:
            proc = subprocess.Popen(
                [trigger, "--file", str(wav_path), "--json"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
            )
        except OSError as exc:
            return "error", {"ok": False, "error": str(exc)}

        assert proc.stdout is not None and proc.stderr is not None
        out_fd = proc.stdout.fileno()
        err_fd = proc.stderr.fileno()
        os.set_blocking(out_fd, False)
        os.set_blocking(err_fd, False)

        sel = selectors.DefaultSelector()
        sel.register(out_fd, selectors.EVENT_READ, data="stdout")
        sel.register(err_fd, selectors.EVENT_READ, data="stderr")

        out_buf = bytearray()
        err_buf = bytearray()
        deadline = time.monotonic() + timeout
        handed_to_reaper = False

        def _close_pipes() -> None:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        try:
            while True:
                if stop_event.is_set():
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                            proc.wait(timeout=1.0)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    return "aborted", {"ok": False, "error": "shutdown"}

                if is_aborted():
                    # Do NOT kill dusky_trigger on a turn reopen (could leave dusky_granite half-started);
                    # hand off pipe draining + reaping to a tiny daemon thread and defer WAV cleanup.
                    handed_to_reaper = True
                    rem_timeout = max(5.0, deadline - time.monotonic())

                    def _reap(p: subprocess.Popen[bytes], wait_s: float) -> None:
                        try:
                            p.communicate(timeout=wait_s)
                        except Exception:
                            try:
                                p.kill()
                                p.wait(timeout=1.0)
                            except (OSError, subprocess.SubprocessError):
                                pass

                    threading.Thread(
                        target=_reap, args=(proc, rem_timeout), name="stt-trigger-reap", daemon=True
                    ).start()
                    return "aborted", {"ok": False, "error": "turn_aborted"}

                if time.monotonic() >= deadline:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                            proc.wait(timeout=1.0)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    return "error", {"ok": False, "error": f"{self._cfg.stt.trigger_bin} timed out after {timeout:.0f}s"}

                if sel.get_map():
                    for key, _ in sel.select(timeout=0.025):
                        fd = int(key.fd)
                        try:
                            chunk = os.read(fd, 4096)
                        except BlockingIOError:
                            continue
                        except OSError:
                            chunk = b""
                        if not chunk:
                            try:
                                sel.unregister(fd)
                            except (KeyError, ValueError):
                                pass
                            continue
                        target_buf = out_buf if key.data == "stdout" else err_buf
                        if len(target_buf) < _MAX_TRIGGER_CAPTURE_BYTES:
                            target_buf.extend(chunk[: _MAX_TRIGGER_CAPTURE_BYTES - len(target_buf)])
                else:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.025)

                if proc.poll() is not None and not sel.get_map():
                    break
        finally:
            sel.close()
            if not handed_to_reaper:
                _close_pipes()

        out_str = out_buf.decode("utf-8", errors="replace").strip()
        if out_str:
            try:
                parsed = json.loads(out_str)
                if isinstance(parsed, dict):
                    return "ok", parsed
            except ValueError:
                pass
        err_str = err_buf.decode("utf-8", errors="replace").strip()
        return "ok", {
            "ok": False,
            "error": err_str or out_str or f"dusky_trigger exited with code {proc.returncode}",
        }

    @staticmethod
    def _is_transient_busy(resp: dict[str, Any]) -> bool:
        if resp.get("retry") is True:
            return True
        if resp.get("ok") is True:
            return False
        err = str(resp.get("error") or "").casefold()
        state = str(resp.get("state") or "").casefold()
        return "busy" in err or "stopping" in err or state in {"busy", "stopping", "recording", "transcribing"}

    def _submit_file_job(
        self,
        wav_path: Path,
        *,
        is_aborted: Callable[[], bool],
        stop_event: threading.Event,
    ) -> tuple[str, str | None, bool, str]:
        """Submit wav_path to dusky_granite. Returns (status, job_id, handed_to_granite, detail)."""
        deadline = time.monotonic() + self._cfg.stt.busy_wait_s
        backoff_s = 0.05
        payload = {"command": "file", "path": str(wav_path)}
        handed = False

        while not is_aborted():
            try:
                resp = self._send_seqpacket(
                    payload,
                    timeout=min(10.0, self._cfg.stt.timeout_s),
                    is_aborted=is_aborted,
                )
            except _STTAborted as exc:
                return "aborted", None, (handed or exc.handed), exc.detail
            except _STTTimeout as exc:
                # Never fall back to dusky_trigger on socket timeout (risks duplicate submission).
                return "error", None, (handed or exc.handed), str(exc)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED, errno.ENOTSOCK):
                    return "error", None, handed, f"dusky_granite socket error: {exc}"
                if is_aborted():
                    return "aborted", None, handed, "aborted_before_bootstrap"
                logger.debug("dusky_granite socket unavailable; waking via %s", self._cfg.stt.trigger_bin)
                handed = True
                b_status, resp = self._bootstrap_via_trigger(
                    wav_path,
                    is_aborted=is_aborted,
                    stop_event=stop_event,
                )
                if b_status == "aborted":
                    return "aborted", None, True, "aborted_during_bootstrap"
                if b_status == "error":
                    return "error", None, True, str(resp.get("error") or "bootstrap_failed")

            if resp.get("ok") is True and resp.get("job"):
                return "ok", str(resp["job"]), True, ""

            if self._is_transient_busy(resp) and time.monotonic() < deadline:
                logger.debug("dusky_granite busy/retrying (%s); retrying in %.0fms", resp, backoff_s * 1000)
                end_sleep = min(deadline, time.monotonic() + backoff_s)
                while time.monotonic() < end_sleep:
                    if is_aborted():
                        return "aborted", None, handed, "aborted_while_busy"
                    time.sleep(0.015)
                backoff_s = min(0.20, backoff_s * 1.5)
                continue

            err = str(resp.get("error") or resp)
            return "error", None, handed, f"dusky_granite rejected STT job: {err}"

        return "aborted", None, handed, "aborted_before_submit"

    def transcribe(
        self,
        audio: VADAudio,
        *,
        cancel_scope: CancelScope,
        speculative_turns: SpeculativeTurnTracker,
        stop_event: threading.Event,
    ) -> STTOutcome:
        def is_aborted() -> bool:
            return (
                stop_event.is_set()
                or cancel_scope.is_stale(audio.cancel_generation)
                or not speculative_turns.is_latest(audio.turn_id, audio.turn_revision)
            )

        self.cleanup_pending_wavs()

        if is_aborted():
            return STTOutcome("aborted", detail="stale_before_write")

        wav_path = self._write_tmpfs_wav(audio)
        handed_to_granite = False
        job_file: Path | None = None
        job_completed = False

        try:
            sub_status, job_id, handed_to_granite, detail = self._submit_file_job(
                wav_path,
                is_aborted=is_aborted,
                stop_event=stop_event,
            )
            if sub_status == "aborted":
                return STTOutcome("aborted", detail=detail)
            if sub_status != "ok" or not job_id:
                return STTOutcome("error", detail=detail or "submit_failed")

            job_file = self._state_dir / "jobs" / f"{job_id}.json"
            deadline = time.monotonic() + self._cfg.stt.timeout_s
            poll_s = 0.015

            while time.monotonic() < deadline:
                if is_aborted():
                    logger.debug("Aborted STT wait for stale turn=%s rev=%d", audio.turn_id, audio.turn_revision)
                    return STTOutcome("aborted", detail="stale_during_poll")
                try:
                    raw = job_file.read_text(encoding="utf-8")
                    result = json.loads(raw)
                except (FileNotFoundError, ValueError, OSError):
                    time.sleep(poll_s)
                    poll_s = min(0.05, poll_s * 1.35)
                    continue

                job_completed = True
                if not isinstance(result, dict):
                    return STTOutcome("error", detail=f"malformed job result for {job_id}")
                if result.get("ok") is not True:
                    err = str(result.get("error") or result)
                    return STTOutcome("error", detail=f"dusky_granite job {job_id} failed: {err}")

                transcript_path = result.get("path")
                if not transcript_path:
                    return STTOutcome("empty", detail="missing_transcript_path")
                try:
                    text = Path(str(transcript_path)).read_text(encoding="utf-8").strip()
                except OSError as exc:
                    return STTOutcome("error", detail=f"could not read transcript {transcript_path}: {exc}")

                if not text:
                    return STTOutcome("empty", detail="empty_transcript")
                return STTOutcome("ok", text=text)

            return STTOutcome(
                "error",
                detail=f"timed out waiting for dusky_granite job {job_id} after {self._cfg.stt.timeout_s:.1f}s",
            )
        finally:
            if not handed_to_granite or job_completed:
                try:
                    wav_path.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                # dusky_granite may still open/read wav_path via ffmpeg; defer unlink safely.
                self._defer_wav_cleanup(wav_path, job_file)


def unload_granite(trigger_bin: str = "dusky_trigger") -> dict[str, Any]:
    """Best-effort unload of dusky_granite without waking it if already stopped."""
    if not granite_socket_path().exists():
        return {"ok": True, "event": "already_unloaded"}
    exe = _resolve_trigger_executable(trigger_bin)
    try:
        proc = subprocess.run(
            [exe, "--unload", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20.0,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if out:
            return json.loads(out)
        return {"ok": proc.returncode == 0, "event": "unloaded" if proc.returncode == 0 else "failed"}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


# === Streaming <think> Separator & Zero-NLTK Deterministic Sentence Chunker ===


_ABBREVIATIONS = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "st",
        "vs",
        "etc",
        "eg",
        "ie",
        "e.g",
        "i.e",
        "fig",
        "no",
        "vol",
        "inc",
        "ltd",
        "corp",
        "u.s",
        "u.k",
        "a.m",
        "p.m",
    }
)

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+")
_MD_LIST_RE = re.compile(r"(?m)^\s*[-*•]\s+")
_MD_CODEFENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*")
_MD_INLINE_RE = re.compile(r"(\*\*|__|~~|`)")
_MD_EMPH_RE = re.compile(r"(?<!\w)\*([^*\n]+)\*(?!\w)")
_THINK_TAG_RE = re.compile(r"</?think>", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")


def clean_for_speech(text: str) -> str:
    """Strip markdown and stray reasoning tags while skipping empty/punctuation-only chunks."""
    s = _THINK_TAG_RE.sub(" ", text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _MD_CODEFENCE_RE.sub(" ", s)
    s = _MD_HEADING_RE.sub("", s)
    s = _MD_LIST_RE.sub("", s)
    s = _MD_INLINE_RE.sub("", s)
    s = _MD_EMPH_RE.sub(r"\1", s)
    s = s.replace("\n", " ")
    s = _WHITESPACE_RE.sub(" ", s).strip()
    if not any(ch.isalnum() for ch in s):
        return ""
    return s


class ThinkStripper:
    """Streaming state machine separating <think>...</think> reasoning from visible spoken text."""

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self._in_think = False
        self._pending = ""
        self._last_emitted_char = ""
        self._need_space = False
        self._unopened_close_seen = False
        self.unopened_close_count = 0

    def take_unopened_close(self) -> bool:
        """Return True once per feed() call that encountered an unopened </think> tag."""
        seen = self._unopened_close_seen
        self._unopened_close_seen = False
        return seen

    def _append_visible(self, out_parts: list[str], chunk: str) -> None:
        if not chunk:
            return
        if self._need_space:
            if not chunk[0].isspace():
                out_parts.append(" ")
            self._need_space = False
        out_parts.append(chunk)
        self._last_emitted_char = chunk[-1]

    def feed(self, text: str) -> tuple[str, str, str]:
        """Feed a content delta; returns (visible_text, thinking_text, pre_close_leaked)."""
        if not text:
            return "", "", ""
        buf = self._pending + text
        self._pending = ""
        out_parts: list[str] = []
        think_parts: list[str] = []
        leaked_parts: list[str] = []

        while buf:
            lower = buf.lower()
            if self._in_think:
                idx = lower.find(self._CLOSE_TAG)
                if idx != -1:
                    if idx > 0:
                        think_parts.append(buf[:idx])
                    buf = buf[idx + len(self._CLOSE_TAG) :]
                    self._in_think = False
                    if self._last_emitted_char and not self._last_emitted_char.isspace():
                        self._need_space = True
                    continue
                keep = self._longest_tag_prefix(lower, self._CLOSE_TAG)
                if keep:
                    if len(buf) > keep:
                        think_parts.append(buf[:-keep])
                    self._pending = buf[-keep:]
                else:
                    think_parts.append(buf)
                break

            open_idx = lower.find(self._OPEN_TAG)
            close_idx = lower.find(self._CLOSE_TAG)

            if open_idx != -1 and (close_idx == -1 or open_idx < close_idx):
                if open_idx > 0:
                    self._append_visible(out_parts, buf[:open_idx])
                buf = buf[open_idx + len(self._OPEN_TAG) :]
                self._in_think = True
                continue

            if close_idx != -1:
                self.unopened_close_count += 1
                self._unopened_close_seen = True
                if self.unopened_close_count == 1:
                    logger.warning(
                        "ThinkStripper encountered unopened </think> tag in model output; discarding leaked prefix"
                    )
                if out_parts:
                    leaked_parts.extend(out_parts)
                    out_parts.clear()
                if close_idx > 0:
                    leaked_parts.append(buf[:close_idx])
                self._last_emitted_char = ""
                self._need_space = False
                buf = buf[close_idx + len(self._CLOSE_TAG) :]
                continue

            keep = max(
                self._longest_tag_prefix(lower, self._OPEN_TAG),
                self._longest_tag_prefix(lower, self._CLOSE_TAG),
            )
            if keep:
                if len(buf) > keep:
                    self._append_visible(out_parts, buf[:-keep])
                self._pending = buf[-keep:]
            else:
                self._append_visible(out_parts, buf)
            break

        return "".join(out_parts), "".join(think_parts), "".join(leaked_parts)

    def flush(self) -> tuple[str, str]:
        """Flush any buffered partial tag suffix; returns (visible_text, thinking_text)."""
        if not self._pending:
            return "", ""
        pending = self._pending
        self._pending = ""
        if self._in_think:
            return "", pending
        out_parts: list[str] = []
        self._append_visible(out_parts, pending)
        return "".join(out_parts), ""

    @staticmethod
    def _longest_tag_prefix(lower_buf: str, tag: str) -> int:
        max_len = min(len(lower_buf), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if lower_buf.endswith(tag[:length]):
                return length
        return 0


class SpokenSentenceChunker:
    """Zero-NLTK deterministic sentence/clause chunker tuned for smooth, low-TTFA TTS."""

    _SUBSEQUENT_MIN_CHARS = 48

    def __init__(self, *, first_chunk_min_chars: int = 32, max_chunk_chars: int = 220) -> None:
        self._first_min = max(8, first_chunk_min_chars)
        self._max_chars = max(self._first_min, max_chunk_chars)
        self._first_clause_min = min(self._max_chars, max(96, self._first_min * 2))
        self._buf = ""
        self._emitted_first = False

    def feed(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += delta
        chunks: list[str] = []

        while True:
            split_idx = self._find_split_index()
            if split_idx is None:
                break
            raw = self._buf[:split_idx]
            self._buf = self._buf[split_idx:].lstrip()
            cleaned = clean_for_speech(raw)
            if cleaned:
                chunks.append(cleaned)
                self._emitted_first = True

        return chunks

    def flush(self) -> list[str]:
        cleaned = clean_for_speech(self._buf)
        self._buf = ""
        if not cleaned:
            return []
        self._emitted_first = True
        return [cleaned]

    def _find_split_index(self) -> int | None:
        buf = self._buf
        n = len(buf)
        if n == 0:
            return None

        min_sentence_chars = (
            self._first_min
            if not self._emitted_first
            else min(self._SUBSEQUENT_MIN_CHARS, self._max_chars)
        )

        # 1. Paragraph / explicit newline break once minimum substantive length is reached.
        nl = buf.find("\n")
        if nl != -1 and len(buf[:nl].strip()) >= min_sentence_chars:
            return nl + 1

        # 2. Sentence boundary (. ! ? …) followed by whitespace (guarding abbreviations, decimals,
        #    ordinals, and merging short 1-word openers like "Sure." into the following sentence on chunk 0).
        for idx in range(n - 1):
            ch = buf[idx]
            if ch not in ".!?…":
                continue
            nxt_idx = idx + 1
            while nxt_idx < n and buf[nxt_idx] in "\"')]}":
                nxt_idx += 1
            if nxt_idx >= n or not buf[nxt_idx].isspace():
                continue
            if ch == "." and self._is_non_terminal_period(buf, idx):
                continue
            if len(buf[:nxt_idx].strip()) >= min_sentence_chars:
                return nxt_idx

        # 3. Fallback first-chunk clause boundary (, ; : —) only if the opening sentence runs long.
        if not self._emitted_first and n >= self._first_clause_min:
            for idx in range(n - 2, self._first_min - 2, -1):
                ch = buf[idx]
                if ch in ",;:—" and buf[idx + 1].isspace():
                    return idx + 1

        # 4. Hard ceiling split at last clause or word boundary.
        if n >= self._max_chars:
            window = buf[: self._max_chars]
            for punct in ("; ", ": ", ", ", " — ", " - "):
                pos = window.rfind(punct)
                if pos >= self._max_chars // 3:
                    return pos + len(punct)
            space_pos = window.rfind(" ")
            if space_pos > 0:
                return space_pos + 1
            return self._max_chars

        return None

    @staticmethod
    def _is_non_terminal_period(buf: str, dot_idx: int) -> bool:
        if (dot_idx > 0 and buf[dot_idx - 1] == ".") or (dot_idx + 1 < len(buf) and buf[dot_idx + 1] == "."):
            return True
        if dot_idx > 0 and buf[dot_idx - 1].isdigit() and dot_idx + 1 < len(buf) and buf[dot_idx + 1].isdigit():
            return True
        start = dot_idx - 1
        while start >= 0 and (buf[start].isalnum() or buf[start] == "."):
            start -= 1
        token = buf[start + 1 : dot_idx].lower()
        if not token:
            return False
        if token in _ABBREVIATIONS:
            return True
        if len(token) == 1 and token.isalpha():
            return True
        # Guard single- and multi-digit list ordinals ("1. ", "10. ", "12. ") without blocking 4-digit years.
        if token.isdigit() and len(token) <= 3:
            return True
        return False


# === Llama LLM Client (Stdlib HTTP SSE + Race-Free SHUT_RDWR Barge-In) ===


_UNOPENED_THINK_HOLD_MAX_CHARS = 1600
_UNOPENED_THINK_HOLD_MAX_S = 4.0


class LlamaLLMClient:
    """Streams /v1/chat/completions from local llama-server with race-free barge-in socket abort."""

    def __init__(
        self,
        cfg: DuskyConfig,
        llama_mgr: LlamaServerManager,
        history: ConversationHistory,
    ) -> None:
        self._cfg = cfg
        self._llama_mgr = llama_mgr
        self._history = history
        self._conn_lock = threading.Lock()
        self._active_conn: http.client.HTTPConnection | None = None
        self._think_lock = threading.Lock()
        self._unopened_think_fp: tuple[Any, ...] | None = None

    def update_config(self, cfg: DuskyConfig) -> None:
        self._cfg = cfg
        self._history.set_max_turns(cfg.generation.max_history_turns)

    def abort_active(self) -> None:
        """Shut down the active SSE TCP socket under _conn_lock without closing the fd cross-thread.

        stream_turn() remains the sole closer of conn/sock after clearing _active_conn under
        _conn_lock, eliminating kernel fd-reuse races during rapid barge-in cancellation.
        """
        with self._conn_lock:
            conn = self._active_conn
            if conn is None:
                return
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _release_active_conn(self, conn: http.client.HTTPConnection | None) -> None:
        if conn is None:
            return
        with self._conn_lock:
            if self._active_conn is conn:
                self._active_conn = None
        try:
            conn.close()
        except OSError:
            pass

    def stream_turn(
        self,
        transcription: Transcription,
        *,
        cancel_scope: CancelScope,
        speculative_turns: SpeculativeTurnTracker,
        stop_event: threading.Event,
        on_delta: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        on_reaped_turn: Callable[[str, str, float], None] | None = None,
    ) -> Iterator[TTSChunk | ResetResponse | EndOfResponse]:
        turn_id = transcription.turn_id
        turn_rev = transcription.turn_revision
        gen = transcription.cancel_generation

        def is_aborted() -> bool:
            return (
                stop_event.is_set()
                or cancel_scope.is_stale(gen)
                or not speculative_turns.is_latest(turn_id, turn_rev)
            )

        if is_aborted():
            yield EndOfResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, cancelled=True)
            return

        try:
            host, port = self._llama_mgr.ensure_running(stop_event=stop_event)
        except Exception as exc:
            logger.error("Failed to start llama-server: %s", exc)
            yield EndOfResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, error=str(exc))
            return

        if is_aborted():
            yield EndOfResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, cancelled=True)
            return

        cfg_snap = self._cfg
        delivery_mode = cfg_snap.tts.delivery_mode
        emit_thinking = on_thinking if cfg_snap.logging.show_thinking else None

        reaped = self._history.stage_turn(
            turn_id,
            turn_rev,
            gen,
            transcription.text,
            keep_interrupted_prefix=cfg_snap.generation.keep_interrupted_prefix,
        )
        if reaped and on_reaped_turn is not None:
            now_ts = time.time()
            for u_text, a_text in reaped:
                on_reaped_turn(u_text, a_text, now_ts)

        messages = self._history.build_messages(cfg_snap.prompt.system_prompt, transcription.text)

        payload: dict[str, Any] = {
            "model": "local",
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": cfg_snap.generation.temperature,
            "top_p": cfg_snap.generation.top_p,
            "min_p": cfg_snap.generation.min_p,
            "max_tokens": cfg_snap.generation.max_tokens,
        }
        if cfg_snap.generation.repeat_penalty > 0.0 and cfg_snap.generation.repeat_penalty != 1.0:
            payload["repeat_penalty"] = cfg_snap.generation.repeat_penalty
        if cfg_snap.generation.presence_penalty != 0.0:
            payload["presence_penalty"] = cfg_snap.generation.presence_penalty
        if cfg_snap.generation.reasoning_effort == "none":
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            payload["reasoning_effort"] = cfg_snap.generation.reasoning_effort

        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Connection": "close",
        }

        resp: http.client.HTTPResponse | None = None
        conn: http.client.HTTPConnection | None = None
        retry_deadline = time.monotonic() + 3.5
        backoff_s = 0.03

        # Open SSE stream with interruptible 503 retry (slot 0 may still be draining after a barge-in abort).
        while True:
            if is_aborted():
                yield EndOfResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, cancelled=True)
                return
            conn = http.client.HTTPConnection(host, port, timeout=60.0)
            try:
                # Connect first so conn.sock is live before publishing to _active_conn.
                conn.connect()
                with self._conn_lock:
                    if is_aborted():
                        raise _STTAborted(handed=False, detail="aborted_on_connect")
                    self._active_conn = conn
                conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
                resp = conn.getresponse()
            except _STTAborted:
                self._release_active_conn(conn)
                yield EndOfResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, cancelled=True)
                return
            except (OSError, http.client.HTTPException) as exc:
                self._release_active_conn(conn)
                if is_aborted():
                    yield EndOfResponse(
                        turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, cancelled=True
                    )
                    return
                logger.error("llama-server request failed: %s", exc)
                yield EndOfResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, error=str(exc))
                return

            if resp.status == 503 and time.monotonic() < retry_deadline:
                try:
                    resp.read()
                except OSError:
                    pass
                self._release_active_conn(conn)
                logger.debug("llama-server returned 503 (slot busy); retrying in %.0fms", backoff_s * 1000)
                sleep_end = min(retry_deadline, time.monotonic() + backoff_s)
                while time.monotonic() < sleep_end:
                    if is_aborted():
                        yield EndOfResponse(
                            turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, cancelled=True
                        )
                        return
                    time.sleep(0.015)
                backoff_s = min(0.12, backoff_s * 1.5)
                continue

            if resp.status != 200:
                err_body = ""
                try:
                    err_body = resp.read(2048).decode("utf-8", errors="replace").strip()
                except OSError:
                    pass
                self._release_active_conn(conn)
                msg = f"llama-server HTTP {resp.status}: {err_body}"
                logger.error("%s", msg)
                yield EndOfResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen, error=msg)
                return
            break

        stripper = ThinkStripper()
        chunker = SpokenSentenceChunker(
            first_chunk_min_chars=cfg_snap.tts.first_chunk_min_chars,
            max_chunk_chars=cfg_snap.tts.max_chunk_chars,
        )
        full_spoken_parts: list[str] = []
        full_raw_parts: list[str] = []
        chunk_idx = 0
        cancelled = False
        error_msg: str | None = None
        finish_reason: str | None = None
        reasoning_chars = 0
        usage_summary: dict[str, Any] | None = None
        timings_summary: dict[str, Any] | None = None
        emitted_any_delta = False

        model_fp = cfg_snap.llama_restart_fingerprint()
        with self._think_lock:
            hold_for_unopened_think = (
                cfg_snap.generation.reasoning_effort == "none"
                and self._unopened_think_fp == model_fp
            )
        hold_buf: list[str] = []
        hold_chars = 0
        hold_started_at = time.monotonic()
        pending_close_discard = False
        dangling_pre_close: list[str] = []

        def _discard_unopened_prefix() -> ResetResponse | None:
            nonlocal chunker, chunk_idx, hold_for_unopened_think, hold_chars, pending_close_discard
            pending_close_discard = False
            dangling_pre_close.clear()
            if hold_for_unopened_think:
                if hold_buf and emit_thinking is not None:
                    emit_thinking("".join(hold_buf))
                hold_buf.clear()
                hold_chars = 0
                hold_for_unopened_think = False
                return None

            full_spoken_parts.clear()
            full_raw_parts.clear()
            chunker = SpokenSentenceChunker(
                first_chunk_min_chars=cfg_snap.tts.first_chunk_min_chars,
                max_chunk_chars=cfg_snap.tts.max_chunk_chars,
            )
            self._history.clear_staged_spoken(turn_id, turn_rev, gen)
            if emitted_any_delta and on_reset is not None:
                on_reset()
            if delivery_mode == "streaming" and chunk_idx > 0:
                chunk_idx = 0
                return ResetResponse(turn_id=turn_id, turn_revision=turn_rev, cancel_generation=gen)
            return None

        try:
            self._llama_mgr.mark_activity()
            while True:
                if is_aborted():
                    cancelled = True
                    break
                try:
                    raw_line = resp.readline()
                except (OSError, http.client.HTTPException) as exc:
                    if is_aborted():
                        cancelled = True
                    else:
                        error_msg = f"SSE stream error: {exc}"
                        logger.warning("%s", error_msg)
                    break

                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break

                try:
                    event = json.loads(data_str)
                except ValueError:
                    continue

                if isinstance(event.get("usage"), dict):
                    usage_summary = event["usage"]
                if isinstance(event.get("timings"), dict):
                    timings_summary = event["timings"]

                choices = event.get("choices") or []
                if not choices:
                    continue
                choice0 = choices[0]
                if choice0.get("finish_reason"):
                    finish_reason = str(choice0["finish_reason"])
                delta = choice0.get("delta") or {}

                # Stream structured reasoning to terminal only; never speak or persist in history.
                r_piece = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(r_piece, str) and r_piece:
                    reasoning_chars += len(r_piece)
                    if emit_thinking is not None:
                        emit_thinking(r_piece)

                piece = delta.get("content")
                if not isinstance(piece, str) or not piece:
                    continue

                visible, thinking, pre_close_leaked = stripper.feed(piece)
                if thinking:
                    reasoning_chars += len(thinking)
                    if emit_thinking is not None:
                        emit_thinking(thinking)

                if stripper.take_unopened_close():
                    with self._think_lock:
                        self._unopened_think_fp = model_fp
                    pending_close_discard = True
                    if pre_close_leaked:
                        if hold_for_unopened_think:
                            hold_buf.append(pre_close_leaked)
                            hold_chars += len(pre_close_leaked)
                        else:
                            dangling_pre_close.append(pre_close_leaked)

                if not visible:
                    continue

                if pending_close_discard:
                    if not visible.strip():
                        continue
                    reset_evt = _discard_unopened_prefix()
                    if reset_evt is not None:
                        yield reset_evt
                elif hold_for_unopened_think:
                    hold_buf.append(visible)
                    hold_chars += len(visible)
                    if (
                        hold_chars < _UNOPENED_THINK_HOLD_MAX_CHARS
                        and (time.monotonic() - hold_started_at) < _UNOPENED_THINK_HOLD_MAX_S
                    ):
                        continue
                    hold_for_unopened_think = False
                    visible = "".join(hold_buf)
                    hold_buf.clear()
                    hold_chars = 0

                if on_delta is not None:
                    on_delta(visible)
                    emitted_any_delta = True

                if delivery_mode == "full":
                    full_raw_parts.append(visible)
                    continue

                for spoken_chunk in chunker.feed(visible):
                    if is_aborted():
                        cancelled = True
                        break
                    full_spoken_parts.append(spoken_chunk)
                    yield TTSChunk(
                        text=spoken_chunk,
                        chunk_index=chunk_idx,
                        turn_id=turn_id,
                        turn_revision=turn_rev,
                        cancel_generation=gen,
                        speech_end_at_s=transcription.speech_end_at_s,
                    )
                    chunk_idx += 1
                if cancelled:
                    break

            if not cancelled and error_msg is None:
                tail, tail_thinking = stripper.flush()
                if tail_thinking:
                    reasoning_chars += len(tail_thinking)
                    if emit_thinking is not None:
                        emit_thinking(tail_thinking)

                if pending_close_discard and tail.strip():
                    reset_evt = _discard_unopened_prefix()
                    if reset_evt is not None:
                        yield reset_evt
                elif hold_for_unopened_think:
                    # [DONE] arrived without post-</think> text (normal response or dangling trailing </think>).
                    tail = "".join(hold_buf) + tail
                    hold_buf.clear()
                    hold_chars = 0
                    hold_for_unopened_think = False
                elif pending_close_discard and dangling_pre_close:
                    tail = "".join(dangling_pre_close) + tail
                    dangling_pre_close.clear()

                if tail:
                    if on_delta is not None:
                        on_delta(tail)
                        emitted_any_delta = True
                    if delivery_mode == "full":
                        full_raw_parts.append(tail)

                if delivery_mode == "full":
                    cleaned_full = clean_for_speech("".join(full_raw_parts))
                    if cleaned_full and not is_aborted():
                        full_spoken_parts.append(cleaned_full)
                        yield TTSChunk(
                            text=cleaned_full,
                            chunk_index=0,
                            turn_id=turn_id,
                            turn_revision=turn_rev,
                            cancel_generation=gen,
                            speech_end_at_s=transcription.speech_end_at_s,
                        )
                        chunk_idx = 1
                else:
                    for spoken_chunk in chunker.feed(tail) + chunker.flush():
                        if is_aborted():
                            cancelled = True
                            break
                        full_spoken_parts.append(spoken_chunk)
                        yield TTSChunk(
                            text=spoken_chunk,
                            chunk_index=chunk_idx,
                            turn_id=turn_id,
                            turn_revision=turn_rev,
                            cancel_generation=gen,
                            speech_end_at_s=transcription.speech_end_at_s,
                        )
                        chunk_idx += 1
        finally:
            self._release_active_conn(conn)
            self._llama_mgr.mark_activity()
            full_text = " ".join(full_spoken_parts).strip()
            logger.debug(
                "LLM turn complete (turn=%s rev=%d, delivery=%s, finish=%s, chunks=%d, chars=%d, reasoning_chars=%d, usage=%s, cancelled=%s)",
                turn_id,
                turn_rev,
                delivery_mode,
                finish_reason,
                chunk_idx,
                len(full_text),
                reasoning_chars,
                usage_summary,
                cancelled,
            )

        yield EndOfResponse(
            turn_id=turn_id,
            turn_revision=turn_rev,
            cancel_generation=gen,
            full_text=" ".join(full_spoken_parts).strip(),
            error=error_msg,
            cancelled=cancelled,
            timings=timings_summary,
            usage=usage_summary,
            ctx_size=cfg_snap.llama.ctx_size,
        )


# === Phonon TTS Client (Single-Socket Streaming Session + Fenced Async Stop + Pause-Aware Watchdogs) ===


_TERMINAL_TTS_EVENTS = frozenset(
    {
        "done",
        "finished",
        "completed",
        "deduplicated",
        "interrupted",
        "cancelled",
        "canceled",
        "stopped",
        "error",
        "rejected",
    }
)
_PLAYER_CLOSED_TOKENS = (
    "playerclosed",
    "player_closed",
    "player closed",
    "mpv exited",
    "mpv closed",
    "mpv quit",
    "window closed",
    "closed by user",
)
_PHONON_ENV_KEYS = (
    "WAYLAND_DISPLAY",
    "HYPRLAND_INSTANCE_SIGNATURE",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "PULSE_SERVER",
    "PIPEWIRE_REMOTE",
    "PIPEWIRE_RUNTIME_DIR",
)

_TTS_PRE_ACK_TIMEOUT_S = 30.0
_TTS_LOAD_TIMEOUT_S = 125.0
_TTS_MIN_PLAYBACK_TIMEOUT_S = 45.0


def _is_player_closed_msg(msg: dict[str, Any]) -> bool:
    """Return True if a dusky_phonon status/error payload indicates the user closed the mpv player."""
    fields = (
        msg.get("event"),
        msg.get("status"),
        msg.get("code"),
        msg.get("error"),
        msg.get("reason"),
        msg.get("message"),
    )
    combined = " ".join(str(f).casefold() for f in fields if f is not None)
    return any(tok in combined for tok in _PLAYER_CLOSED_TOKENS)


class PhononTTSClient:
    """Integrates with socket-activated dusky_phonon over one persistent AF_UNIX SOCK_STREAM per turn."""

    def __init__(
        self,
        cfg: DuskyConfig,
        *,
        response_playing: threading.Event,
        history: ConversationHistory,
    ) -> None:
        self._cfg = cfg
        self.response_playing = response_playing
        self._history = history
        self._active_lock = threading.Lock()
        self._active_sock: socket.socket | None = None
        self._active_stop_sent: bool = False

        # Dedicated non-blocking stop-RPC dispatcher with fence so barge-in never blocks
        # vad-worker or daemon loop while preventing a delayed stop from killing a newer turn.
        self._stop_cond = threading.Condition()
        self._stop_gen: int = 0
        self._stop_done_gen: int = 0
        self._stop_unconditional: bool = False
        self._stop_closed: bool = False
        self._stop_thread: threading.Thread | None = None

    def update_config(self, cfg: DuskyConfig) -> None:
        self._cfg = cfg

    @staticmethod
    def _send_oneshot(payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        sock_path = phonon_socket_path()
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as sock:
            sock.settimeout(timeout)
            sock.connect(str(sock_path))
            sock.sendall(raw)
            buf = bytearray()
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                buf.extend(data)
                if b"\n" in data:
                    break
        line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            return {"ok": True}
        parsed = json.loads(line)
        return parsed if isinstance(parsed, dict) else {"ok": True, "raw": parsed}

    def _stop_rpc_loop(self) -> None:
        while True:
            with self._stop_cond:
                while not self._stop_closed and self._stop_gen == self._stop_done_gen:
                    self._stop_cond.wait()
                if self._stop_gen == self._stop_done_gen and self._stop_closed:
                    return
                target_gen = self._stop_gen
                unconditional = self._stop_unconditional
                self._stop_unconditional = False

            do_rpc = unconditional
            if not do_rpc:
                if shutil.which("systemctl"):
                    try:
                        res = subprocess.run(
                            ["systemctl", "--user", "is-active", "--quiet", "dusky_phonon.service"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=1.0,
                            check=False,
                        )
                        do_rpc = res.returncode == 0
                    except (OSError, subprocess.SubprocessError):
                        do_rpc = False
                else:
                    do_rpc = True

            if do_rpc:
                try:
                    self._send_oneshot({"cmd": "stop"}, timeout=0.5)
                except (OSError, ValueError) as exc:
                    logger.debug("dusky_phonon stop RPC skipped/failed: %s", exc)

            with self._stop_cond:
                if target_gen > self._stop_done_gen:
                    self._stop_done_gen = target_gen
                self._stop_cond.notify_all()
                if self._stop_closed and self._stop_gen == self._stop_done_gen:
                    return

    def _wait_for_stop_fence(self, timeout_s: float = 0.6) -> None:
        deadline = time.monotonic() + timeout_s
        with self._stop_cond:
            while self._stop_done_gen < self._stop_gen:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._stop_cond.wait(remaining)

    def stop_playback(self, *, force: bool = False) -> None:
        """Immediately halt local TTS state and asynchronously flush dusky_phonon without blocking callers."""
        with self._active_lock:
            has_unstopped_sock = self._active_sock is not None and not self._active_stop_sent
            was_active = self.response_playing.is_set() or has_unstopped_sock
            # Shut down active socket under _active_lock (never closing fds cross-thread).
            if self._active_sock is not None:
                self._active_stop_sent = True
                try:
                    self._active_sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.response_playing.clear()

        if not was_active and not force:
            return

        with self._stop_cond:
            if self._stop_closed:
                return
            self._stop_gen += 1
            if was_active:
                self._stop_unconditional = True
            if self._stop_thread is None or not self._stop_thread.is_alive():
                self._stop_thread = threading.Thread(
                    target=self._stop_rpc_loop,
                    name="phonon-stop",
                    daemon=True,
                )
                self._stop_thread.start()
            self._stop_cond.notify_all()

    def close(self) -> None:
        """Wait briefly for any in-flight stop RPC, then cleanly shut down the phonon-stop thread."""
        self._wait_for_stop_fence(0.6)
        with self._stop_cond:
            self._stop_closed = True
            thread = self._stop_thread
            self._stop_thread = None
            self._stop_cond.notify_all()
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    def _close_active_sock(self, sel: selectors.BaseSelector | None = None) -> None:
        """Close the active stream socket (called exclusively by TTSWorker)."""
        with self._active_lock:
            sock = self._active_sock
            self._active_sock = None
            self._active_stop_sent = False
        if sock is None:
            return
        if sel is not None:
            try:
                sel.unregister(sock)
            except (KeyError, ValueError):
                pass
        try:
            sock.close()
        except OSError:
            pass

    @staticmethod
    def _connect_stream_socket() -> tuple[socket.socket | None, str | None]:
        sock_path = phonon_socket_path()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            sock.settimeout(5.0)
            sock.connect(str(sock_path))
            sock.setblocking(False)
            return sock, None
        except OSError as exc:
            err = f"Failed to connect to dusky_phonon stream socket: {exc}"
            logger.error("%s", err)
            try:
                sock.close()
            except OSError:
                pass
            return None, err

    def serve_response(
        self,
        first_item: TTSChunk | ResetResponse | EndOfResponse,
        *,
        queue_in: Queue[Any],
        cancel_scope: CancelScope,
        speculative_turns: SpeculativeTurnTracker,
        stop_event: threading.Event,
        on_turn_complete: Callable[[str, str, float], None] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> Any | None:
        """Consume one full LLM response (TTSChunks + ResetResponse + EndOfResponse) over a single stream socket.

        Shared by both streaming and full delivery modes so mpv launches at most once per turn.
        Returns PIPELINE_END OR any non-stale item belonging to a newer turn encountered while
        reading/draining, so newer turns are never dropped. Guarantees response_playing is cleared
        in finally on every exit path.
        """
        turn_id = first_item.turn_id
        turn_rev = first_item.turn_revision
        gen = first_item.cancel_generation

        def is_aborted() -> bool:
            return (
                stop_event.is_set()
                or cancel_scope.is_stale(gen)
                or not speculative_turns.is_latest(turn_id, turn_rev)
            )

        def is_same_response(item: TTSChunk | ResetResponse | EndOfResponse) -> bool:
            return (
                item.cancel_generation == gen
                and item.turn_id == turn_id
                and item.turn_revision == turn_rev
            )

        def is_valid_newer_item(item: TTSChunk | ResetResponse | EndOfResponse) -> bool:
            return (
                not stop_event.is_set()
                and not cancel_scope.is_stale(item.cancel_generation)
                and speculative_turns.is_latest(item.turn_id, item.turn_revision)
            )

        pending_chunks: deque[TTSChunk] = deque()
        end_item: EndOfResponse | None = None
        deferred_item: Any | None = None

        if isinstance(first_item, TTSChunk):
            pending_chunks.append(first_item)
        elif isinstance(first_item, EndOfResponse):
            end_item = first_item

        committed = False
        aborted = False
        player_closed = False
        stream_failed = False
        tts_error_emitted = False
        dispatch_failures = 0

        # Per-stream state (reset cleanly if ResetResponse arrives after an unopened </think>)
        stream_opened = False
        stream_accepted = False
        started_playing = False
        terminal_received = False
        first_audio_logged = False
        end_queued = False
        end_sent = False
        mpv_speed = 1.0
        user_paused = False
        cache_paused = False
        played_audio_s = 0.0
        play_resumed_at: float | None = None
        stage_deadline = 0.0
        last_tick_at = time.monotonic()
        sel_events = 0
        out_buf = bytearray()
        in_buf = bytearray()
        first_chunk: TTSChunk | None = None
        sent_chunks: dict[int, TTSChunk] = {}
        chunk_timeline: list[tuple[float, int]] = []
        recorded_seqs: set[int] = set()

        sel = selectors.DefaultSelector()

        def current_played_audio_s(now: float) -> float:
            if not started_playing:
                return 0.0
            if user_paused or cache_paused or play_resumed_at is None:
                return played_audio_s
            return played_audio_s + max(0.0, now - play_resumed_at) * mpv_speed

        def record_heard_chunks(now: float, *, include_all: bool = False) -> None:
            if not started_playing:
                return
            elapsed = current_played_audio_s(now)
            for start_s, seq in chunk_timeline:
                if seq in recorded_seqs:
                    continue
                if include_all or elapsed >= start_s:
                    chunk = sent_chunks.get(seq)
                    if chunk is not None:
                        self._history.record_spoken_chunk(
                            chunk.turn_id,
                            chunk.turn_revision,
                            chunk.cancel_generation,
                            chunk.text,
                        )
                    recorded_seqs.add(seq)

        def playback_budget_s() -> float:
            unplayed_chars = sum(
                len(c.text) for seq, c in sent_chunks.items() if seq not in recorded_seqs
            )
            if first_chunk is not None and unplayed_chars == 0:
                unplayed_chars = len(first_chunk.text)
            return max(_TTS_MIN_PLAYBACK_TIMEOUT_S, (unplayed_chars * 0.35) / max(0.5, mpv_speed))

        def close_stream() -> None:
            nonlocal stream_opened, sel_events
            self._close_active_sock(sel)
            stream_opened = False
            sel_events = 0
            out_buf.clear()
            in_buf.clear()

        def update_selector() -> None:
            nonlocal sel_events
            with self._active_lock:
                sock = self._active_sock
            if sock is None:
                sel_events = 0
                return
            want = selectors.EVENT_READ | (selectors.EVENT_WRITE if out_buf else 0)
            if want != sel_events:
                if sel_events == 0:
                    sel.register(sock, want)
                else:
                    sel.modify(sock, want)
                sel_events = want

        def queue_cmd(payload: dict[str, Any]) -> None:
            out_buf.extend((json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8"))

        def flush_out() -> bool:
            """Non-blocking flush of out_buf. Returns False if the stream socket broke."""
            nonlocal end_sent, stage_deadline
            with self._active_lock:
                sock = self._active_sock
            if sock is None:
                return False
            while out_buf:
                try:
                    sent = sock.send(out_buf)
                except BlockingIOError:
                    break
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        break
                    if not is_aborted():
                        logger.warning("dusky_phonon stream write failed: %s", exc)
                    return False
                if sent <= 0:
                    return False
                del out_buf[:sent]
            if not out_buf and end_queued and not end_sent:
                end_sent = True
                if started_playing:
                    stage_deadline = max(stage_deadline, time.monotonic() + playback_budget_s())
            return True

        def emit_tts_error(message: str) -> None:
            nonlocal tts_error_emitted
            if not tts_error_emitted and on_event is not None:
                tts_error_emitted = True
                on_event(
                    {
                        "event": "error",
                        "ts": time.time(),
                        "stage": "tts",
                        "message": message,
                    }
                )

        def handle_stream_line(line: str) -> str:
            """Handle one NDJSON event line from dusky_phonon.

            Returns: "continue" | "done" | "player_closed" | "cancelled" | "error"
            """
            nonlocal stream_accepted, started_playing, terminal_received, first_audio_logged
            nonlocal mpv_speed, user_paused, cache_paused, played_audio_s, play_resumed_at
            nonlocal stage_deadline, dispatch_failures
            if not line:
                return "continue"
            try:
                msg = json.loads(line)
            except ValueError:
                logger.debug("Ignoring non-JSON line from dusky_phonon: %r", line)
                return "continue"
            if not isinstance(msg, dict):
                return "continue"

            now = time.monotonic()
            if _is_player_closed_msg(msg):
                logger.info("dusky_phonon player closed by user (turn=%s rev=%d); finishing response cleanly", turn_id, turn_rev)
                terminal_received = True
                return "player_closed"

            event = str(msg.get("event") or msg.get("status") or "").casefold()
            ok = msg.get("ok")

            if ok is False or "error" in msg:
                err_text = str(msg.get("error") or msg)
                logger.warning("dusky_phonon stream error (turn=%s rev=%d): %s", turn_id, turn_rev, err_text)
                dispatch_failures += 1
                emit_tts_error(err_text)
                terminal_received = True
                return "error"

            if event == "accepted":
                stream_accepted = True
                stage_deadline = max(stage_deadline, now + _TTS_LOAD_TIMEOUT_S)
                return "continue"

            if event == "started":
                raw_speed = msg.get("mpv_speed")
                if isinstance(raw_speed, (int, float)) and not isinstance(raw_speed, bool) and raw_speed > 0:
                    mpv_speed = max(0.5, min(2.0, float(raw_speed)))
                started_playing = True
                played_audio_s = 0.0
                user_paused = bool(msg.get("paused", user_paused))
                cache_paused = bool(msg.get("paused_for_cache", cache_paused))
                play_resumed_at = None if (user_paused or cache_paused) else now
                stage_deadline = now + playback_budget_s()
                with self._active_lock:
                    if is_aborted():
                        return "cancelled"
                    self.response_playing.set()
                if not first_audio_logged and first_chunk is not None:
                    first_audio_logged = True
                    ttfa_ms = (time.perf_counter() - first_chunk.speech_end_at_s) * 1000.0
                    logger.info(
                        "TTS playback started (turn=%s rev=%d, ttfa=%.0fms): %r",
                        turn_id,
                        turn_rev,
                        ttfa_ms,
                        first_chunk.text[:80],
                    )
                    if on_event is not None:
                        on_event(
                            {
                                "event": "tts_start",
                                "ts": time.time(),
                                "turn_id": turn_id,
                                "turn_revision": turn_rev,
                                "chunk_index": first_chunk.chunk_index,
                                "text": first_chunk.text,
                                "ttfa_ms": round(ttfa_ms, 1),
                            }
                        )
                record_heard_chunks(now)
                return "continue"

            if event == "chunk_started":
                raw_seqs = msg.get("seqs")
                raw_start = msg.get("start_s", 0.0)
                start_s = float(raw_start) if isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool) else 0.0
                if isinstance(raw_seqs, list):
                    for raw_seq in raw_seqs:
                        if isinstance(raw_seq, int) and not isinstance(raw_seq, bool):
                            chunk_timeline.append((start_s, raw_seq))
                if started_playing:
                    stage_deadline = max(stage_deadline, now + playback_budget_s())
                    record_heard_chunks(now)
                return "continue"

            if event == "paused":
                new_user_paused = bool(msg.get("paused", user_paused))
                new_cache_paused = bool(msg.get("paused_for_cache", cache_paused))
                was_eff = user_paused or cache_paused
                now_eff = new_user_paused or new_cache_paused
                if started_playing:
                    if not was_eff and now_eff:
                        if play_resumed_at is not None:
                            played_audio_s += max(0.0, now - play_resumed_at) * mpv_speed
                        play_resumed_at = None
                    elif was_eff and not now_eff:
                        play_resumed_at = now
                user_paused = new_user_paused
                cache_paused = new_cache_paused
                if started_playing:
                    record_heard_chunks(now)
                return "continue"

            if event in _TERMINAL_TTS_EVENTS:
                terminal_received = True
                if event in {"done", "finished", "completed"}:
                    record_heard_chunks(now, include_all=True)
                    return "done"
                return "cancelled"

            return "continue"

        def reset_stream_state() -> None:
            nonlocal stream_accepted, started_playing, terminal_received, first_audio_logged
            nonlocal end_queued, end_sent, mpv_speed, user_paused, cache_paused
            nonlocal played_audio_s, play_resumed_at, stage_deadline
            nonlocal first_chunk, dispatch_failures, stream_failed, tts_error_emitted
            pending_chunks.clear()
            if stream_opened:
                self.stop_playback()
                close_stream()
            self._history.clear_staged_spoken(turn_id, turn_rev, gen)
            stream_accepted = False
            started_playing = False
            terminal_received = False
            first_audio_logged = False
            end_queued = False
            end_sent = False
            mpv_speed = 1.0
            user_paused = False
            cache_paused = False
            played_audio_s = 0.0
            play_resumed_at = None
            stage_deadline = 0.0
            first_chunk = None
            sent_chunks.clear()
            chunk_timeline.clear()
            recorded_seqs.clear()
            dispatch_failures = 0
            stream_failed = False
            tts_error_emitted = False

        try:
            # Gate chunk 0 behind speculative reopen grace BEFORE opening a stream to dusky_phonon.
            if pending_chunks:
                allowed = speculative_turns.wait_for_gate(
                    turn_id,
                    turn_rev,
                    hold_for_grace=True,
                    commit=True,
                    should_abort=is_aborted,
                )
                if not allowed:
                    aborted = True
                else:
                    committed = True

            while not aborted and not player_closed and not stream_failed:
                # 1. Pull queued chunks / ResetResponse / EndOfResponse without dropping newer turns.
                while end_item is None and deferred_item is None:
                    try:
                        nxt = (
                            queue_in.get_nowait()
                            if (stream_opened or pending_chunks)
                            else queue_in.get(timeout=0.03)
                        )
                    except Empty:
                        break

                    if nxt == PIPELINE_END:
                        deferred_item = nxt
                        aborted = True
                        break
                    if isinstance(nxt, (TTSChunk, ResetResponse, EndOfResponse)):
                        if is_same_response(nxt):
                            if isinstance(nxt, TTSChunk):
                                pending_chunks.append(nxt)
                            elif isinstance(nxt, ResetResponse):
                                logger.info(
                                    "Flushing leaked pre-</think> TTS audio (turn=%s rev=%d)",
                                    turn_id,
                                    turn_rev,
                                )
                                reset_stream_state()
                            else:
                                end_item = nxt
                                break
                        elif is_valid_newer_item(nxt):
                            deferred_item = nxt
                            aborted = True
                            break

                if aborted or is_aborted():
                    aborted = True
                    break

                # Ensure a response starting with ResetResponse still passes reopen grace before chunk 0.
                if pending_chunks and not committed:
                    allowed = speculative_turns.wait_for_gate(
                        turn_id,
                        turn_rev,
                        hold_for_grace=True,
                        commit=True,
                        should_abort=is_aborted,
                    )
                    if not allowed:
                        aborted = True
                        break
                    committed = True

                # 2. Lazily open the single persistent stream socket when chunk 0 is ready.
                if pending_chunks and not stream_opened:
                    self._wait_for_stop_fence(0.6)
                    if is_aborted():
                        aborted = True
                        break

                    sock, err_msg = self._connect_stream_socket()
                    if sock is None:
                        dispatch_failures += 1
                        stream_failed = True
                        pending_chunks.clear()
                        emit_tts_error(err_msg or "Failed to connect to dusky_phonon")
                        break

                    # Close TOCTOU window: re-check abort under _active_lock before registering.
                    raced_abort = False
                    with self._active_lock:
                        if is_aborted():
                            raced_abort = True
                        else:
                            self._active_sock = sock
                            self._active_stop_sent = False

                    if raced_abort:
                        try:
                            sock.close()
                        except OSError:
                            pass
                        aborted = True
                        break

                    stream_opened = True
                    now = time.monotonic()
                    last_tick_at = now
                    stage_deadline = now + _TTS_PRE_ACK_TIMEOUT_S
                    queue_cmd(
                        {
                            "cmd": "stream_start",
                            "mode": "interrupt",
                            "window": self._cfg.tts.mpv_window,
                            "client": "dusky_model",
                            "env": {k: os.environ[k] for k in _PHONON_ENV_KEYS if k in os.environ},
                        }
                    )

                # 3. Enqueue newly arrived chunks and stream_end onto the open stream socket.
                if stream_opened:
                    while pending_chunks:
                        chunk = pending_chunks.popleft()
                        if first_chunk is None:
                            first_chunk = chunk
                        sent_chunks[chunk.chunk_index] = chunk
                        queue_cmd(
                            {
                                "cmd": "stream_chunk",
                                "seq": chunk.chunk_index,
                                "text": chunk.text,
                            }
                        )
                        if started_playing:
                            stage_deadline = max(stage_deadline, time.monotonic() + playback_budget_s())

                    if end_item is not None and not pending_chunks and not end_queued:
                        if end_item.cancelled:
                            aborted = True
                            break
                        queue_cmd({"cmd": "stream_end"})
                        end_queued = True

                    if not flush_out():
                        if is_aborted():
                            aborted = True
                        else:
                            dispatch_failures += 1
                            stream_failed = True
                        close_stream()
                        break

                    update_selector()

                # 4. Exit when response is complete and no active stream remains.
                if end_item is not None and not pending_chunks and not stream_opened:
                    break
                if not stream_opened:
                    continue

                # 5. Poll socket for read/write readiness and enforce pause-aware stage watchdogs.
                events = sel.select(timeout=0.03)
                for _key, mask in events:
                    if mask & selectors.EVENT_WRITE:
                        if not flush_out():
                            if is_aborted():
                                aborted = True
                            else:
                                dispatch_failures += 1
                                stream_failed = True
                            close_stream()
                            break
                        update_selector()

                    if mask & selectors.EVENT_READ:
                        with self._active_lock:
                            sock = self._active_sock
                        if sock is None:
                            break
                        eof = False
                        try:
                            data = sock.recv(4096)
                        except BlockingIOError:
                            continue
                        except OSError as exc:
                            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                                continue
                            eof = True
                            data = b""

                        outcome = "continue"
                        if data:
                            in_buf.extend(data)
                            while b"\n" in in_buf:
                                raw_line, _, rest = in_buf.partition(b"\n")
                                in_buf = bytearray(rest)
                                outcome = handle_stream_line(raw_line.decode("utf-8", errors="replace").strip())
                                if outcome != "continue":
                                    break
                        else:
                            eof = True
                            tail = in_buf.decode("utf-8", errors="replace").strip()
                            in_buf.clear()
                            if tail:
                                outcome = handle_stream_line(tail)

                        if outcome == "player_closed":
                            player_closed = True
                            pending_chunks.clear()
                            close_stream()
                            self.response_playing.clear()
                            break
                        if outcome == "error":
                            stream_failed = True
                            pending_chunks.clear()
                            close_stream()
                            break
                        if outcome == "cancelled":
                            aborted = True
                            close_stream()
                            break
                        if outcome == "done" or eof:
                            if eof and is_aborted():
                                aborted = True
                            elif eof and not terminal_received:
                                logger.warning("dusky_phonon closed stream socket unexpectedly (turn=%s rev=%d)", turn_id, turn_rev)
                                dispatch_failures += 1
                                stream_failed = True
                            close_stream()
                            break

                if aborted or player_closed or stream_failed or not stream_opened:
                    continue

                now = time.monotonic()
                dt = max(0.0, now - last_tick_at)
                last_tick_at = now
                if started_playing:
                    record_heard_chunks(now)
                    # Freeze Stage 3 watchdog while user paused mpv or while mpv awaits slow LLM chunks.
                    if user_paused or (cache_paused and not end_sent):
                        stage_deadline += dt
                if now >= stage_deadline:
                    stage_name = "pre-ack" if not stream_accepted else ("load" if not started_playing else "playback")
                    logger.warning(
                        "dusky_phonon %s watchdog expired (turn=%s rev=%d); closing stream",
                        stage_name,
                        turn_id,
                        turn_rev,
                    )
                    self.stop_playback()
                    close_stream()
                    if not started_playing:
                        dispatch_failures += 1
                    stream_failed = True
                    break

            # Ensure dusky_phonon halts if aborted after stream_end was already transmitted.
            if aborted and stream_opened and not terminal_received:
                self.stop_playback()
                close_stream()

            # Drain remaining items for THIS response while preserving newer turns:
            # - If player_closed (or stream_failed) while LLM is still finishing, absorb remaining
            #   TTSChunks quietly until EndOfResponse arrives so mpv is never re-spawned mid-turn.
            absorb_turn = player_closed or stream_failed
            while end_item is None and deferred_item is None:
                if absorb_turn and is_aborted():
                    aborted = True
                    break
                try:
                    nxt = queue_in.get(timeout=0.05) if absorb_turn else queue_in.get_nowait()
                except Empty:
                    if absorb_turn:
                        continue
                    break
                if nxt == PIPELINE_END:
                    deferred_item = nxt
                    break
                if isinstance(nxt, (TTSChunk, ResetResponse, EndOfResponse)):
                    if is_same_response(nxt):
                        if isinstance(nxt, EndOfResponse):
                            end_item = nxt
                            break
                    elif is_valid_newer_item(nxt):
                        deferred_item = nxt
                        break
        finally:
            if started_playing:
                record_heard_chunks(time.monotonic())
            close_stream()
            sel.close()
            # Invariant: response_playing is ALWAYS cleared when a response exits.
            self.response_playing.clear()
            if first_audio_logged and on_event is not None:
                on_event(
                    {
                        "event": "tts_done",
                        "ts": time.time(),
                        "turn_id": turn_id,
                        "turn_revision": turn_rev,
                        "cancelled": bool(aborted or (end_item is not None and end_item.cancelled)),
                        "player_closed": player_closed,
                    }
                )

            all_tts_failed = dispatch_failures > 0 and not started_playing
            if aborted or all_tts_failed or (end_item is not None and (end_item.cancelled or end_item.error)):
                pair = self._history.abort_turn(
                    turn_id,
                    turn_rev,
                    gen,
                    keep_interrupted_prefix=self._cfg.generation.keep_interrupted_prefix,
                )
                if pair is not None and on_turn_complete is not None:
                    on_turn_complete(pair[0], pair[1], time.time())
            else:
                full_text = end_item.full_text if end_item is not None else ""
                pair = self._history.commit_turn(turn_id, turn_rev, gen, full_text)
                if pair is not None and on_turn_complete is not None:
                    on_turn_complete(pair[0], pair[1], time.time())

            if committed:
                speculative_turns.close(turn_id, turn_rev)

        return deferred_item


def unload_phonon() -> dict[str, Any]:
    """Unload dusky_phonon ONLY if its service is currently active (never wakes stopped socket unit)."""
    active = False
    if shutil.which("systemctl"):
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "dusky_phonon.service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
        )
        active = res.returncode == 0
    if not active:
        return {"ok": True, "event": "already_unloaded"}
    try:
        return PhononTTSClient._send_oneshot({"cmd": "unload"}, timeout=10.0)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
