# Dusky Tray

An on-demand Rust control center for Linux / Hyprland / Wayland, using Iced
and the standard Wayland window backend. Escape or a click outside the panel
exits the process. Nothing is kept running to prewarm the panel. No GTK GUI
dependency is used.

Sources stay in this directory. The executable lives at
`~/.local/share/dusky/dusky_tray/dusky_tray`, with a launcher symlink at
`~/.local/bin/dusky_tray`, matching Dusky Papers. GTK launchers and desktop
keybinds are not replaced.

## Run and rebuild

```sh
python3 ~/user_scripts/arch_setup_scripts/scripts/152_dusky_tray_setup.py
./scripts/reload_tray.sh
~/.local/bin/dusky_tray

./scripts/build_on_tmpfs.sh --force-rebuild
./scripts/build_on_tmpfs.sh --test
./scripts/build_on_tmpfs.sh --clippy
```

`--release` (the default) and `--install` both run setup. Native release builds
use `-C target-cpu=native` and native C/C++ flags. The manifest records source
and binary SHA256 values, version, target, and CPU identity. Unchanged builds
are reused; changed sources (even without a version bump), or a different CPU,
trigger compilation. All three setup profiles run this after Dusky Papers.

Native compiler output and temporary files prefer executable `/tmp` or
`/dev/shm` tmpfs (with a single disk retry under `/var/tmp` or user cache if
RAM is exhausted) and are removed afterward.
Dependencies are checked offline first; missing crates may be fetched with a
bounded timeout unless `CARGO_NET_OFFLINE=true`. Compilation is frozen/offline.
The smoke-tested binary atomically replaces the old executable, followed by
its manifest and launcher. Failed builds retain a verified older native binary,
or use the generic `/usr/bin/dusky_tray` package. Rerun setup to retry a build.

Editable appearance and ignored-app defaults are copied beside the installed
binary only when absent, preserving user edits. The obsolete source-directory
executable is removed after successful installation.

The separate ISO recipe lives at
`user_scripts/arch_iso_scripts/offline_iso/iso_maker/python/dusky_packages_compile/dusky_tray/`.
The factory discovers it automatically. It builds a generic x86-64 pacman
package with `target-cpu=x86-64` and generic C/C++ flags, regardless of the
builder's CPU. Compiler output stays on `/tmp` tmpfs; the package contains the
executable and defaults. Setup reuses a verified native build for the current
CPU or a source-matched generic ISO package without recompiling; pass
`--force-rebuild` to compile natively regardless.

Check modes use `/tmp/dusky_tray-target-$UID`, verify tmpfs and reject output
inside the project. Ordinary Cargo commands run from this project default to
`/tmp/dusky_tray-target`; use the wrapper for mount verification. Neither creates
a source-directory `target/` tree. The Cargo registry cache is separate.

The reload script restarts this user's installed tray, including an old inode
after an atomic update. A per-user lock prevents concurrent panels.
`service/dusky_tray.service` optionally launches `~/.local/bin/dusky_tray` through
systemd; it has no login autostart section and does not restart a closed panel.
The notification timestamp daemon runs independently.

## Appearance and controls

- A truly centered clock, with weather and power aligned with its first line.
  Hovering the clock opens a fixed 6-row Sunday-first calendar tooltip with
  soft red weekend columns, highlighting today (with luminance-aware contrast)
  and the current ISO week; scrolling up/down over the clock steps through
  previous/next months without scrolling the panel and resets when the cursor
  leaves.
- A consistent 24 × 24 vector icon grid, embedded in Rust. No Nerd Font or GTK
  icon theme lookup is required for controls.
- The GTK panel's compact 320 px width and 12 px insets, with dark translucent
  surfaces. A dedicated Matugen palette supplies the lowest dark surface,
  foreground, primary/secondary/tertiary tones, lighter hover accent, and
  harmonized green/blue/red power-profile colors.
- The Animations quick button disables all animations and restores the last enabled
  Rofi preset, including its orientation. A plain play icon distinguishes it from
  Visuals. Its highlight follows Hyprland's live state.
  Visuals retains its blur/shadow toggle; right-click opens the shader picker.
  Hypridle right-click opens its configuration TUI with app ID `dusky_tui`.
  Each mouse action occupies its own tooltip line.
- Five evenly spaced quick controls per row; additional configured controls
  wrap. Left, middle, and right mouse commands are supported.
- Compact 22 × 44 px Wi-Fi / Bluetooth switches and power profile controls retain
  the existing desktop integrations. Click the Wi-Fi icon to open the network TUI,
  or left-click the Bluetooth icon to open the Rust-based Dusky Bluetooth manager, independently of their radio switches.
  Right-click the Bluetooth icon for master Bluetooth recovery: pause proximity
  monitoring, unblock Bluetooth, restart BlueZ, power on detected adapters, then
  restore monitoring only if it was running. Paired-device identities are retained.
  This shares `user_scripts/bluetooth/bluetooth_recovery.py` with the proximity TUI.
  Run `485_sudoers_nopassword.sh` to install its passwordless restart permission.
  Unknown radio states are unavailable rather than
  being reported as successful changes.
