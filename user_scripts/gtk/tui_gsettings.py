#!/usr/bin/env python3
"""GTK application preferences for Hyprland, using installed schema metadata."""
import os
import sys
from pathlib import Path
from typing import Any
lazy import shlex
lazy import shutil

_SCRIPT_PATH = Path(__file__).resolve()
_USER_SCRIPTS_DIR = _SCRIPT_PATH.parents[1]
_DUSKY_TUI_ROOT = _USER_SCRIPTS_DIR / "dusky_tui"
_CURSOR_DIR = _USER_SCRIPTS_DIR / "cursor"

for _p in (str(_DUSKY_TUI_ROOT), str(_CURSOR_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

if __name__ == "__main__":
    if sys.argv[1:] == ["--sync-cursor"]:
        from python.engines.gsettings import GSettingsEngine

        engine = GSettingsEngine()
        if not engine.sync_cursor_wayland():
            print(engine.last_sync_error, file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    router = _DUSKY_TUI_ROOT / "python/main/main.py"
    if not router.is_file():
        print(f"Error: Dusky TUI router not found at {router}", file=sys.stderr)
        sys.exit(1)
    os.execv(sys.executable, [sys.executable, str(router), str(_SCRIPT_PATH), *sys.argv[1:]])

import cursor_core
from python.engines.gsettings import GSettingsEngine, INTEGER_LIMITS, SCALAR_KINDS
from python.frontend.core_types import ConfigItem

# Metadata is required for truthful defaults and typed controls.
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio


def _xdg(var: str, fallback: Path) -> Path:
    val = os.environ.get(var, "").strip()
    return Path(val) if val.startswith("/") else fallback


HOME = Path.home()
CONFIG_HOME = _xdg("XDG_CONFIG_HOME", HOME / ".config")
DATA_HOME = _xdg("XDG_DATA_HOME", HOME / ".local/share")

ENGINE_TYPE = "gsettings"
TARGET_FILE = str(CONFIG_HOME / "dconf/user")
APP_TITLE = "Dusky GSettings Manager"
DEFAULT_MODE = "auto"
THEME_FILE = str(CONFIG_HOME / "matugen/generated/dusky_tui.json")
ENABLE_USER_PRESETS = True
USER_PRESETS_TAB = "Presets"
HIDE_MISSING_ITEMS = True

SOURCE = Gio.SettingsSchemaSource.get_default()
INSTALLED_SCHEMAS = set(SOURCE.list_schemas(True)[0]) if SOURCE else set()
TABS: list[str] = []
SCHEMA: dict[int, list[ConfigItem]] = {}
TAB_NOTICES: dict[int, dict[str, str]] = {}

_INT_STEPS = frozendict({
    ("org.gnome.desktop.interface", "cursor-blink-time"): 50,
    ("org.gnome.desktop.thumbnail-cache", "maximum-age"): 30,
    ("org.gnome.desktop.thumbnail-cache", "maximum-size"): 64,
    ("org.nemo.preferences", "thumbnail-limit"): 1048576,
})


class GSettingsItem(ConfigItem):
    __slots__ = ()

    def deserialize(self, raw: Any) -> Any:
        # Gio returns literal strings, unlike file engines parsing quoted text.
        if self.type_ in {"string", "picker", "cycle"} and isinstance(raw, str):
            return raw
        return super().deserialize(raw)

    def validate_preset_value(self, value: Any) -> Any:
        if value is None:
            raise ValueError("GSettings values cannot be null")
        _, variant = GSettingsEngine._variant_for_key(self.scope, self.key, str(value))
        text = GSettingsEngine._normalize_cursor_value(
            self.scope, self.key, GSettingsEngine._variant_text(variant)
        )
        return self.deserialize(text)


def _data_roots() -> list[Path]:
    data_home = _xdg("XDG_DATA_HOME", Path.home() / ".local/share")
    roots = [data_home]
    for entry in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"):
        if entry.startswith("/"):
            roots.append(Path(entry))
    return list(dict.fromkeys(roots))


def _is_valid_icon_theme(index_file: Path) -> bool:
    """Inspect only the [Icon Theme] header without parsing entire directory tables."""
    in_header = False
    has_dirs = False
    try:
        with index_file.open("r", encoding="utf-8", errors="replace") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    if in_header:
                        break
                    in_header = line == "[Icon Theme]"
                    continue
                if not in_header:
                    continue
                key, eq, val = line.partition("=")
                if not eq:
                    continue
                key = key.strip()
                val = val.strip()
                if key in ("Directories", "ScaledDirectories") and val:
                    has_dirs = True
                elif key == "Hidden" and val.lower() in ("true", "1", "yes"):
                    return False
    except OSError:
        return False
    return has_dirs


def _discover_themes(kind: str) -> list[str]:
    subdirectory = "themes" if kind == "gtk" else "icons"
    roots = list(dict.fromkeys([
        *(root / subdirectory for root in _data_roots()),
        Path.home() / (".themes" if kind == "gtk" else ".icons"),
    ]))
    found: set[str] = set()
    for root in roots:
        try:
            for entry in root.iterdir():
                if entry.name.startswith(".") or not entry.is_dir():
                    continue
                if kind == "gtk":
                    valid = (entry / "gtk-3.0/gtk.css").is_file() or (entry / "gtk-4.0/gtk.css").is_file()
                elif kind == "cursor":
                    valid = (entry / "cursors").is_dir() or (entry / "hyprcursors").is_dir() or (entry / "manifest.hl").is_file()
                else:
                    valid = _is_valid_icon_theme(entry / "index.theme")
                if valid:
                    found.add(entry.name)
        except OSError:
            continue
    return sorted(found, key=lambda name: (not name.lower().startswith("dusky"), name.casefold()))


GTK_THEMES = _discover_themes("gtk")
ICON_THEMES = _discover_themes("icon")
CURSOR_THEMES = cursor_core.discover_themes()
TERMINALS = [
    name for name in (
        "xdg-terminal-exec", "kitty", "alacritty", "wezterm", "foot", "ghostty",
        "gnome-terminal", "konsole", "xfce4-terminal", "terminator",
    ) if shutil.which(name)
]

INTERFACE = "org.gnome.desktop.interface"
_LIVE_CURSOR_THEME: str | None = None
if SOURCE is not None and INTERFACE in INSTALLED_SCHEMAS:
    _iface_schema = SOURCE.lookup(INTERFACE, True)
    if _iface_schema is not None and _iface_schema.has_key("cursor-theme"):
        _LIVE_CURSOR_THEME = (
            Gio.Settings.new_full(_iface_schema, None, None).get_string("cursor-theme").strip()
            or None
        )

_HAS_DUSKY_CURSOR = any(
    cursor_core.slot_is_valid(slot) for slot in cursor_core.SLOTS
) or cursor_core.find_source_cursors(cursor_core.DEFAULT_SOURCE_THEME) is not None
_NON_DUSKY_CURSORS = [name for name in CURSOR_THEMES if name != cursor_core.LOGICAL_THEME]
DEFAULT_CURSOR_THEME = (
    cursor_core.LOGICAL_THEME
    if _HAS_DUSKY_CURSOR
    else (_NON_DUSKY_CURSORS[0] if _NON_DUSKY_CURSORS else cursor_core.LOGICAL_THEME)
)
DEFAULT_CURSOR_SIZE = cursor_core.get_default_size(
    theme=DEFAULT_CURSOR_THEME, gs_theme=_LIVE_CURSOR_THEME
)


def _add(tab: str, scope: str, keys: str | None, group: str, notice: str = "") -> None:
    if scope not in INSTALLED_SCHEMAS or SOURCE is None:
        return
    schema = SOURCE.lookup(scope, True)
    if schema is None:
        return
    settings = Gio.Settings.new_full(schema, None, None)
    items = []
    for name in keys.split() if keys is not None else sorted(schema.list_keys()):
        if not schema.has_key(name):
            continue
        metadata = schema.get_key(name)
        signature = metadata.get_value_type().dup_string()
        kind = "string" if signature == "as" else SCALAR_KINDS.get(signature)
        if kind is None:
            continue  # Runtime geometry and internal history are not controls.
        default_variant = settings.get_default_value(name)
        default = default_variant.print_(True) if signature == "as" else default_variant.unpack()
        range_kind, bounds = metadata.get_range().unpack()
        options = list(bounds) if range_kind == "enum" else []
        if options:
            kind = "cycle"

        is_terminal_exec = scope.endswith("default-applications.terminal") and name == "exec"
        discovered = (
            TERMINALS
            if is_terminal_exec
            else {"gtk-theme": GTK_THEMES, "icon-theme": ICON_THEMES,
                  "cursor-theme": CURSOR_THEMES}.get(name)
        )
        if discovered is not None:
            kind = "picker"
            live_val = settings.get_string(name).strip()
            if scope == INTERFACE and name == "cursor-theme":
                default = DEFAULT_CURSOR_THEME
                live_val = cursor_core.logical_theme_name(live_val) if live_val else ""
                candidates = [*discovered, default, live_val]
            elif is_terminal_exec:
                if default not in discovered and discovered:
                    default = discovered[0]
                candidates = [*discovered, live_val]
            elif name == "gtk-theme":
                # GTK embeds built-in themes (such as Adwaita) without on-disk CSS files.
                candidates = [*discovered, default, live_val]
            else:
                candidates = [*discovered, live_val]
            options = list(dict.fromkeys(opt for opt in candidates if opt))

        minimum = maximum = None
        if range_kind == "range":
            minimum, maximum = bounds
        elif kind == "int":
            minimum, maximum = INTEGER_LIMITS[signature]

        description = metadata.get_description() or metadata.get_summary() or name
        if scope == INTERFACE and name == "cursor-size":
            minimum = 1
            maximum = cursor_core.MAX_CURSOR_SIZE
            default = DEFAULT_CURSOR_SIZE
            raw_live_theme = settings.get_string("cursor-theme").strip() or None
            active_theme = cursor_core.logical_theme_name(
                raw_live_theme or DEFAULT_CURSOR_THEME
            )
            native = cursor_core.theme_native_sizes(active_theme, gs_theme=raw_live_theme)
            if native:
                description += (
                    f"\n\nNative bitmap sizes for `{active_theme}`: "
                    f"{', '.join(str(s) for s in native)}px."
                )
        if signature == "as":
            description += "\n\nEnter a GVariant string array, for example `['one', 'two']` or `@as []`."
        if scope == "org.gnome.desktop.privacy":
            description += (
                "\n\nThis preference applies to participating GTK applications and file managers."
            )

        step = (
            0.1 if kind == "float"
            else _INT_STEPS.get((scope, name), 1) if kind == "int"
            else None
        )
        items.append(GSettingsItem(
            label=metadata.get_summary() or name.replace("-", " ").title(),
            key=name, scope=scope, type_=kind, default=default,
            options=options, min_val=minimum, max_val=maximum,
            step=step, group=group, read_only=not settings.is_writable(name),
            extended_help=f"**{name}**\n\n{description}\n\nSchema: `{scope}`",
        ))
    if not items:
        return
    if tab not in TABS:
        TABS.append(tab)
        index = len(TABS) - 1
        SCHEMA[index] = []
        TAB_NOTICES[index] = {
            "level": "info",
            "message": notice or "Preferences apply to applications and services that honor these schemas.",
        }
    SCHEMA[TABS.index(tab)].extend(items)


_add(
    "Appearance",
    INTERFACE,
    "color-scheme accent-color gtk-theme icon-theme cursor-theme cursor-size",
    "Themes & Cursor",
    'GTK and libadwaita appearance preferences. Cursor changes stay synchronized across '
    'Hyprland, cursor.conf, GTK 3/4, Lua env, and systemd/D-Bus.',
)
_add("Fonts", INTERFACE, "font-name document-font-name monospace-font-name text-scaling-factor", "Fonts & Scaling")
_add("Fonts", INTERFACE, "font-rendering font-antialiasing font-hinting font-rgba-order", "Rendering")
_add(
    "GTK",
    INTERFACE,
    "enable-animations overlay-scrolling gtk-enable-primary-paste toolkit-accessibility",
    "Application Behavior",
    'GTK application behavior; these settings do not configure Hyprland input, animations, '
    'or Waybar.',
)
_add("GTK", INTERFACE, "cursor-blink cursor-blink-time cursor-blink-timeout", "Text Caret")
_add("GTK", INTERFACE, "gtk-im-module gtk-key-theme menubar-accel", "Input & Menus")
_add(
    "Titlebars",
    "org.gnome.desktop.wm.preferences",
    'button-layout action-double-click-titlebar action-middle-click-titlebar '
    'action-right-click-titlebar titlebar-font titlebar-uses-system-font',
    "Client-side Decorations",
    'GTK client-side titlebars where supported. Hyprland controls compositor borders and '
    'window management.',
)
_add(
    "Apps",
    "org.gnome.desktop.default-applications.terminal",
    "exec exec-arg",
    "Terminal Launcher",
    'Legacy terminal launch preference for applications that consult GSettings; MIME '
    'associations are configured separately. Keep executable and arguments consistent.',
)
_add("Apps", "org.cinnamon.desktop.default-applications.terminal", "exec exec-arg", "Cinnamon Terminal Launcher")
for tab, scope in (("Nemo", "org.nemo.preferences"), ("Nautilus", "org.gnome.nautilus.preferences")):
    _add(
        tab,
        scope,
        'show-hidden-files sort-directories-first default-folder-viewer default-sort-order '
        'default-sort-in-reverse-order show-image-thumbnails thumbnail-limit click-policy '
        'executable-text-activation confirm-trash show-delete-link date-format search-view '
        'always-use-location-entry recursive-search show-create-link show-open-in-terminal '
        'show-full-path-titles close-device-view-on-device-eject',
        "File Management",
    )
    for suffix in ("icon-view", "list-view", "compact-view"):
        _add(
            tab,
            scope.removesuffix("preferences") + suffix,
            "default-zoom-level default-visible-columns default-column-order",
            suffix.replace("-", " ").title(),
        )
for version, scope in (("GTK3", "org.gtk.Settings.FileChooser"), ("GTK4", "org.gtk.gtk4.Settings.FileChooser")):
    _add(
        "Dialogs",
        scope,
        'show-hidden sort-directories-first location-mode startup-mode view-type '
        'sort-column sort-order show-size-column show-type-column type-format date-format '
        'clock-format expand-folders',
        version,
        'Open/Save dialog preferences. Portal-provided dialogs may use a different '
        'implementation.',
    )
_add(
    "Media",
    "org.gnome.desktop.media-handling",
    'automount automount-open autorun-never autorun-x-content-ignore '
    'autorun-x-content-open-folder autorun-x-content-start-app',
    "Removable Media",
    "Media handling requires a file manager or service that implements these preferences.",
)
_add("Media", "org.gnome.desktop.thumbnail-cache", None, "Thumbnail Cache")
_add(
    "Sound",
    "org.gnome.desktop.sound",
    "event-sounds input-feedback-sounds theme-name",
    "Application Sounds",
    "Sound preferences for participating applications and GTK/canberra event sounds; "
    "these do not configure PipeWire volume.",
)
_add(
    "Privacy",
    "org.gnome.desktop.privacy",
    'remember-recent-files recent-files-max-age remember-app-usage remove-old-temp-files '
    'remove-old-trash-files old-files-age',
    "History & Cleanup",
    'Recent-file and cleanup preferences honored by GTK dialogs and participating file managers.',
)
_add("Proxy", "org.gnome.system.proxy", "mode autoconfig-url use-same-proxy ignore-hosts", "Proxy Mode",
     "Proxy preferences for applications using GSettings; these do not change system routing or all applications.")
for protocol in ("http", "https", "ftp", "socks"):
    _add(
        "Proxy",
        f"org.gnome.system.proxy.{protocol}",
        "host port enabled use-authentication authentication-user authentication-password",
        protocol.upper(),
    )

TABS.append("Presets")
SCHEMA[len(TABS) - 1] = [
    ConfigItem(
        label="Apply Defaults",
        key="preset_factory_reset",
        scope="DEFAULT",
        type_="preset",
        default=None,
        group="Defaults",
        confirm_message=(
            f"Apply defaults to all managed settings "
            f"(cursor: {DEFAULT_CURSOR_THEME} @ {DEFAULT_CURSOR_SIZE}px)?"
        ),
        preset_payload={"__ALL_DEFAULTS__": True},
        extended_help=(
            f"Applies installed defaults, with cursor `{DEFAULT_CURSOR_THEME}` @ `{DEFAULT_CURSOR_SIZE}px`, "
            "to managed keys. This writes explicit values; it does not erase dconf overrides or "
            "change unmanaged keys."
        ),
    ),
]
if INTERFACE in INSTALLED_SCHEMAS:
    SCHEMA[len(TABS) - 1].append(
        ConfigItem(
            label="Sync Hyprland Cursor", key="action_sync_cursor",
            scope="DEFAULT", type_="action",
            default=shlex.join([
                sys.executable, str(_SCRIPT_PATH), "--sync-cursor",
            ]),
            group="Actions", popup_message="Cursor synchronization completed.",
            extended_help=(
                "Reads the active cursor theme and size from GSettings and synchronizes "
                "Hyprland, cursor.conf, environment_variables.lua, GTK 3/4 settings.ini, "
                "default/index.theme, and the systemd/D-Bus session environment."
            ),
        )
    )
TAB_NOTICES[len(TABS) - 1] = {
    "level": "info",
    "message": "Apply installed defaults, manage saved presets, or synchronize the current cursor.",
}
