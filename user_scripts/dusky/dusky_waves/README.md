# Dusky Waves (`dusky_waves`)

Native Rust Wayland `zwlr_layer_shell_v1` audio visualizer daemon for Arch Linux and Hyprland.

Renders directly onto transparent, click-through Wayland layer surfaces using `wgpu` 27 (Vulkan first, Wayland EGL fallback) with an automatic `tiny-skia` + `wl_shm` CPU fallback, driven by Cava 1.0.0 16-bit PipeWire binary audio frames.

## Features

- **16 built-in styles:** `bars`, `segments`, `dots`, `wave`, `line`, `radial`, `circle`, `spectrum`, `aurora`, `psychedelic`, `kaleidoscope`, `nebula`, `lightning`, `perimeter`, `monitor` (CRT phosphor oscilloscope), `horizon` (dual-layer reflection).
- **Wayland / Hyprland native:** `BOTTOM` layer by default with `TOP` overlay toggle, full input passthrough, exact `wp_fractional_scale_v1` + `wp_viewporter` HiDPI scaling, multi-monitor targeting (`primary`, `all`, or named connector), and opt-in Hyprland `dusky_waves_blur` layer rules (`glass_blur: false` by default, `ignore_alpha = 0.5`).
- **Zero-wakeup primary GPU discovery:** Resolves the compositor's primary GPU via a 3-tier zero-wakeup chain (`AQ_DRM_DEVICES` -> Wayland `zwp_linux_dmabuf_v1` `main_device` -> zero-wakeup sysfs `boot_vga` / `power/runtime_status`), pins Vulkan ICDs and EGL vendor JSONs, disables implicit Vulkan layers (`~implicit~`), and rejects slow CPU Vulkan/GL adapters so hybrid dGPUs stay in D3cold suspend.
- **Zero-idle overhead:** Per-surface VSync-tolerant pacing gated on `wl_surface.frame()` callbacks and `CLOCK_MONOTONIC` `timerfd`; releases GPU resources when disabled and settles to 0% CPU when silent with `idle_wave = false`.
- **Live hot reload & Matugen theming:** Linux `inotify` reloads `config.json` and Matugen palettes atomically without clobbering malformed JSON or unknown extension keys.

## Requirements

- Arch Linux (`x86_64`), Wayland + Hyprland
- Runtime: `pipewire`, `wireplumber`, `cava`, Mesa / Vulkan or Wayland EGL driver (software fallback works without GPU acceleration)
- Build (when compiling natively): `rust` (`cargo`), cached crates in `CARGO_HOME` or network access to `static.crates.io`

## Installation & Build

Use the Dusky setup script (reuses a verified native build or matching generic ISO package, otherwise compiles natively in temporary tmpfs/disk storage):

```sh
python3 ~/user_scripts/arch_setup_scripts/scripts/161_dusky_waves_setup.py
```

Force a clean native rebuild:

```bash
python3 ~/user_scripts/arch_setup_scripts/scripts/161_dusky_waves_setup.py --force-rebuild
```

Installed layout:

- Binary & build manifest: `~/.local/share/dusky/dusky_waves/dusky_waves`, `~/.local/share/dusky/dusky_waves/binary_manifest.json`
- Launcher symlink: `~/.local/bin/dusky_waves`
- Systemd user unit: `~/.config/systemd/user/dusky_waves.service` (disabled by default; synced from `dusky_waves.service`)

For direct local development builds (intermediates go to `/tmp/dusky_waves-target` via `.cargo/config.toml`):

```bash
cd ~/user_scripts/dusky/dusky_waves
cargo check --all-targets --offline
cargo test --offline
cargo test --offline -- --ignored   # offscreen Vulkan + EGL pixel check for all 16 styles
```

## CLI Usage

```bash
dusky_waves [--daemon] [--namespace <NAME>] [--no-hyprland-rules]
dusky_waves <toggle|overlay|enable|disable|reload|status>
dusky_waves <--setup|--reset|--config|--version|--help>
```

- `toggle` — Toggle rendering (starts `dusky_waves.service` and enables if stopped).
- `overlay` — Toggle `TOP` / `BOTTOM` layer mode (starts service if stopped).
- `enable` — Enable rendering (starts service if stopped).
- `disable` — Disable rendering on the running daemon.
- `reload` — Reload `config.json`, Matugen colors, and Hyprland blur rules immediately.
- `status` — Print live daemon status as single-line JSON (including `renderer` and active `gpu_adapter`).
- `--setup` — Create or normalize `config.json` without modifying systemd units. Refuses to overwrite malformed JSON.
- `--reset` — Overwrite `config.json` with factory defaults.
- `--config` — Print the resolved configuration file path and existence status.
- `--namespace <NAME>` — Override the `zwlr_layer_shell_v1` namespace (default: `dusky-waves`).
- `--no-hyprland-rules` — Skip pushing Hyprland `dusky_waves_blur` rules over IPC.
- `--version` (`-V`, `-v`) / `--help` (`-h`) — Print version or usage and exit immediately.

## Configuration & Paths

| Item | Path |
| --- | --- |
| Config file | `$XDG_CONFIG_HOME/dusky/waves/config.json` (`~/.config/dusky/waves/config.json`) |
| Matugen colors (priority order) | `$XDG_CONFIG_HOME/matugen/generated/dusky_waves_colors.json`, then `dusky_visualizer_colors.json`, then `dusky.json` |
| Generated Cava config | `$XDG_CACHE_HOME/dusky/cava_waves.conf` |
| Control socket & locks | `$XDG_RUNTIME_DIR/dusky_waves.sock`, `dusky_waves.lock`, `dusky_waves-client.lock` |

### TUI Configuration

Edit all 27 settings and toggle `dusky_waves.service` interactively via Dusky TUI:

```bash
python3 ~/user_scripts/dusky/dusky_waves/tui_waves.py
```

### Systemd Service Management

`dusky_waves.service` ships disabled by default:

```bash
systemctl --user enable --now dusky_waves.service
systemctl --user disable --now dusky_waves.service
systemctl --user status dusky_waves.service
journalctl --user -u dusky_waves.service -f
```

## Troubleshooting

- **Non-destructive live verification:** Run `bash ~/user_scripts/dusky/dusky_waves/tests/live_smoke.sh` (checks binary, CLI flags, `cava`, systemd state, control socket `status` including `gpu_adapter`, Hyprland layer visibility, and read-only dGPU `power/runtime_status` without mutating config or waking suspended GPUs).
- **No audio reaction:** Confirm `cava` is installed (`which cava`), PipeWire is running (`systemctl --user status pipewire wireplumber`), and `cava_running` is `true` in `dusky_waves status`.
- **Malformed `config.json`:** The daemon retains in-memory settings and `--setup` refuses to overwrite broken JSON. Fix the syntax error manually or run `dusky_waves --reset`.
- **GPU issues:** Check `renderer` and `gpu_adapter` in `dusky_waves status`. Set `"gpu_acceleration": false` in `config.json` to force `software-tiny-skia`, or override the GPU backend with `WGPU_BACKEND=gl` / `WGPU_BACKEND=vulkan`.
- **Hyprland blur:** `glass_blur` defaults to `false` to keep soft bloom halos artifact-free. Set `"glass_blur": true` (best on solid/low-bloom bars) and run `dusky_waves reload` after any `hyprctl reload` to re-apply the `dusky_waves_blur` (`ignore_alpha = 0.5`) layer rule.
