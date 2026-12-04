#!/usr/bin/env python3
"""
===============================================================================
DUSKY TUI: DUSKY WAVES CONFIGURATION SCHEMA
===============================================================================
Target: ~/.config/dusky/waves/config.json
Engine: json_engine
"""

import os
import sys
from pathlib import Path

_DUSKY_TUI_ROOT = Path.home() / "user_scripts" / "dusky_tui"
if str(_DUSKY_TUI_ROOT) not in sys.path:
    sys.path.insert(0, str(_DUSKY_TUI_ROOT))

_CONFIG_ROOT = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")

from python.frontend.core_types import ConfigItem

# =============================================================================
# 1. CORE APPLICATION ROUTING
# =============================================================================
ENGINE_TYPE = "json"
TARGET_FILE = str(_CONFIG_ROOT / "dusky/waves/config.json")
APP_TITLE = "Dusky Waves"

# =============================================================================
# 2. UI & ENVIRONMENT BEHAVIOR
# =============================================================================
DEFAULT_MODE = "auto"
THEME_FILE = str(_CONFIG_ROOT / "matugen/generated/dusky_tui.json")

# =============================================================================
# 3. TABS DEFINITION
# =============================================================================
TABS = [
    "Style",
    "Motion",
    "Effects",
    "Audio",
    "Advanced",
]

