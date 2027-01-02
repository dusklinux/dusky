#!/usr/bin/env bash
# Verification suite for Dusky NemotronLabs RE-USE speech enhancement.
# Modes: static (default) | live | all
# Target: Arch Linux (rolling), Wayland/Hyprland, Bash 5.3.20+.
set -uo pipefail

APP_DIR="${DUSKY_ENHANCE_APP_DIR:-$HOME/contained_apps/uv/dusky_enhance}"
CONFIG="${DUSKY_ENHANCE_CONFIG:-$APP_DIR/config.json}"
CLI="${DUSKY_ENHANCE_CLI:-$HOME/.local/bin/dusky_enhance}"
PY="$APP_DIR/.venv/bin/python"

REUSE_SHA="827faf209c6988b9cfd07b08ee7f212a7b2eeb7870a25380df671d55338b3879"
LAUGHTER_SHA="15715fbb45e1ba3ae45da52c3018f60ef32f4fd48ff278cb14b402f9e12a32bf"

PASSED=0
FAILED=0
WORK_TMP=""

cleanup() {
    if [[ -n "$WORK_TMP" && -d "$WORK_TMP" ]]; then
        rm -rf -- "$WORK_TMP"
    fi
}
trap cleanup EXIT

check() {
    local label=$1
    shift
    if "$@"; then
        PASSED=$((PASSED + 1))
        printf '✓ %s\n' "$label"
    else
        FAILED=$((FAILED + 1))
        printf '✗ %s\n' "$label"
    fi
}

