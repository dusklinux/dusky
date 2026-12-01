# Dusky Granite STT

Local, clipboard-only English dictation for Arch Linux (Wayland/Hyprland) powered
by **IBM Granite Speech 5.0 470M TurboCTC** (`Q4_K_M` GGUF) over a unified native
C++ Vulkan/CPU worker (`transcribe.cpp` v0.5.2).

Press your hotkey to record; press again to stop. Dusky captures natively from
PipeWire, transcribes locally with native punctuation and capitalization, saves
the transcript, copies it to the Wayland clipboard via `wl-copy`, and sends a
desktop notification. It never types, pastes, or injects keystrokes.

## Architecture

* **Single model only:** `granite-speech-5.0-470m-turboctc-Q4_K_M.gguf` (~279 MB,
  October 2026 punctuated/capitalized release, pinned and verified by SHA-256
  `959646de88d43100a82459da1c0c9d3a2b1a7536b54338b9c4fc9535bdb30970`).
* **Unified native worker (`dusky_worker`):** Compiled C++17 binary linked
  against shared `libtranscribe.so` with dynamic `ggml` backend modules
  (`libggml-vulkan` + all x86-64 `libggml-cpu` ISA variants). Supports both
  2 GiB VRAM discrete Vulkan GPUs and pure CPU execution from one installation
  with zero Python ML packages.
* **Hybrid laptop D3 sleep friendly:**
  * Capture (`dusky_main.py`), control (`dusky_trigger.py`), and passive hardware
    probing (`dusky_hardware.py`) never load Vulkan/CUDA libraries or invoke
    active GPU tools.
  * The native Rust GTK4 layer-shell pill (`dusky_rec_indicator`, namespace
    `dusky_stt`) forces Wayland GL with Mesa EGL and `DRI_PRIME` pinned to the
    primary iGPU so GTK4 never probes the NVIDIA Vulkan ICD.
  * In `cpu` mode, `dusky_worker` passes `TRANSCRIBE_BACKEND_MASK_CPU` to
    `transcribe_init_backends_ex()`, so `libggml-vulkan` is never loaded.
  * In `auto` mode, `dusky_hardware.py` passively inspects sysfs PCI/DRM state,
    `AQ_DRM_DEVICES`, connected displays, and `pci.ids` without waking sleeping
    dGPUs: it selects the currently active display/compositor GPU and scopes
    `VK_DRIVER_FILES` in the worker environment so `libvulkan` never probes or
    wakes a D3-suspended dGPU. You can also pin any detected GPU explicitly
    (`dusky_trigger --device ...` or `dusky_trigger --tui`).
  * `dusky_worker` starts only after PipeWire delivers audio, chunks long audio
    on 120 ms quiet/minimum-energy boundaries within the model's effective input
    limit (max 30 s per chunk) to stay comfortably inside 2 GiB VRAM, and falls
    back cleanly to CPU if Vulkan initialization or inference fails.
* **30-second warm grace period + complete VRAM eviction:**
  * On-demand self-exiting daemon with no systemd service.
  * After each job finishes, the warm `dusky_worker` stays loaded in VRAM (or
    RAM in CPU mode) for `idle_timeout_seconds` (default **30 s**) so
    back-to-back dictations run immediately with zero reload latency. Any new
    capture or `--file` job resets the countdown; `--status` never resets it.
  * When the grace timer expires (or immediately on `--unload`, `--kill`, or an
    idle `--backend` switch), the daemon shuts down and reaps `dusky_worker`
    and exits itself, releasing every Vulkan/DRM handle so a sleeping dGPU
    cleanly returns to PCI D3 `suspended`.
  * Kernel parent-death protection (`PR_SET_PDEATHSIG`) plus a socket-hangup
    watchdog ensure `dusky_worker` never orphans a GPU context if the daemon
    dies unexpectedly.
* **Silence normalization:** Granite's `<|nospeech|>` control token is stripped
  automatically; silent recordings return empty text and leave the existing
  clipboard untouched.
* **Zero third-party Python dependencies:** `dusky_main.py`, `dusky_trigger.py`,
  `dusky_hardware.py`, and `dusky_installer.py` run purely on Python 3.15+
  stdlib inside a relocatable `uv` `.venv`.

## Requirements

Arch Linux (rolling), Linux 7.3+, systemd 262+, GIL-enabled Python 3.15+,
Wayland + Hyprland, PipeWire (`pw-record`), `ffmpeg`, `wl-clipboard`,
`libnotify`, `uv`, `gtk4`, `gtk4-layer-shell`, `rust`, `pkgconf`, `cmake`,
`ninja`, `vulkan-headers`, `spirv-headers`, `shaderc`, `vulkan-icd-loader`, and `curl`.