- Volume, brightness, and night-light sliders use 12 px rails and live values.
  Rails use primary, secondary, and tertiary tones without value-dependent
  saturation changes, boosted by 30% over the palette saturation. Icons and values increase
  linearly from 40% saturation at 0 to 140% at 100.
  Saturation is capped at the color gamut; the minimum has no colored rail fill.
  Hue and maximum-channel brightness stay fixed. White handles remain visible
  without hovering, with 3 px clearance at both ends. Volume zero or a
  WirePlumber `[MUTED]` sink shows a crossed-out speaker with muted tint
  (dragging above zero unmutes); brightness at its safe minimum (1) shows a dim sun.
  The night-light scale is
  0–100 without a percent sign: 0 disables the filter; 100 is warmest (1000 K),
  communicating directly with Hyprsunset's `.hyprsunset.sock` socket.
  The three rails share the same width and a compact 26 px three-digit value column.
  The clock, date, weather, and power button have a subtle fixed glow. Gaussian
  masks give text and icons a continuous falloff without displaced glyph copies.
  The renderer caches shaped text masks and filtered SVGs; each halo needs one
  extra draw, with no GPU offscreen pass or extra animation timer. Cache hits
  verify raster glyph identities, positions, and alpha so changing equal-width
  digits cannot retain an earlier number’s halo.
  Click the volume icon for pavucontrol; right-click selects playback output in Rofi.
  At most one apply operation and one latest pending value exist per slider; older
  drag positions are discarded. Stale polling results cannot roll back a drag.
- Notification timestamps use `service/notification_time_service/dusky_notif_time.py`,
  an event-driven background service that monitors `org.freedesktop.Notifications`
  and `fr.emersion.Mako` over `busctl --user monitor` (with 150 ms burst
  debouncing and a 60-second safety sweep, falling back to polling if needed) and
  writes compact JSON atomically to `$XDG_RUNTIME_DIR/dusky_notif_times.json`.
  Times appear beside individual notifications, including expanded groups. To
  install it independently:

  ```sh
  install -Dm644 service/notification_time_service/dusky_notif_time.service \
    "$HOME/.config/systemd/user/dusky_notif_time.service"
  systemctl --user daemon-reload
  systemctl --user enable --now dusky_notif_time.service
  ```

- Grouped notifications render as subtle frosted headers with a disclosure
  triangle, borderless inline count pill, and (when collapsed) a single
  truncated summary preview line. Expanding a group joins the header flush
  above a full-width recessed accordion drawer with inset row dividers and
  omits the redundant repeated app header so child cards keep full panel text
  width. Notification hover covers each card/row, including its independent
  close button with a red hover background.
  DND, item dismissal, group dismissal, and clear-all use Mako: dismissal
  blacklists IDs synchronously in a deduplicated batch and only invokes
  `makoctl dismiss` for active notifications; clear-all blacklists all raw Mako
  active and history IDs beyond the 50-item UI cap. Historical items resolve
  desktop entries and launch detached via `gio launch`; active items invoke
  their Mako action before closing the panel.
- One scroll area is capped to 85% of the output height. Its viewport reaches
  the top and bottom panel edges; vertical content padding (including 44 px at
  the bottom to clear the subtle bottom scroll fade when notifications are
  present) scrolls with the list, while the 12 px side insets remain fixed.
  Escape has keyboard focus immediately after opening.
- Power saver's tooltip uses two lines: `Power saver` and `RMB: Powertop auto-tune`.
- The power button uses muted red (`#812824`) regardless of the wallpaper accent.
  Network metrics use the whole module width without an up/down icon.
- The panel appears on the first rendered frame with its current clock and
  available controls; hardware and notification queries never gate visibility.
  Read-only boot queries start before graphics initialization and run on four
  bounded blocking workers, separately from Iced's two stream workers. Volume,
  brightness, and night light deliver independent results. Each refresh category
  allows one outstanding query, so slow DDC cannot block later notification,
  radio, or volume refreshes. Hidden sections do not schedule queries. Controls
  reject polling results from before their latest action, even if that action
  has already finished. Every opening still reads live state; no startup snapshot
  or additional resident process is used.
  The clock updates on each two-second tick independently of hardware refreshes.
  Loading and empty notification labels share a fixed 56 px slot, so an empty
  result only changes the label. Sliders still appear only when available.
  The `dusky_tray_window` window rule in Hyprland's `window_rules.lua`
  uses `slide bottom`, independently of the app's live blur preference. Panel
  height changes resize the compact window and keep its bottom edge anchored.
  Hyprland handles window animations; the application sends geometry changes
  only when the measured content size changes. No prewarm process or new service
  is used.