static_checks() {
    check 'Python 3.15+ with GIL in .venv' \
        "$PY" -c 'import sys; assert sys.version_info >= (3, 15) and sys._is_gil_enabled()'

    check 'Daemon process GPU/DRM/GL library isolation' \
        bash -c '"$1" -B -s -S -X utf8 "$2/dusky_main.py" --config "$3" --check-cpu-isolation >/dev/null' _ "$PY" "$APP_DIR" "$CONFIG"

    check 'Isolated speech.cpp Vulkan and CPU binaries executable' \
        bash -c 'test -x "$1/native/vulkan/speech" && test -x "$1/native/cpu/speech"' _ "$APP_DIR"

    check 'RE-USE F32 GGUF model(s) match pinned SHA-256' \
        "$PY" - "$CONFIG" "$REUSE_SHA" "$LAUGHTER_SHA" <<'PYSHA'
import hashlib
import json
import sys
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
models_dir = Path(cfg.get("models_dir", "~/.local/share/dusky_enhance/models")).expanduser()

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()

base = models_dir / "NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf"
assert base.is_file(), f"missing base model: {base}"
assert sha256_file(base) == sys.argv[2], f"SHA-256 mismatch for {base}"

laughter = models_dir / "NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf"
if laughter.is_file():
    assert sha256_file(laughter) == sys.argv[3], f"SHA-256 mismatch for {laughter}"
PYSHA

    check 'Direct RE-USE CPU worker self-test (protocol v4 round-trip)' \
        "$PY" - "$PY" "$APP_DIR" "$CONFIG" <<'PYCPU'
import json
import os
import subprocess
import sys

py_bin, app_dir, cfg_path = sys.argv[1], sys.argv[2], sys.argv[3]
env = dict(os.environ, DUSKY_ENHANCE_APP_DIR=app_dir)
out = subprocess.check_output(
    [py_bin, "-B", "-s", "-S", "-X", "utf8", f"{app_dir}/dusky_main.py", "--config", cfg_path, "--self-test", "cpu"],
    env=env,
    text=True,
    encoding="utf-8",
)
rep = json.loads(out.strip().splitlines()[-1])
assert rep.get("ok") is True, rep
assert str(rep.get("backend", "")).casefold().startswith("cpu"), rep
assert rep.get("protocol") == 4, rep
assert rep.get("output_samples") == rep.get("input_samples") and rep["output_samples"] > 0, rep
PYCPU

    if "$PY" - "$APP_DIR" "$CONFIG" <<'PYHASGPU'
import json
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from dusky_hardware import resolve_worker_target

cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
eff, gpu, _icds, _reason = resolve_worker_target(cfg)
sys.exit(0 if eff == "gpu" and gpu is not None else 1)
PYHASGPU
    then
        check 'Direct RE-USE Vulkan GPU worker self-test (scoped ICD round-trip)' \
            "$PY" - "$PY" "$APP_DIR" "$CONFIG" <<'PYGPU'
import json
import os
import subprocess
import sys

py_bin, app_dir, cfg_path = sys.argv[1], sys.argv[2], sys.argv[3]
env = dict(os.environ, DUSKY_ENHANCE_APP_DIR=app_dir)
out = subprocess.check_output(
    [py_bin, "-B", "-s", "-S", "-X", "utf8", f"{app_dir}/dusky_main.py", "--config", cfg_path, "--self-test", "gpu"],
    env=env,
    text=True,
    encoding="utf-8",
)
rep = json.loads(out.strip().splitlines()[-1])
assert rep.get("ok") is True, rep
assert str(rep.get("backend", "")).casefold().startswith("vulkan"), rep
assert rep.get("protocol") == 4, rep
assert rep.get("output_samples") == rep.get("input_samples") and rep["output_samples"] > 0, rep
PYGPU
    fi

    check 'Passive GPU discovery (--gpus --json)' \
        "$PY" - "$CLI" <<'PYGPUS'
import json
import subprocess
import sys

out = subprocess.check_output([sys.argv[1], "--gpus", "--json"], text=True, encoding="utf-8")
data = json.loads(out)
assert data.get("ok") is True and isinstance(data.get("gpus"), list), data
PYGPUS

    check 'Passive status check (never spawns daemon)' \
        "$PY" - "$CLI" <<'PYSTATUS'
import json
import os
import subprocess
import sys
from pathlib import Path

rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "dusky_enhance"
was_socket = (rt / "control.sock").exists()
out = subprocess.check_output([sys.argv[1], "--status", "--json"], text=True, encoding="utf-8")
data = json.loads(out)
assert data.get("ok") is True, data
if not was_socket:
    assert data.get("running") is False and data.get("pid") is None, data
PYSTATUS

    check 'TUI schema (tui_enhance.py) valid under host python3' \
        python3 - "$APP_DIR" "$CONFIG" <<'PYTUI'
import importlib.util
import os
import sys
from pathlib import Path

os.environ["DUSKY_ENHANCE_APP_DIR"] = sys.argv[1]
os.environ["DUSKY_ENHANCE_CONFIG"] = sys.argv[2]
tui_path = Path(sys.argv[1]) / "tui_enhance.py"
assert tui_path.is_file(), f"missing {tui_path}"
spec = importlib.util.spec_from_file_location("tui_enhance", tui_path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
assert mod.ENGINE_TYPE == "json", mod.ENGINE_TYPE
assert len(mod.TABS) == 4, mod.TABS
assert len(mod.SCHEMA[0]) >= 5 and len(mod.SCHEMA[1]) >= 5, mod.SCHEMA
PYTUI
}

live_checks() {
    WORK_TMP=$(mktemp -d "${TMPDIR:-/tmp}/dusky_enhance_verify.XXXXXX")

    local mono_in="$WORK_TMP/noisy_mono_16k.wav"
    local mono_out="$WORK_TMP/clean_mono_16k.flac"
    local stereo_in="$WORK_TMP/noisy_stereo_44k.wav"
    local stereo_out="$WORK_TMP/clean_stereo_44k.flac"
    local video_in="$WORK_TMP/clip_in.mp4"
    local video_out="$WORK_TMP/clip_out.mp4"

    # Synthesize deterministic 3s 16 kHz noisy mono test audio and 2s 44.1 kHz stereo audio.
    "$PY" - "$mono_in" "$stereo_in" <<'PYGEN'
import math
import random
import struct
import sys
import wave

def write_mono_noisy(path: str) -> None:
    sr = 16000
    n = sr * 3
    rng = random.Random(2026)
    buf = bytearray(n * 2)
    for i in range(n):
        t = i / sr
        noise = rng.uniform(-0.08, 0.08)
        sig = 0.0
        if 1.0 <= t <= 2.0:
            env = math.sin(math.pi * (t - 1.0))
            f0 = 155.0 + 25.0 * math.sin(2.0 * math.pi * 3.0 * t)
            sig = env * (
                0.35 * math.sin(2.0 * math.pi * f0 * t)
                + 0.20 * math.sin(2.0 * math.pi * 2.0 * f0 * t)
                + 0.12 * math.sin(2.0 * math.pi * 3.0 * f0 * t)
            )
        sample = max(-1.0, min(1.0, sig + noise))
        struct.pack_into("<h", buf, i * 2, int(round(sample * 32767.0)))
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.take_bytes())

def write_stereo_noisy(path: str) -> None:
    sr = 44100
    n = sr * 2
    rng = random.Random(77)
    buf = bytearray(n * 4)
    for i in range(n):
        t = i / sr
        left = 0.25 * math.sin(2.0 * math.pi * 220.0 * t) + rng.uniform(-0.05, 0.05)
        right = 0.25 * math.sin(2.0 * math.pi * 330.0 * t) + rng.uniform(-0.05, 0.05)
        struct.pack_into(
            "<hh",
            buf,
            i * 4,
            int(round(max(-1.0, min(1.0, left)) * 32767.0)),
            int(round(max(-1.0, min(1.0, right)) * 32767.0)),
        )
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.take_bytes())

