"""Real native PipeWire capture through a disposable virtual microphone.
Run with APP/.venv/bin/python tests/stress_microphone.py APP SPEECH.wav.
Does not change the physical microphone or global default device.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from stress_stt import ROOT, request


def stress(app: Path, audio: Path) -> None:
    app = app.resolve()
    audio = audio.resolve()
    sink = f"dusky_stt_test_{os.getpid()}"
    module = subprocess.run(
        ["pactl", "load-module", "module-null-sink", f"sink_name={sink}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    source = f"{sink}_mic"
    source_module = None
    try:
        source_module = subprocess.run(
            ["pactl", "load-module", "module-remap-source", f"master={sink}.monitor", f"source_name={source}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        with tempfile.TemporaryDirectory(prefix="dusky_microphone_") as td:
            root = Path(td)
            config = root / "config.json"
            cfg = json.loads((app / "config.json").read_text(encoding="utf-8"))
            cfg.update(
                state_dir=str(root / "state"),
                notifications=False,
                capture_target=source,
                idle_timeout_seconds=30,
                max_chunk_seconds=5,
                worker_binary=str(app / "dusky_worker"),
            )
            config.write_text(json.dumps(cfg), encoding="utf-8")
            (root / "dusky_rec_indicator").symlink_to(app / "dusky_rec_indicator")

            real_rt = os.environ["XDG_RUNTIME_DIR"]
            env = dict(
                os.environ,
                PIPEWIRE_REMOTE=str(Path(real_rt) / "pipewire-0"),
                XDG_RUNTIME_DIR=str(root / "runtime"),
                PULSE_SERVER=f"unix:{real_rt}/pulse/native",
                PULSE_SOURCE=f"{sink}.monitor",
                DUSKY_REAL_RUNTIME_DIR=real_rt,
            )
            env["WAYLAND_DISPLAY"] = str(Path(real_rt) / os.environ["WAYLAND_DISPLAY"])
            log = open(root / "daemon.log", "w+", encoding="utf-8")
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "tests/stress_stt.py"), "--serve", str(config)],
                env=env,
                stdout=log,
                stderr=log,
            )
            endpoint = root / "runtime/dusky_stt/control.sock"
            try:
                deadline = time.monotonic() + 15
                while not endpoint.exists():
                    assert proc.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.05)

                started = request(endpoint, {"command": "start"})
                assert started["ok"], started
                time.sleep(0.5)
                st = request(endpoint, {"command": "status"})
                assert st["state"] == "recording", st
                assert request(endpoint, {"command": "pause"})["event"] == "paused"
                subprocess.run(["pw-play", "--target", sink, str(audio)], check=True, timeout=90)
                assert request(endpoint, {"command": "pause"})["event"] == "resumed"
                subprocess.run(["pw-play", "--target", sink, str(audio)], check=True, timeout=90)

                before_stop = request(endpoint, {"command": "status"})
                assert before_stop["worker_pid"] is not None, "worker was not preloaded during capture"
                assert before_stop["worker_ready"], "worker did not finish loading during capture"
                assert before_stop["progress"] == 0.0, "recorded audio was processed before Stop"
                worker_pid = before_stop["worker_pid"]

                stopped = request(endpoint, {"command": "stop"})
                assert stopped["ok"], stopped
                result = root / "state/jobs" / f"{started['job']}.json"
                deadline = time.monotonic() + 120
                progress: list[float] = []
                processing_pill_seen = False
                while not result.exists():
                    assert proc.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                    status = request(endpoint, {"command": "status"})
                    if status["state"] == "finalizing":
                        progress.append(float(status["progress"]))
                        layers = json.loads(subprocess.check_output(["hyprctl", "layers", "-j"]))
                        processing_pill_seen |= any(
                            entry.get("namespace") == "dusky_stt" and entry.get("alpha", 0) > 0
                            for output in layers.values()
                            for entries in output["levels"].values()
                            for entry in entries
                        )

                job = json.loads(result.read_text(encoding="utf-8"))
                assert job["ok"], job
                text = Path(job["path"]).read_text(encoding="utf-8").strip()
                assert text and "<|nospeech|>" not in text, text

                deadline = time.monotonic() + 15
                while True:
                    after = request(endpoint, {"command": "status"})
                    if after["state"] == "idle":
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.05)

                assert after["worker_pid"] == worker_pid, "warm worker not retained during 30s grace"
                assert after["grace_remaining_seconds"] > 0, after
                assert Path(f"/proc/{worker_pid}").exists(), "worker exited prematurely during grace"

                assert request(endpoint, {"command": "unload"})["ok"]
                assert not Path(f"/proc/{worker_pid}").exists(), "worker survived explicit unload"

                print(
                    json.dumps(
                        {
                            "backend": after["backend"],
                            "device": after.get("device", ""),
                            "model": Path(cfg["model_path"]).name,
                            "processing_pill_seen": processing_pill_seen,
                            "max_processing_progress": max(progress) if progress else 0.0,
                            "checks": [
                                "real native PipeWire capture",
                                "paused speech excluded",
                                "worker preloaded during capture; recognition waited for Stop",
                                "warm worker retained during grace window",
                                "explicit unload evicted worker cleanly",
                            ],
                            "transcript": text,
                        },
                        indent=2,
                    )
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
    finally:
        if source_module:
            subprocess.run(["pactl", "unload-module", source_module], check=True)
        subprocess.run(["pactl", "unload-module", module], check=True)


if __name__ == "__main__":
    stress(Path(sys.argv[1]), Path(sys.argv[2]))
