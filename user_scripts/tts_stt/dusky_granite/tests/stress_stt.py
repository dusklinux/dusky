"""Real Granite model control, warm-grace reuse/eviction, and recovery test.
Run with APP/.venv/bin/python tests/stress_stt.py APP SPEECH.wav [REPEATS].
"""

import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def request(path: Path, payload: object) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
        sock.settimeout(10)
        sock.connect(str(path))
        sock.send(json.dumps(payload).encode("utf-8"))
        return json.loads(sock.recv(65536).decode("utf-8"))


def serve(config: Path, *, allow_self_stop: bool = False) -> int:
    spec = importlib.util.spec_from_file_location("stress_main", ROOT / "dusky_main.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    mod.APP_DIR = config.parent
    if not allow_self_stop:
        mod.DuskyDaemon._maybe_self_stop = lambda self: None
    indicator_env = dict(os.environ)

    def indicator(sess):
        binary = config.parent / "dusky_rec_indicator"
        if binary.is_file():
            return subprocess.Popen(
                [str(binary), sess.session_id],
                env=indicator_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
        return None

    mod.DuskyDaemon._spawn_indicator = staticmethod(indicator)
    daemon = mod.DuskyDaemon(config)
    os.environ["XDG_RUNTIME_DIR"] = os.environ["DUSKY_REAL_RUNTIME_DIR"]
    return daemon.run()


def _verify_real_grace_expiry(app: Path, audio: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="dusky_grace_") as td:
        root = Path(td)
        cfg = json.loads((app / "config.json").read_text(encoding="utf-8"))
        cfg.update(
            state_dir=str(root / "state"),
            notifications=False,
            idle_timeout_seconds=2,
            worker_binary=str(app / "dusky_worker"),
        )
        config = root / "config.json"
        config.write_text(json.dumps(cfg), encoding="utf-8")
        real_rt = os.environ["XDG_RUNTIME_DIR"]
        env = dict(
            os.environ,
            XDG_RUNTIME_DIR=str(root / "runtime"),
            DUSKY_APP_DIR=str(root),
            DUSKY_CONFIG=str(config),
            DUSKY_REAL_RUNTIME_DIR=real_rt,
        )
        env["WAYLAND_DISPLAY"] = str(Path(real_rt) / os.environ["WAYLAND_DISPLAY"])
        endpoint = root / "runtime/dusky_stt/control.sock"
        with (root / "grace.log").open("w+", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [sys.executable, str(__file__), "--serve-evict", str(config)],
                env=env,
                stdout=log,
                stderr=log,
            )
            try:
                deadline = time.monotonic() + 15
                while not endpoint.exists():
                    assert proc.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                reply = request(endpoint, {"command": "file", "path": str(audio)})
                assert reply["ok"], reply
                job_file = root / "state/jobs" / f"{reply['job']}.json"
                deadline = time.monotonic() + 120
                while not job_file.exists():
                    assert proc.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                assert json.loads(job_file.read_text(encoding="utf-8"))["ok"]
                st = request(endpoint, {"command": "status"})
                worker_pid = st["worker_pid"]
                assert worker_pid is not None and st["grace_remaining_seconds"] > 0, st
                assert proc.wait(timeout=15) == 0, "daemon did not exit after grace expiry"
                assert not Path(f"/proc/{worker_pid}").exists(), "worker survived grace expiry"
                return "2s warm grace expired cleanly; worker reaped and daemon exited"
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()


def stress(app: Path, audio: Path, repeats: int) -> None:
    app = app.resolve()
    audio = audio.resolve()
    with tempfile.TemporaryDirectory(prefix="dusky_stress_") as td:
        root = Path(td)
        cfg = json.loads((app / "config.json").read_text(encoding="utf-8"))
        cfg.update(
            state_dir=str(root / "state"),
            notifications=False,
            idle_timeout_seconds=30,
            worker_binary=str(app / "dusky_worker"),
        )
        config = root / "config.json"
        config.write_text(json.dumps(cfg), encoding="utf-8")

        with wave.open(str(audio)) as wav:
            params = wav.getparams()
            frames = wav.readframes(wav.getnframes())
            duration = params.nframes / params.framerate
        long_wav = root / "long.wav"
        with wave.open(str(long_wav), "wb") as wav:
            wav.setparams(params)
            for _ in range(repeats):
                wav.writeframes(frames)

        real_rt = os.environ["XDG_RUNTIME_DIR"]
        env = dict(
            os.environ,
            XDG_RUNTIME_DIR=str(root / "runtime"),
            DUSKY_APP_DIR=str(root),
            DUSKY_CONFIG=str(config),
            DUSKY_REAL_RUNTIME_DIR=real_rt,
        )
        env["WAYLAND_DISPLAY"] = str(Path(real_rt) / os.environ["WAYLAND_DISPLAY"])
        endpoint = root / "runtime/dusky_stt/control.sock"
        log = open(root / "daemon.log", "w+", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(__file__), "--serve", str(config)],
            env=env,
            stdout=log,
            stderr=log,
        )
        checks: list[str] = []
        pids: set[int] = set()
        latencies: list[float] = []
        peak = 0.0

        def wait_idle() -> dict:
            deadline = time.monotonic() + 30
            while True:
                st = request(endpoint, {"command": "status"})
                if st["state"] == "idle":
                    return st
                assert time.monotonic() < deadline
                time.sleep(0.05)

        def run_job(path: Path, *, cancel: bool = False, crash: bool = False) -> dict:
            nonlocal peak
            wait_idle()
            reply = request(endpoint, {"command": "file", "path": str(path)})
            assert reply["ok"], reply
            result = root / "state/jobs" / f"{reply['job']}.json"
            start = time.monotonic()
            injected = False
            while not result.exists():
                assert proc.poll() is None, "daemon exited"
                assert time.monotonic() - start < 600, "job timeout"
                tick = time.monotonic()
                status = request(endpoint, {"command": "status"})
                latencies.append(time.monotonic() - tick)
                pid = status.get("worker_pid")
                if pid:
                    pids.add(pid)
                    try:
                        rss = next(
                            line.split()[1]
                            for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines()
                            if line.startswith("VmRSS:")
                        )
                        peak = max(peak, int(rss) / 1024.0)
                    except (OSError, StopIteration):
                        pass
                if cancel and not injected and time.monotonic() - start > 0.25:
                    assert request(endpoint, {"command": "stop"})["ok"]
                    injected = True
                if crash and pid and not injected and time.monotonic() - start > 0.25:
                    os.kill(pid, signal.SIGKILL)
                    injected = True
                time.sleep(0.05)
            answer = json.loads(result.read_text(encoding="utf-8"))
            answer["elapsed_s"] = time.monotonic() - start
            return answer

        try:
            deadline = time.monotonic() + 15
            while not endpoint.exists():
                assert proc.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.05)

            assert not request(endpoint, [])["ok"]
            checks.append("invalid control request rejected")

            baseline = run_job(audio)
            assert baseline["ok"], baseline
            st1 = wait_idle()
            backend = st1["backend"]
            warm_pid = st1["worker_pid"]
            assert warm_pid is not None and st1["grace_remaining_seconds"] > 0, st1
            expected = Path(baseline["path"]).read_text(encoding="utf-8").strip()
            assert "<|nospeech|>" not in expected, expected

            # Back-to-back job must reuse the warm worker with identical PID.
            second = run_job(audio)
            assert second["ok"], second
            st2 = wait_idle()
            assert st2["worker_pid"] == warm_pid, (warm_pid, st2)
            checks.append("back-to-back job reused warm worker PID")

            result = run_job(long_wav)
            assert result["ok"], result
            assert wait_idle()["backend"] == backend, "backend changed during long recording"
            text = Path(result["path"]).read_text(encoding="utf-8")
            marker = expected.split(".")[0].casefold()
            assert text.casefold().count(marker) == repeats, (marker, text)
            checks.append(f"all {repeats} repeated segments retained across chunking")

            bad = root / "bad.wav"
            bad.write_text("invalid", encoding="utf-8")
            assert not run_job(bad)["ok"]
            checks.append("invalid file fails cleanly")

            assert not run_job(long_wav, cancel=True)["ok"]
            checks.append("cancellation reports failure")

            recovered = run_job(audio)
            assert recovered["ok"], recovered
            checks.append("recovered after cancellation")

            restarted = run_job(audio, crash=True)
            assert restarted["ok"], restarted
            checks.append("worker crash retried cleanly")

            st_before_unload = wait_idle()
            unload_pid = st_before_unload["worker_pid"]
            assert request(endpoint, {"command": "unload"})["ok"]
            if unload_pid:
                assert not Path(f"/proc/{unload_pid}").exists(), "worker survived unload"
            checks.append("explicit unload evicted worker")

            maps = Path(f"/proc/{proc.pid}/maps").read_text(encoding="utf-8").casefold()
            assert "libvulkan" not in maps and "libcuda" not in maps and "libnvidia" not in maps
            checks.append("daemon process remained GPU-library free")

            checks.append(_verify_real_grace_expiry(app, audio))

            print(
                json.dumps(
                    {
                        "backend": backend,
                        "device": st1.get("device", ""),
                        "model": Path(cfg["model_path"]).name,
                        "audio_s": round(duration * repeats, 2),
                        "processing_s": round(result["elapsed_s"], 2),
                        "sampled_worker_rss_mib": round(peak, 1),
                        "max_status_ms": round(max(latencies) * 1000.0, 2),
                        "checks": checks,
                        "transcript_preview": text[:160],
                    },
                    indent=2,
                ),
                flush=True,
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            log.seek(0)
            logs = log.read()
            log.close()
            if sys.exc_info()[0]:
                print(logs, file=sys.stderr)
            for pid in pids:
                assert not Path(f"/proc/{pid}").exists(), f"worker {pid} survived shutdown"


if __name__ == "__main__":
    if sys.argv[1] == "--serve":
        sys.exit(serve(Path(sys.argv[2]), allow_self_stop=False))
    if sys.argv[1] == "--serve-evict":
        sys.exit(serve(Path(sys.argv[2]), allow_self_stop=True))
    stress(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 6)