## Opacity, blur, and live themes

For an installed tray, edit `~/.local/share/dusky/dusky_tray/appearance.toml`:

```toml
opacity = 0.85 # scales panel rendering; 0.0 = invisible, 1.0 = opaque
blur = true   # enables this panel's Hyprland window blur
```

Both settings (shipped default `0.88`, fallback `0.85` when omitted) reload
within two seconds while the panel is open, using stat-cached checks so
unchanged ticks perform no file reads or parsing. Tooltips appear after a
500 ms hover delay, always have opaque backgrounds, and are drawn outside the
panel-opacity wrapper.
When Hyprland's global blur is off, the panel renders fully opaque. Turning
blur on restores the configured opacity within the same two-second refresh.
The app reads Hyprland state (`monitors`, `animations:enabled`,
`decoration:blur:enabled`) and dispatches window resize/move/blur rules
directly over Hyprland's `.socket.sock`, independently
of the quick-control layout and the shared Visuals indicator. Failed reads retain
the last observed state; the panel starts opaque until the first successful read.
For an installed binary, create `$XDG_CONFIG_HOME/dusky/tray/appearance.toml`
(or `~/.config/dusky/tray/appearance.toml`). That file takes precedence
over the installed defaults at `~/.local/share/dusky/dusky_tray/appearance.toml`.
Source `appearance.toml` edits do not override installed defaults. Invalid edits
retain the last valid settings; omitted keys use their defaults.

The app uses the standard `iced_winit` Wayland backend, without a copied
layer-shell library. Hyprland's `dusky_tray_window` rule makes the window
floating, compact, transparent, borderless, and animated with `slide bottom`.
The window is pinned on every launch. Its compositor rounding is 20 logical
pixels with rounding power 2, matching the panel's circular corners so background
blur is clipped to the same outline.
The panel remains inset 20 logical pixels from the bottom right and follows its
content height, capped to the monitor's available area. Dusky's shared
`click_away_to_dismiss/dusky.c` helper uses Hyprland's focus-grab protocol:
pointer movement outside keeps it open, while an outside click dismisses it.
The helper is compiled into the executable, so no separate `.so` is needed at
runtime. Its native entry point borrows the window's Wayland display and surface;
the event thread only enqueues dismissal, and joins before the window is released.
This is a regular window (listed by `hyprctl clients`), not a fullscreen state
or a layer surface. Normal focus and fullscreen policies apply.

After the window's first successful fit and when its blur preference changes,
the app sets a locked `no_blur` window property through Hyprland's Lua
`window.set_prop` dispatcher. This survives configuration reloads (including
the Visuals toggle) and overrides workspace rules for this window only.
There is no background-effect protocol request. Hyprland's global
`decoration:blur:enabled` setting must also be enabled. The panel draws no
outer shadow and leaves its surrounding desktop pixels transparent.
At the old 0.94 opacity, the base covered 94% of the desktop and overlapping
cards covered approximately 98.2%, making even working blur difficult to see.
The 0.85 default leaves more of the blurred background visible.

Matugen's template is `~/.config/matugen/templates/dusky_tray.json`,
registered in `~/.config/matugen/config.toml`. It generates
`$XDG_CONFIG_HOME/matugen/generated/dusky_tray.json` in the normal theme
workflow (the configured output is `~/.config/matugen/generated/` here).
The template explicitly uses dark roles even when the desktop selects light mode.
Only semantic profile hues have seed colors; Matugen blends their hues towards
the current primary. The panel reads a complete palette in one step on open and
every two seconds; a missing/partially written file cannot replace a valid palette.
It no longer mixes a GTK surface file with a separately generated TUI accent.
Template generation and filters were exercised with installed Matugen 4.2.0.

Weather reads `$XDG_CONFIG_HOME/dusky/settings/waybar_weather` (v2 format).
When the cache is missing or older than `weather.py`'s 3540-second freshness
window (and outside its 45-second failure backoff and lock), the tray launches
`~/user_scripts/waybar/weather.py` detached via `systemd-run`—preserving any
cached `request_key` coordinates or unit overrides—so weather stays fresh even
when Waybar is off, without delaying panel startup. Stale cached entries show
an `Updating` or `Offline` age banner in the tooltip. Clicking weather opens
the existing `wthr` terminal forecast using `foot --app-id=dusky_tui --hold`;
the report remains visible when the query ends.
Network rates come directly from physical Linux interfaces,
including virtio devices, avoiding duplicate VPN/bridge accounting and a
Waybar network daemon dependency. The first rate sample is zero; subsequent
samples use elapsed `CLOCK_BOOTTIME` (as do CPU usage and RAPL deltas,
rebasing cleanly across suspends). Wi-Fi connection status and `hypridle`
status are read directly from sysfs (`phy80211`/`wireless`) and `/proc` without
spawning `nmcli` or `pgrep`. Update counts use the existing package cache plus
`dusky_update_behind_commit`.
The update badge shows only a positive total of confirmed counts; zero or
unavailable counts produce no badge. Unavailable categories remain marked
`unknown` in the tooltip. `update_counter.sh` collects package counts;
`update_checker.sh` checks Dusky commits. The existing `update_checker.timer`
refreshes both when enabled; the tray only reads their caches.

