# Dusky NemotronLabs RE-USE Speech Enhancement

Local universal speech enhancement for Arch Linux (Wayland/Hyprland) powered by
**NVIDIA NemotronLabs RE-USE** (`F32` GGUF, 9.6M parameters) running over
**`speech.cpp` v0.21.0** (`speech worker` protocol v4) with Vulkan GPU
acceleration, isolated CPU fallback, and hybrid laptop D3 sleep hygiene.

Removes background noise, reverberation, clipping, narrowband limits, codec
artifacts, and secondary speakers while preserving the primary speaker across
any language at 8–48 kHz.

## Architecture

* **Exact F32 GGUF weights (~38.5 MB each, zero quantization loss):**
  * `re-use` (`NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf`, default) — removes
    noise, reverb, and laughter.
  * `re-use-laughter` (`NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf`) —
    retains natural laughter while removing noise and reverb.
  * Peak Vulkan VRAM with default 5.0 s chunks is ~1.0 GiB at 16 kHz and
    ~2.2 GiB at 48 kHz — fitting comfortably inside 4 GiB GPUs such as the
    RTX 3050 Ti Mobile. Lower `chunk_size_in_seconds` to `2.5`–`3.0` s on
    tighter 2 GiB VRAM cards.
* **Hybrid laptop D3 sleep & `nvidia_icd.json_inactive` support:**
  * `dusky_hardware.py` inspects `/sys/bus/pci/devices`, `/sys/class/drm`,
    `pci.ids`, and both active (`*.json`) and inactive (`*_inactive`) Vulkan
    ICD manifests purely passively — never loading `libvulkan` or waking a
    suspended dGPU during `--status`, `--gpus`, or TUI launch.
  * When a discrete GPU uses an inactive system ICD such as
    `/usr/share/vulkan/icd.d/nvidia_icd.json_inactive`, the daemon stages an
    ephemeral `.json` manifest inside `$XDG_RUNTIME_DIR/dusky_enhance/vk_icd/`
    scoped strictly to that worker's `VK_DRIVER_FILES` without ever modifying
    `/usr/share/vulkan/icd.d/`.
  * `auto` mode prefers discrete Vulkan GPUs (waking them only for active jobs),
    falling back to integrated Vulkan GPUs and then to the isolated
    `native/cpu/speech` binary (zero Vulkan linkage).
  * After `idle_timeout_seconds` (default **30 s**), or immediately on
    `--unload` / `--kill`, the daemon closes `speech worker` cleanly, sweeps
    ephemeral ICD manifests, and exits completely so discrete GPUs return to
    PCI D3 `suspended`.
* **Audio, Multi-Channel & Video Pipeline (`dusky_media.py`):**
  * Supports all `ffmpeg`-readable audio and video containers.
  * Preserves multi-channel layouts by enhancing each channel independently
    (`channel_mode = "preserve"`), or downmixes to mono (`--mono`) for 2x
    faster stereo runs.
  * Clamps sample rates cleanly into 8–48 kHz and supports optional `--bwe HZ`
    bandwidth extension up to 48 kHz.
  * Video containers stream-copy video (`-c:v copy`), secondary audio tracks,
    subtitles, chapters, and audio `start_time` offsets while replacing only
    the primary audio track.
  * Atomic output commits via sibling temp files and `os.replace()`; in-place
    overwrites are refused and identical-stem batch collisions are
    automatically disambiguated.
* **Zero third-party Python dependencies:** Runs purely on GIL-enabled CPython
  3.15+ stdlib inside a relocatable `uv` `.venv`.

## Requirements

Arch Linux (rolling), Linux 7.3+, systemd 262+, Bash 5.3.20+, GIL-enabled
CPython 3.15+, Wayland + Hyprland, `ffmpeg`, `pipewire`, `wl-clipboard`,
`libnotify`, `mpv`, `uv`, `curl`, `unzip`, and `vulkan-icd-loader`.

## Install

Run from `~/user_scripts/tts_stt/dusky_nemotronlabs_speech_enhance`
(or any checkout path) inside your Wayland/Hyprland user session:

```bash
python3 dusky_installer.py
# Unattended install with recommended dGPU-first auto backend:
python3 dusky_installer.py --yes
# Fully offline ISO install using preinstalled packages and cached artifacts:
python3 dusky_installer.py --yes --offline
```

