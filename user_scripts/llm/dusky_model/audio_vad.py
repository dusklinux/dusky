#!/usr/bin/env python3
"""PipeWire audio capture, AudioChannel, 3-tier Silero/DSP VAD, Push-to-Talk, CancelScope, and speculative turn tracker.

Audio framing is fixed to 16 kHz mono s16le in 512-sample (32 ms / 1024 byte) chunks.
Zero heavy ML frameworks required:
  - Tier 1: libdusky_vad.so C11 shim compiled against host onnxruntime_c_api.h
  - Tier 2: system python-onnxruntime + Silero ONNX (if already installed)
  - Tier 3: pure-stdlib DC-blocked speech-band adaptive noise-floor VAD

Thread ownership invariant:
  vad-worker is the sole owner/caller of VADProcessor, VADIterator, and VADEngine.
  Mute, reset, config, and PTT start/stop updates arrive in-band as AudioControl messages over AudioChannel.
"""

from __future__ import annotations

import array
import ctypes
import logging
import math
import os
import selectors
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from queue import Empty
from typing import Any, NamedTuple, Protocol

from config import (
    DuskyConfig,
    detect_pipewire_sources,
    silero_model_path,
    vad_shim_path,
)

logger = logging.getLogger("dusky_model.audio_vad")

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512
FRAME_BYTES = FRAME_SAMPLES * 2
FRAME_MS = FRAME_SAMPLES / SAMPLE_RATE * 1000.0  # 32.0 ms
_MODEL_RESET_IDLE_MS = 500
_SHORT_SEGMENT_MIN_FRAGMENT_MS = 100.0
_PTT_MIN_DURATION_MS = 96.0


# === In-Band Audio Control & Unified Single-Deque AudioChannel ===


@dataclass(slots=True, frozen=True)
class AudioControl:
    """In-band control message delivered over AudioChannel to keep vad-worker single-owner."""

    kind: str  # "mute" | "reset" | "config" | "ptt_start" | "ptt_stop"
    cfg: DuskyConfig | None = None
    cancel_generation: int | None = None


class AudioChannel:
    """Ordered, lock-safe audio/control channel with bounded PCM shedding and clean shutdown.

    Guarantees:
      - AudioControl messages are never dropped and never reordered relative to surviving frames.
      - Overflow drops only the oldest PCM bytes frame while preserving control order.
      - "mute", "reset", and "ptt_start" atomically purge stale queued PCM frames before appending;
        "ptt_start" also purges stale queued "ptt_start"/"ptt_stop" controls to prevent rapid-tap races.
      - "ptt_stop" preserves all queued PCM frames ahead of it so every captured frame is finalized.
      - close() is idempotent, clears stale PCM, and unblocks readers immediately with None.
    """

    def __init__(self, max_pcm: int = 128) -> None:
        self._cond = threading.Condition()
        self._items: deque[bytes | AudioControl] = deque()
        self._pcm_count: int = 0
        self._max_pcm: int = max(1, max_pcm)
        self._closed: bool = False

    def put_pcm(self, frame: bytes) -> None:
        with self._cond:
            if self._closed:
                return
            if self._pcm_count >= self._max_pcm:
                if self._items and isinstance(self._items[0], bytes):
                    self._items.popleft()
                    self._pcm_count -= 1
                else:
                    # Preserve any leading AudioControl items in exact FIFO order while dropping oldest PCM.
                    rebuilt: deque[bytes | AudioControl] = deque()
                    dropped = False
                    for existing in self._items:
                        if not dropped and isinstance(existing, bytes):
                            dropped = True
                            self._pcm_count -= 1
                            continue
                        rebuilt.append(existing)
                    self._items = rebuilt
            self._items.append(frame)
            self._pcm_count += 1
            self._cond.notify()

    def put_control(self, ctrl: AudioControl) -> None:
        with self._cond:
            if self._closed:
                return
            if ctrl.kind in ("mute", "reset", "ptt_start"):
                if ctrl.kind == "ptt_start":
                    self._items = deque(
                        item
                        for item in self._items
                        if not isinstance(item, bytes)
                        and not (isinstance(item, AudioControl) and item.kind in ("ptt_start", "ptt_stop"))
                    )
                    self._pcm_count = 0
                elif self._pcm_count > 0:
                    self._items = deque(item for item in self._items if not isinstance(item, bytes))
                    self._pcm_count = 0
                if (
                    ctrl.kind == "mute"
                    and self._items
                    and isinstance(self._items[-1], AudioControl)
                    and self._items[-1].kind == "mute"
                ):
                    return
            self._items.append(ctrl)
            self._cond.notify()

    def get(self, timeout: float | None = None) -> bytes | AudioControl | None:
        deadline = None if timeout is None else (time.monotonic() + timeout)
        with self._cond:
            while not self._items and not self._closed:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise Empty
                    self._cond.wait(remaining)
            if self._closed:
                return None
            item = self._items.popleft()
            if isinstance(item, bytes):
                self._pcm_count -= 1
            return item

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._items.clear()
            self._pcm_count = 0
            self._cond.notify_all()


# === CancelScope (Lock-Protected Monotonic 32-bit Generation Counter) ===


