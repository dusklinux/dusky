"""Inject Vulkan GPU worker failures, then verify real Granite CPU + clipboard recovery.
Run with APP/.venv/bin/python tests/stress_backend.py APP SPEECH.wav.
GPU failures are simulated; CPU Granite recovery and Wayland clipboard output are real.
"""

import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from stress_stt import ROOT, request, serve

FAKE_WORKER_TEMPLATE = """#!{python}
import json, os, socket, struct, sys
from pathlib import Path

REAL_WORKER = {real_worker!r}
backend = sys.argv[sys.argv.index("--backend") + 1]
if backend == "cpu":
    os.execv(REAL_WORKER, [REAL_WORKER, *sys.argv[1:]])

fd = int(sys.argv[sys.argv.index("--fd") + 1])
sock = socket.socket(fileno=fd)
config = json.loads(Path(sys.argv[sys.argv.index("--config") + 1]).read_text(encoding="utf-8"))
mode = config["test_failure"]

if mode == "startup":
    sock.sendall(
        (json.dumps({{"ok": False, "event": "ready", "hardware": "gpu", "error": "injected Vulkan init failure"}}) + "\\n").encode()
    )
else:
    sock.sendall(
        (json.dumps({{"ok": True, "event": "ready", "hardware": "gpu", "backend": "vulkan", "device": "Injected GPU"}}) + "\\n").encode()
    )
    buf = b""
    audio_fd = -1
    while b"\\n" not in buf:
        chunk, anc, _, _ = sock.recvmsg(65536, socket.CMSG_SPACE(4 * 4))
        for _, kind, data in anc:
            if kind == socket.SCM_RIGHTS:
                n = len(data) // struct.calcsize("i")
                for got in struct.unpack(f"{{n}}i", data[: n * struct.calcsize("i")]):
                    if audio_fd < 0:
                        audio_fd = got
                    else:
                        os.close(got)
        if not chunk:
            break
        buf += chunk
    if audio_fd >= 0:
        os.close(audio_fd)
    if mode == "crash":
        os._exit(3)
    req = json.loads(buf.split(b"\\n", 1)[0].decode("utf-8"))
    sock.sendall(
        (
            json.dumps(
                {{
                    "ok": False,
                    "request_id": req["request_id"],
                    "error": "injected Vulkan inference OOM",
                    "backend_error": True,
                }}
            )
            + "\\n"
        ).encode()
    )
sock.close()
"""


def stress(app: Path, audio: Path) -> None:
    app = app.resolve()
    audio = audio.resolve()
    checks: list[str] = []

    for failure in ("startup", "inference", "crash"):
        with tempfile.TemporaryDirectory(prefix="dusky_backend_") as td:
            root = Path(td)
            cfg = json.loads((app / "config.json").read_text(encoding="utf-8"))
            fake_worker = root / "fake_worker"
            fake_worker.write_text(
                FAKE_WORKER_TEMPLATE.format(
                    python=sys.executable,
                    real_worker=str(app / "dusky_worker"),
                ),
                encoding="utf-8",
            )
            fake_worker.chmod(0o755)

            cfg.update(
                backend="auto",
                state_dir=str(root / "state"),
                notifications=False,
                idle_timeout_seconds=30,
                test_failure=failure,
                worker_binary=str(fake_worker),
            )
            config = root / "config.json"
            config.write_text(json.dumps(cfg), encoding="utf-8")

            real_rt = os.environ["XDG_RUNTIME_DIR"]
            env = dict(
                os.environ,
                XDG_RUNTIME_DIR=str(root / "runtime"),
                DUSKY_REAL_RUNTIME_DIR=real_rt,
            )
            env["WAYLAND_DISPLAY"] = str(Path(real_rt) / os.environ["WAYLAND_DISPLAY"])
            endpoint = root / "runtime/dusky_stt/control.sock"

            with (root / "daemon.log").open("w+", encoding="utf-8") as log:
                proc = subprocess.Popen(
                    [sys.executable, str(__file__), "--serve", str(config)],
                    env=env,
                    stdout=log,
                    stderr=log,
                )
                try:
                    deadline = time.monotonic() + 60
                    while not endpoint.exists():
                        assert proc.poll() is None
                        assert time.monotonic() < deadline
                        time.sleep(0.05)

                    reply = request(endpoint, {"command": "file", "path": str(audio)})
                    assert reply["ok"], reply
                    result = root / "state/jobs" / f"{reply['job']}.json"
                    while not result.exists():
                        assert proc.poll() is None
                        assert time.monotonic() < deadline
                        time.sleep(0.05)

                    job = json.loads(result.read_text(encoding="utf-8"))
                    assert job["ok"], job
                    text = Path(job["path"]).read_text(encoding="utf-8").strip()
                    assert text and "<|nospeech|>" not in text, text

                    while request(endpoint, {"command": "status"})["state"] != "idle":
                        assert time.monotonic() < deadline
                        time.sleep(0.05)

                    status = request(endpoint, {"command": "status"})
                    assert status["hardware"] == "cpu" and status["fallback_reason"], status
                    assert subprocess.check_output(["wl-paste", "--no-newline"]).decode("utf-8") == text

                    switched = request(endpoint, {"command": "backend", "backend": "cpu"})
                    assert switched["ok"], switched
                    assert json.loads(config.read_text(encoding="utf-8"))["backend"] == "cpu"
                    assert not request(endpoint, {"command": "backend", "backend": "invalid"})["ok"]

                    checks.append(
                        f"{failure}: original recording recovered on CPU Granite; clipboard and backend switch verified"
                    )
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    if sys.exc_info()[0]:
                        log.seek(0)
                        print(log.read(), file=sys.stderr)

    print(json.dumps({"checks": checks, "gpu_inference": "simulated", "cpu_inference": "real"}, indent=2))


if __name__ == "__main__":
    if sys.argv[1] == "--serve":
        import dusky_hardware

        dusky_hardware.has_vulkan_gpu = lambda gpus=None: True
        sys.exit(serve(Path(sys.argv[2]), allow_self_stop=False))
    stress(Path(sys.argv[1]), Path(sys.argv[2]))
