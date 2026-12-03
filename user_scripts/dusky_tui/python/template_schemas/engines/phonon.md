# Engine: `phonon`

- **Class:** `PhononEngine` (inherits from `TomlEngine`) — `engines/phonon.py`
- **Engine types:** `phonon` (alias: `dusky_phonon`)
- **Default target:** `~/.config/dusky_phonon/config.toml` (override with `DUSKY_PHONON_CONFIG`, `TARGET_FILE` or `DUSKY_CONFIG`)

## Target format

Standard TOML v1.0 configuration for the Dusky Phonon neural speech synthesis daemon:

```toml
[engine]
model = "31m-en"           # 31m-en | 40m-en | local path | hf://...
quant = "q8"               # q8 | f32 | auto
device = "cpu"             # cpu | cuda | auto
threads = 0                # 0 = auto

[voice]
name = "Zoey"
duration_delta = 0.0       # -0.50 (faster) .. +0.50 (slower); keep within -0.30..+0.30
gain_db = 0.0              # -12.0 .. +12.0 dB

[text]
target_segment_chars = 350
max_segment_chars = 600
min_segment_chars = 24

[playback]
mpv_speed = 1.0
volume = 100
window = true

[daemon]
socket_path = ""           # "" = $XDG_RUNTIME_DIR/dusky_phonon/control.sock
process_idle_timeout_s = 30.0
exit_when_idle = true
```

## Special Phonon Features

1. **Segment-Budget Invariant Preservation:**
   - When `target_segment_chars` or `max_segment_chars` changes, the engine keeps `max_segment_chars >= target_segment_chars`, clamping the other value atomically to match `dusky_main.py`.
2. **Virgin File Auto-Creation:**
   - If `config.toml` is missing, creates it with full comments and defaults, and ensures `~/contained_apps/uv/dusky_phonon/config.toml` is symlinked.
3. **Live Socket IPC Hot-Reload:**
   - On every mutation, the engine sends a live reload command to `$XDG_RUNTIME_DIR/dusky_phonon/control.sock` (with fallback to `dusky_phonon --reload`).
4. **Zero-Wake Daemon Liveness Detection:**
   - Checks systemd unit state and `daemon.pid` cmdline instead of cold-booting an idle socket-activated unit.
5. **Dynamic Telemetry:**
   - Injects `daemon.status` ("RUNNING", "STANDBY (Socket)", "STOPPED", ...) and `daemon.gpu_power_state` ("D3cold", "D0").

## Example items

```python
# Voice Selection & Rate
ConfigItem(label="Voice", key="name", scope="voice", type_="cycle", default="Zoey", options=["Zoey", "default", ...], group="Voices"),
ConfigItem(label="Neural Rate", key="duration_delta", scope="voice", type_="float", default=0.0, min_val=-0.30, max_val=0.30, step=0.05, group="Voices"),

# Independent Dual Speed Controls
ConfigItem(label="Speech Gen Speed", key="target_segment_chars", scope="text", type_="int", default=350, min_val=24, max_val=1000, group="Speed"),
ConfigItem(label="MPV Playback Speed", key="mpv_speed", scope="playback", type_="float", default=1.0, min_val=0.50, max_val=2.00, step=0.05, group="Speed"),
```
