#!/usr/bin/env bash
# Static checks never start recording. `live` explicitly records three seconds,
# checks warm grace residency, and verifies clean worker eviction on --unload.
set -uo pipefail

APP_DIR="${DUSKY_APP_DIR:-$HOME/contained_apps/uv/dusky_stt}"
CONFIG="${DUSKY_CONFIG:-$APP_DIR/config.json}"
TRIGGER="${DUSKY_TRIGGER:-$HOME/.local/bin/dusky_trigger}"
PY="$APP_DIR/.venv/bin/python"
WORKER="$APP_DIR/dusky_worker"
EXPECTED_SHA="959646de88d43100a82459da1c0c9d3a2b1a7536b54338b9c4fc9535bdb30970"

PASSED=0
FAILED=0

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
    check 'Python 3.15+ with GIL' \
        "$PY" -c 'import sys; assert sys.version_info >= (3,15) and sys._is_gil_enabled()'

    check 'Capture process GPU-library isolation' \
        "$PY" "$APP_DIR/dusky_main.py" --config "$CONFIG" --check-cpu-isolation

    check 'Native dusky_worker and shared libraries installed' \
        bash -c 'test -x "$1" && test -e "$2/native/lib/libtranscribe.so" && ls "$2"/native/lib/libggml*.so* >/dev/null 2>&1' _ "$WORKER" "$APP_DIR"

    check 'Granite Q4_K_M GGUF matches pinned SHA-256' \
        "$PY" -c '
import hashlib, json, sys
from pathlib import Path
p = Path(json.loads(Path(sys.argv[1]).read_text())["model_path"])
assert p.is_file(), f"missing model: {p}"
h = hashlib.sha256()
with p.open("rb") as f:
    while chunk := f.read(1 << 20):
        h.update(chunk)
assert h.hexdigest() == sys.argv[2], h.hexdigest()
' "$CONFIG" "$EXPECTED_SHA"

    check 'Granite CPU self-test (silence -> empty)' \
        "$PY" -c '
import json, subprocess, sys
out = subprocess.check_output([sys.argv[1], "--config", sys.argv[2], "--backend", "cpu", "--self-test"], text=True)
rep = json.loads(out.strip().splitlines()[-1])
assert rep.get("ok") is True and str(rep.get("backend", "")).casefold().startswith("cpu"), rep
' "$WORKER" "$CONFIG"

    if "$PY" -c '
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from dusky_hardware import resolve_worker_target
cfg = json.loads(Path(sys.argv[2]).read_text())
eff, _gpu, _vk, _ = resolve_worker_target(cfg)
sys.exit(0 if eff == "gpu" else 1)
' "$APP_DIR" "$CONFIG"; then
        check 'Granite Vulkan GPU self-test (active/pinned target -> empty silence)' \
            "$PY" -c '
import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from dusky_hardware import resolve_worker_target
cfg = json.loads(Path(sys.argv[3]).read_text())
eff, gpu, vk_files, _ = resolve_worker_target(cfg)
cmd = [sys.argv[2], "--config", sys.argv[3], "--backend", "gpu", "--self-test"]
if gpu and gpu.get("pci_id"):
    cmd.extend(["--gpu-device", gpu["pci_id"]])
env = dict(os.environ)
env.pop("VK_ICD_FILENAMES", None)
if vk_files:
    env["VK_DRIVER_FILES"] = vk_files
out = subprocess.check_output(cmd, env=env, text=True)
rep = json.loads(out.strip().splitlines()[-1])
assert rep.get("ok") is True and str(rep.get("backend", "")).casefold().startswith("vulkan"), rep
' "$APP_DIR" "$WORKER" "$CONFIG"
    fi

    check 'Native Rust UI (dusky_rec_indicator) installed' \
        test -x "$APP_DIR/dusky_rec_indicator"

    check 'Passive GPU discovery (--gpus --json)' \
        "$TRIGGER" --gpus --json

    check 'Granite TUI schema (tui_granite.py) valid' \
        python3 -c '
