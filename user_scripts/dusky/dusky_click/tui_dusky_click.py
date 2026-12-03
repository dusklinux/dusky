#!/usr/bin/env python3
"""
Dusky TUI schema for dusky_click — Native Dual-Mode Keyboard Sound Engine.

Manages all scalar TOML settings in $XDG_CONFIG_HOME/dusky/click/config.toml
(default: ~/.config/dusky/click/config.toml) via TomlEngine while preserving
the devices.excluded_keywords TOML array untouched.
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path

_DUSKY_TUI_ROOT = Path.home() / "user_scripts" / "dusky_tui"
if str(_DUSKY_TUI_ROOT) not in sys.path:
    sys.path.insert(0, str(_DUSKY_TUI_ROOT))

from python.frontend.core_types import ConfigItem

_DEFAULT_SOUNDPACK = "audio_pack_1"


def _xdg_config_home() -> Path:
    """Resolve XDG_CONFIG_HOME matching dusky_click's precedence."""
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        return Path(xdg_config).expanduser()
    return Path.home() / ".config"


def _resolve_target_file() -> str:
    """Resolve config.toml matching dusky_click's XDG_CONFIG_HOME precedence."""
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        return str(Path(xdg_config).expanduser() / "dusky" / "click" / "config.toml")
    return "~/.config/dusky/click/config.toml"


def _is_valid_pack_name(name: str) -> bool:
    trimmed = name.strip()
    return (
        bool(trimmed)
        and trimmed not in (".", "..")
        and "/" not in trimmed
        and "\\" not in trimmed
        and "\x00" not in trimmed
    )


def _read_configured_pack_settings(target_file: str) -> tuple[str, str]:
    """Read current audio.soundpack and audio.soundpack_dir from config.toml if present."""
    cfg_path = Path(target_file).expanduser()
    if not cfg_path.is_file():
        return _DEFAULT_SOUNDPACK, ""
    try:
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return _DEFAULT_SOUNDPACK, ""
    audio = data.get("audio")
    if not isinstance(audio, dict):
        return _DEFAULT_SOUNDPACK, ""
    raw_pack = audio.get("soundpack")
    raw_dir = audio.get("soundpack_dir")
    pack = (
        raw_pack.strip()
        if isinstance(raw_pack, str) and _is_valid_pack_name(raw_pack)
        else _DEFAULT_SOUNDPACK
    )
    pack_dir = raw_dir.strip() if isinstance(raw_dir, str) else ""
    return pack, pack_dir


def _discover_soundpacks(target_file: str) -> tuple[list[str], list[str]]:
    """Discover valid soundpacks in the active dusky_click directory while preserving defaults."""
    configured_pack, configured_dir = _read_configured_pack_settings(target_file)
    base_dir = (
        Path(configured_dir).expanduser()
        if configured_dir
        else _xdg_config_home() / "dusky_click"
    )

    installed: set[str] = set()
    if base_dir.is_dir():
        try:
            for entry in base_dir.iterdir():
                name = entry.name
                if not name or name.startswith(".") or not _is_valid_pack_name(name):
                    continue
                if entry.is_dir() and (entry / "config.json").is_file():
                    installed.add(name)
        except OSError:
            pass

    options_set = set(installed)
    options_set.add(_DEFAULT_SOUNDPACK)
    if _is_valid_pack_name(configured_pack):
        options_set.add(configured_pack)

    options = sorted(options_set, key=lambda s: (s.lower(), s))
    hints: list[str] = []
    for name in options:
        if name in installed:
            if name == _DEFAULT_SOUNDPACK:
                hints.append("Default soundpack (installed)")
            else:
                hints.append("Installed soundpack")
        elif name == _DEFAULT_SOUNDPACK:
            hints.append("Default pack (missing on disk — falls back to procedural)")
        else:
            hints.append("Configured pack (missing on disk — falls back to procedural)")

    return options, hints


_BIN_RESOLVE = (
    'bin="$(command -v dusky_click 2>/dev/null '
    '|| printf \'%s/.local/bin/dusky_click\' "$HOME")"'
)

_PAUSE_PROMPT = (
    "printf '\\nPress any key to return... '; "
    "if command -v bash >/dev/null 2>&1; then "
    "bash -c 'read -r -s -n 1 _' </dev/tty 2>/dev/null || read -r _; "
    "else read -r _; fi; "
    "printf '\\n'"
)


def _cmd_noninteractive(subcmd: str) -> str:
    """Build a portable non-interactive command for fast daemon control."""
    return (
        f"{_BIN_RESOLVE}; "
        'if [ ! -x "$bin" ]; then '
        'printf \'dusky_click binary not found or not executable: %s\\n\' "$bin" >&2; '
        "exit 127; "
        "fi; "
        f'"$bin" {subcmd}'
    )