write_mono_noisy(sys.argv[1])
write_stereo_noisy(sys.argv[2])
PYGEN

    check 'Live daemon mono 16 kHz enhancement + objective noise-floor reduction' \
        "$PY" - "$CLI" "$mono_in" "$mono_out" <<'PYMONO'
import array
import json
import math
import subprocess
import sys
from pathlib import Path

cli, src, dst = sys.argv[1], sys.argv[2], sys.argv[3]
out = subprocess.check_output(
    [cli, src, "-o", dst, "--wait", "--json", "--no-notify", "--overwrite"],
    text=True,
    encoding="utf-8",
)
rep = json.loads(out)
assert rep.get("ok") is True and rep.get("succeeded") == 1, rep
assert Path(dst).is_file(), f"missing output {dst}"

def decode_s16(path: str) -> array.array:
    raw = subprocess.check_output(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path, "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]
    )
    arr = array.array("h")
    arr.frombytes(raw)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr

in_s = decode_s16(src)
out_s = decode_s16(dst)
assert len(out_s) == len(in_s), f"sample count mismatch: {len(out_s)} != {len(in_s)}"

def rms(samples: array.array, start_idx: int, end_idx: int) -> float:
    seg = samples[start_idx:end_idx]
    return math.sqrt(sum(x * x for x in seg) / len(seg))

# Measure quiet noise-only segments (0.15s..0.85s and 2.15s..2.85s)
in_noise = 0.5 * (rms(in_s, 2400, 13600) + rms(in_s, 34400, 45600))
out_noise = 0.5 * (rms(out_s, 2400, 13600) + rms(out_s, 34400, 45600))
assert in_noise > 100.0, f"unexpectedly quiet input noise floor: {in_noise}"
assert out_noise < in_noise * 0.7, f"expected noise reduction: in={in_noise:.1f}, out={out_noise:.1f}"
PYMONO

    check 'Live daemon stereo 44.1 kHz channel preservation + duration parity' \
        "$PY" - "$CLI" "$stereo_in" "$stereo_out" <<'PYSTEREO'
import json
import subprocess
import sys
from pathlib import Path

cli, src, dst = sys.argv[1], sys.argv[2], sys.argv[3]
out = subprocess.check_output(
    [cli, src, "-o", dst, "--preserve-channels", "--wait", "--json", "--no-notify", "--overwrite"],
    text=True,
    encoding="utf-8",
)
rep = json.loads(out)
assert rep.get("ok") is True and rep.get("succeeded") == 1, rep
assert Path(dst).is_file(), f"missing output {dst}"

probe = json.loads(
    subprocess.check_output(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", dst],
        text=True,
        encoding="utf-8",
    )
)
astreams = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
assert len(astreams) == 1, probe
assert int(astreams[0]["channels"]) == 2, astreams[0]
assert int(astreams[0]["sample_rate"]) == 44100, astreams[0]
dur = float(astreams[0].get("duration") or 0.0)
assert abs(dur - 2.0) < 0.05, f"unexpected stereo duration: {dur}"
PYSTEREO

    check 'Live daemon video .mp4 remux (-c:v copy bit-identical video stream)' \
        "$PY" - "$CLI" "$mono_in" "$video_in" "$video_out" <<'PYVIDEO'
import json
import subprocess
import sys
from pathlib import Path

cli, audio_src, vid_in, vid_out = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
subprocess.run(
    [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=2",
        "-i", audio_src,
        "-t", "2",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "128k",
        vid_in,
    ],
    check=True,
)

out = subprocess.check_output(
    [cli, vid_in, "-o", vid_out, "--wait", "--json", "--no-notify", "--overwrite"],
    text=True,
    encoding="utf-8",
)
rep = json.loads(out)
assert rep.get("ok") is True and rep.get("succeeded") == 1, rep
assert Path(vid_out).is_file(), f"missing video output {vid_out}"