import importlib.util, os, sys
from pathlib import Path
os.environ.setdefault("DUSKY_CONFIG", sys.argv[2])
tui_path = Path(sys.argv[1]) / "tui_granite.py"
assert tui_path.is_file(), f"missing {tui_path}"
spec = importlib.util.spec_from_file_location("tui_granite", tui_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
assert mod.ENGINE_TYPE == "json" and len(mod.TABS) == 3 and len(mod.SCHEMA[0]) >= 5
' "$APP_DIR" "$CONFIG"

    check 'Passive status check (never spawns daemon)' \
        "$TRIGGER" --status --json
}

live_checks() {
    local response job result state_dir idle_timeout status_json daemon_pid worker_pid
    if ! response=$("$TRIGGER" --start --json); then
        FAILED=$((FAILED + 1))
        printf '✗ Capture start failed\n'
        return
    fi
    job=$("$PY" -c 'import json, sys; print(json.load(sys.stdin)["job"])' <<< "$response") || return 1
    state_dir=$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1]))["state_dir"])' "$CONFIG") || return 1
    idle_timeout=$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1])).get("idle_timeout_seconds", 30))' "$CONFIG") || return 1
    result="$state_dir/jobs/$job.json"

    sleep 3
    if ! "$TRIGGER" --stop >/dev/null; then
        FAILED=$((FAILED + 1))
        printf '✗ Capture stop failed\n'
        return
    fi

    local found=0
    for _ in {1..240}; do
        if [[ -f $result ]]; then
            found=1
            break
        fi
        sleep 0.5
    done
    if [[ $found -ne 1 ]]; then
        FAILED=$((FAILED + 1))
        printf '✗ Capture did not finalize\n'
        return
    fi

    check 'Exact microphone job succeeded' \
        "$PY" -c 'import json, sys; r = json.load(open(sys.argv[1])); assert r["ok"], r' "$result"

    if [[ $idle_timeout -gt 0 ]]; then
        status_json=$("$TRIGGER" --status --json)
        daemon_pid=$("$PY" -c 'import json, sys; s = json.load(sys.stdin); print(s.get("pid") or "")' <<< "$status_json")
        worker_pid=$("$PY" -c 'import json, sys; s = json.load(sys.stdin); print(s.get("worker_pid") or "")' <<< "$status_json")
        check 'Warm worker retained during grace period' \
            "$PY" -c '
import json, sys
s = json.load(sys.stdin)
assert s["state"] == "idle" and s.get("worker_pid") and s.get("grace_remaining_seconds", 0) > 0, s
' <<< "$status_json"

        check 'Explicit --unload evicts worker and stops daemon' \
            "$PY" -c '
import json, subprocess, sys, time
from pathlib import Path
trigger, daemon_str, worker_str = sys.argv[1], sys.argv[2], sys.argv[3]
out = subprocess.check_output([trigger, "--unload", "--json"], text=True)
assert json.loads(out).get("ok") is True, out
deadline = time.monotonic() + 10.0
while time.monotonic() < deadline:
    st = json.loads(subprocess.check_output([trigger, "--status", "--json"], text=True))
    daemon_gone = not daemon_str or not Path(f"/proc/{daemon_str}").exists()
    worker_gone = not worker_str or not Path(f"/proc/{worker_str}").exists()
    if st.get("running") is False and daemon_gone and worker_gone:
        sys.exit(0)
    time.sleep(0.1)
raise AssertionError("Worker or daemon remained alive after --unload")
' "$TRIGGER" "$daemon_pid" "$worker_pid"
    fi
}

case "${1:-static}" in
    static) static_checks ;;
    live) live_checks ;;
    all) static_checks; live_checks ;;
    -h|--help) printf 'Usage: dusky_verify [static|live|all]\n'; exit 0 ;;
    *) printf 'Usage: dusky_verify [static|live|all]\n' >&2; exit 2 ;;
esac

printf '%d passed · %d failed\n' "$PASSED" "$FAILED"
[[ $FAILED -eq 0 ]]