Clock, weather, power, memory/CPU, radio-manager, volume, update (left and
right click), and audio-studio launchers close the panel as they hand off to
the configured application. Idle and visual left-click controls remain open for
immediate feedback; their TUI/shader launchers close the panel. Those external
configured applications can still use Python or GTK; the panel itself does not.

## Configuration and runtime

Configuration is read from `$XDG_CONFIG_HOME/dusky/tray/config.toml`, or
`$HOME/.config/dusky/tray/config.toml`. Existing GTK toggle commands and
layout keys are reused. An absent file receives embedded defaults. Empty
`toggles=[]` is respected. `show_media` remains a reserved, unimplemented key.

Runtime data normally lives in `$XDG_RUNTIME_DIR/dusky_tray`, with
per-user runtime fallbacks. The tray verifies the filesystem is tmpfs before
creating its runtime directory and remembers that directory for its lifetime.
Mako's blacklist and timestamp files are read from
the shared runtime root so GTK, Rofi, and Rust agree on dismissed notifications.
Queries and slider commands use nonblocking captured pipes, timeouts, and
Linux parent-death cleanup. A pollable process descriptor reports command exit,
avoiding periodic wakeups while waiting. Application launchers use separate systemd scopes.

Backlight devices and Bluetooth adapters are discovered at runtime. Local
brightness uses writable sysfs, then logind SetBrightness, then brightnessctl.
The logind fallback uses its automatic session object, so it works without
`XDG_SESSION_ID` and avoids a separate session lookup. Panel clipping passes
the visible viewport to children, avoiding drawing below the panel height; the
tray retains its existing backlight ranking and DDC support. External
DDC brightness checks `/sys/class/drm` external connectors first (skipping
`ddcutil` completely when no external monitor is connected), caches discovered
`(bus, max)` pairs alongside connected external connectors for 45 seconds
(invalidating immediately on hotplug), and scales brightness directly using
each monitor's cached VCP maximum. The running Hyprsunset state is queried and
updated directly over `.hyprsunset.sock`.

## Dependencies and verification

The installed environment was checked: Rust 1.100, Python 3.15, Bash 5.3.20,
systemd 262, Hyprland 0.57, WirePlumber 0.5.19, Hyprsunset 0.4, Mako 1.11, and
Matugen 4.2. These checks describe the development machine, not the final
unshipped ISO package manifest.

Iced widget 0.14.2 and Iced core/renderer 0.14 are current stable releases.
The regular-window runner is `iced_winit` 0.14.1, with only its Wayland
feature enabled. Iced's renderer requires wgpu 27; Vulkan-first / Wayland
EGL fallback and explicit GPU environment overrides are retained.
See [Iced's published API](https://docs.rs/iced_widget/0.14.2/iced_widget/)
and [the window runner](https://docs.rs/iced_winit/0.14.1/iced_winit/).

Run the checks without retaining generated screenshots or logs:

```sh
./scripts/build_on_tmpfs.sh --test
./scripts/build_on_tmpfs.sh --clippy
cargo fmt --check
```

GPU-dependent tests are ignored by default. On a machine with working adapters,
also exercise rendering, fractional scaling, and wheel scrolling on both backends:
Run these GPU tests serially; concurrent headless adapter initialization stalled
on the development machine, while serial Vulkan and EGL runs both passed.

```sh
WGPU_BACKEND=vulkan cargo test --locked --offline -- --include-ignored --test-threads=1
WGPU_BACKEND=gl cargo test --locked --offline -- --ignored --test-threads=1
```

For a first-frame submission timestamp without verbose Wayland logging:

```sh
DUSKY_TRAY_TRACE=1 ~/.local/bin/dusky_tray
```

The first submitted frame contains the visible panel. Query completion
phases identify slow background work separately from `first-present`.
Slider phases are `volume-ready`, `brightness-ready`, and `sunset-ready`;
`snapshot-ready` means all enabled categories have delivered their first result.
This measures GPU frame submission, not the time at which the display scans
out a frame. No result here promises identical latency on different hardware
or after a disk-cold boot.
