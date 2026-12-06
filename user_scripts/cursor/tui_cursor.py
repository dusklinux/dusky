#!/usr/bin/env python3
"""
===============================================================================
DUSKY TUI: CURSOR CONFIGURATION SCHEMA
===============================================================================
Target: $XDG_CONFIG_HOME/dusky/settings/cursor.conf
Engine: env (KEY=VALUE store consumed by dusky_cursor.py and cursor_size.py)

Controls cursor theme selection, pointer size, and Matugen-adaptive or custom
RGB color recoloring across all desktop layers (Hyprland compositor, GTK 3/4,
Qt 5/6, Firefox/Electron, and systemd session environment).
===============================================================================
"""

import shlex
import sys
from pathlib import Path

# Inject cursor root (for cursor_core) and Dusky TUI root into sys.path dynamically.
_CURSOR_DIR = Path(__file__).resolve().parent
_USER_SCRIPTS_DIR = _CURSOR_DIR.parent
_DUSKY_TUI_ROOT = _USER_SCRIPTS_DIR / "dusky_tui"
_DUSKY_CURSOR_SCRIPT = _CURSOR_DIR / "color" / "dusky_cursor.py"

for _p in (str(_CURSOR_DIR), str(_DUSKY_TUI_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cursor_core as core
from python.frontend.core_types import ConfigItem


def _cursor_cmd(*flags: str) -> str:
    return " ".join(
        [shlex.quote(sys.executable), shlex.quote(str(_DUSKY_CURSOR_SCRIPT)), *map(shlex.quote, flags)]
    )


# =============================================================================
# 1. CORE APPLICATION ROUTING
# =============================================================================
ENGINE_TYPE = "env"
TARGET_FILE = str(core.CURSOR_CONF)
APP_TITLE = "Cursor Settings"

# =============================================================================
# 2. UI & ENVIRONMENT BEHAVIOR
# =============================================================================
DEFAULT_MODE = "auto"
THEME_FILE = str(core.MATUGEN_TUI_JSON)
ENABLE_USER_PRESETS = True
USER_PRESETS_TAB = "Presets"

try:
    _conf_theme, _conf_size = core.load_conf_theme_size()
    _DETECTED_THEME = _conf_theme or core.LOGICAL_THEME
    _DETECTED_SIZE = _conf_size or core.detect_size(
        prefer_conf=True,
        fallback=core.DEFAULT_FALLBACK_SIZE,
        theme=_DETECTED_THEME,
    )
except Exception:
    _DETECTED_THEME = core.LOGICAL_THEME
    _DETECTED_SIZE = core.DEFAULT_FALLBACK_SIZE


def _discover_themes_with_hints() -> tuple[list[str], list[str]]:
    ordered = core.discover_themes()
    hints_map = {
        "Dusky": "Matugen-adaptive A/B theme (rebuilt from wallpaper colors)",
        "Bibata-Modern-Classic": "Upstream Bibata theme (black pointer, white edge)",
        "Adwaita": "GNOME standard system cursor",
    }
    hints = [hints_map.get(t, "Installed cursor theme") for t in ordered]
    return ordered, hints


def _discover_sizes_with_hints(theme: str, current_size: int) -> tuple[list[str], list[str]]:
    native = core.theme_native_sizes(theme)
    sizes = sorted({s for s in native if 12 <= s <= 96})
    if not sizes:
        sizes = [16, 20, 24, 28, 32, 36, 40, 48, 56, 64]
    if current_size not in sizes:
        sizes = sorted({*sizes, current_size})

    labels = {
        16: "16px (Compact)",
        20: "20px (Dusky Default)",
        24: "24px (Standard)",
        32: "32px (HiDPI / 1440p)",
        48: "48px (4K UHD)",
        64: "64px (Large)",
    }
    options = [str(s) for s in sizes]
    hints = [labels.get(s, f"{s}px") for s in sizes]
    return options, hints


DISCOVERED_THEMES, THEME_HINTS = _discover_themes_with_hints()
SIZE_OPTIONS, SIZE_HINTS = _discover_sizes_with_hints(_DETECTED_THEME, _DETECTED_SIZE)

TAB_NOTICES = {
    0: [
        {
            "level": "info",
            "position": "top",
            "message": "Select theme and pointer size. Run **Apply Changes** to push updates across all desktop layers without restarting.",
        },
        {
            "level": "info",
            "position": "bottom",
            "message": "**Wayland Note**: Pointer changes apply immediately via A/B theme switching with zero size jumps; move across a surface if a client caches its active shape.",
        },
    ],
    1: [
        {
            "level": "info",
            "position": "top",
            "message": "Color customizations apply to the **Dusky** theme. Set to 'matugen' to follow your wallpaper automatically.",
        },
        {
            "level": "info",
            "position": "bottom",
            "message": "**Wayland Note**: Rebuilding writes into the alternate Dusky slot so every running app reloads the new palette cleanly.",
        },
    ],
    2: {
        "level": "info",
        "position": "top",
        "message": "Press Enter on any color preset to write it to cursor.conf, then run **Apply Changes** on the Cursor tab.",
    },
}

# =============================================================================
# 3. TABS DEFINITION
# =============================================================================
TABS = [
    "Cursor",
    "Colors",
    "Presets",
]

COLOR_PRESETS = [
    "matugen",
    "#ffffff",
    "#000000",
    "#ff5555",
    "#faba72",
    "#f8e369",
    "#5ff08a",
    "#5fd8f0",
    "#5f8ff0",
    "#b48cf2",
    "#f06cb0",
    "#83d5c6",
]

COLOR_HINTS = [
    "Matugen",
    "White (#ffffff)",
    "Black (#000000)",
    "Red (#ff5555)",
    "Orange (#faba72)",
    "Yellow (#f8e369)",
    "Green (#5ff08a)",
    "Cyan (#5fd8f0)",
    "Blue (#5f8ff0)",
    "Purple (#b48cf2)",
    "Pink (#f06cb0)",
    "Mint (#83d5c6)",
]

# =============================================================================
# 4. SCHEMA DEFINITION
# =============================================================================
SCHEMA: dict[int, list[ConfigItem]] = {
    # -------------------------------------------------------------------------
    # TAB 0: CURSOR THEME & SIZE
    # -------------------------------------------------------------------------
    0: [
        ConfigItem(
            label="Cursor Theme",
            key="THEME",
            scope="DEFAULT",
            type_="picker",
            default=_DETECTED_THEME,
            options=DISCOVERED_THEMES,
            hints=THEME_HINTS,
            group="Theme & Size",
            extended_help=(
                "**Cursor Theme**\n\n"
                "Selects the active pointer theme:\n"
                "• **Dusky**: Dynamically recolored from your wallpaper/Matugen theme or custom colors.\n"
                "• **Bibata-Modern-Classic**: Clean black arrow with white border.\n"
                "• **Adwaita**: Standard GNOME cursor."
            ),
        ),
        ConfigItem(
            label="Cursor Size",
            key="SIZE",
            scope="DEFAULT",
            type_="picker",
            default=str(_DETECTED_SIZE),
            options=SIZE_OPTIONS,
            hints=SIZE_HINTS,
            group="Theme & Size",
            extended_help=(
                "**Cursor Size**\n\n"
                "Pointer size in pixels matching the active theme's native bitmap sizes.\n"
                "Synchronized with Hyprland shortcuts (SUPER + SHIFT + +/-)."
            ),
        ),
        ConfigItem(
            label="Apply Changes",
            key="action_apply",
            scope="DEFAULT",
            type_="action",
            default=_cursor_cmd("--apply"),
            group="Actions",
            extended_help=(
                "**Apply Changes**\n\n"
                "Applies theme and size immediately across Hyprland, gsettings, GTK 3/4, "
                "default/index.theme, and the systemd session environment. Rebuilds Dusky "
                "automatically whenever colors changed, and skips rebuilding when only size "
                "or a stock theme changed."
            ),
        ),
        ConfigItem(
            label="Restore Bibata Stock Theme",
            key="action_restore_bibata",
            scope="DEFAULT",
            type_="action",
            default=_cursor_cmd("--restore"),
            group="Actions",
            confirm_message="Restore Bibata-Modern-Classic cursor theme across all layers?",
            extended_help=(
                "**Restore Bibata Stock Theme**\n\n"
                "Switches the compositor, GTK, and session configuration back to the stock "
                "Bibata-Modern-Classic theme. The Dusky theme slots remain installed."
            ),
        ),
        ConfigItem(
            label="Check Cursor Status",
            key="action_check_status",
            scope="DEFAULT",
            type_="action",
            default=_cursor_cmd("--status"),
            group="Actions",
            extended_help=(
                "**Check Cursor Status**\n\n"
                "Verifies current cursor theme, active A/B slot, size, palette, and persistent layer sync."
            ),
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 1: DUSKY THEME RECOLOR
    # -------------------------------------------------------------------------
    1: [
        ConfigItem(
            label="Border Outline",
            key="BORDER",
            scope="DEFAULT",
            type_="color",
            default="matugen",
            options=COLOR_PRESETS,
            hints=COLOR_HINTS,
            group="Dusky Theme Recolor",
            extended_help=(
                "**Border Outline**\n\n"
                "The light outer border edge of the pointer.\n"
                "Set to `matugen` to automatically follow your wallpaper accent."
            ),
        ),
        ConfigItem(
            label="Base Fill",
            key="BASE",
            scope="DEFAULT",
            type_="color",
            default="matugen",
            options=COLOR_PRESETS,
            hints=COLOR_HINTS,
            group="Dusky Theme Recolor",
            extended_help=(
                "**Base Fill**\n\n"
                "The dark interior fill of the pointer.\n"
                "Set to `matugen` to automatically derive a deep tone from the accent."
            ),
        ),
        ConfigItem(
            label="Accent Override",
            key="ACCENT",
            scope="DEFAULT",
            type_="color",
            default="matugen",
            options=COLOR_PRESETS,
            hints=COLOR_HINTS,
            group="Dusky Theme Recolor",
            extended_help=(
                "**Accent Override**\n\n"
                "Global accent override for border outline and derived base fill.\n"
                "Set to `matugen` to follow your wallpaper colors."
            ),
        ),
        ConfigItem(
            label="Spinner Background",
            key="WATCH_BG",
            scope="DEFAULT",
            type_="color",
            default="matugen",
            options=COLOR_PRESETS,
            hints=COLOR_HINTS,
            group="Dusky Theme Recolor",
            extended_help=(
                "**Spinner Background**\n\n"
                "Background fill for loading and busy pointers.\n"
                "Set to `matugen` to follow your wallpaper background."
            ),
        ),
        ConfigItem(
            label="Apply & Rebuild Theme",
            key="action_apply_colors",
            scope="DEFAULT",
            type_="action",
            default=_cursor_cmd("--rebuild", "--theme", core.LOGICAL_THEME),
            group="Actions",
            extended_help=(
                "**Apply & Rebuild Theme**\n\n"
                "Forces a fresh rebuild of the Dusky theme bitmaps into the alternate A/B slot, "
                "activates Dusky, and applies it across all desktop layers immediately."
            ),
        ),
        ConfigItem(
            label="Reset Colors to Matugen",
            key="action_reset_colors",
            scope="DEFAULT",
            type_="action",
            default=_cursor_cmd("--reset-colors"),
            group="Actions",
            confirm_message="Reset all color overrides to follow Matugen?",
            extended_help="Resets color overrides in cursor.conf to 'matugen', restoring automatic wallpaper theming.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 2: CURATED PRESETS
    # -------------------------------------------------------------------------
    2: [
        ConfigItem(
            label="Matugen Adaptive",
            key="pre_matugen_adaptive",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Adaptive Presets",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "matugen",
                "BORDER": "matugen",
                "ACCENT": "matugen",
                "WATCH_BG": "matugen",
            },
            confirm_message="Switch to Matugen adaptive colors?",
            extended_help="Automatically adapts cursor colors to your wallpaper whenever you switch themes.",
        ),
        ConfigItem(
            label="Bibata Classic (Black & White)",
            key="pre_bibata_bw",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Curated Themes",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "#000000",
                "BORDER": "#ffffff",
                "ACCENT": "#ffffff",
                "WATCH_BG": "#000000",
            },
            confirm_message="Apply Bibata Classic Black & White colors?",
            extended_help="High-contrast black fill with pure white outline.",
        ),
        ConfigItem(
            label="Pure White Minimal",
            key="pre_white_minimal",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Curated Themes",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "#ffffff",
                "BORDER": "#000000",
                "ACCENT": "#ffffff",
                "WATCH_BG": "#ffffff",
            },
            confirm_message="Apply Pure White Minimal colors?",
            extended_help="Inverted white fill with crisp black outline.",
        ),
        ConfigItem(
            label="Sunset Orange",
            key="pre_sunset_orange",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Curated Themes",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "#2b1704",
                "BORDER": "#faba72",
                "ACCENT": "#faba72",
                "WATCH_BG": "#1a0f02",
            },
            confirm_message="Apply Sunset Orange preset?",
            extended_help="Warm amber border with deep espresso fill.",
        ),
        ConfigItem(
            label="Neon Cyan",
            key="pre_neon_cyan",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Curated Themes",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "#04202b",
                "BORDER": "#5fd8f0",
                "ACCENT": "#5fd8f0",
                "WATCH_BG": "#02141a",
            },
            confirm_message="Apply Neon Cyan preset?",
            extended_help="Vibrant cyan outline with deep navy fill.",
        ),
        ConfigItem(
            label="Emerald Green",
            key="pre_emerald_green",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Curated Themes",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "#042b10",
                "BORDER": "#5ff08a",
                "ACCENT": "#5ff08a",
                "WATCH_BG": "#021a0a",
            },
            confirm_message="Apply Emerald Green preset?",
            extended_help="Lush green outline with deep forest fill.",
        ),
        ConfigItem(
            label="Cyberpunk Pink",
            key="pre_cyberpunk_pink",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Curated Themes",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "#2b041a",
                "BORDER": "#f06cb0",
                "ACCENT": "#f06cb0",
                "WATCH_BG": "#1a0210",
            },
            confirm_message="Apply Cyberpunk Pink preset?",
            extended_help="Hot neon pink outline with deep plum fill.",
        ),
        ConfigItem(
            label="Pastel Purple",
            key="pre_pastel_purple",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Curated Themes",
            preset_payload={
                "THEME": "Dusky",
                "BASE": "#1f1433",
                "BORDER": "#b48cf2",
                "ACCENT": "#b48cf2",
                "WATCH_BG": "#120c1f",
            },
            confirm_message="Apply Pastel Purple preset?",
            extended_help="Soft lavender outline with midnight violet fill.",
        ),
    ],
}

# =============================================================================
# DIRECT EXECUTION HANDLER
# =============================================================================
if __name__ == "__main__":
    import subprocess

    script_path = Path(__file__).resolve()
    main_router = _DUSKY_TUI_ROOT / "python" / "main" / "main.py"

    if main_router.exists():
        sys.exit(
            subprocess.run(
                [sys.executable, str(main_router), str(script_path)] + sys.argv[1:]
            ).returncode
        )
    else:
        print(f"[-] Error: Main Dusky TUI router not found at {main_router}", file=sys.stderr)
        sys.exit(1)