Key installer flags:

* `--backend {auto,gpu,cpu}` — select execution mode (`auto` prefers dGPU with
  fallback to iGPU then CPU).
* `--gpu-device TARGET` — pin a specific GPU by PCI BDF, `dgpu`, `igpu`,
  vendor, name, or ordinal (`auto` clears a previous pin).
* `--model {re-use,re-use-laughter}` — choose default model variant.
* `--skip-laughter` — install only the base `re-use` model (~38.5 MB).
* `--speech-vulkan-zip PATH` / `--speech-cpu-zip PATH` — use pre-downloaded
  `speech.cpp v0.21.0` archives (verified against pinned SHA-256).
* `--model-path PATH` / `--laughter-model-path PATH` — use local verified
GGUFs.
* `--idle-timeout SECONDS` — warm grace period before VRAM eviction (default
`30`).
* `--offline`, `--skip-pacman`, `--verbose`, `--yes`, `--uninstall`.

## Paths & Offline ISO Cache

All paths resolve dynamically via XDG environment variables (zero hardcoded
usernames or device IDs):

* Application directory: `~/contained_apps/uv/dusky_enhance/` (override:
  `DUSKY_ENHANCE_APP_DIR`) containing `.venv/`, `native/vulkan/`,
`native/cpu/`,
  Python modules, `config.json` (schema v1), and `manifest.json`.
* Entrypoints: `~/.local/bin/dusky_enhance`,
`~/.local/bin/dusky_enhance_verify`,
  and `~/.local/bin/dusky_enhance_tui`.
* Models (retained across reinstalls/uninstalls):
  `~/.local/share/dusky_enhance/models/`.
* Offline ISO archive cache: `~/.cache/dusky_enhance/`
  (`speech-0.21.0-linux-x64-vulkan.zip`, `speech-0.21.0-linux-x64-cpu.zip`).
* Runtime sockets, locks & ephemeral ICDs (`0700`):
  `$XDG_RUNTIME_DIR/dusky_enhance/` (`control.sock`, `launch.lock`,
  `instance.lock`, `vk_icd/`).
* State, logs, PCM spools, job receipts & default `--record` outputs:
  `/mnt/zram1/dusky_enhance/` when `/mnt/zram1` is mounted and writable
  (avoids SSD write amplification), falling back to
  `$XDG_STATE_HOME/dusky_enhance/` (`~/.local/state/dusky_enhance/`).

## Use

```bash
dusky_enhance clip.wav --wait                      # Enhance single file -> clip_enhanced.flac
dusky_enhance phone.wav --bwe 48000 -o wide.flac --wait
dusky_enhance meeting.mp4 --wait                   # Enhance audio, stream-copy video (-c:v copy)
dusky_enhance ./raw_audio -r -o ./clean --wait     # Recursive batch directory enhancement
dusky_enhance --model re-use-laughter talk.wav --wait
dusky_enhance --clipboard --play                   # Enhance file path(s) from Wayland clipboard
dusky_enhance --record --duration 5 --play         # Capture PipeWire mic, enhance, and preview

dusky_enhance --gpus                               # Passive PCI GPU, ICD, and D3 power table
dusky_enhance --device 01:00.0                     # Pin specific GPU (auto/dgpu/igpu/cpu/PCI ID)
dusky_enhance --backend auto                       # Switch backend while idle
dusky_enhance --model re-use-laughter              # Persist default model variant while idle
dusky_enhance --tui                                # Open interactive Dusky TUI configurator
dusky_enhance --status                             # Passive status + dGPU power (never spawns)
dusky_enhance --reload                             # Apply config.json edits on live idle daemon
dusky_enhance --unload                             # Immediately evict VRAM and exit daemon
dusky_enhance --cancel                             # Cancel active and queued jobs cleanly
dusky_enhance --kill                               # Stop daemon immediately
dusky_enhance --logs                               # Follow runtime.log
```

Hyprland keybind example:

```ini
bind = SUPER SHIFT, E, exec, dusky_enhance --clipboard --play
```

## Verification & Testing

```bash
dusky_enhance_verify static
dusky_enhance_verify live
dusky_enhance_verify all

~/contained_apps/uv/dusky_enhance/.venv/bin/python -m unittest discover -s tests -v
```