def video_stream_md5(path: str) -> str:
    return subprocess.check_output(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path, "-map", "0:v:0", "-c", "copy", "-f", "md5", "-"],
        text=True,
        encoding="utf-8",
    ).strip()

assert video_stream_md5(vid_in) == video_stream_md5(vid_out), "video stream was re-encoded instead of stream-copied"
probe = json.loads(
    subprocess.check_output(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", vid_out],
        text=True,
        encoding="utf-8",
    )
)
codecs = {s.get("codec_type"): s.get("codec_name") for s in probe.get("streams", [])}
assert codecs.get("video") == "h264" and codecs.get("audio") == "aac", codecs
PYVIDEO

    local idle_timeout status_json daemon_pid worker_pid used_dgpu
    idle_timeout=$("$PY" -c 'import json, sys; print(int(json.loads(open(sys.argv[1], encoding="utf-8").read()).get("idle_timeout_seconds", 30)))' "$CONFIG")

    if (( idle_timeout > 0 )); then
        status_json=$("$CLI" --status --json)
        daemon_pid=$("$PY" -c 'import json, sys; print(json.load(sys.stdin).get("pid") or "")' <<< "$status_json")
        worker_pid=$("$PY" -c 'import json, sys; print(json.load(sys.stdin).get("worker_pid") or "")' <<< "$status_json")
        used_dgpu=$("$PY" - "$APP_DIR" "$status_json" <<'PYDGPU'
import json
import sys

sys.path.insert(0, sys.argv[1])
from dusky_hardware import detect_gpus

st = json.loads(sys.argv[2])
pci = st.get("resolved_gpu") or ""
if st.get("backend") == "vulkan" and pci:
    for g in detect_gpus():
        if g["pci_id"] == pci and g["device_type"] == "gpu":
            print(pci)
            break
PYDGPU
)

        check 'Warm worker retained during grace period' \
            "$PY" -c '
import json, sys
s = json.load(sys.stdin)
assert s.get("state") == "idle" and s.get("worker_pid") and s.get("grace_remaining_seconds", 0) > 0, s
' <<< "$status_json"

        check 'Explicit --unload evicts worker and stops daemon' \
            "$PY" - "$CLI" "$daemon_pid" "$worker_pid" <<'PYUNLOAD'
import json
import subprocess
import sys
import time
from pathlib import Path

cli, daemon_str, worker_str = sys.argv[1], sys.argv[2], sys.argv[3]
out = subprocess.check_output([cli, "--unload", "--json"], text=True, encoding="utf-8")
assert json.loads(out).get("ok") is True, out
deadline = time.monotonic() + 10.0
while time.monotonic() < deadline:
    st = json.loads(subprocess.check_output([cli, "--status", "--json"], text=True, encoding="utf-8"))
    daemon_gone = not daemon_str or not Path(f"/proc/{daemon_str}").exists()
    worker_gone = not worker_str or not Path(f"/proc/{worker_str}").exists()
    if st.get("running") is False and daemon_gone and worker_gone:
        sys.exit(0)
    time.sleep(0.1)
raise AssertionError("Worker or daemon remained alive after --unload")
PYUNLOAD

        if [[ -n "$used_dgpu" && -r "/sys/bus/pci/devices/$used_dgpu/power/runtime_status" ]]; then
            local d3_ok=0 pstate=""
            for _ in {1..50}; do
                pstate=$(<"/sys/bus/pci/devices/$used_dgpu/power/runtime_status")
                if [[ "$pstate" == "suspended" ]]; then
                    d3_ok=1
                    break
                fi
                sleep 0.5
            done
            if (( d3_ok )); then
                PASSED=$((PASSED + 1))
                printf '✓ Discrete GPU %s returned to PCI D3 suspended after --unload\n' "$used_dgpu"
            else
                printf '! Discrete GPU %s remained %s after 25s (may be held active externally or desktop card without D3)\n' "$used_dgpu" "$pstate"
            fi
        fi
    fi
}

case "${1:-static}" in
    static) static_checks ;;
    live) live_checks ;;
    all) static_checks; live_checks ;;
    -h|--help) printf 'Usage: dusky_enhance_verify [static|live|all]\n'; exit 0 ;;
    *) printf 'Usage: dusky_enhance_verify [static|live|all]\n' >&2; exit 2 ;;
esac

printf '%d passed · %d failed\n' "$PASSED" "$FAILED"
[[ $FAILED -eq 0 ]]