class CancelScope:
    """Thread-safe monotonic generation counter for pipeline-wide barge-in cancellation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gen: int = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._gen

    def cancel(self) -> int:
        """Invalidate in-flight work by advancing the 32-bit generation counter."""
        with self._lock:
            self._gen = (self._gen + 1) & 0xFFFFFFFF
            return self._gen

    def is_stale(self, gen: int | None) -> bool:
        if gen is None:
            return False
        with self._lock:
            return gen != self._gen


# === Out-of-Process-TTS-Aware SpeculativeTurnTracker ===


class TurnPhase(str, Enum):
    LISTENING = "listening"
    SOFT_ENDED = "soft_ended"
    ANSWERING = "answering"
    CLOSED = "closed"
    ABANDONED = "abandoned"


class TurnGateAction(str, Enum):
    ACCEPT = "accept"
    DROP = "drop"
    HOLD = "hold"


@dataclass(slots=True, frozen=True)
class TurnGate:
    action: TurnGateAction
    deadline: float | None = None


_ACCEPT = TurnGate(TurnGateAction.ACCEPT)
_DROP = TurnGate(TurnGateAction.DROP)


class _TurnReference(NamedTuple):
    turn_id: str
    revision: int


class SpeculativeTurnTracker:
    """Thread-safe monotonic-clock turn cursor adapted for out-of-process dusky_phonon TTS.

    STT and LLM prefill run speculatively immediately at SOFT_ENDED, while TTSWorker
    waits on wait_for_gate(hold_for_grace=True, commit=True) before emitting the first
    speak RPC to dusky_phonon so resumed user speech never collides with premature audio.
    """

    _ABORT_POLL_S = 0.02

    def __init__(self, unanswered_reopen_ms: int = 2000) -> None:
        self._condition = threading.Condition()
        self._sequence = 0
        self._current: _TurnReference | None = None
        self._pending_reopen_active: bool = False
        self._pending_reopen_deadline: float | None = None
        self._reopen_grace: float | None = None
        self._phase: TurnPhase | None = None
        self._last_final_at: float | None = None
        self._expedited_turn_id: str | None = None
        self._unanswered_reopen_s: float = max(0, unanswered_reopen_ms) / 1000.0

    @property
    def phase(self) -> TurnPhase | None:
        with self._condition:
            return self._phase

    def current_turn(self) -> tuple[str | None, int | None]:
        with self._condition:
            if self._current is None:
                return None, None
            return self._current.turn_id, self._current.revision

    def configure_reopen(self, unanswered_reopen_ms: int) -> None:
        with self._condition:
            self._unanswered_reopen_s = max(0, unanswered_reopen_ms) / 1000.0
            if self._unanswered_reopen_s <= 0.0:
                self._pending_reopen_active = False
                self._pending_reopen_deadline = None
                self._reopen_grace = None
                self._condition.notify_all()

    def can_reopen(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        with self._condition:
            return self._can_reopen_locked(t)

    def _can_reopen_locked(self, now: float) -> bool:
        return (
            self._unanswered_reopen_s > 0.0
            and self._current is not None
            and self._phase == TurnPhase.SOFT_ENDED
            and self._last_final_at is not None
            and max(0.0, now - self._last_final_at) <= self._unanswered_reopen_s
        )

    def speech_candidate_started(self, now: float | None = None, *, max_hold_s: float = 15.0) -> bool:
        t = time.monotonic() if now is None else now
        with self._condition:
            if self._pending_reopen_active:
                self._pending_reopen_deadline = max(
                    self._pending_reopen_deadline or 0.0,
                    time.monotonic() + max(1.0, max_hold_s),
                )
                return True
            if not self._can_reopen_locked(t):
                return False
            self._pending_reopen_active = True
            self._pending_reopen_deadline = time.monotonic() + max(1.0, max_hold_s)
            self._condition.notify_all()
            return True

    def speech_candidate_cancelled(self) -> None:
        with self._condition:
            if self._pending_reopen_active or self._pending_reopen_deadline is not None:
                self._pending_reopen_active = False
                self._pending_reopen_deadline = None
                self._condition.notify_all()

    def clear_reopen_window(self) -> None:
        """Clear pending reopen eligibility (e.g., entering mute, pause, or PTT)."""
        with self._condition:
            self._pending_reopen_active = False
            self._pending_reopen_deadline = None
            self._reopen_grace = None
            self._last_final_at = None
            self._condition.notify_all()

    def has_speech_candidate(self) -> bool:
        with self._condition:
            return self._pending_reopen_active

    def speech_started(self, now: float | None = None) -> tuple[str, int, bool, TurnPhase | None]:
        """Start or reopen a turn. Returns (turn_id, revision, reopened, previous_phase)."""
        t = time.monotonic() if now is None else now
        with self._condition:
            prev_phase = self._phase
            if self._current is not None and self._phase == TurnPhase.LISTENING:
                return self._current.turn_id, self._current.revision, False, prev_phase
            if (
                self._current is not None
                and self._phase == TurnPhase.SOFT_ENDED
                and (self._pending_reopen_active or self._can_reopen_locked(t))
            ):
                turn_id, revision = self._current
                self._current = _TurnReference(turn_id, revision + 1)
                self._phase = TurnPhase.LISTENING
                self._pending_reopen_active = False
                self._pending_reopen_deadline = None
                self._reopen_grace = None
                self._condition.notify_all()
                return turn_id, revision + 1, True, prev_phase
            turn_id, revision = self._start_turn_locked()
            return turn_id, revision, False, prev_phase

    def _start_turn_locked(self) -> tuple[str, int]:
        self._sequence += 1
        self._current = _TurnReference(f"turn_{self._sequence}", 0)
        self._phase = TurnPhase.LISTENING
        self._last_final_at = None
        self._pending_reopen_active = False
        self._pending_reopen_deadline = None
        self._reopen_grace = None
        self._condition.notify_all()
        return self._current.turn_id, self._current.revision

    def expedite(self, turn_id: str | None) -> None:
        """Skip reopen grace for an interrupting barge-in or PTT turn."""
        with self._condition:
            self._expedited_turn_id = turn_id
            if self._current is not None and self._current.turn_id == turn_id:
                self._reopen_grace = None
            self._condition.notify_all()

    def segment_finalized(
        self,
        output_hold_ms: int = 0,
        *,
        finalized_at: float | None = None,
    ) -> None:
        with self._condition:
            if self._current is None or self._phase in (
                TurnPhase.ANSWERING,
                TurnPhase.CLOSED,
                TurnPhase.ABANDONED,
            ):
                return
            started_at = time.monotonic() if finalized_at is None else finalized_at
            self._phase = TurnPhase.SOFT_ENDED
            self._last_final_at = started_at
            self._pending_reopen_active = False
            self._pending_reopen_deadline = None
            effective_hold_ms = 0 if self._current.turn_id == self._expedited_turn_id else max(0, output_hold_ms)
            if effective_hold_ms > 0 and self._unanswered_reopen_s > 0.0:
                deadline = started_at + effective_hold_ms / 1000.0
                if self._reopen_grace is None or deadline > self._reopen_grace:
                    self._reopen_grace = deadline
            else:
                self._reopen_grace = None
            self._condition.notify_all()

    def segment_discarded(self) -> None:
        with self._condition:
            self._pending_reopen_active = False
            self._pending_reopen_deadline = None
            if self._phase == TurnPhase.LISTENING:
                self._phase = TurnPhase.ABANDONED
                self._last_final_at = None
                self._reopen_grace = None
            self._condition.notify_all()

    def abandon(self, turn_id: str | None, revision: int | None) -> None:
        """Close an unanswered turn (e.g., empty/failed STT) so stale PCM is never reopened."""
        if turn_id is None or revision is None:
            return
        key = _TurnReference(turn_id, revision)
        with self._condition:
            if self._current == key and self._phase in (TurnPhase.LISTENING, TurnPhase.SOFT_ENDED):
                self._phase = TurnPhase.ABANDONED
                self._last_final_at = None
                self._pending_reopen_active = False
                self._pending_reopen_deadline = None
                self._reopen_grace = None
                self._condition.notify_all()

    def is_latest(self, turn_id: str | None, revision: int | None) -> bool:
        if turn_id is None or revision is None:
            return True
        with self._condition:
            if self._phase == TurnPhase.ABANDONED:
                return False
            return self._current == _TurnReference(turn_id, revision)

    def wait_for_gate(
        self,
        turn_id: str | None,
        revision: int | None,
        *,
        hold_for_grace: bool = True,
        commit: bool = False,
        should_abort: Callable[[], bool] | None = None,
    ) -> bool:
        if turn_id is None or revision is None:
            return True
        with self._condition:
            while True:
                if should_abort is not None and should_abort():
                    return False
                decision = self._gate_locked(turn_id, revision, hold_for_grace, commit)
                if decision.action is not TurnGateAction.HOLD:
                    return decision.action is TurnGateAction.ACCEPT
                assert decision.deadline is not None
                remaining_s = max(0.0, decision.deadline - time.monotonic())
                wait_s = min(remaining_s, self._ABORT_POLL_S) if should_abort is not None else remaining_s
                self._condition.wait(wait_s)

    def close(self, turn_id: str | None, revision: int | None) -> None:
        with self._condition:
            if turn_id is None or revision is None:
                return
            key = _TurnReference(turn_id, revision)
            if self._current == key and self._phase == TurnPhase.ANSWERING:
                self._phase = TurnPhase.CLOSED
                self._condition.notify_all()

    def _gate_locked(
        self,
        turn_id: str,
        revision: int,
        hold_for_grace: bool,
        commit: bool,
    ) -> TurnGate:
        key = _TurnReference(turn_id, revision)
        if self._phase == TurnPhase.ABANDONED or key != self._current:
            return _DROP
        if self._phase == TurnPhase.ANSWERING:
            return _ACCEPT

        now = time.monotonic()
        pending_deadline: float | None = None
        if self._pending_reopen_active:
            if self._pending_reopen_deadline is not None and self._pending_reopen_deadline > now:
                pending_deadline = self._pending_reopen_deadline
            else:
                self._pending_reopen_active = False
                self._pending_reopen_deadline = None

        deadlines = (pending_deadline, self._reopen_grace if hold_for_grace else None)
        deadline = min((end for end in deadlines if end is not None and end > now), default=None)
        if deadline is not None:
            return TurnGate(TurnGateAction.HOLD, deadline)
        if commit:
            self._phase = TurnPhase.ANSWERING
            self._reopen_grace = None
            self._condition.notify_all()
        return _ACCEPT

    def reset(self) -> None:
        with self._condition:
            self._sequence = 0
            self._current = None
            self._phase = None
            self._last_final_at = None
            self._expedited_turn_id = None
            self._pending_reopen_active = False
            self._pending_reopen_deadline = None
            self._reopen_grace = None
            self._condition.notify_all()


# === 3-Tier VAD Engine Loader ===


class VADEngine(Protocol):
    name: str
    supports_confidence: bool

    def step(self, pcm_frame: bytes) -> float: ...
    def reset(self) -> None: ...
    def close(self) -> None: ...


class CShimVADEngine:
    """Tier 1: Silero VAD v5/v6 via compiled libdusky_vad.so (zero Python ML deps, lowest RSS)."""

    name = "silero-c-shim"
    supports_confidence = True

    def __init__(self, shim_path: Path, model_path: Path, intra_threads: int = 1) -> None:
        lib = ctypes.CDLL(str(shim_path))
        lib.vad_create.argtypes = (ctypes.c_char_p, ctypes.c_int)
        lib.vad_create.restype = ctypes.c_void_p
        lib.vad_reset.argtypes = (ctypes.c_void_p,)
        lib.vad_reset.restype = None
        lib.vad_step.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int)
        lib.vad_step.restype = ctypes.c_float
        lib.vad_destroy.argtypes = (ctypes.c_void_p,)
        lib.vad_destroy.restype = None

        handle = lib.vad_create(os.fsencode(model_path), max(1, intra_threads))
        if not handle:
            raise RuntimeError(f"vad_create failed for {model_path}")
        self._lib = lib
        self._handle: int | None = int(handle)

    def reset(self) -> None:
        if self._handle is not None:
            self._lib.vad_reset(self._handle)

    def step(self, pcm_frame: bytes) -> float:
        if self._handle is None:
            return 0.0
        prob = float(self._lib.vad_step(self._handle, pcm_frame, FRAME_SAMPLES))
        return 0.0 if prob < 0.0 or not math.isfinite(prob) else min(1.0, prob)

    def close(self) -> None:
        if self._handle is not None:
            self._lib.vad_destroy(self._handle)
            self._handle = None


class OnnxPythonVADEngine:
    """Tier 2: Silero VAD v5/v6 via system python-onnxruntime + numpy."""

    name = "silero-ort-python"
    supports_confidence = True

    def __init__(self, model_path: Path, intra_threads: int = 1) -> None:
        import numpy as np  # type: ignore[import-not-found]
        import onnxruntime as ort  # type: ignore[import-not-found]

        self._np = np
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = max(1, intra_threads)
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._session = ort.InferenceSession(
            str(model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        sr_input = next((inp for inp in self._session.get_inputs() if inp.name == "sr"), None)
        sr_rank = len(sr_input.shape) if sr_input is not None and sr_input.shape is not None else 0
        self._sr = np.array([SAMPLE_RATE], dtype=np.int64) if sr_rank >= 1 else np.array(SAMPLE_RATE, dtype=np.int64)
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, 64), dtype=np.float32)

    def reset(self) -> None:
        self._state.fill(0.0)
        self._context.fill(0.0)

    def step(self, pcm_frame: bytes) -> float:
        np = self._np
        samples = np.frombuffer(pcm_frame, dtype=np.int16).astype(np.float32) * (1.0 / 32768.0)
        x = np.concatenate((self._context, samples.reshape(1, FRAME_SAMPLES)), axis=1)
        out_prob, out_state = self._session.run(
            ["output", "stateN"],
            {"input": x, "state": self._state, "sr": self._sr},
        )
        self._state = out_state
        self._context = x[:, -64:]
        return float(out_prob.reshape(-1)[0])

    def close(self) -> None:
        self._session = None


class EnergyVADEngine:
    """Tier 3: Pure-stdlib DC-blocked speech-band (300-3400 Hz) adaptive noise-floor VAD.

    Preserves IIR filter state across idle resets to prevent DC-step transients, tracks a
    minimum-statistics-bounded noise floor so neither room dips nor sustained speech corrupt
    the threshold, and weights by speech-band energy ratio to reject low-frequency thumps.
    """

    name = "stdlib-energy-dsp"
    supports_confidence = False

    def __init__(self) -> None:
        self._noise_rms: float = 0.0025
        self._prev_x: float = 0.0
        self._prev_y: float = 0.0
        self._lp_low: float = 0.0
        self._lp_high: float = 0.0
        self._warmup_frames: int = 0
        self._warmup_vals: list[float] = []
        self._rms_window: deque[float] = deque(maxlen=40)

    def reset(self) -> None:
        # Keep DC-blocker and bandpass IIR state continuous across idle resets to avoid
        # injecting step transients on microphones with non-zero DC offset.
        pass

    @property
    def noise_rms(self) -> float:
        return self._noise_rms

    def step(self, pcm_frame: bytes) -> float:
        samples = array.array("h")
        samples.frombytes(pcm_frame)
        n = len(samples)
        if n == 0:
            return 0.0

        inv_scale = 1.0 / 32768.0
        prev_x = self._prev_x
        prev_y = self._prev_y
        lp_low = self._lp_low
        lp_high = self._lp_high
        full_energy = 0.0
        band_energy = 0.0
        zero_crossings = 0

        for raw in samples:
            x = raw * inv_scale
            # 1-pole DC blocker (~20 Hz cutoff at 16 kHz)
            y = x - prev_x + 0.992 * prev_y
            prev_x = x
            if (y >= 0.0) != (prev_y >= 0.0):
                zero_crossings += 1
            prev_y = y
            full_energy += y * y

            # Lightweight 300-3400 Hz speech bandpass difference of two 1-pole LPFs
            lp_low = 0.89 * lp_low + 0.11 * y
            lp_high = 0.26 * lp_high + 0.74 * y
            band = lp_high - lp_low
            band_energy += band * band

        self._prev_x = prev_x
        self._prev_y = prev_y
        self._lp_low = lp_low
        self._lp_high = lp_high

        rms = math.sqrt(full_energy / n)
        band_rms = math.sqrt(band_energy / n)
        zcr = zero_crossings / n
        self._rms_window.append(band_rms)

        # Warmup: seed noise floor from lower quartile so startup speech/pops cannot ratchet it up.
        if self._warmup_frames < 10:
            self._warmup_vals.append(max(0.0005, min(0.018, band_rms)))
            self._warmup_frames += 1
            sorted_w = sorted(self._warmup_vals)
            q_idx = min(len(sorted_w) - 1, len(sorted_w) // 4)
            self._noise_rms = sorted_w[q_idx]
        else:
            tentative_snr = 20.0 * math.log10((band_rms + 1e-7) / (self._noise_rms + 1e-7))
            if band_rms < self._noise_rms:
                # Slow downward decay (~0.5 s) prevents brief quiet dips from undercutting steady room noise.
                self._noise_rms = 0.94 * self._noise_rms + 0.06 * band_rms
            elif tentative_snr < 4.0:
                self._noise_rms = 0.992 * self._noise_rms + 0.008 * band_rms

            # Anchor upper bound to recent 20th-percentile floor so sustained speech never drags noise_rms up.
            if len(self._rms_window) >= 20:
                sorted_win = sorted(self._rms_window)
                p20 = sorted_win[len(sorted_win) // 5]
                ceiling = max(0.0005, p20 * 1.35)
                if self._noise_rms > ceiling:
                    self._noise_rms = 0.90 * self._noise_rms + 0.10 * ceiling

        self._noise_rms = max(0.0005, min(0.08, self._noise_rms))
        if band_rms < 0.0010:
            return 0.0

        snr_db = 20.0 * math.log10((band_rms + 1e-7) / (self._noise_rms + 1e-7))
        band_ratio = band_rms / (rms + 1e-7)
        band_weight = 1.0 if band_ratio >= 0.35 else max(0.15, band_ratio / 0.35)

        if 0.008 <= zcr <= 0.50:
            zcr_weight = 1.0
        elif zcr < 0.008:
            zcr_weight = max(0.4, zcr / 0.008)
        else:
            zcr_weight = max(0.25, 1.0 - (zcr - 0.50) * 2.0)

        # Centered at 7.5 dB speech-band SNR: ~0.02 at steady room noise, ~0.70+ at soft speech.
        logit = (snr_db - 7.5) * 0.55
        if logit >= 20.0:
            prob = 1.0
        elif logit <= -20.0:
            prob = 0.0
        else:
            prob = 1.0 / (1.0 + math.exp(-logit))
        return max(0.0, min(1.0, prob * band_weight * zcr_weight))

    def close(self) -> None:
        pass


def create_vad_engine(cfg: DuskyConfig) -> VADEngine:
    """Resolve VAD engine in strict priority: libdusky_vad.so -> python-onnxruntime -> stdlib DSP."""
    pref = cfg.vad.engine
    if pref == "energy":
        logger.info("Using pure-stdlib adaptive energy VAD (configured)")
        return EnergyVADEngine()

    onnx_file = Path(cfg.vad.model_path).expanduser() if cfg.vad.model_path else silero_model_path()
    errors: list[str] = []

    if onnx_file.is_file():
        # Tier 1: compiled C11 shim libdusky_vad.so (fast startup, minimal RSS, zero Python ML deps)
        shim = vad_shim_path()
        if shim.is_file():
            try:
                eng = CShimVADEngine(shim, onnx_file)
                logger.info("Loaded VAD engine: %s (%s)", eng.name, shim)
                return eng
            except Exception as exc:
                errors.append(f"libdusky_vad.so: {exc}")
        else:
            errors.append(f"libdusky_vad.so missing at {shim}")

        # Tier 2: system python-onnxruntime + numpy
        try:
            eng = OnnxPythonVADEngine(onnx_file)
            logger.info("Loaded VAD engine: %s (%s)", eng.name, onnx_file)
            return eng
        except Exception as exc:
            errors.append(f"python-onnxruntime: {exc}")
    else:
        errors.append(f"silero_vad.onnx missing at {onnx_file}")

    if pref == "silero":
        raise RuntimeError(f"vad.engine='silero' requested but unavailable ({'; '.join(errors)})")

    logger.warning(
        "Silero ONNX VAD unavailable (%s); falling back to stdlib adaptive DSP VAD",
        "; ".join(errors),
    )
    return EnergyVADEngine()


# === VADIterator (Hysteresis, Pre-Roll, Confident Speech & Periodic Idle Reset) ===


class VADIterator:
    """Streaming frame-by-frame VAD state machine operating directly on 1024-byte PCM frames."""

    def __init__(
        self,
        engine: VADEngine,
        *,
        threshold: float = 0.55,
        confident_threshold: float = 0.90,
        min_silence_ms: int = 600,
        speech_pad_ms: int = 64,
        max_speech_ms: int = 60000,
    ) -> None:
        self.engine = engine
        self.threshold = threshold
        self.confident_threshold = confident_threshold
        self.min_silence_samples = int(SAMPLE_RATE * min_silence_ms / 1000)
        self.speech_pad_frames = max(0, math.ceil(speech_pad_ms / FRAME_MS))
        self.max_speech_samples = int(SAMPLE_RATE * max_speech_ms / 1000)
        self._model_reset_idle_samples = int(SAMPLE_RATE * _MODEL_RESET_IDLE_MS / 1000)
        self.reset_states()

    def reconfigure(
        self,
        *,
        threshold: float,
        confident_threshold: float,
        min_silence_ms: int,
        speech_pad_ms: int,
        max_speech_ms: int,
    ) -> None:
        self.threshold = threshold
        self.confident_threshold = confident_threshold
        self.min_silence_samples = int(SAMPLE_RATE * min_silence_ms / 1000)
        self.speech_pad_frames = max(0, math.ceil(speech_pad_ms / FRAME_MS))
        self.max_speech_samples = int(SAMPLE_RATE * max_speech_ms / 1000)
        self._pre_speech = deque(self._pre_speech, maxlen=max(1, self.speech_pad_frames))

    def reset_states(self) -> None:
        self.engine.reset()
        self._model_idle_samples = 0
        self.triggered = False
        self.temp_end = 0
        self.current_sample = 0
        self.last_speech_end_sample: int | None = None
        self._pre_speech: deque[bytes] = deque(maxlen=max(1, self.speech_pad_frames))
        self.buffer: list[bytes] = []
        self.active_speech_samples = 0
        self.last_utterance_active_speech_samples = 0
        self.confident_speech_samples = 0
        self.last_utterance_confident_speech_samples = 0
        self.last_prob: float = 0.0

    def reset_utterance_only(self) -> None:
        """Clear in-progress utterance state (e.g., entering half-duplex mute) without resetting audio clock."""
        self.engine.reset()
        self._model_idle_samples = 0
        self.triggered = False
        self.temp_end = 0
        self._pre_speech.clear()
        self.buffer.clear()
        self.active_speech_samples = 0
        self.confident_speech_samples = 0
        self.last_prob = 0.0

    @property
    def buffer_samples(self) -> int:
        return len(self.buffer) * FRAME_SAMPLES

    def step(self, pcm_frame: bytes) -> bytes | None:
        """Process one 1024-byte (512-sample) s16le frame; returns concatenated PCM bytes on speech end."""
        self.current_sample += FRAME_SAMPLES
        prob = self.engine.step(pcm_frame)
        self.last_prob = prob
        release_thresh = max(0.05, self.threshold - 0.15)

        if not self.triggered:
            if prob >= self.threshold:
                self._model_idle_samples = 0
                self.triggered = True
                self.temp_end = 0
                self.buffer = list(self._pre_speech) if self.speech_pad_frames > 0 else []
                self._pre_speech.clear()
                self.buffer.append(pcm_frame)
                self.active_speech_samples = FRAME_SAMPLES
                self.last_utterance_active_speech_samples = 0
                self.confident_speech_samples = FRAME_SAMPLES if prob >= self.confident_threshold else 0
                self.last_utterance_confident_speech_samples = 0
                return None

            if self.speech_pad_frames > 0:
                self._pre_speech.append(pcm_frame)
            if prob < release_thresh:
                self._model_idle_samples += FRAME_SAMPLES
                if self._model_idle_samples >= self._model_reset_idle_samples:
                    self.engine.reset()
                    self._model_idle_samples = 0
            else:
                self._model_idle_samples = 0
            return None

        # Currently inside a triggered speech segment
        self.buffer.append(pcm_frame)
        if prob >= release_thresh:
            self.active_speech_samples += FRAME_SAMPLES
            if prob >= self.confident_threshold:
                self.confident_speech_samples += FRAME_SAMPLES
            self.temp_end = 0
            if self.buffer_samples >= self.max_speech_samples:
                self.last_speech_end_sample = self.current_sample
                return self._finalize_utterance()
            return None

        if self.temp_end == 0:
            self.temp_end = self.current_sample

        if (self.current_sample - self.temp_end) < self.min_silence_samples:
            if self.buffer_samples >= self.max_speech_samples:
                self.last_speech_end_sample = self.temp_end - FRAME_SAMPLES
                return self._finalize_utterance()
            return None

        self.last_speech_end_sample = self.temp_end - FRAME_SAMPLES
        return self._finalize_utterance()

    def _finalize_utterance(self) -> bytes:
        pcm = b"".join(self.buffer)
        self.buffer.clear()
        self.triggered = False
        self.temp_end = 0
        self.last_utterance_active_speech_samples = self.active_speech_samples
        self.active_speech_samples = 0
        self.last_utterance_confident_speech_samples = self.confident_speech_samples
        self.confident_speech_samples = 0
        self.engine.reset()
        self._model_idle_samples = 0
        return pcm


# === VAD & PTT Turn Processor (Short-Segment Stitching, Reopen Prefix, Barge-In, PTT) ===


@dataclass(slots=True)
class VADAudio:
    pcm: bytes
    turn_id: str
    turn_revision: int
    cancel_generation: int
    duration_s: float
    active_ms: float
    speech_end_at_s: float


@dataclass(slots=True)
class _PendingShortSegment:
    pcm: bytes
    active_ms: float
    start_at: float
    end_at: float


def _passes_pre_stt_sanity_gate(
    pcm: bytes,
    *,
    noise_rms: float | None,
    is_neural_vad: bool,
) -> tuple[bool, str]:
    """Reject quiet noise drift and 1-frame clicks while short-circuiting as soon as speech passes."""
    samples = array.array("h")
    samples.frombytes(pcm)
    total = len(samples)
    if total < FRAME_SAMPLES:
        return False, "too_short"

    inv_scale = 1.0 / 32768.0
    prev_x = 0.0
    prev_y = 0.0
    clip_peak = 0.0
    max_rms = 0.0
    voiced_frames = 0
    cur_run = 0
    max_run = 0

    speech_floor = 0.0025 if is_neural_vad else max(0.0035, (noise_rms or 0.0025) * 1.9)

    for offset in range(0, total - FRAME_SAMPLES + 1, FRAME_SAMPLES):
        energy = 0.0
        zero_crossings = 0
        for raw in samples[offset : offset + FRAME_SAMPLES]:
            x = raw * inv_scale
            y = x - prev_x + 0.992 * prev_y
            prev_x = x
            if (y >= 0.0) != (prev_y >= 0.0):
                zero_crossings += 1
            prev_y = y
            ay = abs(y)
            if ay > clip_peak:
                clip_peak = ay
            energy += y * y

        rms = math.sqrt(energy / FRAME_SAMPLES)
        if rms > max_rms:
            max_rms = rms

        if is_neural_vad:
            if rms >= speech_floor:
                voiced_frames += 1
            if clip_peak >= 0.008 and max_rms >= 0.0025 and voiced_frames >= 2:
                return True, "ok"
        else:
            zcr = zero_crossings / FRAME_SAMPLES
            if rms >= speech_floor and 0.008 <= zcr <= 0.55:
                voiced_frames += 1
            if rms >= (speech_floor * 0.85) and 0.006 <= zcr <= 0.58:
                cur_run += 1
                if cur_run > max_run:
                    max_run = cur_run
            else:
                cur_run = 0
            if clip_peak >= 0.012 and max_rms >= speech_floor and voiced_frames >= 3 and max_run >= 2:
                return True, "ok"

    if is_neural_vad:
        return False, f"quiet_clip(peak={clip_peak:.4f},rms={max_rms:.4f},frames={voiced_frames})"
    if clip_peak < 0.012 or max_rms < speech_floor:
        return False, f"below_floor(peak={clip_peak:.4f},rms={max_rms:.4f},floor={speech_floor:.4f})"
    return False, f"impulsive_noise(voiced={voiced_frames},run={max_run},rms={max_rms:.4f})"


class VADProcessor:
    """Turn-taking speech segmenter (VAD + Push-to-Talk) owned exclusively by vad-worker."""

    def __init__(
        self,
        cfg: DuskyConfig,
        *,
        cancel_scope: CancelScope,
        speculative_turns: SpeculativeTurnTracker,
        response_playing: threading.Event,
        on_barge_in: Callable[[int], None] | None = None,
        on_abort_llm: Callable[[int], None] | None = None,
        on_ptt_auto_stop: Callable[[], None] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._cfg = cfg
        self.cancel_scope = cancel_scope
        self.speculative_turns = speculative_turns
        self.response_playing = response_playing
        self._on_barge_in = on_barge_in
        self._on_abort_llm = on_abort_llm
        self._on_ptt_auto_stop = on_ptt_auto_stop
        self._on_event = on_event

        self.engine = create_vad_engine(cfg)
        self.iterator = VADIterator(
            self.engine,
            threshold=cfg.vad.threshold,
            confident_threshold=cfg.vad.confident_threshold,
            min_silence_ms=cfg.vad.min_silence_ms,
            speech_pad_ms=cfg.vad.speech_pad_ms,
            max_speech_ms=cfg.vad.max_speech_ms,
        )
        self._apply_reopen_policy()

        self._total_samples: int = 0
        self._speech_started_emitted: bool = False
        self._reopen_pending_confirm: bool = False
        self._speculative_audio_prefix: bytes | None = None
        self._speculative_prefix_key: tuple[str, int] | None = None
        self._speculative_prefix_end_at: float | None = None
        self._pending_short_segment: _PendingShortSegment | None = None
        self._turn_cancel_gen: int = cancel_scope.generation
        self._last_level_at: float = 0.0

        # Push-to-Talk direct capture state (bypasses VAD engine, silence tail, and sanity gate).
        self._ptt_recording: bool = False
        self._ptt_buffer: list[bytes] = []
        self._ptt_turn_id: str | None = None
        self._ptt_turn_rev: int = 0

    def _effective_reopen_windows(self) -> tuple[int, int]:
        """Return (unanswered_reopen_ms, output_hold_ms). Disabled on non-neural DSP VAD."""
        hold_ms = self._cfg.vad.speculative_reopen_ms
        if not self.engine.supports_confidence or hold_ms <= 0:
            return 0, 0
        return max(hold_ms, 2000), hold_ms

    def _apply_reopen_policy(self) -> None:
        unanswered_ms, _ = self._effective_reopen_windows()
        self.speculative_turns.configure_reopen(unanswered_ms)

    @property
    def _candidate_max_hold_s(self) -> float:
        return max(10.0, self._cfg.vad.max_speech_ms / 1000.0 + 1.0)

    def _emit(self, event: str, **fields: Any) -> None:
        if self._on_event is not None:
            self._on_event({"event": event, "ts": time.time(), **fields})

    def _maybe_emit_mic_level(self, pcm_frame: bytes, *, triggered: bool, ptt_recording: bool = False) -> None:
        if self._on_event is None:
            return
        now = time.monotonic()
        if (now - self._last_level_at) < 0.25:
            return
        self._last_level_at = now
        samples = array.array("h")
        samples.frombytes(pcm_frame)
        if not samples:
            return
        inv = 1.0 / 32768.0
        mean_sq = sum((s * inv) ** 2 for s in samples) / len(samples)
        rms = math.sqrt(mean_sq)
        db = 20.0 * math.log10(rms + 1e-7)
        self._emit(
            "mic_level",
            rms=round(rms, 5),
            db=round(db, 1),
            prob=0.0 if ptt_recording else round(self.iterator.last_prob, 3),
            triggered=triggered,
            playing=self.response_playing.is_set(),
            ptt_recording=ptt_recording,
        )

    @property
    def engine_name(self) -> str:
        return self.engine.name

    def handle_control(self, ctrl: AudioControl) -> VADAudio | None:
        """Process an in-band AudioControl item on vad-worker; returns VADAudio on PTT stop."""
        if ctrl.kind == "mute":
            self.notify_muted()
            return None
        if ctrl.kind == "reset":
            self.reset_session()
            return None
        if ctrl.kind == "config" and ctrl.cfg is not None:
            self.update_config(ctrl.cfg)
            return None
        if ctrl.kind == "ptt_start":
            self._handle_ptt_start(ctrl.cancel_generation)
            return None
        if ctrl.kind == "ptt_stop":
            return self._finalize_ptt(auto_stopped=False)
        return None

    def update_config(self, cfg: DuskyConfig) -> None:
        old_mode = self._cfg.audio.listen_mode
        new_mode = cfg.audio.listen_mode
        if old_mode == "ptt" and new_mode != "ptt" and self._ptt_recording:
            self._cancel_ptt(reason="mode_changed")
        elif old_mode != "ptt" and new_mode == "ptt":
            self.notify_muted()

        self._cfg = cfg
        self.iterator.reconfigure(
            threshold=cfg.vad.threshold,
            confident_threshold=cfg.vad.confident_threshold,
            min_silence_ms=cfg.vad.min_silence_ms,
            speech_pad_ms=cfg.vad.speech_pad_ms,
            max_speech_ms=cfg.vad.max_speech_ms,
        )
        self._apply_reopen_policy()

    def _clear_prefix(self) -> None:
        self._speculative_audio_prefix = None
        self._speculative_prefix_key = None
        self._speculative_prefix_end_at = None

    def _handle_ptt_start(self, cancel_generation: int | None) -> None:
        if cancel_generation is not None and self.cancel_scope.is_stale(cancel_generation):
            logger.debug("Ignoring stale ptt_start control (gen=%d)", cancel_generation)
            return
        if self._cfg.audio.listen_mode != "ptt":
            return
        if self._ptt_recording:
            return

        self.iterator.reset_utterance_only()
        self._speech_started_emitted = False
        self._reopen_pending_confirm = False
        self._pending_short_segment = None
        self._clear_prefix()
        self.speculative_turns.clear_reopen_window()

        turn_id, turn_rev, _, _ = self.speculative_turns.speech_started()
        self.speculative_turns.expedite(turn_id)
        self._turn_cancel_gen = (
            cancel_generation if cancel_generation is not None else self.cancel_scope.generation
        )
        self._ptt_turn_id = turn_id
        self._ptt_turn_rev = turn_rev
        self._ptt_buffer.clear()
        self._ptt_recording = True
        self._last_level_at = 0.0

        logger.info(
            "PTT recording started (turn=%s rev=%d, gen=%d)",
            turn_id,
            turn_rev,
            self._turn_cancel_gen,
        )
        self._emit(
            "ptt_start",
            turn_id=turn_id,
            turn_revision=turn_rev,
            cancel_generation=self._turn_cancel_gen,
        )

    def _cancel_ptt(self, *, reason: str) -> None:
        if not self._ptt_recording:
            return
        turn_id = self._ptt_turn_id
        turn_rev = self._ptt_turn_rev
        self._ptt_recording = False
        self._ptt_buffer.clear()
        self._ptt_turn_id = None
        self._ptt_turn_rev = 0
        self.speculative_turns.segment_discarded()
        logger.info("PTT recording cancelled (turn=%s rev=%d, reason=%s)", turn_id, turn_rev, reason)
        self._emit("ptt_cancelled", turn_id=turn_id, turn_revision=turn_rev, reason=reason)

    def _finalize_ptt(self, *, auto_stopped: bool) -> VADAudio | None:
        if not self._ptt_recording:
            return None
        turn_id = self._ptt_turn_id
        turn_rev = self._ptt_turn_rev
        pcm = b"".join(self._ptt_buffer)
        self._ptt_recording = False
        self._ptt_buffer.clear()
        self._ptt_turn_id = None
        self._ptt_turn_rev = 0

        if auto_stopped and self._on_ptt_auto_stop is not None:
            self._on_ptt_auto_stop()

        if self.cancel_scope.is_stale(self._turn_cancel_gen):
            self.speculative_turns.segment_discarded()
            self._emit("ptt_cancelled", turn_id=turn_id, turn_revision=turn_rev, reason="stale")
            return None

        samples = len(pcm) // 2
        duration_ms = samples / SAMPLE_RATE * 1000.0
        if turn_id is None or duration_ms < _PTT_MIN_DURATION_MS:
            self.speculative_turns.segment_discarded()
            logger.debug("PTT recording discarded (too short: %.0fms, turn=%s)", duration_ms, turn_id)
            self._emit(
                "ptt_cancelled",
                turn_id=turn_id,
                turn_revision=turn_rev,
                reason="too_short",
                duration_ms=round(duration_ms, 0),
            )
            return None

        now_mono = time.monotonic()
        speech_end_at = time.perf_counter()
        self.speculative_turns.segment_finalized(output_hold_ms=0, finalized_at=now_mono)

        duration_s = samples / SAMPLE_RATE
        logger.info(
            "PTT recording finalized (dur=%.2fs, turn=%s rev=%d, gen=%d, auto=%s)",
            duration_s,
            turn_id,
            turn_rev,
            self._turn_cancel_gen,
            auto_stopped,
        )
        self._emit(
            "ptt_stop",
            turn_id=turn_id,
            turn_revision=turn_rev,
            duration_s=round(duration_s, 2),
            auto_stopped=auto_stopped,
        )
        return VADAudio(
            pcm=pcm,
            turn_id=turn_id,
            turn_revision=turn_rev,
            cancel_generation=self._turn_cancel_gen,
            duration_s=duration_s,
            active_ms=duration_ms,
            speech_end_at_s=speech_end_at,
        )

    def notify_muted(self) -> None:
        """Called on vad-worker when half-duplex mute or pause interrupts incoming audio."""
        if self._ptt_recording:
            self._cancel_ptt(reason="muted")

        was_started = self._speech_started_emitted
        was_reopen_pending = self._reopen_pending_confirm

        if self.iterator.triggered or was_started or was_reopen_pending:
            self.iterator.reset_utterance_only()
            if was_reopen_pending:
                self.speculative_turns.speech_candidate_cancelled()
            elif was_started:
                self.speculative_turns.segment_discarded()
            else:
                self.speculative_turns.speech_candidate_cancelled()
            self._speech_started_emitted = False
            self._reopen_pending_confirm = False
            if was_started:
                self._emit("vad_speech_cancelled", reason="muted")

        self._pending_short_segment = None
        self._clear_prefix()
        self.speculative_turns.clear_reopen_window()

    def reset_session(self) -> None:
        if self._ptt_recording:
            self._cancel_ptt(reason="reset")

        was_started = self._speech_started_emitted
        self.iterator.reset_states()
        self._total_samples = 0
        self._speech_started_emitted = False
        self._reopen_pending_confirm = False
        self._clear_prefix()
        self._pending_short_segment = None
        self.speculative_turns.reset()
        self._turn_cancel_gen = self.cancel_scope.generation
        if was_started:
            self._emit("vad_speech_cancelled", reason="reset")

    def close(self) -> None:
        self.engine.close()

    def _active_min_ms(self, start_at: float) -> float:
        vad_cfg = self._cfg.vad
        if self.engine.supports_confidence and (
            self.speculative_turns.has_speech_candidate() or self.speculative_turns.can_reopen(start_at)
        ):
            return float(
                min(vad_cfg.min_speech_ms, max(_SHORT_SEGMENT_MIN_FRAGMENT_MS, vad_cfg.min_speech_continuation_ms))
            )
        if self.response_playing.is_set():
            return float(vad_cfg.barge_in_ms)
        return float(vad_cfg.min_speech_ms)

    def _passes_barge_in_gate(self, active_ms: float, confident_ms: float) -> bool:
        vad_cfg = self._cfg.vad
        if active_ms < vad_cfg.barge_in_ms:
            return False
        if self.engine.supports_confidence and vad_cfg.barge_in_min_confident_speech_ms > 0:
            return confident_ms >= vad_cfg.barge_in_min_confident_speech_ms
        return True

    def _can_merge_short(self, start_at: float) -> bool:
        pending = self._pending_short_segment
        window_s = self._cfg.vad.short_segment_merge_ms / 1000.0
        return pending is not None and window_s > 0.0 and max(0.0, start_at - pending.end_at) <= window_s

    def _expire_short(self, ref_at: float | None = None) -> None:
        pending = self._pending_short_segment
        if pending is None:
            return
        now = time.monotonic() if ref_at is None else ref_at
        if max(0.0, now - pending.end_at) > (self._cfg.vad.short_segment_merge_ms / 1000.0):
            self._pending_short_segment = None

    def _merge_short(self, pcm: bytes, active_ms: float, end_at: float) -> tuple[bytes, float, float]:
        dur_s = (len(pcm) // 2) / SAMPLE_RATE
        start_at = end_at - dur_s
        if not self._can_merge_short(start_at):
            self._expire_short(start_at)
            return pcm, active_ms, start_at
        pending = self._pending_short_segment
        assert pending is not None
        self._pending_short_segment = None
        gap_ms = max(0.0, (start_at - pending.end_at) * 1000.0)
        gap_bytes = int(gap_ms * SAMPLE_RATE / 1000.0) * 2
        merged = pending.pcm + (b"\x00" * gap_bytes) + pcm
        return merged, pending.active_ms + active_ms, pending.start_at

    def _combine_turn_pcm(
        self,
        current_pcm: bytes,
        segment_start_at: float,
        turn_id: str,
        turn_rev: int,
        *,
        reopened: bool,
    ) -> bytes:
        if (
            not reopened
            or turn_rev <= 0
            or self._speculative_audio_prefix is None
            or self._speculative_prefix_key != (turn_id, turn_rev - 1)
        ):
            return current_pcm
        gap_ms = 0.0
        if self._speculative_prefix_end_at is not None:
            # Preserve natural acoustic spacing between reopened clauses (capped at 500 ms).
            gap_ms = max(0.0, min(500.0, (segment_start_at - self._speculative_prefix_end_at) * 1000.0))
        gap_bytes = int(gap_ms * SAMPLE_RATE / 1000.0) * 2
        return self._speculative_audio_prefix + (b"\x00" * gap_bytes) + current_pcm

    def _discard_in_progress(self, *, reason: str) -> None:
        was_started = self._speech_started_emitted
        if self._reopen_pending_confirm:
            self.speculative_turns.speech_candidate_cancelled()
        elif was_started:
            self.speculative_turns.segment_discarded()
        else:
            self.speculative_turns.speech_candidate_cancelled()
        self._speech_started_emitted = False
        self._reopen_pending_confirm = False
        if was_started:
            self._emit("vad_speech_cancelled", reason=reason)

    def _trigger_barge_in(
        self,
        turn_id: str,
        turn_rev: int,
        *,
        reopened: bool,
        active_ms: float,
        confident_ms: float,
        emit_start: bool,
    ) -> None:
        new_gen = self.cancel_scope.cancel()
        self._turn_cancel_gen = new_gen
        self.speculative_turns.expedite(turn_id)
        if emit_start:
            self._emit(
                "vad_speech_start",
                turn_id=turn_id,
                turn_revision=turn_rev,
                reopened=reopened,
                barge_in=True,
            )
        logger.info(
            "Barge-in confirmed (active=%.0fms, conf=%.0fms, turn=%s rev=%d, gen=%d)",
            active_ms,
            confident_ms,
            turn_id,
            turn_rev,
            new_gen,
        )
        if self._on_barge_in is not None:
            self._on_barge_in(new_gen)

    def _trigger_llm_supersede(self, turn_id: str, turn_rev: int, *, reopened: bool) -> None:
        new_gen = self.cancel_scope.cancel()
        self._turn_cancel_gen = new_gen
        logger.info(
            "%s; aborting in-flight single-slot LLM decode (turn=%s rev=%d, gen=%d)",
            "Turn reopened after validation" if reopened else "New turn superseded unfinished prefill",
            turn_id,
            turn_rev,
            new_gen,
        )
        if self._on_abort_llm is not None:
            self._on_abort_llm(new_gen)

    def process_frame(self, pcm_frame: bytes) -> VADAudio | None:
        """Feed one 1024-byte s16le frame; returns finalized VADAudio when an utterance completes."""
        self._total_samples += FRAME_SAMPLES

        if self._cfg.audio.listen_mode == "ptt":
            if not self._ptt_recording:
                return None
            self._ptt_buffer.append(pcm_frame)
            self._maybe_emit_mic_level(pcm_frame, triggered=True, ptt_recording=True)
            if len(self._ptt_buffer) * FRAME_SAMPLES >= self.iterator.max_speech_samples:
                return self._finalize_ptt(auto_stopped=True)
            return None

        now_mono = time.monotonic()
        received_at = time.perf_counter()
        utterance = self.iterator.step(pcm_frame)
        is_triggered = self.iterator.triggered
        self._maybe_emit_mic_level(pcm_frame, triggered=is_triggered)

        # Deferred speech_started confirmation + synchronous barge-in / prefill-supersede trigger
        if is_triggered and not self._speech_started_emitted:
            buf_s = self.iterator.buffer_samples / SAMPLE_RATE
            active_ms = self.iterator.active_speech_samples / SAMPLE_RATE * 1000.0
            confident_ms = self.iterator.confident_speech_samples / SAMPLE_RATE * 1000.0
            start_at = now_mono - buf_s

            eff_start_at = start_at
            eff_active_ms = active_ms
            if active_ms >= _SHORT_SEGMENT_MIN_FRAGMENT_MS and self._can_merge_short(start_at):
                assert self._pending_short_segment is not None
                eff_start_at = self._pending_short_segment.start_at
                eff_active_ms = self._pending_short_segment.active_ms + active_ms

            self.speculative_turns.speech_candidate_started(eff_start_at, max_hold_s=self._candidate_max_hold_s)

            playing_now = self.response_playing.is_set()
            if playing_now:
                accepted = self._passes_barge_in_gate(eff_active_ms, confident_ms)
            else:
                accepted = eff_active_ms >= self._active_min_ms(eff_start_at)

            if accepted:
                if playing_now:
                    turn_id, turn_rev, reopened, _ = self.speculative_turns.speech_started(eff_start_at)
                    if not reopened and turn_rev == 0:
                        self._clear_prefix()
                    self._speech_started_emitted = True
                    self._reopen_pending_confirm = False
                    self._trigger_barge_in(
                        turn_id,
                        turn_rev,
                        reopened=reopened,
                        active_ms=eff_active_ms,
                        confident_ms=confident_ms,
                        emit_start=True,
                    )
                elif self.speculative_turns.has_speech_candidate():
                    # Hold rev=0 TTS output while user speaks, but defer cancelling rev=0
                    # until this continuation passes pre-STT sanity validation.
                    cur_id, cur_rev = self.speculative_turns.current_turn()
                    self._reopen_pending_confirm = True
                    self._speech_started_emitted = True
                    self._emit(
                        "vad_speech_start",
                        turn_id=cur_id or "pending",
                        turn_revision=(cur_rev + 1) if cur_rev is not None else 0,
                        reopened=True,
                        barge_in=False,
                    )
                    logger.debug(
                        "Reopen candidate speaking (active=%.0fms, base=%s rev=%s)",
                        eff_active_ms,
                        cur_id,
                        cur_rev,
                    )
                else:
                    turn_id, turn_rev, reopened, prev_phase = self.speculative_turns.speech_started(eff_start_at)
                    if not reopened and turn_rev == 0:
                        self._clear_prefix()
                    self._speech_started_emitted = True
                    self._reopen_pending_confirm = False
                    if prev_phase is TurnPhase.ANSWERING:
                        # Closed commit-to-playback window: TTSWorker committed prior turn just before connect.
                        self._trigger_barge_in(
                            turn_id,
                            turn_rev,
                            reopened=reopened,
                            active_ms=eff_active_ms,
                            confident_ms=confident_ms,
                            emit_start=True,
                        )
                    elif prev_phase is TurnPhase.SOFT_ENDED:
                        self._trigger_llm_supersede(turn_id, turn_rev, reopened=reopened)
                        self._emit(
                            "vad_speech_start",
                            turn_id=turn_id,
                            turn_revision=turn_rev,
                            reopened=reopened,
                            barge_in=False,
                        )
                    else:
                        self._turn_cancel_gen = self.cancel_scope.generation
                        self._emit(
                            "vad_speech_start",
                            turn_id=turn_id,
                            turn_revision=turn_rev,
                            reopened=reopened,
                            barge_in=False,
                        )
                        logger.debug(
                            "Speech started (active=%.0fms, turn=%s rev=%d, gen=%d)",
                            eff_active_ms,
                            turn_id,
                            turn_rev,
                            self._turn_cancel_gen,
                        )
        elif not is_triggered and utterance is None:
            self._expire_short(now_mono)

        if utterance is None:
            return None

        if not utterance:
            self._discard_in_progress(reason="empty")
            self._expire_short(now_mono)
            return None

        end_at = now_mono
        raw_active_ms = self.iterator.last_utterance_active_speech_samples / SAMPLE_RATE * 1000.0
        raw_conf_ms = self.iterator.last_utterance_confident_speech_samples / SAMPLE_RATE * 1000.0

        pcm = utterance
        active_ms = raw_active_ms
        if raw_active_ms >= _SHORT_SEGMENT_MIN_FRAGMENT_MS:
            pcm, active_ms, start_at = self._merge_short(pcm, active_ms, end_at)
        else:
            start_at = end_at - (len(pcm) // 2) / SAMPLE_RATE

        playing_now = self.response_playing.is_set()
        if self._speech_started_emitted:
            accepted_final = True
        elif playing_now:
            accepted_final = self._passes_barge_in_gate(active_ms, raw_conf_ms)
        else:
            accepted_final = active_ms >= self._active_min_ms(start_at)

        if not accepted_final:
            if (
                self._cfg.vad.short_segment_merge_ms > 0
                and raw_active_ms >= _SHORT_SEGMENT_MIN_FRAGMENT_MS
                and not playing_now
            ):
                self._pending_short_segment = _PendingShortSegment(
                    pcm=pcm, active_ms=active_ms, start_at=start_at, end_at=end_at
                )
            self._discard_in_progress(reason="too_short")
            return None

        noise_rms = getattr(self.engine, "noise_rms", None)
        sane, reason = _passes_pre_stt_sanity_gate(
            pcm,
            noise_rms=noise_rms,
            is_neural_vad=self.engine.supports_confidence,
        )
        if not sane:
            log_fn = logger.info if self._speech_started_emitted else logger.debug
            log_fn("VAD dropped pre-STT clip (%s, active=%.0fms)", reason, active_ms)
            self._discard_in_progress(reason=reason)
            return None

        reopened = False
        if self._reopen_pending_confirm:
            self._reopen_pending_confirm = False
            turn_id, turn_rev, reopened, prev_phase = self.speculative_turns.speech_started(start_at)
            if not reopened and turn_rev == 0:
                self._clear_prefix()
            if prev_phase is TurnPhase.ANSWERING:
                self._trigger_barge_in(
                    turn_id,
                    turn_rev,
                    reopened=reopened,
                    active_ms=active_ms,
                    confident_ms=raw_conf_ms,
                    emit_start=False,
                )
            elif reopened or prev_phase is TurnPhase.SOFT_ENDED:
                self._trigger_llm_supersede(turn_id, turn_rev, reopened=reopened)
            else:
                self._turn_cancel_gen = self.cancel_scope.generation
        elif not self._speech_started_emitted:
            turn_id, turn_rev, reopened, prev_phase = self.speculative_turns.speech_started(start_at)
            if not reopened and turn_rev == 0:
                self._clear_prefix()
            if playing_now or prev_phase is TurnPhase.ANSWERING:
                self._trigger_barge_in(
                    turn_id,
                    turn_rev,
                    reopened=reopened,
                    active_ms=active_ms,
                    confident_ms=raw_conf_ms,
                    emit_start=True,
                )
            elif reopened or prev_phase is TurnPhase.SOFT_ENDED:
                self._trigger_llm_supersede(turn_id, turn_rev, reopened=reopened)
                self._emit(
                    "vad_speech_start",
                    turn_id=turn_id,
                    turn_revision=turn_rev,
                    reopened=reopened,
                    barge_in=False,
                )
            else:
                self._turn_cancel_gen = self.cancel_scope.generation
                self._emit(
                    "vad_speech_start",
                    turn_id=turn_id,
                    turn_revision=turn_rev,
                    reopened=reopened,
                    barge_in=False,
                )
        else:
            cur_id, cur_rev = self.speculative_turns.current_turn()
            if cur_id is None or cur_rev is None:
                turn_id, turn_rev, reopened, _ = self.speculative_turns.speech_started(start_at)
                if not reopened and turn_rev == 0:
                    self._clear_prefix()
                self._turn_cancel_gen = self.cancel_scope.generation
            else:
                turn_id, turn_rev = cur_id, cur_rev
                reopened = turn_rev > 0

        combined_pcm = self._combine_turn_pcm(pcm, start_at, turn_id, turn_rev, reopened=reopened)
        self._speculative_audio_prefix = combined_pcm
        self._speculative_prefix_key = (turn_id, turn_rev)
        self._speculative_prefix_end_at = end_at
        self._speech_started_emitted = False
        self._reopen_pending_confirm = False

        _, output_hold_ms = self._effective_reopen_windows()
        self.speculative_turns.segment_finalized(
            output_hold_ms=output_hold_ms,
            finalized_at=end_at,
        )

        speech_end_at = received_at
        if self.iterator.last_speech_end_sample is not None:
            lag_samples = max(0, self._total_samples - self.iterator.last_speech_end_sample)
            speech_end_at = received_at - lag_samples / SAMPLE_RATE

        duration_s = (len(combined_pcm) // 2) / SAMPLE_RATE
        logger.info(
            "Speech soft-ended (dur=%.2fs, active=%.0fms, turn=%s rev=%d, gen=%d)",
            duration_s,
            active_ms,
            turn_id,
            turn_rev,
            self._turn_cancel_gen,
        )
        self._emit(
            "vad_speech_end",
            turn_id=turn_id,
            turn_revision=turn_rev,
            duration_s=round(duration_s, 2),
            active_ms=round(active_ms, 0),
        )
        return VADAudio(
            pcm=combined_pcm,
            turn_id=turn_id,
            turn_revision=turn_rev,
            cancel_generation=self._turn_cancel_gen,
            duration_s=duration_s,
            active_ms=active_ms,
            speech_end_at_s=speech_end_at,
        )


# === PipeWire Unbuffered Audio Capture with Hot-Swap Watchdog ===


class PipeWireCapture:
    """Streams unbuffered 16 kHz mono s16le 512-sample frames from PipeWire via stdbuf + pw-record."""

    _STALL_TIMEOUT_S = 3.5

    def __init__(
        self,
        cfg: DuskyConfig,
        *,
        out_channel: AudioChannel,
        stop_event: threading.Event,
        paused_event: threading.Event,
        response_playing: threading.Event,
        ptt_active: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._cfg_lock = threading.Lock()
        self._cfg = cfg
        self._out_channel = out_channel
        self._stop_event = stop_event
        self._paused_event = paused_event
        self._response_playing = response_playing
        self._ptt_active = ptt_active if ptt_active is not None else threading.Event()
        self._on_event = on_event
        self._reload_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._proc_lock = threading.Lock()
        self._was_playing = False
        self._mute_until = 0.0
        self._was_muted = False

        _, self._effective_duplex, self._aec_active = self._resolve_audio_routing(cfg, allow_explicit=True)

    @property
    def effective_duplex_mode(self) -> str:
        with self._cfg_lock:
            return self._effective_duplex

    def update_config(self, cfg: DuskyConfig) -> None:
        """Apply updated audio config without running blocking pw-dump on the daemon main loop."""
        with self._cfg_lock:
            old = self._cfg.audio
            new = cfg.audio
            restart_needed = (
                old.capture_source != new.capture_source
                or old.sample_rate != new.sample_rate
                or old.latency_ms != new.latency_ms
            )
            self._cfg = cfg
            if not restart_needed and old.duplex_mode != new.duplex_mode:
                # Recompute effective duplex using the active stream's actual AEC status
                # so a fallback to default source is never clobbered by a non-audio reload.
                self._effective_duplex = (
                    ("full" if self._aec_active else "half") if new.duplex_mode == "auto" else new.duplex_mode
                )
        if restart_needed:
            self._reload_event.set()

    @staticmethod
    def _resolve_audio_routing(cfg: DuskyConfig, *, allow_explicit: bool) -> tuple[str | None, str, bool]:
        """Resolve (pw_target, effective_duplex_mode, aec_active). In 'auto', require active AEC for full-duplex."""
        src = cfg.audio.capture_source
        target: str | None = None
        aec_active = False

        if allow_explicit and src and src != "default":
            if src == "auto":
                pw = detect_pipewire_sources()
                if pw.get("aec_pair_ready") and pw.get("aec_source"):
                    target = str(pw["aec_source"])
                    aec_active = True
                    logger.info("PipeWire verified AEC pair detected; targeting %s", target)
            else:
                target = src
                aec_active = "echo-cancel" in src.lower()

        mode = cfg.audio.duplex_mode
        effective = ("full" if aec_active else "half") if mode == "auto" else mode
        return target, effective, aec_active

    @staticmethod
    def _build_cmd(cfg: DuskyConfig, target: str | None) -> list[str]:
        pw_cmd = [
            "pw-record",
            "--format=s16",
            f"--rate={cfg.audio.sample_rate}",
            "--channels=1",
            f"--latency={cfg.audio.latency_ms}ms",
            "--media-category=Capture",
            "--media-role=Communication",
            "--raw",
        ]
        if target:
            pw_cmd.extend(["--target", target])
        pw_cmd.append("-")

        if shutil.which("stdbuf"):
            return ["stdbuf", "-o0", *pw_cmd]
        return pw_cmd

    def _terminate_proc(self) -> None:
        with self._proc_lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    def _classify_frame_gate(self) -> str:
        """Return 'pass', 'mute' (emit AudioControl('mute')), or 'drop_silent' (PTT idle drop)."""
        if self._paused_event.is_set():
            # Reset half-duplex guard state so unpausing never inherits a stale playback tail.
            self._was_playing = False
            self._mute_until = 0.0
            return "mute"
        with self._cfg_lock:
            listen_mode = self._cfg.audio.listen_mode
            effective_duplex = self._effective_duplex
            guard_ms = self._cfg.audio.post_playback_guard_ms

        if listen_mode == "ptt":
            if self._ptt_active.is_set():
                # Pressing PTT is explicit user intent: bypass half-duplex post_playback_guard_ms.
                self._was_playing = False
                self._mute_until = 0.0
                return "pass"
            return "drop_silent"

        if effective_duplex == "half":
            now = time.monotonic()
            playing = self._response_playing.is_set()
            if playing:
                self._was_playing = True
                return "mute"
            if self._was_playing:
                self._was_playing = False
                self._mute_until = now + guard_ms / 1000.0
            if now < self._mute_until:
                return "mute"
        return "pass"

    def _emit_error(self, message: str) -> None:
        if self._on_event is not None:
            self._on_event({"event": "error", "ts": time.time(), "stage": "audio", "message": message})

    def run(self) -> None:
        backoff_s = 0.25
        allow_explicit = True
        consecutive_launch_errors = 0

        try:
            while not self._stop_event.is_set():
                with self._cfg_lock:
                    cfg_snap = self._cfg
                target, effective_duplex, aec_active = self._resolve_audio_routing(
                    cfg_snap, allow_explicit=allow_explicit
                )
                with self._cfg_lock:
                    self._effective_duplex = effective_duplex
                    self._aec_active = aec_active
                cmd = self._build_cmd(cfg_snap, target)
                logger.info("Starting PipeWire capture: %s", " ".join(cmd))

                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        bufsize=0,
                        close_fds=True,
                    )
                except OSError as exc:
                    consecutive_launch_errors += 1
                    logger.error("Failed to launch pw-record: %s", exc)
                    if consecutive_launch_errors in (1, 5) or consecutive_launch_errors % 20 == 0:
                        self._emit_error(f"Failed to launch pw-record: {exc}")
                    self._stop_event.wait(backoff_s)
                    backoff_s = min(2.0, backoff_s * 2.0)
                    continue

                consecutive_launch_errors = 0
                with self._proc_lock:
                    self._proc = proc

                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                os.set_blocking(fd, False)
                sel = selectors.DefaultSelector()
                sel.register(fd, selectors.EVENT_READ)

                buf = bytearray()
                last_data_at = time.monotonic()
                frames_seen = 0
                restart_reason = "eof"

                try:
                    while not self._stop_event.is_set():
                        if self._reload_event.is_set():
                            self._reload_event.clear()
                            restart_reason = "config_reload"
                            allow_explicit = True
                            break

                        events = sel.select(timeout=0.1)
                        if not events:
                            if proc.poll() is not None:
                                restart_reason = f"exited({proc.returncode})"
                                break
                            if (time.monotonic() - last_data_at) >= self._STALL_TIMEOUT_S:
                                restart_reason = "stalled"
                                break
                            continue

                        try:
                            chunk = os.read(fd, 4096)
                        except BlockingIOError:
                            continue
                        except OSError as exc:
                            restart_reason = f"read_error({exc})"
                            break

                        if not chunk:
                            restart_reason = f"eof(rc={proc.poll()})"
                            break

                        last_data_at = time.monotonic()
                        buf.extend(chunk)

                        while len(buf) >= FRAME_BYTES:
                            frame = bytes(buf[:FRAME_BYTES])
                            del buf[:FRAME_BYTES]
                            frames_seen += 1
                            if frames_seen == 1:
                                backoff_s = 0.25

                            gate = self._classify_frame_gate()
                            if gate == "mute":
                                if not self._was_muted:
                                    self._was_muted = True
                                    self._out_channel.put_control(AudioControl("mute"))
                                continue
                            if gate == "drop_silent":
                                self._was_muted = False
                                continue
                            self._was_muted = False
                            self._out_channel.put_pcm(frame)
                finally:
                    sel.close()
                    self._terminate_proc()

                if self._stop_event.is_set():
                    break

                if restart_reason == "config_reload":
                    logger.info("Restarting PipeWire capture for updated audio configuration")
                    backoff_s = 0.25
                    continue

                # If an explicit --target vanished or stalled without delivering audio, fall back to default.
                if target is not None and frames_seen == 0:
                    logger.warning(
                        "PipeWire capture target %r failed (%s); falling back to default source",
                        target,
                        restart_reason,
                    )
                    allow_explicit = False
                else:
                    logger.warning("PipeWire capture interrupted (%s); respawning in %.2fs", restart_reason, backoff_s)

                self._stop_event.wait(backoff_s)
                backoff_s = min(2.0, backoff_s * 1.5)
        finally:
            self._terminate_proc()
            self._out_channel.close()