def _cmd_interactive_inspect(subcmd: str, *, status_mode: bool = False) -> str:
    """Build a suspended-TTY command that reports exit state and pauses cleanly."""
    if status_mode:
        summary = (
            'if [ "$rc" -eq 0 ]; then '
            "printf '\\n[Status: running (exit 0)]\\n'; "
            'elif [ "$rc" -eq 3 ]; then '
            "printf '\\n[Status: stopped (exit 3)]\\n'; "
            "else "
            'printf \'\\n[Status: exited with code %d]\\n\' "$rc"; '
            "fi"
        )
    else:
        summary = (
            'if [ "$rc" -ne 0 ]; then '
            'printf \'\\n[Command exited with code %d]\\n\' "$rc"; '
            "fi"
        )

    return (
        f"{_BIN_RESOLVE}; "
        'if [ ! -x "$bin" ]; then '
        'printf \'dusky_click binary not found or not executable: %s\\n\' "$bin" >&2; '
        f"{_PAUSE_PROMPT}; "
        "exit 127; "
        "fi; "
        f'"$bin" {subcmd}; '
        "rc=$?; "
        f"{summary}; "
        f"{_PAUSE_PROMPT}; "
        "exit 0"
    )


def _cmd_interactive_debug_run() -> str:
    """Run dusky_click in foreground debug mode with clean Ctrl+C return."""
    return (
        f"{_BIN_RESOLVE}; "
        'if [ ! -x "$bin" ]; then '
        'printf \'dusky_click binary not found or not executable: %s\\n\' "$bin" >&2; '
        f"{_PAUSE_PROMPT}; "
        "exit 127; "
        "fi; "
        "printf 'Starting dusky_click in foreground debug mode. Press Ctrl+C to stop and return...\\n\\n'; "
        "trap ':' INT; "
        '"$bin" run --debug; '
        "rc=$?; "
        "trap - INT; "
        'printf \'\\n[Foreground debug session stopped (exit %d)]\\n\' "$rc"; '
        f"{_PAUSE_PROMPT}; "
        "exit 0"
    )


def _cmd_interactive_tui() -> str:
    """Launch the native dusky_click TUI in a suspended TTY."""
    return (
        f"{_BIN_RESOLVE}; "
        'if [ ! -x "$bin" ]; then '
        'printf \'dusky_click binary not found or not executable: %s\\n\' "$bin" >&2; '
        f"{_PAUSE_PROMPT}; "
        "exit 127; "
        "fi; "
        '"$bin" tui'
    )


ENGINE_TYPE = "toml"
TARGET_FILE = _resolve_target_file()
APP_TITLE = "Dusky Click"
DEFAULT_MODE = "auto"
THEME_FILE = "~/.config/matugen/generated/dusky_tui.json"
ENABLE_USER_PRESETS = True
USER_PRESETS_TAB = "Presets"
HIDE_MISSING_ITEMS = False
REQUIRE_ROOT = False

_SOUNDPACK_OPTIONS, _SOUNDPACK_HINTS = _discover_soundpacks(TARGET_FILE)

TABS = [
    "Audio",
    "Synthesis",
    "Devices",
    "System",
    "Presets",
]

TAB_NOTICES = {
    0: {
        "level": "info",
        "position": "bottom",
        "message": (
            "Edits save immediately in auto mode (TomlEngine regenerates config.toml "
            "without comments). Run System -> Reload Config (SIGHUP) so changes—"
            "especially mode/soundpack switches and PipeWire stream parameters—apply live."
        ),
    },
    2: {
        "level": "warning",
        "position": "top",
        "message": (
            "devices.excluded_keywords is a TOML string array preserved untouched by "
            "TomlEngine and omitted here to prevent type corruption. Use Edit Excluded "
            "Keywords (dusky_click tui) below to manage it, then press F5 to refresh."
        ),
    },
    4: {
        "level": "warning",
        "position": "top",
        "message": (
            "Built-in presets are strict snapshots: any unlisted PipeWire, Device, or "
            "General setting reverts to its factory default (excluded_keywords stays "
            "intact). To swap only the soundpack or procedural profile, edit Audio tab "
            "items directly or save a custom profile with Ctrl+P. Reload Config afterward."
        ),
    },
}

_PRESET_CONFIRM = (
    "Apply this profile snapshot? Unlisted PipeWire, Device, and General settings "
    "will revert to factory defaults (devices.excluded_keywords is preserved). "
    "Run System -> Reload Config afterward to apply live."
)

