"""Integration tests for live DuskyEnhanceDaemon IPC, queuing, config switch, and grace exit."""

import json
import math
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

import dusky_trigger as dt

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FAKE_CPU_SPEECH = """#!{python}
import base64
import json
import os
import queue
import sys
import threading
import time

delay = float(os.environ.get("FAKE_ENHANCE_DELAY", "0.0"))
print(json.dumps({
    "type": "ready",
    "protocol": 4,
    "version": "0.21.0",
    "defaults": {},
    "model": {"name": "re-use", "device": "CPU"},
}), flush=True)

lock = threading.Lock()
out_lock = threading.Lock()
buffers = {}
cancelled = set()
work_q = queue.Queue()

def emit(obj):
    with out_lock:
        print(json.dumps(obj), flush=True)

def worker_loop():
    while True:
        item = work_q.get()
        if item is None:
            return
        rid, data = item
        with lock:
            is_c = rid in cancelled
        if is_c:
            emit({"type": "cancelled", "id": rid})
            continue
        if delay > 0:
            steps = max(1, int(delay / 0.02))
            aborted = False
            for _ in range(steps):
                time.sleep(0.02)
                with lock:
                    if rid in cancelled:
                        aborted = True
                        break
            if aborted:
                emit({"type": "cancelled", "id": rid})
                continue
        emit({"type": "chunk", "id": rid, "seq": 0, "pcm": base64.b64encode(data).decode("ascii")})
        emit({"type": "end", "id": rid, "samples": len(data) // 2, "stop": "complete"})

wt = threading.Thread(target=worker_loop, daemon=True)
wt.start()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    t = msg.get("type")
    rid = msg.get("id")
    if t == "cancel":
        with lock:
            cancelled.add(rid)
            collecting = rid in buffers
            if collecting:
                buffers.pop(rid, None)
        if collecting:
            emit({"type": "cancelled", "id": rid})
    elif t == "chunk":
        with lock:
            if rid not in cancelled:
                buffers.setdefault(rid, bytearray()).extend(base64.b64decode(msg["pcm"]))
    elif t == "enhance":
        with lock:
            if rid in cancelled:
                cancelled.discard(rid)
                continue
            data = bytes(buffers.pop(rid, b""))
        work_q.put((rid, data))

work_q.put(None)
wt.join(timeout=5.0)
sys.exit(0)
"""