## Install

Run from the `dusky_granite` source directory inside your Hyprland Wayland
session:

```bash
python3 dusky_installer.py
# Unattended (keeps existing backend preference, otherwise auto):
python3 dusky_installer.py --yes
# Fully offline using preinstalled packages and cached artifacts:
python3 dusky_installer.py --yes --offline
```

Key installer flags:

- `--backend {auto,gpu,cpu}` — select execution mode (`auto` prefers a verified
  Vulkan GPU and falls back cleanly to CPU).
- `--gpu-device ID` — pin a specific Vulkan device by PCI bus ID, UUID, name,
  or ordinal index (`auto` clears a previous pin).
- `--model-path PATH` — use a pre-downloaded Granite `Q4_K_M` GGUF (verified
  against the pinned SHA-256).
- `--transcribe-src PATH` — use a local `transcribe.cpp` v0.5.2 directory or
  `.tar.gz` archive.
- `--input-device TARGET` — PipeWire source node name or serial (`auto` follows
  the default microphone).
- `--idle-timeout SECONDS` — warm grace duration before eviction (default `30`;
  `0` evicts immediately after each take).
- `--skip-pacman`, `--offline`, `--verbose`, `--yes`, `--uninstall`.

## Paths & Offline ISO Caching

All user-owned paths use underscores and resolve XDG directories dynamically:

- Application directory: `~/contained_apps/uv/dusky_stt/` (override with
  `DUSKY_APP_DIR`) containing `.venv/`, `dusky_worker`,
`native/lib/`,`dusky_rec_indicator`, `config.json` (schema v4), and
`manifest.json`.
- Launchers: `~/.local/bin/dusky_trigger` and `~/.local/bin/dusky_verify`.
- Model file:
`~/.local/share/dusky_stt/models/granite-speech-5.0-470m-turboctc-Q4_K_M.gguf`.
- Build/source caches (retained across installs; `~/.cache/uv` is never
touched):`~/.cache/dusky_stt/` (`transcribe_cpp_v0.5.2.tar.gz`, extracted
source,
  CMake/Ninja build directories, and `rust_target/`).
- Runtime sockets & locks: `$XDG_RUNTIME_DIR/dusky_stt/`
(`control.sock`,`launch.lock`, `instance.lock`).
- State & outputs: `~/.local/state/dusky_stt/`
(`transcripts/capture_*.txt`,`jobs/*.json`, `runtime.log`, `install.log`, and
auto-unlinked `audio_*`
  capture spools).

## Use

```bash
dusky_trigger                  # Record / stop, transcribe, and copy
dusky_trigger --start          # Start recording
dusky_trigger --pause          # Pause / resume recording
dusky_trigger --stop           # Stop capture (or cancel during processing)
dusky_trigger --file clip.m4a --wait
dusky_trigger --gpus           # List detected GPUs, D3 state, and active auto pick
dusky_trigger --device 01:00.0 # Switch target GPU (auto / cpu / gpu / PCI ID / vendor)
dusky_trigger --tui            # Open interactive GPU/config TUI (tui_granite.py)
dusky_trigger --status         # Passive state + dGPU power status (never spawns daemon)
dusky_trigger --reload         # Apply config.json edits on live idle daemon
dusky_trigger --unload         # Immediately evict worker from VRAM/RAM and exit daemon
dusky_trigger --backend auto   # Switch backend while idle (auto clears pinned GPU)
dusky_trigger --kill           # Cancel and stop the active daemon
dusky_trigger --logs           # Follow runtime.log
dusky_verify                   # Static integrity & self-test checks
dusky_verify live              # 3-second mic capture + warm grace + eviction check
```

Hyprland keybind:

```
bind = SUPER, I, exec, dusky_trigger
```

## Testing

```bash
~/contained_apps/uv/dusky_stt/.venv/bin/python -m unittest discover -s tests -v
~/contained_apps/uv/dusky_stt/.venv/bin/python tests/stress_stt.py ~/contained_apps/uv/dusky_stt SPEECH.wav
~/contained_apps/uv/dusky_stt/.venv/bin/python tests/stress_microphone.py ~/contained_apps/uv/dusky_stt SPEECH.wav
~/contained_apps/uv/dusky_stt/.venv/bin/python tests/stress_backend.py ~/contained_apps/uv/dusky_stt SPEECH.wav
```