SCHEMA: dict[int, list[ConfigItem]] = {
    0: [
        ConfigItem(
            label="Audio Mode",
            key="mode",
            scope="audio",
            type_="picker",
            default="soundpack",
            options=[
                "soundpack",
                "procedural",
            ],
            hints=[
                "Native .wav/.ogg packs with automatic procedural ISO fallback (default)",
                "Zero-asset 4-layer procedural mechanical switch synthesizer",
            ],
            group="Sound",
            extended_help=(
                "**Audio Engine Mode (`audio.mode`)**\n\n"
                "Selects between native `.wav`/`.ogg` sample packs and the built-in "
                "procedural mechanical keyboard synthesizer.\n\n"
                "- **`soundpack` (default):** Decodes the active pack off the RT thread "
                "with lock-free playback and automatic fallback to `audio.preset` if the "
                "pack is missing on a fresh ISO.\n"
                "- **`procedural`:** Runs the zero-asset 4-layer DSP synthesizer directly.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
        ConfigItem(
            label="Soundpack",
            key="soundpack",
            scope="audio",
            type_="picker",
            default=_DEFAULT_SOUNDPACK,
            options=_SOUNDPACK_OPTIONS,
            hints=_SOUNDPACK_HINTS,
            group="Sound",
            extended_help=(
                "**Active Soundpack (`audio.soundpack`)**\n\n"
                "Selects the soundpack directory inside `audio.soundpack_dir` "
                "(default: `$XDG_CONFIG_HOME/dusky_click/<pack>/config.json`).\n\n"
                "- **Dynamic discovery:** Packs containing `config.json` are scanned "
                "automatically on launch (`audio_pack_1` is always kept selectable).\n"
                "- **Graceful ISO fallback:** If the selected pack is absent or has no "
                "playable clips, `dusky_click` falls back cleanly to `audio.preset`.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
        ConfigItem(
            label="Sound Profile",
            key="preset",
            scope="audio",
            type_="picker",
            default="thocky_linear",
            options=[
                "thocky_linear",
                "creamy_tactile",
                "crisp_clicky",
                "typewriter",
                "minimal_tick",
                "silent_tactile",
            ],
            hints=[
                "Deep PBT gasket-mount linear thock (default)",
                "Marbly, resonant lubed tactile",
                "Sharp click-bar mechanical snap",
                "Vintage mechanical hammer with subtle steel ring",
                "Ultra-short, low-fatigue precision tick",
                "Dampened O-ring / quiet studio tactile thud",
            ],
            group="Sound",
            extended_help=(
                "**Procedural Sound Profile (`audio.preset`)**\n\n"
                "Selects the base acoustic model synthesized by `dusky_click` when "
                "`audio.mode = \"procedural\"`, and serves as the automatic fallback "
                "profile whenever a configured soundpack is missing.\n\n"
                "- **Fallback:** Unknown names default to `thocky_linear`.\n"
                "- **Preserves other settings:** Changing this item only updates "
                "`audio.preset`, keeping your PipeWire, device, and synthesis tweaks intact.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
        ConfigItem(
            label="Master Volume",
            key="volume",
            scope="audio",
            type_="float",
            default=0.85,
            min_val=0.05,
            max_val=1.50,
            step=0.05,
            group="Sound",
            extended_help=(
                "**Master Output Gain (`audio.volume`)**\n\n"
                "Controls overall output volume across both soundpack and procedural modes.\n\n"
                "- **Range:** `0.05` to `1.50` (default `0.85`).\n"
                "- **Protection:** Internal soft-clipping prevents harsh digital distortion "
                "above `1.00`.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
        ConfigItem(
            label="Stereo Width",
            key="stereo_width",
            scope="audio",
            type_="float",
            default=0.35,
            min_val=0.0,
            max_val=1.0,
            step=0.05,
            group="Sound",
            extended_help=(
                "**Stereo Spatialization (`audio.stereo_width`)**\n\n"
                "Pans keystrokes across the stereo field based on physical keyboard column.\n\n"
                "- **`0.00`:** Preserves native stereo recordings untouched (or centered mono).\n"
                "- **`> 0.00`:** Gently pans across keyboard columns up to `1.00`.\n"
                "- **Default:** `0.35`.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
        ConfigItem(
            label="Sample Rate",
            key="sample_rate",
            scope="audio",
            type_="int",
            default=0,
            min_val=0,
            max_val=192000,
            step=1000,
            options=[0, 44100, 48000, 96000, 192000],
            group="PipeWire",
            extended_help=(
                "**Preferred PipeWire Sample Rate (`audio.sample_rate`)**\n\n"
                "Sets the target sample rate in Hz for the PipeWire audio stream.\n\n"
                "- **`0` (default):** Auto-matches the active PipeWire graph rate; sample "
                "packs use real-time 4-point Cubic Hermite resampling for any graph rate.\n"
                "- **Explicit rates:** Non-zero values are clamped by `dusky_click` to "
                "`8000`–`192000` Hz (common presets: `44100`, `48000`, `96000`, `192000`).\n"
                "- **Stream rebuild:** Changing this triggers a PipeWire stream format update "
                "on **System -> Reload Config**."
            ),
        ),
        ConfigItem(
            label="Buffer Size",
            key="buffer_size",
            scope="audio",
            type_="int",
            default=128,
            min_val=32,
            max_val=2048,
            step=32,
            options=[64, 128, 256, 512],
            group="PipeWire",
            extended_help=(
                "**PipeWire Buffer Quantum (`audio.buffer_size`)**\n\n"
                "Requested audio buffer size in samples.\n\n"
                "- **Range:** `32` to `2048` samples (hybrid choices: `64`, `128`, `256`, `512`).\n"
                "- **Latency vs stability:** `128` samples at 48 kHz is ~2.7 ms latency. "
                "Raise to `256` or `512` if you hear crackles or xruns under load.\n"
                "- **Stream rebuild:** Requires **System -> Reload Config** to re-negotiate "
                "with PipeWire."
            ),
        ),
        ConfigItem(
            label="Max Voices",
            key="max_voices",
            scope="audio",
            type_="int",
            default=32,
            min_val=1,
            max_val=32,
            step=1,
            group="PipeWire",
            extended_help=(
                "**Maximum Polyphonic Voices (`audio.max_voices`)**\n\n"
                "Caps how many simultaneous keystroke voices (sample and procedural combined) "
                "can ring out at once.\n\n"
                "- **Range:** `1` to `32` (`MAX_VOICES = 32`; recommended `8`–`32`).\n"
                "- **Default:** `32`.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
        ConfigItem(
            label="Idle Suspend (ms)",
            key="idle_suspend_ms",
            scope="audio",
            type_="int",
            default=0,
            min_val=0,
            max_val=600000,
            step=250,
            options=[0, 250, 500, 1000, 5000, 30000, 60000, 300000],
            group="PipeWire",
            extended_help=(
                "**Idle Stream Suspension Timeout (`audio.idle_suspend_ms`)**\n\n"
                "Suspends the PipeWire output stream after typing inactivity to save power.\n\n"
                "- **`0` (default):** Keeps the stream warm continuously for zero wake latency.\n"
                "- **Non-zero timeout:** Clamped to `250`–`600000` ms (10 minutes). Arrow stepping "
                "moves in `250` ms increments to skip the clamped `1`–`249` ms dead zone.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
    ],
    1: [
        ConfigItem(
            label="Key Release Sounds",
            key="enable_key_release",
            scope="synthesis",
            type_="bool",
            default=True,
            is_parent=True,
            expanded=True,
            group="Release",
            extended_help=(
                "**Key-Up Release Synthesis (`synthesis.enable_key_release`)**\n\n"
                "Synthesizes softer top-out sounds when a key is released (`EV_KEY` value `0`).\n\n"
                "- **Default:** `true`.\n"
                "- **Mode scope:** Active in `procedural` mode and procedural fallback; "
                "ignored while a sample pack is actively playing to prevent double-triggered "
                "clips.\n"
                "- **Nested control:** Expand this row to adjust **Release Volume**.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP)."
            ),
        ),
        ConfigItem(
            label="Release Volume",
            key="release_volume",
            scope="synthesis",
            type_="float",
            default=0.35,
            min_val=0.10,
            max_val=0.80,
            step=0.05,
            parent_ref="synthesis.enable_key_release",
            group="Release",
            extended_help=(
                "**Key-Up Release Gain Scale (`synthesis.release_volume`)**\n\n"
                "Relative volume multiplier applied to key-release top-out sounds compared to "
                "downstroke sounds (procedural mode and procedural fallback).\n\n"
                "- **Range:** `0.10` to `0.80` (default `0.35`).\n"
                "- **Dependency:** Only audible while **Key Release Sounds** is enabled."
            ),
        ),
        ConfigItem(
            label="Randomization",
            key="randomization",
            scope="synthesis",
            type_="float",
            default=0.50,
            min_val=0.0,
            max_val=1.0,
            step=0.05,
            group="Character",
            extended_help=(
                "**Micro-Randomization Intensity (`synthesis.randomization`)**\n\n"
                "Controls per-keystroke variation to prevent repetitive machine-gun artifacts.\n\n"
                "- **Procedural mode:** Varies pitch, timbre, decay, and gain.\n"
                "- **Soundpack mode:** Applies gentle gain (±8%) and pitch (±1.5%) micro-jitter "
                "so spoken and SFX clips stay natural. Set to `0.00` for bit-exact playback.\n"
                "- **Range:** `0.00` to `1.00` (default `0.50`)."
            ),
        ),
        ConfigItem(
            label="Stabilizer Depth",
            key="stabilizer_depth",
            scope="synthesis",
            type_="float",
            default=1.00,
            min_val=0.50,
            max_val=1.50,
            step=0.05,
            group="Character",
            extended_help=(
                "**Stabilized Key Acoustic Depth (`synthesis.stabilizer_depth`)**\n\n"
                "Scales the deeper resonant body synthesized for large stabilized keys "
                "(Spacebar, Enter, Backspace) in procedural mode and procedural fallback.\n\n"
                "- **Range:** `0.50` (lighter) to `1.50` (deeper thock).\n"
                "- **Default:** `1.00`."
            ),
        ),
    ],
    2: [
        ConfigItem(
            label="Trackpad Sounds",
            key="enable_trackpad_sounds",
            scope="devices",
            type_="bool",
            default=False,
            group="Touchpad",
            extended_help=(
                "**Allow Trackpad Click Sounds (`devices.enable_trackpad_sounds`)**\n\n"
                "Permits touchpad and trackpad click events to trigger sounds.\n\n"
                "- **Default:** `false`.\n"
                "- **Note:** When enabled, **Auto-Detect Touchpads** and `excluded_keywords` "
                "filtering are bypassed.\n"
                "- **Apply live:** Run **System -> Reload Config** to refresh evdev device filters."
            ),
        ),
        ConfigItem(
            label="Auto-Detect Touchpads",
            key="auto_detect_touchpads",
            scope="devices",
            type_="bool",
            default=True,
            group="Touchpad",
            extended_help=(
                "**Automatic Touchpad Exclusion (`devices.auto_detect_touchpads`)**\n\n"
                "Automatically detects and ignores touchpads using libudev tags and "
                "multitouch + finger evdev capabilities.\n\n"
                "- **Default:** `true`.\n"
                "- **Active only when:** **Trackpad Sounds** is `false`.\n"
                "- **Apply live:** Run **System -> Reload Config** to rescan input devices."
            ),
        ),
        ConfigItem(
            label="Mouse Click Sounds",
            key="enable_mouse_sounds",
            scope="devices",
            type_="bool",
            default=False,
            group="Mouse",
            extended_help=(
                "**Mouse Button Sounds (`devices.enable_mouse_sounds`)**\n\n"
                "Enables click audio for mouse buttons (`0x110`–`0x11f`).\n\n"
                "- **Soundpack mode:** Plays the mapped button clip from `config.json` if "
                "present, otherwise falls back to the dedicated procedural micro-switch click.\n"
                "- **Default:** `false`.\n"
                "- **Apply live:** Run **System -> Reload Config** to rebind evdev listeners."
            ),
        ),
        ConfigItem(
            label="Inspect Input Devices",
            key="action_devices_inspect",
            scope="DEFAULT",
            type_="action",
            default=_cmd_interactive_inspect("devices"),
            force_interactive=True,
            group="Exclusions",
            extended_help=(
                "**Inspect Detected Input Devices (`dusky_click devices`)**\n\n"
                "Temporarily suspends the TUI to print all evdev input devices seen by "
                "`dusky_click`, along with their names and filter status.\n\n"
                "Use this to verify touchpad exclusion or find exact device-name substrings "
                "to add to `devices.excluded_keywords`."
            ),
        ),
        ConfigItem(
            label="Edit Excluded Keywords",
            key="action_devices_native_tui",
            scope="DEFAULT",
            type_="action",
            default=_cmd_interactive_tui(),
            force_interactive=True,
            popup_message=(
                "Returned from dusky_click tui. If you saved changes (such as "
                "excluded_keywords), press F5 to reload config.toml before editing here."
            ),
            group="Exclusions",
            extended_help=(
                "**Edit `excluded_keywords` in Native TUI (`dusky_click tui`)**\n\n"
                "`devices.excluded_keywords` is a TOML array of case-insensitive evdev device "
                "name substrings (default: `touchpad`, `trackpad`, `glidepoint`, "
                "`magic trackpad`, `clickpad`).\n\n"
                "Because `TomlEngine` edits scalar values while preserving existing TOML arrays "
                "untouched, launch `dusky_click tui` here to safely add or remove keywords "
                "(or bootstrap a missing `config.toml`), then press **F5** back in Dusky TUI "
                "to refresh the file snapshot."
            ),
        ),
    ],
    3: [
        ConfigItem(
            label="Toggle Daemon",
            key="action_daemon_toggle",
            scope="DEFAULT",
            type_="action",
            default=_cmd_noninteractive("toggle"),
            force_interactive=False,
            group="Daemon",
            extended_help=(
                "**Toggle Daemon (`dusky_click toggle`)**\n\n"
                "Starts `dusky_click` if stopped, or stops it if running, and updates the "
                "state file (sending a notification if **Notifications** is enabled)."
            ),
        ),
        ConfigItem(
            label="Start Daemon",
            key="action_daemon_start",
            scope="DEFAULT",
            type_="action",
            default=_cmd_noninteractive("start"),
            force_interactive=False,
            group="Daemon",
            extended_help=(
                "**Start Daemon (`dusky_click start`)**\n\n"
                "Starts the background `dusky_click` daemon.\n\n"
                "If `config.toml` does not yet exist on disk, starting the daemon bootstraps "
                "a default configuration file automatically (press **F5** afterward to sync "
                "the file snapshot)."
            ),
        ),
        ConfigItem(
            label="Stop Daemon",
            key="action_daemon_stop",
            scope="DEFAULT",
            type_="action",
            default=_cmd_noninteractive("stop"),
            force_interactive=False,
            group="Daemon",
            extended_help=(
                "**Stop Daemon (`dusky_click stop`)**\n\n"
                "Stops the running `dusky_click` background daemon cleanly and updates the "
                "state file."
            ),
        ),
        ConfigItem(
            label="Reload Config",
            key="action_daemon_reload",
            scope="DEFAULT",
            type_="action",
            default=_cmd_noninteractive("reload"),
            force_interactive=False,
            group="Daemon",
            extended_help=(
                "**Live-Reload Configuration (`dusky_click reload`)**\n\n"
                "Sends `SIGHUP` to the active `dusky_click` daemon so changes saved to "
                "`config.toml` (mode, soundpack, edited pack files, DSP parameters, PipeWire "
                "stream format, and device filters) take effect immediately."
            ),
        ),
        ConfigItem(
            label="Daemon Status",
            key="action_daemon_status",
            scope="DEFAULT",
            type_="action",
            default=_cmd_interactive_inspect("status", status_mode=True),
            force_interactive=True,
            group="Diagnostics",
            extended_help=(
                "**Inspect Daemon Status (`dusky_click status`)**\n\n"
                "Suspends the TUI to display live daemon state, PID, active mode, soundpack, "
                "procedural preset, and runtime paths.\n\n"
                "Exit code `0` indicates the daemon is running; exit code `3` indicates it "
                "is stopped cleanly."
            ),
        ),
        ConfigItem(
            label="Foreground Debug Run",
            key="action_daemon_debug_run",
            scope="DEFAULT",
            type_="action",
            default=_cmd_interactive_debug_run(),
            force_interactive=True,
            confirm_message=(
                "Launch dusky_click in foreground debug mode? Stop any running background "
                "daemon first to avoid lock contention. Press Ctrl+C when finished."
            ),
            group="Diagnostics",
            extended_help=(
                "**Foreground Debug Session (`dusky_click run --debug`)**\n\n"
                "Runs `dusky_click` in the foreground with per-keypress dispatch latency "
                "logging enabled.\n\n"
                "- Stop the background daemon first so `$XDG_RUNTIME_DIR/dusky_click.lock` "
                "is free.\n"
                "- Press **Ctrl+C** to terminate the session and inspect the final lines "
                "before returning to the TUI."
            ),
        ),
        ConfigItem(
            label="Notifications",
            key="notifications",
            scope="general",
            type_="bool",
            default=True,
            group="General",
            extended_help=(
                "**Desktop Toggle Notifications (`general.notifications`)**\n\n"
                "Sends desktop notifications via `notify-send` whenever `dusky_click` is "
                "toggled on or off.\n\n"
                "- **Default:** `true`."
            ),
        ),
        ConfigItem(
            label="Debug Latency Log",
            key="debug",
            scope="general",
            type_="bool",
            default=False,
            warning_msg="Adds per-keypress stdout logging overhead when running `dusky_click run`.",
            group="General",
            extended_help=(
                "**Per-Keypress Latency Logging (`general.debug`)**\n\n"
                "Prints per-keypress dispatch latency measurements to stdout whenever "
                "`dusky_click run` is active.\n\n"
                "- **Default:** `false`.\n"
                "- **Recommendation:** Keep disabled for normal daily use; use "
                "**Foreground Debug Run** above for one-off diagnostics."
            ),
        ),
        ConfigItem(
            label="Soundpack Directory",
            key="soundpack_dir",
            scope="audio",
            type_="string",
            default="",
            group="General",
            extended_help=(
                "**Soundpack Root Directory Override (`audio.soundpack_dir`)**\n\n"
                "Optional custom root directory containing `<pack>/config.json` folders.\n\n"
                "- **Empty string `\"\"` (default):** Dynamically resolves to "
                "`$XDG_CONFIG_HOME/dusky_click` (`~/.config/dusky_click`).\n"
                "- **Tilde expansion:** Leading `~/` paths are expanded automatically by "
                "`dusky_click`.\n"
                "- **Refresh list:** Re-open Dusky TUI after changing this path to rescan "
                "available soundpacks."
            ),
        ),
        ConfigItem(
            label="State File Override",
            key="state_file",
            scope="general",
            type_="string",
            default="",
            group="General",
            extended_help=(
                "**State File Path Override (`general.state_file`)**\n\n"
                "Optional custom path for the `True`/`False` toggle state file.\n\n"
                "- **Empty string `\"\"` (default):** Dynamically resolves to "
                "`$XDG_CONFIG_HOME/dusky/settings/dusky_click` "
                "(`~/.config/dusky/settings/dusky_click`).\n"
                "- **Tilde expansion:** Leading `~/` paths are expanded automatically by "
                "`dusky_click`."
            ),
        ),
    ],
    4: [
        ConfigItem(
            label="Default Soundpack",
            key="preset_default_soundpack",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=_PRESET_CONFIRM,
            preset_payload={
                "audio.mode": "soundpack",
                "audio.soundpack": _DEFAULT_SOUNDPACK,
                "audio.preset": "thocky_linear",
                "audio.volume": 0.85,
                "audio.stereo_width": 0.35,
                "synthesis.enable_key_release": True,
                "synthesis.release_volume": 0.35,
                "synthesis.randomization": 0.50,
                "synthesis.stabilizer_depth": 1.00,
            },
            group="Soundpack",
            extended_help=(
                "**Default Soundpack Snapshot (`audio_pack_1`)**\n\n"
                "Activates native sample-pack mode using `audio_pack_1` with balanced volume "
                "(`0.85`), gentle column spatialization (`0.35`), and `thocky_linear` as "
                "automatic ISO fallback.\n\n"
                "- **Strict snapshot:** Unlisted PipeWire, Device, and General keys revert "
                "to factory defaults (`excluded_keywords` is preserved)."
            ),
        ),
        ConfigItem(
            label="Thocky Linear",
            key="preset_thocky_linear",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=_PRESET_CONFIRM,
            preset_payload={
                "audio.mode": "procedural",
                "audio.preset": "thocky_linear",
                "audio.volume": 0.85,
                "audio.stereo_width": 0.35,
                "synthesis.enable_key_release": True,
                "synthesis.release_volume": 0.35,
                "synthesis.randomization": 0.50,
                "synthesis.stabilizer_depth": 1.00,
            },
            group="Procedural Profiles",
            extended_help=(
                "**Thocky Linear Snapshot (Procedural)**\n\n"
                "Switches to procedural DSP with deep PBT gasket-mount linear thock "
                "(`volume = 0.85`, `stereo_width = 0.35`, key release enabled).\n\n"
                "- **Strict snapshot:** Unlisted PipeWire, Device, and General keys revert "
                "to factory defaults (`excluded_keywords` is preserved)."
            ),
        ),
        ConfigItem(
            label="Creamy Tactile",
            key="preset_creamy_tactile",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=_PRESET_CONFIRM,
            preset_payload={
                "audio.mode": "procedural",
                "audio.preset": "creamy_tactile",
                "audio.volume": 0.85,
                "audio.stereo_width": 0.40,
                "synthesis.enable_key_release": True,
                "synthesis.release_volume": 0.40,
                "synthesis.randomization": 0.55,
                "synthesis.stabilizer_depth": 1.10,
            },
            group="Procedural Profiles",
            extended_help=(
                "**Creamy Tactile Snapshot (Procedural)**\n\n"
                "Switches to procedural DSP with marbly, resonant lubed tactile tuning, "
                "fuller key-up release (`0.40`), gentle stereo spread (`0.40`), and richer "
                "stabilizer depth (`1.10`).\n\n"
                "- **Strict snapshot:** Unlisted PipeWire, Device, and General keys revert "
                "to factory defaults (`excluded_keywords` is preserved)."
            ),
        ),
        ConfigItem(
            label="Crisp Clicky",
            key="preset_crisp_clicky",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=_PRESET_CONFIRM,
            preset_payload={
                "audio.mode": "procedural",
                "audio.preset": "crisp_clicky",
                "audio.volume": 0.75,
                "audio.stereo_width": 0.45,
                "synthesis.enable_key_release": True,
                "synthesis.release_volume": 0.30,
                "synthesis.randomization": 0.45,
                "synthesis.stabilizer_depth": 1.05,
            },
            group="Procedural Profiles",
            extended_help=(
                "**Crisp Clicky Snapshot (Procedural)**\n\n"
                "Switches to procedural DSP with sharp click-bar mechanical snap, moderated "
                "master gain (`0.75`), and controlled release volume (`0.30`).\n\n"
                "- **Strict snapshot:** Unlisted PipeWire, Device, and General keys revert "
                "to factory defaults (`excluded_keywords` is preserved)."
            ),
        ),
        ConfigItem(
            label="Vintage Typewriter",
            key="preset_typewriter",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=_PRESET_CONFIRM,
            preset_payload={
                "audio.mode": "procedural",
                "audio.preset": "typewriter",
                "audio.volume": 0.90,
                "audio.stereo_width": 0.55,
                "synthesis.enable_key_release": True,
                "synthesis.release_volume": 0.45,
                "synthesis.randomization": 0.65,
                "synthesis.stabilizer_depth": 1.25,
            },
            group="Procedural Profiles",
            extended_help=(
                "**Vintage Typewriter Snapshot (Procedural)**\n\n"
                "Switches to procedural DSP with mechanical hammer timbre, subtle steel ring, "
                "wider stereo panning (`0.55`), expressive randomization (`0.65`), and heavier "
                "stabilizer weight (`1.25`).\n\n"
                "- **Strict snapshot:** Unlisted PipeWire, Device, and General keys revert "
                "to factory defaults (`excluded_keywords` is preserved)."
            ),
        ),
        ConfigItem(
            label="Minimal Tick",
            key="preset_minimal_tick",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=_PRESET_CONFIRM,
            preset_payload={
                "audio.mode": "procedural",
                "audio.preset": "minimal_tick",
                "audio.volume": 0.70,
                "audio.stereo_width": 0.20,
                "synthesis.enable_key_release": False,
                "synthesis.release_volume": 0.20,
                "synthesis.randomization": 0.25,
                "synthesis.stabilizer_depth": 0.80,
            },
            group="Procedural Profiles",
            extended_help=(
                "**Minimal Tick Snapshot (Procedural)**\n\n"
                "Switches to procedural DSP with an ultra-short, low-fatigue precision tick, "
                "key-release sounds disabled, tight stereo focus (`0.20`), and clean "
                "transients (`0.25`).\n\n"
                "- **Strict snapshot:** Unlisted PipeWire, Device, and General keys revert "
                "to factory defaults (`excluded_keywords` is preserved)."
            ),
        ),
        ConfigItem(
            label="Silent Studio Tactile",
            key="preset_silent_tactile",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=_PRESET_CONFIRM,
            preset_payload={
                "audio.mode": "procedural",
                "audio.preset": "silent_tactile",
                "audio.volume": 0.65,
                "audio.stereo_width": 0.25,
                "synthesis.enable_key_release": True,
                "synthesis.release_volume": 0.25,
                "synthesis.randomization": 0.40,
                "synthesis.stabilizer_depth": 0.90,
            },
            group="Procedural Profiles",
            extended_help=(
                "**Silent Studio Tactile Snapshot (Procedural)**\n\n"
                "Switches to procedural DSP with dampened O-ring quiet studio tactile thud "
                "tuned for late-night or shared-room typing (`volume = 0.65`, release `0.25`).\n\n"
                "- **Strict snapshot:** Unlisted PipeWire, Device, and General keys revert "
                "to factory defaults (`excluded_keywords` is preserved)."
            ),
        ),
        ConfigItem(
            label="Factory Reset",
            key="preset_factory_reset",
            scope="DEFAULT",
            type_="preset",
            default=None,
            confirm_message=(
                "Reset all 20 managed dusky_click settings to factory defaults? "
                "(devices.excluded_keywords will remain unchanged.)"
            ),
            preset_payload={"__ALL_DEFAULTS__": True},
            group="Reset",
            extended_help=(
                "**Factory Reset (`__ALL_DEFAULTS__`)**\n\n"
                "Reverts every schema-managed scalar key across `[audio]`, `[synthesis]`, "
                "`[devices]`, and `[general]` to the upstream defaults defined in "
                "`dusky_click/src/config.rs` (including `audio.mode = \"soundpack\"` and "
                "`audio.soundpack = \"audio_pack_1\"`).\n\n"
                "- **Preserved:** `devices.excluded_keywords` is untouched.\n"
                "- **Apply live:** Run **System -> Reload Config** (SIGHUP) after resetting."
            ),
        ),
    ],
}

if __name__ == "__main__":
    import subprocess

    script_path = Path(__file__).resolve()
    main_router = _DUSKY_TUI_ROOT / "python" / "main" / "main.py"
    sys.exit(
        subprocess.run(
            [sys.executable, str(main_router), str(script_path), *sys.argv[1:]]
        ).returncode
    )