def _write_wav(path: Path, duration_s: float = 0.25) -> None:
    sr = 16000
    n = int(sr * duration_s)
    buf = bytearray(n * 2)
    for i in range(n):
        val = int(round(0.2 * 32767.0 * math.sin(2.0 * math.pi * 300.0 * i / sr)))
        struct.pack_into("<h", buf, i * 2, val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.take_bytes())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class DaemonIPCTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_daemon_")
        self.root = Path(self._tmp.name)
        self.app_dir = self.root / "dusky_enhance"
        self.runtime_root = self.root / "xdg_runtime"
        self.state_dir = self.root / "state"
        self.models_dir = self.root / "models"
        for d in (self.app_dir, self.runtime_root, self.state_dir, self.models_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Link project modules and venv interpreter into isolated app_dir
        for mod in ("dusky_hardware.py", "dusky_worker.py", "dusky_media.py", "dusky_main.py", "dusky_trigger.py"):
            os.symlink(PROJECT_ROOT / mod, self.app_dir / mod)
        venv_bin = self.app_dir / ".venv/bin"
        venv_bin.mkdir(parents=True)
        os.symlink(sys.executable, venv_bin / "python")

        speech_cpu = self.app_dir / "native/cpu/speech"
        speech_cpu.parent.mkdir(parents=True)
        speech_cpu.write_text(FAKE_CPU_SPEECH.replace("{python}", sys.executable), encoding="utf-8")
        speech_cpu.chmod(stat.S_IRWXU)

        (self.models_dir / "NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf").write_bytes(b"GGUFbase")
        (self.models_dir / "NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf").write_bytes(b"GGUFlaugh")

        self.cfg_path = self.app_dir / "config.json"
        self.cfg = {
            "schema_version": 1,
            "backend": "cpu",
            "gpu_device": "auto",
            "model_variant": "re-use",
            "models_dir": str(self.models_dir),
            "chunk_size_in_seconds": 5.0,
            "hop_length_portion": 0.5,
            "bwe_hz": 0,
            "channel_mode": "preserve",
            "output_format": "flac",
            "output_suffix": "_enhanced",
            "overwrite": True,
            "threads": 0,
            "warmup": False,
            "idle_timeout_seconds": 2,
            "job_timeout_seconds": 60,
            "state_dir": str(self.state_dir),
            "notifications": False,
            "capture_target": "",
            "auto_play": False,
        }
        self.cfg_path.write_text(json.dumps(self.cfg, indent=2) + "\n", encoding="utf-8")

        self._orig_env = {
            k: os.environ.get(k)
            for k in ("DUSKY_ENHANCE_APP_DIR", "DUSKY_ENHANCE_CONFIG", "XDG_RUNTIME_DIR", "FAKE_ENHANCE_DELAY")
        }
        os.environ["DUSKY_ENHANCE_APP_DIR"] = str(self.app_dir)
        os.environ["DUSKY_ENHANCE_CONFIG"] = str(self.cfg_path)
        os.environ["XDG_RUNTIME_DIR"] = str(self.runtime_root)
        os.environ["FAKE_ENHANCE_DELAY"] = "0.0"

    def tearDown(self) -> None:
        try:
            dt.stop_running(timeout=10.0)
        except Exception:
            pass
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_check_cpu_isolation(self) -> None:
        out = subprocess.check_output(
            [sys.executable, "-B", "-s", "-S", "-X", "utf8", str(self.app_dir / "dusky_main.py"), "--config", str(self.cfg_path), "--check-cpu-isolation"],
            text=True,
        )
        rep = json.loads(out)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["gpu_maps"], [])

    def test_fifo_queue_manifest_unspool_reload_model_switch_and_grace_expiry(self) -> None:
        wav1 = self.root / "a.wav"
        wav2 = self.root / "b.wav"
        out1 = self.root / "a_out.flac"
        out2 = self.root / "b_out.flac"
        _write_wav(wav1)
        _write_wav(wav2)

        # Inline enhance + second queued job
        ack1 = dt.submit_enhance_job([str(wav1)], str(out1), {}, notify=False, source="test", timeout=10.0)
        ack2 = dt.submit_enhance_job([str(wav2)], str(out2), {}, notify=False, source="test", timeout=10.0)
        self.assertTrue(ack1["ok"] and ack2["ok"])

        rec1 = dt.wait_for_job(ack1["job"])
        rec2 = dt.wait_for_job(ack2["job"])
        self.assertTrue(rec1["ok"] and out1.is_file(), rec1)
        self.assertTrue(rec2["ok"] and out2.is_file(), rec2)

        # Force manifest path path (>48 KiB threshold via low monkeypatch)
        orig_thresh = dt.MANIFEST_THRESHOLD_BYTES
        try:
            dt.MANIFEST_THRESHOLD_BYTES = 16
            out3 = self.root / "c_out.flac"
            ack3 = dt.submit_enhance_job([str(wav1)], str(out3), {}, notify=False, source="test", timeout=10.0)
            self.assertTrue(ack3["ok"])
            rec3 = dt.wait_for_job(ack3["job"])
            self.assertTrue(rec3["ok"] and out3.is_file(), rec3)
        finally:
            dt.MANIFEST_THRESHOLD_BYTES = orig_thresh

        # Warm worker retained during idle grace
        st = dt.send_command({"command": "status"}, start_process=False)
        self.assertEqual(st["state"], "idle")
        self.assertIsNotNone(st["worker_pid"])
        self.assertGreater(st["grace_remaining_seconds"], 0.0)

        # Model switch on live idle daemon updates config and evicts mismatched worker cleanly
        mresp = dt.set_model_offline_or_live("re-use-laughter", timeout=10.0)
        self.assertTrue(mresp["ok"], mresp)
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["model_variant"], "re-use-laughter")

        # Reload when stopped is zero-wake no-op
        rresp = dt.reload_running(timeout=10.0)
        self.assertTrue(rresp["ok"])
        self.assertFalse(rresp["running"])

        # Backend switch offline updates config
        bresp = dt.set_backend_offline_or_live("cpu", timeout=10.0)
        self.assertTrue(bresp["ok"])
        self.assertFalse(bresp["running"])

        # Launch once more and verify warm grace auto-eviction after 2s
        out4 = self.root / "d_out.flac"
        ack4 = dt.submit_enhance_job([str(wav1)], str(out4), {}, notify=False, source="test", timeout=10.0)
        rec4 = dt.wait_for_job(ack4["job"])
        self.assertTrue(rec4["ok"])
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if dt.active_daemon_pid() is None and not dt.runtime_available():
                break
            time.sleep(0.1)
        self.assertIsNone(dt.active_daemon_pid())

    def test_live_cancel_command(self) -> None:
        os.environ["FAKE_ENHANCE_DELAY"] = "1.5"
        wav1 = self.root / "slow.wav"
        out1 = self.root / "slow_out.flac"
        _write_wav(wav1)

        ack = dt.submit_enhance_job([str(wav1)], str(out1), {}, notify=False, source="test", timeout=10.0)
        self.assertTrue(ack["ok"])
        time.sleep(0.15)
        cresp = dt.cancel_running(timeout=10.0)
        self.assertTrue(cresp["ok"], cresp)
        rec = dt.wait_for_job(ack["job"])
        self.assertEqual(rec["state"], "cancelled", rec)


if __name__ == "__main__":
    unittest.main()
