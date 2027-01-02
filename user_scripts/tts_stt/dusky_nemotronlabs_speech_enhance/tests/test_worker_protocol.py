"""Unit tests for speech.cpp v0.21.0 worker protocol v4 client and fallback."""

import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import dusky_worker as dw

FAKE_SPEECH_SCRIPT = """#!{python}
import base64
import json
import os
import queue
import sys
import threading
import time

mode = os.environ.get("FAKE_SPEECH_MODE", "ok")
role = os.environ.get("FAKE_SPEECH_ROLE", "cpu")

if mode == "stderr_flood":
    for i in range(512):
        sys.stderr.write(f"flood_line_{i:04d} " + ("x" * 500) + "\\n")
    sys.stderr.flush()

if mode == "fatal_gpu" and role == "gpu":
    print(json.dumps({"type": "fatal", "error": {"code": "device", "option": None, "message": "vulkan init failed"}}), flush=True)
    sys.exit(1)

if mode == "bad_stdout_ready":
    print("NOT VALID JSON", flush=True)
    sys.exit(0)

print(json.dumps({
    "type": "ready",
    "protocol": 4,
    "version": "0.21.0",
    "defaults": {},
    "model": {"name": "re-use", "device": "Vulkan0" if role == "gpu" else "CPU"},
}), flush=True)

lock = threading.Lock()
out_lock = threading.Lock()
buffers = {}
expected_seq = {}
cancelled_ids = set()
work_q = queue.Queue()

def emit(obj):
    with out_lock:
        print(json.dumps(obj), flush=True)

def worker_loop():
    while True:
        item = work_q.get()
        if item is None:
            return
        rid, raw_pcm = item
        if mode == "bad_stdout_run":
            with out_lock:
                print("CORRUPT STDOUT LINE", flush=True)
            os._exit(0)
        if mode == "stderr_flood":
            for i in range(512):
                sys.stderr.write(f"run_flood_{i:04d} " + ("y" * 500) + "\\n")
            sys.stderr.flush()
        emit({"type": "progress", "id": rid, "done": 0.5})
        if mode == "slow_cancel":
            aborted = False
            for _ in range(100):
                time.sleep(0.02)
                with lock:
                    if rid in cancelled_ids:
                        aborted = True
                        break
            if aborted:
                emit({"type": "cancelled", "id": rid})
                continue
        out_pcm = raw_pcm
        reported_samples = len(out_pcm) // 2
        if mode == "sample_mismatch":
            reported_samples += 17
        emit({"type": "chunk", "id": rid, "seq": 0, "pcm": base64.b64encode(out_pcm).decode("ascii")})
        emit({"type": "end", "id": rid, "samples": reported_samples, "stop": "complete"})

wt = threading.Thread(target=worker_loop, daemon=True)
wt.start()

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mtype = msg.get("type")
    rid = msg.get("id")

    if mtype == "cancel":
        with lock:
            cancelled_ids.add(rid)
            collecting = rid in buffers
            if collecting:
                buffers.pop(rid, None)
        if collecting:
            emit({"type": "cancelled", "id": rid})
        continue

    if mtype == "chunk":
        with lock:
            if rid in cancelled_ids:
                continue
            seq = msg["seq"]
            exp = expected_seq.get(rid, 0)
            if seq != exp:
                emit({"type": "error", "id": rid, "error": {"code": "invalid_argument", "option": "seq", "message": "bad seq"}})
                continue
            expected_seq[rid] = exp + 1
            pcm = base64.b64decode(msg["pcm"])
            buffers.setdefault(rid, bytearray()).extend(pcm)
            early_err = mode == "early_error" and seq == 0
            if early_err:
                cancelled_ids.add(rid)
        if early_err:
            emit({"type": "error", "id": rid, "error": {"code": "invalid_argument", "option": "pcm", "message": "early reject"}})
        elif mode == "slow_cancel":
            time.sleep(0.05)
        continue

    if mtype == "enhance":
        with lock:
            if rid in cancelled_ids:
                cancelled_ids.discard(rid)
                continue
            raw_pcm = bytes(buffers.pop(rid, b""))
            expected_seq.pop(rid, None)
        work_q.put((rid, raw_pcm))

work_q.put(None)
wt.join(timeout=5.0)
sys.exit(0)
"""


class WorkerProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_worker_")
        self.root = Path(self._tmp.name)
        self.app_dir = self.root / "app"
        self.runtime_dir = self.root / "run"
        self.models_dir = self.root / "models"
        self.models_dir.mkdir(parents=True)
        (self.models_dir / dw.MODEL_FILES["re-use"]).write_bytes(b"GGUFdummy")

        for role, subdir in (("cpu", "cpu"), ("gpu", "vulkan")):
            target = self.app_dir / "native" / subdir / "speech"
            target.parent.mkdir(parents=True, exist_ok=True)
            body = FAKE_SPEECH_SCRIPT.replace("{python}", sys.executable).replace(
                'os.environ.get("FAKE_SPEECH_ROLE", "cpu")',
                f'"{role}"',
            )
            target.write_text(body, encoding="utf-8")
            target.chmod(stat.S_IRWXU)

        self.base_cfg = {
            "backend": "cpu",
            "gpu_device": "auto",
            "model_variant": "re-use",
            "models_dir": str(self.models_dir),
            "threads": 0,
            "warmup": False,
            "job_timeout_seconds": 30,
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_pcm(self, n_bytes: int) -> Path:
        p = self.root / f"in_{n_bytes}.pcm"
        p.write_bytes(b"\x01\x02" * (n_bytes // 2))
        return p

    def test_roundtrip_progress_and_clean_eof_shutdown(self) -> None:
        in_pcm = self._make_pcm(dw.STREAM_CHUNK_BYTES * 2 + 1024)
        out_pcm = self.root / "out.pcm"
        progress_seen: list[float] = []

        with mock.patch.dict(os.environ, {"FAKE_SPEECH_MODE": "ok"}):
            wm = dw.WorkerManager(self.base_cfg, self.app_dir, self.runtime_dir)
            try:
                opts: dw.EnhanceOptions = {
                    "sample_rate": 16000,
                    "chunk_size_in_seconds": 5.0,
                    "hop_length_portion": 0.5,
                    "bwe": None,
                }
                stats = wm.enhance_pcm_file(in_pcm, out_pcm, opts, progress_cb=progress_seen.append)
                self.assertEqual(stats["backend"], "cpu")
                self.assertEqual(stats["output_samples"], stats["input_samples"])
                self.assertEqual(out_pcm.read_bytes(), in_pcm.read_bytes())
                self.assertTrue(any(p >= 0.5 for p in progress_seen))
                self.assertEqual(progress_seen[-1], 1.0)
                self.assertIsNotNone(wm.pid)
            finally:
                wm.stop()
            self.assertIsNone(wm.pid)

    def test_stderr_256k_flood_no_deadlock(self) -> None:
        in_pcm = self._make_pcm(8192)
        out_pcm = self.root / "out_flood.pcm"
        with mock.patch.dict(os.environ, {"FAKE_SPEECH_MODE": "stderr_flood"}):
            wm = dw.WorkerManager(self.base_cfg, self.app_dir, self.runtime_dir)
            try:
                opts: dw.EnhanceOptions = {
                    "sample_rate": 16000,
                    "chunk_size_in_seconds": 5.0,
                    "hop_length_portion": 0.5,
                    "bwe": None,
                }
                stats = wm.enhance_pcm_file(in_pcm, out_pcm, opts)
                self.assertEqual(stats["output_samples"], 4096)
            finally:
                wm.stop()

    def test_midstream_cancel_stops_sending_cleanly(self) -> None:
        in_pcm = self._make_pcm(dw.STREAM_CHUNK_BYTES * 5)
        out_pcm = self.root / "out_cancel.pcm"
        cancel_ev = threading.Event()
        timer = threading.Timer(0.12, cancel_ev.set)
        timer.start()
        try:
            with mock.patch.dict(os.environ, {"FAKE_SPEECH_MODE": "slow_cancel"}):
                wm = dw.WorkerManager(self.base_cfg, self.app_dir, self.runtime_dir)
                try:
                    opts: dw.EnhanceOptions = {
                        "sample_rate": 16000,
                        "chunk_size_in_seconds": 5.0,
                        "hop_length_portion": 0.5,
                        "bwe": None,
                    }
                    with self.assertRaises(dw.WorkerCancelledError):
                        wm.enhance_pcm_file(in_pcm, out_pcm, opts, cancel_event=cancel_ev)
                finally:
                    wm.stop()
        finally:
            timer.cancel()

    def test_early_worker_error_halts_chunk_stream(self) -> None:
        in_pcm = self._make_pcm(dw.STREAM_CHUNK_BYTES * 4)
        out_pcm = self.root / "out_err.pcm"
        with mock.patch.dict(os.environ, {"FAKE_SPEECH_MODE": "early_error"}):
            wm = dw.WorkerManager(self.base_cfg, self.app_dir, self.runtime_dir)
            try:
                opts: dw.EnhanceOptions = {
                    "sample_rate": 16000,
                    "chunk_size_in_seconds": 5.0,
                    "hop_length_portion": 0.5,
                    "bwe": None,
                }
                with self.assertRaises(dw.WorkerInputError):
                    wm.enhance_pcm_file(in_pcm, out_pcm, opts)
            finally:
                wm.stop()

    def test_malformed_stdout_and_sample_mismatch_rejected(self) -> None:
        in_pcm = self._make_pcm(4096)
        out_pcm = self.root / "out_bad.pcm"
        opts: dw.EnhanceOptions = {
            "sample_rate": 16000,
            "chunk_size_in_seconds": 5.0,
            "hop_length_portion": 0.5,
            "bwe": None,
        }

        with mock.patch.dict(os.environ, {"FAKE_SPEECH_MODE": "bad_stdout_run"}):
            wm = dw.WorkerManager(self.base_cfg, self.app_dir, self.runtime_dir)
            try:
                with self.assertRaises(dw.WorkerCrashError):
                    wm.enhance_pcm_file(in_pcm, out_pcm, opts)
            finally:
                wm.stop()

        with mock.patch.dict(os.environ, {"FAKE_SPEECH_MODE": "sample_mismatch"}):
            wm = dw.WorkerManager(self.base_cfg, self.app_dir, self.runtime_dir)
            try:
                with self.assertRaises(dw.WorkerCrashError):
                    wm.enhance_pcm_file(in_pcm, out_pcm, opts)
            finally:
                wm.stop()

    def test_fatal_vulkan_falls_back_to_cpu_in_auto_mode(self) -> None:
        icd = self.root / "nvidia_icd.json"
        icd.write_text('{"ICD":{"library_path":"libGLX_nvidia.so.0"}}', encoding="utf-8")
        fake_gpu = {
            "pci_id": "0000:01:00.0",
            "vendor": "nvidia",
            "device_name": "NVIDIA RTX 3050 Ti",
            "driver": "nvidia",
            "boot_vga": False,
            "device_type": "gpu",
            "runtime_status": "suspended",
            "awake": False,
            "drm_card": "card1",
            "connected_outputs": 0,
            "connected_connectors": [],
            "has_internal_panel": False,
            "compositor_primary": False,
            "vulkan_capable": True,
            "icd_state": "active",
            "icd_paths": [str(icd)],
        }
        in_pcm = self._make_pcm(4096)
        out_pcm = self.root / "out_fb.pcm"
        auto_cfg = {**self.base_cfg, "backend": "auto"}
        opts: dw.EnhanceOptions = {
            "sample_rate": 16000,
            "chunk_size_in_seconds": 5.0,
            "hop_length_portion": 0.5,
            "bwe": None,
        }

        with (
            mock.patch.dict(os.environ, {"FAKE_SPEECH_MODE": "fatal_gpu"}),
            mock.patch.object(dw, "detect_gpus", return_value=[fake_gpu]),
        ):
            wm = dw.WorkerManager(auto_cfg, self.app_dir, self.runtime_dir)
            try:
                stats = wm.enhance_pcm_file(in_pcm, out_pcm, opts)
                self.assertEqual(stats["backend"], "cpu")
                self.assertIn("vulkan init failed", wm.fallback_reason)
            finally:
                wm.stop()


if __name__ == "__main__":
    unittest.main()