# =============================================================================
# 4. SCHEMA DEFINITION
# =============================================================================
SCHEMA = {
    # -------------------------------------------------------------------------
    # TAB 0: STYLE
    # -------------------------------------------------------------------------
    0: [
        ConfigItem(
            label="Toggle Dusky Waves Service",
            key="dusky_waves.service",
            scope="user",
            type_="bool",
            default=False,
            engine_type_override="systemd",
            group="Service",
            extended_help="Enable and start dusky_waves.service, or disable and stop it. Enabled services start with your graphical session.",
        ),
        ConfigItem(
            label="Style Mode",
            key="style",
            scope="DEFAULT",
            type_="cycle",
            options=[
                "bars",
                "segments",
                "dots",
                "wave",
                "line",
                "radial",
                "circle",
                "spectrum",
                "aurora",
                "psychedelic",
                "kaleidoscope",
                "nebula",
                "lightning",
                "perimeter",
                "monitor",
                "horizon",
                "ripples",
                "helix",
                "prism",
            ],
            default="bars",
            group="Appearance",
            extended_help="Geometric and shader rendering style for Dusky Waves (19 built-in styles).",
        ),
        ConfigItem(
            label="Layer",
            key="layer",
            scope="DEFAULT",
            type_="cycle",
            options=["background", "bottom", "top", "overlay"],
            default="bottom",
            group="Appearance",
            extended_help="Wayland layer-shell plane: 'background' (behind wallpaper/desktop widgets), 'bottom' (above wallpaper, behind normal windows), 'top' (above normal windows and bars), or 'overlay' (above all windows, including fullscreen apps).",
        ),
        ConfigItem(
            label="Position",
            key="position",
            scope="DEFAULT",
            type_="cycle",
            options=["top", "center", "bottom"],
            default="top",
            group="Appearance",
            extended_help="Screen edge anchor for linear styles (fullscreen styles span the entire output).",
        ),
        ConfigItem(
            label="Monitors",
            key="monitors",
            scope="DEFAULT",
            type_="cycle",
            options=["primary", "all"],
            default="primary",
            group="Appearance",
            extended_help="Target 'primary' (focused Hyprland output or first monitor) or 'all' connected monitors. A specific connector name (e.g. 'DP-1') can also be set directly in config.json.",
        ),
        ConfigItem(
            label="Mirror Output",
            key="mirror",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Appearance",
            extended_help="Mirrors the first half of the spectrum symmetrically onto the second half.",
        ),
        ConfigItem(
            label="Rounded Shape",
            key="shape_rounded",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Appearance",
            extended_help="Rounds bar tips (top, center, and bottom), segment blocks, and radial bars.",
        ),
        ConfigItem(
            label="Peak Hold Caps",
            key="peak_caps",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Appearance",
            extended_help="Displays gravity-decaying peak-hold indicator caps on bars, segments, and radial styles.",
        ),
        ConfigItem(
            label="Bars Count",
            key="bars",
            scope="DEFAULT",
            type_="int",
            min_val=16,
            max_val=256,
            step=2,
            default=72,
            group="Geometry",
            extended_help="Number of frequency bands (16-256, even counts for stereo Cava output).",
        ),
        ConfigItem(
            label="Segments Count",
            key="segments_count",
            scope="DEFAULT",
            type_="int",
            min_val=1,
            max_val=128,
            step=2,
            default=18,
            group="Geometry",
            extended_help="Number of vertical LED blocks per bar in Segments style (1-128).",
        ),
        ConfigItem(
            label="Visualizer Height (%)",
            key="height_pct",
            scope="DEFAULT",
            type_="float",
            min_val=0.05,
            max_val=1.00,
            step=0.05,
            default=0.50,
            group="Geometry",
            extended_help="Fraction of monitor height occupied by the visualizer content band (0.05-1.00).",
        ),
        ConfigItem(
            label="Thickness (%)",
            key="thickness",
            scope="DEFAULT",
            type_="float",
            min_val=0.05,
            max_val=1.00,
            step=0.05,
            default=0.80,
            group="Geometry",
            extended_help="Width of bars, dots, or traces relative to their allocated spacing (0.05-1.00).",
        ),
    ],
    # -------------------------------------------------------------------------
    # TAB 1: MOTION
    # -------------------------------------------------------------------------
    1: [
        ConfigItem(
            label="Framerate (FPS)",
            key="fps",
            scope="DEFAULT",
            type_="int",
            min_val=1,
            max_val=240,
            step=5,
            default=60,
            group="Performance",
            extended_help="Target rendering and Cava sampling framerate in FPS (1-240), paced with Wayland frame callbacks.",
        ),
        ConfigItem(
            label="Smoothing Alpha",
            key="smoothing",
            scope="DEFAULT",
            type_="float",
            min_val=0.00,
            max_val=0.99,
            step=0.05,
            default=0.50,
            group="Dynamics",
            extended_help="Frame-rate-independent decay smoothing calibrated to 60 Hz (0.00 = instant, 0.99 = slowest).",
        ),
        ConfigItem(
            label="Visual Gain",
            key="gain",
            scope="DEFAULT",
            type_="float",
            min_val=0.0,
            max_val=10.0,
            step=0.1,
            default=1.0,
            group="Dynamics",
            extended_help="Amplitude multiplier applied to incoming Cava spectrum bands (0.0-10.0).",
        ),
        ConfigItem(
            label="Idle Wave Animation",
            key="idle_wave",
            scope="DEFAULT",
            type_="bool",
            default=True,
            group="Idle State",
            extended_help="Plays a gentle multi-harmonic wave while audio is silent. Disable to clear to transparent at 0% idle CPU.",
        ),
    ],
    # -------------------------------------------------------------------------
    # TAB 2: EFFECTS
    # -------------------------------------------------------------------------
    2: [
        ConfigItem(
            label="Fade Direction",
            key="fade_direction",
            scope="DEFAULT",
            type_="cycle",
            options=["fade_to_base", "fade_to_tip", "solid"],
            default="fade_to_base",
            group="Visual Effects",
            extended_help="Alpha gradient direction from base to tip ('fade_to_base' leaves vivid tips).",
        ),
        ConfigItem(
            label="Fade Amount",
            key="fade_amount",
            scope="DEFAULT",
            type_="float",
            min_val=0.00,
            max_val=1.00,
            step=0.05,
            default=0.80,
            group="Visual Effects",
            extended_help="Transparency depth on the faded end (0.00 = solid, 1.00 = fully transparent).",
        ),
        ConfigItem(
            label="Outer Glow / Bloom",
            key="bloom",
            scope="DEFAULT",
            type_="float",
            min_val=0.00,
            max_val=1.00,
            step=0.05,
            default=1.00,
            group="Visual Effects",
            extended_help="Intensity of the neon halo radiating outward into the background (0.00-1.00).",
        ),
        ConfigItem(
            label="Inner Glow / Highlight",
            key="inner_glow",
            scope="DEFAULT",
            type_="float",
            min_val=0.00,
            max_val=1.00,
            step=0.05,
            default=0.70,
            group="Visual Effects",
            extended_help="Intensity of the bright rim highlight inside active wave and bar edges (0.00-1.00).",
        ),
        ConfigItem(
            label="Liquid Specular Shine",
            key="specular_shine",
            scope="DEFAULT",
            type_="float",
            min_val=0.00,
            max_val=1.00,
            step=0.05,
            default=0.30,
            group="Visual Effects",
            extended_help="Animated liquid-glass light glint sweeping across active crests (0.00-1.00).",
        ),
        ConfigItem(
            label="Stardust Sparkles",
            key="stardust",
            scope="DEFAULT",
            type_="float",
            min_val=0.00,
            max_val=1.00,
            step=0.05,
            default=0.10,
            group="Visual Effects",
            extended_help="Floating sparkle particles drifting through active shapes and Nebula clouds (0.00-1.00).",
        ),
        ConfigItem(
            label="Frosted Glass (Hyprland Blur)",
            key="glass_blur",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Visual Effects",
            extended_help="Applies the Hyprland dusky_waves_blur layer rule (ignore_alpha = 0.5). Works best on solid or low-bloom bar styles; disabled by default to avoid frosted contours around soft glow halos.",
        ),
    ],
    # -------------------------------------------------------------------------
    # TAB 3: AUDIO
    # -------------------------------------------------------------------------
    3: [
        ConfigItem(
            label="Noise Reduction",
            key="cava_noise_reduction",
            scope="DEFAULT",
            type_="float",
            min_val=0.00,
            max_val=1.00,
            step=0.01,
            default=0.77,
            group="Cava (PipeWire 16-bit)",
            extended_help="Cava internal smoothing/noise reduction factor mapped to 0-100 (default 0.77).",
        ),
        ConfigItem(
            label="Lower Freq Cutoff (Hz)",
            key="cava_lower_freq",
            scope="DEFAULT",
            type_="int",
            min_val=20,
            max_val=19999,
            step=10,
            default=50,
            group="Cava (PipeWire 16-bit)",
            extended_help="Lower frequency cutoff passed to Cava in Hz (20-19999, clamped below upper cutoff).",
        ),
        ConfigItem(
            label="Upper Freq Cutoff (Hz)",
            key="cava_upper_freq",
            scope="DEFAULT",
            type_="int",
            min_val=21,
            max_val=20000,
            step=500,
            default=10000,
            group="Cava (PipeWire 16-bit)",
            extended_help="Upper frequency cutoff passed to Cava in Hz (21-20000, clamped above lower cutoff).",
        ),
        ConfigItem(
            label="PipeWire Audio Source",
            key="cava_source",
            scope="DEFAULT",
            type_="cycle",
            options=["", "auto"],
            default="",
            group="Cava (PipeWire 16-bit)",
            extended_help="Audio monitor source: '' (Cava default PipeWire sink) or 'auto'. Specific PipeWire node names/serials can also be edited directly in config.json.",
        ),
    ],
    # -------------------------------------------------------------------------
    # TAB 4: ADVANCED
    # -------------------------------------------------------------------------
    4: [
        ConfigItem(
            label="Rendering Enabled",
            key="enabled",
            scope="DEFAULT",
            type_="bool",
            default=True,
            group="System",
            extended_help="Show or hide the visualizer while dusky_waves.service is running without stopping the service.",
        ),
        ConfigItem(
            label="GPU Acceleration (Vulkan / EGL)",
            key="gpu_acceleration",
            scope="DEFAULT",
            type_="bool",
            default=True,
            group="System",
            extended_help="Use hardware wgpu acceleration (Vulkan first, Wayland EGL fallback) instead of CPU tiny-skia rendering.",
        ),
    ],
}

# =============================================================================
# DIRECT EXECUTION HANDLER
# =============================================================================
if __name__ == "__main__":
    script_path = Path(__file__).resolve()
    main_router = Path.home() / "user_scripts" / "dusky_tui" / "python" / "main" / "main.py"

    if main_router.exists():
        os.execv(sys.executable, [sys.executable, str(main_router), str(script_path), *sys.argv[1:]])
    else:
        print(f"[-] Error: Main Dusky TUI router not found at {main_router}", file=sys.stderr)
        sys.exit(1)
