#!/usr/bin/env bash
# Non-destructive live smoke check for Dusky Waves on Wayland / Hyprland.
# Never toggles the user's visualizer, never mutates config.json, and never
# alters systemd or Hyprland state.

set -uo pipefail

PASS=0
SKIP=0
FAIL=0

pass() { printf '[PASS] %s\n' "$1"; PASS=$((PASS + 1)); }
skip() { printf '[SKIP] %s\n' "$1"; SKIP=$((SKIP + 1)); }
fail() { printf '[FAIL] %s\n' "$1"; FAIL=$((FAIL + 1)); }

resolve_binary() {
    if [[ $# -ge 1 && -n "$1" ]]; then
        printf '%s\n' "$1"
        return 0
    fi
    if [[ -x "${HOME}/.local/bin/dusky_waves" ]]; then
        printf '%s\n' "${HOME}/.local/bin/dusky_waves"
        return 0
    fi
    if command -v dusky_waves >/dev/null 2>&1; then
        command -v dusky_waves
        return 0
    fi
    for candidate in \
        "/tmp/dusky_waves-target/release/dusky_waves" \
        "/tmp/dusky_waves-target/debug/dusky_waves"; do
        if [[ -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

BIN="$(resolve_binary "${1:-}" || true)"
if [[ -z "$BIN" || ! -x "$BIN" ]]; then
    fail "dusky_waves binary not found (checked ~/.local/bin/dusky_waves, PATH, /tmp/dusky_waves-target)"
    printf 'Summary: %d passed, %d skipped, %d failed\n' "$PASS" "$SKIP" "$FAIL"
    exit 1
fi
pass "binary executable: $BIN"

# 1. --version
ver_out="$(timeout 5 "$BIN" --version 2>&1)"
ver_rc=$?
if [[ $ver_rc -eq 0 && "$ver_out" =~ ^dusky_waves[[:space:]]+[0-9]+\.[0-9]+\.[0-9]+ ]]; then
    pass "--version: $ver_out"
else
    fail "--version failed (rc=$ver_rc):$ver_out"
fi

# 2. --help
help_out="$(timeout 5 "$BIN" --help 2>&1)"
help_rc=$?
if [[ $help_rc -eq 0 && "$help_out" == *"dusky_waves"* && "$help_out" == *"Wayland/Hyprland"* ]]; then
    pass "--help succeeded"
else
    fail "--help failed (rc=$help_rc)"
fi

# 3. --config (read-only path resolution)
cfg_out="$(timeout 5 "$BIN" --config 2>&1)"
cfg_rc=$?
if [[ $cfg_rc -eq 0 && "$cfg_out" == *"config.json"* ]]; then
    pass "--config: $cfg_out"
else
    fail "--config failed (rc=$cfg_rc):$cfg_out"
fi

# 4. Unknown flag rejection (exit 2)
timeout 5 "$BIN" --unknown-smoke-flag >/dev/null 2>&1
bad_rc=$?
if [[ $bad_rc -eq 2 ]]; then
    pass "unknown argument rejected with exit code 2"
else
    fail "unknown argument returned exit code $bad_rc (expected 2)"
fi

# 5. Runtime audio dependency check
if command -v cava >/dev/null 2>&1; then
    pass "cava present in PATH ($(command -v cava))"
else
    skip "cava not found in PATH (audio capture will stay idle)"
fi

# 6. systemd --user service state (read-only)
if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    svc_load="$(systemctl --user show -p LoadState --value dusky_waves.service 2>/dev/null || true)"
    svc_active="$(systemctl --user show -p ActiveState --value dusky_waves.service 2>/dev/null || true)"
    svc_enabled="$(systemctl --user show -p UnitFileState --value dusky_waves.service 2>/dev/null || true)"
    if [[ "$svc_active" == "failed" ]]; then
        fail "dusky_waves.service is in failed state (load=$svc_load enabled=$svc_enabled)"
    elif [[ "$svc_load" == "loaded" ]]; then
        pass "dusky_waves.service loaded (active=$svc_active enabled=$svc_enabled)"
    else
        skip "dusky_waves.service not yet installed (load=${svc_load:-unknown})"
    fi
else
    skip "systemd --user session unavailable"
fi

# 7. Control socket & read-only status query (single Python parse)
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
SOCK_PATH="${RUNTIME_DIR}/dusky_waves.sock"
DAEMON_ENABLED=""
DAEMON_HAS_OUTPUTS="0"
DAEMON_RENDERER=""
DAEMON_GPU_ADAPTER=""

if [[ -S "$SOCK_PATH" ]]; then
    pass "control socket present: $SOCK_PATH"
    status_err_file="$(mktemp)"
    status_out="$(timeout 5 "$BIN" status 2>"$status_err_file")"
    status_rc=$?
    status_err="$(<"$status_err_file")"
    rm -f "$status_err_file"
    if [[ $status_rc -eq 0 ]]; then
        parsed_status="$(python3 - "$status_out" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
required = {
    "enabled",
    "overlay",
    "style",
    "position",
    "bars",
    "fps",
    "renderer",
    "gpu_adapter",
    "outputs",
    "cava_running",
}
missing = required - set(data.keys())
if missing:
    raise SystemExit(f"missing keys: {sorted(missing)}")
adapter = data["gpu_adapter"] if data["gpu_adapter"] else "none"
print(
    f"{'1' if data['enabled'] else '0'}\t"
    f"{'1' if data['outputs'] else '0'}\t"
    f"{data['renderer']}\t"
    f"{adapter}"
)
PY
)"
        if [[ $? -eq 0 && -n "$parsed_status" ]]; then
            IFS=$'\t' read -r DAEMON_ENABLED DAEMON_HAS_OUTPUTS DAEMON_RENDERER DAEMON_GPU_ADAPTER <<< "$parsed_status"
            pass "status IPC valid JSON: $status_out"
            pass "active renderer=${DAEMON_RENDERER} gpu_adapter=${DAEMON_GPU_ADAPTER}"
        else
            fail "status IPC returned malformed JSON: $status_out"
        fi
    else
        fail "socket exists at $SOCK_PATH but 'dusky_waves status' failed (rc=$status_rc): ${status_err:-$status_out}"
    fi
else
    skip "daemon not running (no control socket at $SOCK_PATH); skipping live status query"
fi

# 8. Read-only Hyprland layer-shell sanity check
if [[ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]] && command -v hyprctl >/dev/null 2>&1; then
    layers_json="$(timeout 5 hyprctl -j layers 2>&1)"
    layers_rc=$?
    if [[ $layers_rc -ne 0 ]]; then
        fail "hyprctl -j layers failed (rc=$layers_rc)"
    else
        pass "Hyprland layer-shell query succeeded"
        if [[ "$DAEMON_ENABLED" == "1" && "$DAEMON_HAS_OUTPUTS" == "1" ]]; then
            if printf '%s' "$layers_json" | grep -q '"dusky-waves"'; then
                pass "active dusky-waves layer surface visible in Hyprland"
            else
                fail "daemon reports enabled with outputs, but 'dusky-waves' namespace not found in hyprctl layers"
            fi
        else
            skip "dusky-waves not actively rendering; skipped active layer namespace assertion"
        fi
    fi
else
    skip "not in an active Hyprland session (or hyprctl missing); skipped layer-shell check"
fi

# 9. Read-only GPU runtime PM check (never probes DRM connectors or wakes suspended dGPUs)
dgpu_reported=0
for card_dir in /sys/class/drm/card[0-9]*; do
    card_name="${card_dir##*/}"
    [[ "$card_name" =~ ^card[0-9]+$ ]] || continue
    dev_dir="${card_dir}/device"
    [[ -r "${dev_dir}/vendor" && -r "${dev_dir}/power/runtime_status" ]] || continue
    vendor="$(<"${dev_dir}/vendor")"
    pm_state="$(<"${dev_dir}/power/runtime_status")"
    boot_vga="0"
    [[ -r "${dev_dir}/boot_vga" ]] && boot_vga="$(<"${dev_dir}/boot_vga")"
    driver="unknown"
    if [[ -L "${dev_dir}/driver" ]]; then
        drv_target="$(readlink -f "${dev_dir}/driver" 2>/dev/null || true)"
        [[ -n "$drv_target" ]] && driver="${drv_target##*/}"
    fi
    if [[ "$boot_vga" == "0" ]]; then
        pass "secondary GPU ${card_name} (vendor=${vendor} driver=${driver}) runtime_status=${pm_state}"
        dgpu_reported=$((dgpu_reported + 1))
    fi
done
if [[ $dgpu_reported -eq 0 ]]; then
    skip "no secondary/dGPU DRM runtime PM node detected"
fi

printf 'Summary: %d passed, %d skipped, %d failed\n' "$PASS" "$SKIP" "$FAIL"
[[ $FAIL -eq 0 ]]
