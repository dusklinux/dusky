#!/usr/bin/env python3
"""
===============================================================================
DUSKY TUI: SYSTEM REGION & LOCALE MANAGER SCHEMA
===============================================================================
Target: /etc/locale.gen
Engine: locale_gen
Comprehensive region, clock, NTP, locale (/etc/locale.conf), and console/Wayland
keyboard manager (/etc/vconsole.conf) for Arch Linux (systemd 262, Wayland/Hyprland).
"""
import os
import re
import sys
import zoneinfo
from pathlib import Path

# Dynamically locate Dusky TUI root without hardcoded paths or username assumptions
_DUSKY_TUI_ROOT = Path(__file__).resolve().parents[1] / "dusky_tui"
if not _DUSKY_TUI_ROOT.exists():
    _DUSKY_TUI_ROOT = Path.home() / "user_scripts" / "dusky_tui"
if str(_DUSKY_TUI_ROOT) not in sys.path:
    sys.path.insert(0, str(_DUSKY_TUI_ROOT))

from python.frontend.core_types import ConfigItem

# =============================================================================
# 1. CORE APPLICATION ROUTING
# =============================================================================
ENGINE_TYPE = "locale_gen"
TARGET_FILE = "/etc/locale.gen"
APP_TITLE = "System Region & Locale Manager"
REQUIRE_ROOT = True

# =============================================================================
# 2. UI & ENVIRONMENT BEHAVIOR
# =============================================================================
DEFAULT_MODE = "auto"
THEME_FILE = "~/.config/matugen/generated/dusky_tui.json"

# =============================================================================
# 3. PURE-PYTHON ZERO-SUBPROCESS RUNTIME DISCOVERY
# =============================================================================
_LOCALE_GEN_ENABLED_RE = re.compile(
    r"^((?:[a-z]{2,3}(?:_[A-Z0-9]{2,3})?(?:\.[A-Za-z0-9-]+)?(?:@[A-Za-z0-9]+)?)|C\.UTF-8)[ \t]+[A-Z][A-Z0-9_-]*\s*$"
)

_POPULAR_TZS = [
    "UTC",
    "Asia/Kolkata",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Toronto",
    "America/Vancouver",
    "Europe/London",
    "Europe/Paris",
    "Europe/Berlin",
    "Europe/Rome",
    "Europe/Madrid",
    "Europe/Amsterdam",
    "Europe/Stockholm",
    "Europe/Warsaw",
    "Europe/Kyiv",
    "Asia/Tokyo",
    "Asia/Shanghai",
    "Asia/Hong_Kong",
    "Asia/Singapore",
    "Asia/Seoul",
    "Asia/Dubai",
    "Australia/Sydney",
    "Australia/Melbourne",
    "Pacific/Auckland",
]

_POPULAR_LOCALES = [
    "en_US.UTF-8",
    "en_GB.UTF-8",
    "en_CA.UTF-8",
    "en_AU.UTF-8",
    "en_IN",
    "de_DE.UTF-8",
    "fr_FR.UTF-8",
    "es_ES.UTF-8",
    "it_IT.UTF-8",
    "ja_JP.UTF-8",
    "zh_CN.UTF-8",
    "zh_TW.UTF-8",
    "ko_KR.UTF-8",
    "pt_BR.UTF-8",
    "pt_PT.UTF-8",
    "ru_RU.UTF-8",
    "nl_NL.UTF-8",
    "pl_PL.UTF-8",
    "sv_SE.UTF-8",
    "hi_IN",
    "C.UTF-8",
    "C",
]

_POPULAR_KEYMAPS = [
    "us",
    "uk",
    "de",
    "fr",
    "es",
    "it",
    "jp106",
    "dvorak",
    "colemak",
    "pl",
    "ru",
    "se",
    "no",
    "dk",
    "fi",
    "br-abnt2",
    "ca",
]

_POPULAR_FONTS = [
    "default8x16",
    "eurlatgr",
    "ter-v16n",
    "ter-v24n",
    "ter-v32n",
    "Lat2-Terminus16",
    "lat9w-16",
    "iso01-12x22",
]


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _discover_timezones() -> list[str]:
    try:
        popular_set = set(_POPULAR_TZS)
        all_tzs = sorted(zoneinfo.available_timezones())
        return _POPULAR_TZS + [tz for tz in all_tzs if tz not in popular_set]
    except Exception:
        return list(_POPULAR_TZS)


def _discover_enabled_locales() -> list[str]:
    enabled: list[str] = []
    locale_gen = Path("/etc/locale.gen")
    if locale_gen.is_file():
        try:
            for line in locale_gen.read_text(encoding="utf-8", errors="replace").splitlines():
                match = _LOCALE_GEN_ENABLED_RE.match(line)
                if match:
                    enabled.append(match.group(1))
        except OSError:
            pass
    return _dedupe(enabled + _POPULAR_LOCALES + ["C.UTF-8", "C"])


def _discover_console_fonts() -> list[str]:
    font_dir = Path("/usr/share/kbd/consolefonts")
    installed: set[str] = set()
    if font_dir.is_dir():
        try:
            for entry in font_dir.iterdir():
                if not entry.is_file():
                    continue
                name = entry.name
                low = name.lower()
                if low.startswith("readme") or name.upper() in ("ERRORS", "LICENSE", "COPYING"):
                    continue
                for comp in (".gz", ".zst", ".xz", ".bz2"):
                    if name.endswith(comp):
                        name = name[:-len(comp)]
                        break
                if name.lower().endswith((".cp", ".txt", ".md", ".uni", ".sfm", ".trans")):
                    continue
                for ext in (".psfu", ".psf", ".fnt"):
                    if name.endswith(ext):
                        name = name[:-len(ext)]
                        break
                if name:
                    installed.add(name)
        except OSError:
            pass

    if not installed:
        return _dedupe(["unset"] + _POPULAR_FONTS)
    preferred = [f for f in _POPULAR_FONTS if f in installed]
    return _dedupe(["unset"] + preferred + sorted(installed))


def _discover_keymaps() -> list[str]:
    keymap_dir = Path("/usr/share/kbd/keymaps")
    installed: set[str] = set()
    if keymap_dir.is_dir():
        try:
            for _root, dirnames, filenames in os.walk(keymap_dir):
                dirnames[:] = [d for d in dirnames if d != "include"]
                for fname in filenames:
                    if fname.endswith(".map.gz"):
                        name = fname[:-7]
                    elif fname.endswith(".map.zst"):
                        name = fname[:-8]
                    elif fname.endswith(".map"):
                        name = fname[:-4]
                    else:
                        continue
                    if name:
                        installed.add(name)
        except OSError:
            pass

    if not installed:
        return list(_POPULAR_KEYMAPS)
    preferred = [km for km in _POPULAR_KEYMAPS if km in installed]
    return _dedupe(preferred + sorted(installed))


_TIMEZONE_OPTIONS = _discover_timezones()
_LOCALE_OPTIONS = _discover_enabled_locales()
_LOCALE_OVERRIDE_OPTIONS = _dedupe(["unset"] + _LOCALE_OPTIONS)
_LC_COLLATE_OPTIONS = _dedupe(["unset", "C", "C.UTF-8"] + _LOCALE_OPTIONS)
_LC_CTYPE_OPTIONS = _dedupe(["unset", "C.UTF-8", "en_US.UTF-8"] + _LOCALE_OPTIONS)
_KEYMAP_OPTIONS = _discover_keymaps()
_KEYMAP_TOGGLE_OPTIONS = _dedupe(["unset"] + _KEYMAP_OPTIONS)
_FONT_OPTIONS = _discover_console_fonts()

# =============================================================================
# 4. INTERACTIVE SHELL ACTION DEFINITIONS (GNU Bash 5.3)
# =============================================================================
_CMD_SET_TIME = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! command -v timedatectl >/dev/null 2>&1 || ! timedatectl show >/dev/null 2>&1; then
    printf 'Error: timedatectl / systemd-timedated is not available in this environment.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

printf '=== Current System Date & Time ===\n'
timedatectl --no-pager status
printf '\nAccepted formats: YYYY-MM-DD HH:MM:SS | YYYY-MM-DD | HH:MM:SS\n'
printf 'Leave blank and press Enter to cancel.\n\n'
read -r -p 'Enter new system date/time: ' new_time
if [ -z "$new_time" ]; then
    printf 'Cancelled. System clock was not modified.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 0
fi

ntp_state="$(timedatectl show -p NTP --value 2>/dev/null || true)"
disabled_ntp=0
if [ "$ntp_state" = "yes" ]; then
    printf '\nNTP synchronization is currently active.\n'
    printf 'systemd-timedated rejects manual clock changes while NTP is enabled.\n'
    read -r -p 'Disable NTP and apply this date/time? [y/N]: ' ans
    case "$ans" in
        [yY]|[yY][eE][sS])
            if ! $SUDO timedatectl set-ntp false; then
                printf 'Failed to disable NTP. System clock was not modified.\n'
                printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
                exit 1
            fi
            disabled_ntp=1
            ;;
        *)
            printf 'Aborted. NTP and system clock were not modified.\n'
            printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
            exit 0
            ;;
    esac
fi

if $SUDO timedatectl set-time "$new_time"; then
    printf '\nSystem date/time updated successfully:\n\n'
    timedatectl --no-pager status
    if [ "$disabled_ntp" -eq 1 ]; then
        printf '\nNote: NTP was disabled. Reload or restart the TUI to refresh displayed state.\n'
    fi
else
    rc=$?
    printf '\nFailed to set system time (exit code %d).\n' "$rc"
    if [ "$disabled_ntp" -eq 1 ]; then
        if $SUDO timedatectl set-ntp true; then
            printf 'NTP synchronization has been automatically re-enabled.\n'
        else
            printf 'Warning: could not automatically re-enable NTP synchronization.\n'
        fi
    fi
fi
printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
"""

_CMD_SET_TIMEZONE = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! command -v fzf >/dev/null 2>&1; then
    printf 'Error: fzf is required for interactive timezone search.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

tz="$(timedatectl list-timezones | fzf --prompt='Select System Timezone > ')"
if [ -n "$tz" ]; then
    if $SUDO timedatectl set-timezone "$tz"; then
        printf 'System timezone set to %s.\n' "$tz"
        printf 'Note: Reload or restart the TUI to refresh displayed values.\n'
    else
        printf 'Failed to set timezone to %s.\n' "$tz"
    fi
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_SET_LINK_NTP = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! systemctl is-active --quiet systemd-networkd.service; then
    printf 'Per-link runtime NTP servers require systemd-networkd.service to be active.\n'
    printf 'For persistent system-wide NTP servers (including NetworkManager setups),\n'
    printf 'configure "Primary NTP Servers" and "Fallback NTP Servers" in Time & Date.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 0
fi

if ! command -v fzf >/dev/null 2>&1; then
    printf 'Error: fzf is required for interactive interface selection.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

iface="$(for d in /sys/class/net/*; do [ -e "$d" ] || continue; n="${d##*/}"; [ "$n" = "lo" ] || printf '%s\n' "$n"; done | sort | fzf --prompt='Select Network Interface > ')"
if [ -n "$iface" ]; then
    printf 'Selected interface: %s\n' "$iface"
    printf 'Enter space-separated NTP servers (leave blank to cancel):\n'
    read -r -p 'NTP servers: ' srv_input
    if [ -n "$srv_input" ]; then
        set -f
        set -- $srv_input
        set +f
        if $SUDO timedatectl ntp-servers "$iface" "$@"; then
            printf 'Configured runtime NTP servers for %s: %s\n' "$iface" "$*"
        else
            printf 'Failed to configure runtime NTP servers for %s.\n' "$iface"
        fi
    else
        printf 'Cancelled.\n'
    fi
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_REVERT_LINK_NTP = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! systemctl is-active --quiet systemd-networkd.service; then
    printf 'Reverting per-link runtime NTP servers requires systemd-networkd.service to be active.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 0
fi

if ! command -v fzf >/dev/null 2>&1; then
    printf 'Error: fzf is required for interactive interface selection.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

iface="$(for d in /sys/class/net/*; do [ -e "$d" ] || continue; n="${d##*/}"; [ "$n" = "lo" ] || printf '%s\n' "$n"; done | sort | fzf --prompt='Revert NTP Servers on Interface > ')"
if [ -n "$iface" ]; then
    if $SUDO timedatectl revert "$iface"; then
        printf 'Reverted runtime NTP servers on %s.\n' "$iface"
    else
        printf 'Failed to revert runtime NTP servers on %s.\n' "$iface"
    fi
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_SET_LANG = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! command -v fzf >/dev/null 2>&1; then
    printf 'Error: fzf is required for interactive locale selection.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

loc="$(python3 - <<'PY' | fzf --prompt='Select System LANG Locale > '
import re
from pathlib import Path

pat = re.compile(r'^((?:[a-z]{2,3}(?:_[A-Z0-9]{2,3})?(?:\.[A-Za-z0-9-]+)?(?:@[A-Za-z0-9]+)?)|C\.UTF-8)[ \t]+[A-Z][A-Z0-9_-]*\s*$')
seen = []
p = Path('/etc/locale.gen')
if p.is_file():
    for line in p.read_text(encoding='utf-8', errors='replace').splitlines():
        m = pat.match(line)
        if m and m.group(1) not in seen:
            seen.append(m.group(1))
if 'C.UTF-8' not in seen:
    seen.append('C.UTF-8')
print('\n'.join(seen))
PY
)"

if [ -n "$loc" ]; then
    $SUDO python3 - "$loc" <<'PY'
import os, re, stat, subprocess, sys, tempfile
from pathlib import Path

new_lang = sys.argv[1]
conf = Path('/etc/locale.conf')
data = {}
if conf.is_file():
    for raw in conf.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        if k:
            data[k] = v

data['LANG'] = new_lang
assignments = [f'{k}={v}' for k, v in sorted(data.items())]
if Path('/run/systemd/system').is_dir():
    res = subprocess.run(['localectl', 'set-locale', *assignments])
    sys.exit(res.returncode)

needs_q = re.compile(r'''[\s"'\\#$;&|<>()`*?!\[\]{}~]''')
def fmt(v):
    return '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"' if (not v or needs_q.search(v)) else v

content = ''.join(f'{k}={fmt(v)}\n' for k, v in sorted(data.items()))
with tempfile.NamedTemporaryFile('w', delete=False, encoding='utf-8', dir=conf.parent) as tf:
    tmp = Path(tf.name)
    tf.write(content)
    tf.flush()
    os.fsync(tf.fileno())
os.chmod(tmp, stat.S_IMODE(conf.stat().st_mode) if conf.exists() else 0o644)
os.replace(tmp, conf)
PY
    if [ $? -eq 0 ]; then
        printf 'System LANG set to %s (existing LC_* overrides preserved).\n' "$loc"
        printf 'Note: Reload or restart the TUI to refresh displayed values.\n'
    else
        printf 'Failed to set system LANG to %s.\n' "$loc"
    fi
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_SET_KEYMAP = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! command -v fzf >/dev/null 2>&1; then
    printf 'Error: fzf is required for interactive keymap search.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

km="$(localectl list-keymaps | fzf --prompt='Select TTY Keymap > ')"
if [ -n "$km" ]; then
    if $SUDO localectl --no-convert set-keymap "$km"; then
        printf 'TTY keymap set to %s (Wayland/XKB layout preserved).\n' "$km"
        printf 'Note: Reload or restart the TUI to refresh displayed values.\n'
    else
        printf 'Failed to set TTY keymap to %s.\n' "$km"
    fi
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_SET_XKB_LAYOUT = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! command -v fzf >/dev/null 2>&1; then
    printf 'Error: fzf is required for interactive Wayland/XKB layout search.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

layout="$(localectl list-x11-keymap-layouts | fzf --prompt='Select Wayland/XKB Layout > ')"
if [ -n "$layout" ]; then
    $SUDO python3 - "$layout" <<'PY'
import os, re, stat, sys, tempfile
from pathlib import Path

new_layout = sys.argv[1]
conf = Path('/etc/vconsole.conf')
data = {}
if conf.is_file():
    for raw in conf.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        if k:
            data[k] = v

data['XKBLAYOUT'] = new_layout
needs_q = re.compile(r'''[\s"'\\#$;&|<>()`*?!\[\]{}~]''')
def fmt(v):
    return '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"' if (not v or needs_q.search(v)) else v

content = ''.join(f'{k}={fmt(v)}\n' for k, v in sorted(data.items()))
with tempfile.NamedTemporaryFile('w', delete=False, encoding='utf-8', dir=conf.parent) as tf:
    tmp = Path(tf.name)
    tf.write(content)
    tf.flush()
    os.fsync(tf.fileno())
os.chmod(tmp, stat.S_IMODE(conf.stat().st_mode) if conf.exists() else 0o644)
os.replace(tmp, conf)
PY
    if [ $? -eq 0 ]; then
        printf 'XKBLAYOUT set to %s in /etc/vconsole.conf (no /etc/X11 files created).\n' "$layout"
        printf 'Note: Reload or restart the TUI to refresh displayed values.\n'
    else
        printf 'Failed to update XKBLAYOUT in /etc/vconsole.conf.\n'
    fi
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_TOGGLE_ANY_LOCALE = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! command -v fzf >/dev/null 2>&1; then
    printf 'Error: fzf is required for interactive locale toggling.\n'
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
    exit 1
fi

selected="$(python3 - <<'PY' | fzf -m --prompt='Toggle Locales (Tab=multi, Enter=apply) > '
import re
from pathlib import Path

pat = re.compile(r'^(#?)((?:[a-z]{2,3}(?:_[A-Z0-9]{2,3})?(?:\.[A-Za-z0-9-]+)?(?:@[A-Za-z0-9]+)?)|C\.UTF-8)[ \t]+([A-Z][A-Z0-9_-]*)\s*$')
states = {}
order = []
p = Path('/etc/locale.gen')
if p.is_file():
    for line in p.read_text(encoding='utf-8', errors='replace').splitlines():
        m = pat.match(line)
        if not m:
            continue
        full = f'{m.group(2)} {m.group(3)}'
        enabled = not bool(m.group(1))
        if full not in states:
            order.append(full)
            states[full] = enabled
        else:
            states[full] = states[full] or enabled
for full in order:
    tag = '[ON ]' if states[full] else '[OFF]'
    print(f'{tag} {full}')
PY
)"

if [ -n "$selected" ]; then
    printf '%s\n' "$selected" | $SUDO python3 - <<'PY'
import os, re, stat, sys, tempfile
from pathlib import Path

pat = re.compile(r'^(#?)((?:[a-z]{2,3}(?:_[A-Z0-9]{2,3})?(?:\.[A-Za-z0-9-]+)?(?:@[A-Za-z0-9]+)?)|C\.UTF-8)[ \t]+([A-Z][A-Z0-9_-]*)\s*$')
targets = {}
for raw in sys.stdin.read().splitlines():
    if raw.startswith('[ON ] '):
        targets[raw[6:].strip()] = False
    elif raw.startswith('[OFF] '):
        targets[raw[6:].strip()] = True
if not targets:
    sys.exit(0)

p = Path('/etc/locale.gen')
lines = p.read_text(encoding='utf-8', errors='replace').splitlines(keepends=True) if p.is_file() else []
seen_enabled = set()
new_lines = []
for line in lines:
    m = pat.match(line)
    if m:
        full = f'{m.group(2)} {m.group(3)}'
        if full in targets:
            if targets[full] and full not in seen_enabled:
                new_lines.append(f'{full}\n')
                seen_enabled.add(full)
            else:
                new_lines.append(f'#{full}\n')
            continue
    new_lines.append(line)

with tempfile.NamedTemporaryFile('w', delete=False, encoding='utf-8', dir=p.parent) as tf:
    tmp = Path(tf.name)
    tf.write(''.join(new_lines))
    tf.flush()
    os.fsync(tf.fileno())
os.chmod(tmp, stat.S_IMODE(p.stat().st_mode) if p.exists() else 0o644)
os.replace(tmp, p)
for full, en in targets.items():
    print(f"{'Enabled' if en else 'Disabled'}: {full}")
PY
    if [ $? -eq 0 ]; then
        printf '\nNote: Run "Compile Locales (locale-gen)" in System Actions to compile changes,\n'
        printf 'and reload or restart the TUI to refresh displayed toggles.\n'
    else
        printf 'Failed to update /etc/locale.gen.\n'
    fi
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_LOCALE_GEN = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"
if $SUDO locale-gen; then
    printf '\nLocales compiled successfully.\n'
else
    printf '\nlocale-gen failed (exit code %d).\n' "$?"
fi
printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
"""

_CMD_APPLY_VCONSOLE = r"""SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"
if $SUDO systemctl restart systemd-vconsole-setup.service; then
    printf 'Applied virtual console keymap and font via systemd-vconsole-setup.service.\n'
else
    printf 'Failed to restart systemd-vconsole-setup.service (exit code %d).\n' "$?"
fi
printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
"""

_CMD_LIST_LOCALES = r"""if command -v less >/dev/null 2>&1; then
    locale -a | less -RX
else
    locale -a
    printf '\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\n'
fi
"""

_CMD_VIEW_LOCALECTL = (
    "localectl --no-pager status; "
    "printf '\\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\\n'"
)

_CMD_VIEW_TIMEDATECTL = (
    "timedatectl --no-pager status; "
    "printf '\\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\\n'"
)

_CMD_VIEW_TIMESYNC = (
    "timedatectl --no-pager timesync-status; "
    "printf '\\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\\n'"
)

_CMD_VIEW_SHOW_TIMESYNC = (
    "timedatectl --no-pager show-timesync; "
    "printf '\\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\\n'"
)

_CMD_VIEW_SHELL_LOCALE = (
    "locale; "
    "printf '\\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\\n'"
)

# =============================================================================
# 5. TABS DEFINITION
# =============================================================================
TABS = [
    "Time & Date",
    "System Locale",
    "Keyboard & Console",
    "Popular Locales",
    "World Locales",
    "System Actions",
]

# =============================================================================
# 6. SCHEMA DEFINITION
# =============================================================================
SCHEMA = {
    # -------------------------------------------------------------------------
    # TAB 0: TIME & DATE / SYSTEMD TIMEDATED & TIMESYNCD
    # -------------------------------------------------------------------------
    0: [
        ConfigItem(
            label="System Timezone",
            key="timezone",
            scope="DEFAULT",
            type_="picker",
            options=_TIMEZONE_OPTIONS,
            default="UTC",
            group="Timezone & Clock",
            extended_help=(
                "**System Timezone (`timedatectl set-timezone`)**\n\n"
                "Configures the local system timezone symlink (`/etc/localtime`).\n\n"
                "- Select your region and city from the list.\n"
                "- Synchronizes timezone across systemd services, logs, and user desktop."
            ),
        ),
        ConfigItem(
            label="NTP Time Synchronization",
            key="ntp_sync",
            scope="DEFAULT",
            type_="bool",
            default=True,
            group="Timezone & Clock",
            extended_help=(
                "**Network Time Protocol (NTP) Sync**\n\n"
                "Enables automatic network clock synchronization via `systemd-timesyncd` (`timedatectl set-ntp true`)."
            ),
        ),
        ConfigItem(
            label="Hardware Clock (RTC) in Local Time",
            key="rtc_local",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Timezone & Clock",
            extended_help=(
                "**Real-Time Clock (RTC) Local Time Mode**\n\n"
                "- `False` (Recommended): Hardware clock is maintained in UTC.\n"
                "- `True`: Hardware clock is maintained in local timezone (useful when dual-booting with Windows without UTC registry fix).\n\n"
                "Updates `/etc/adjtime` and syncs the hardware RTC from the system clock without shifting live system time."
            ),
        ),
        ConfigItem(
            label="Primary NTP Servers (NTP)",
            key="timesync_ntp",
            scope="DEFAULT",
            type_="string",
            default="",
            group="NTP Servers (systemd-timesyncd)",
            extended_help=(
                "**Primary NTP Servers (`NTP=` in `/etc/systemd/timesyncd.conf.d/99-dusky-tui.conf`)**\n\n"
                "Space-separated list of preferred NTP hostnames or IP addresses (e.g. `0.arch.pool.ntp.org 1.arch.pool.ntp.org`).\n\n"
                "Leave blank to remove the override and use system defaults."
            ),
        ),
        ConfigItem(
            label="Fallback NTP Servers (FallbackNTP)",
            key="timesync_fallback_ntp",
            scope="DEFAULT",
            type_="string",
            default="",
            group="NTP Servers (systemd-timesyncd)",
            extended_help=(
                "**Fallback NTP Servers (`FallbackNTP=` in `/etc/systemd/timesyncd.conf.d/99-dusky-tui.conf`)**\n\n"
                "Space-separated fallback NTP servers used when primary or DHCP-provided servers are unavailable.\n\n"
                "Leave blank to remove the override and use Arch's built-in pool defaults."
            ),
        ),
        ConfigItem(
            label="Set System Date & Time (Manual)",
            key="action_set_time",
            scope="DEFAULT",
            type_="action",
            default=_CMD_SET_TIME,
            force_interactive=True,
            group="Quick Actions",
            extended_help=(
                "**Manual System Date & Time (`timedatectl set-time`)**\n\n"
                "Shows current clock status, prompts for a new date/time (`YYYY-MM-DD HH:MM:SS`, `YYYY-MM-DD`, or `HH:MM:SS`), "
                "and offers to disable NTP if active (automatically re-enabling NTP if `set-time` rejects invalid input)."
            ),
        ),
        ConfigItem(
            label="Interactive Timezone Search (fzf)",
            key="action_set_timezone",
            scope="DEFAULT",
            type_="action",
            default=_CMD_SET_TIMEZONE,
            force_interactive=True,
            group="Quick Actions",
            extended_help="Interactively select and apply system timezone via fuzzy finder (`fzf`).",
        ),
        ConfigItem(
            label="Set Per-Link Runtime NTP Servers (networkd)",
            key="action_set_link_ntp",
            scope="DEFAULT",
            type_="action",
            default=_CMD_SET_LINK_NTP,
            force_interactive=True,
            group="Quick Actions",
            extended_help=(
                "**Per-Link Runtime NTP (`timedatectl ntp-servers`)**\n\n"
                "Assigns runtime NTP servers to a dynamically discovered network interface. "
                "Requires `systemd-networkd.service`."
            ),
        ),
        ConfigItem(
            label="Revert Per-Link Runtime NTP Servers (networkd)",
            key="action_revert_link_ntp",
            scope="DEFAULT",
            type_="action",
            default=_CMD_REVERT_LINK_NTP,
            force_interactive=True,
            group="Quick Actions",
            extended_help=(
                "**Revert Per-Link Runtime NTP (`timedatectl revert`)**\n\n"
                "Clears runtime NTP server overrides for a selected network interface. "
                "Requires `systemd-networkd.service`."
            ),
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 1: SYSTEM LOCALE & FORMATS (/etc/locale.conf)
    # -------------------------------------------------------------------------
    1: [
        ConfigItem(
            label="Primary System Locale (LANG)",
            key="LANG",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OPTIONS,
            default="en_US.UTF-8",
            group="System Language",
            extended_help=(
                "**Primary System Locale (`LANG` in `/etc/locale.conf`)**\n\n"
                "Controls the default language, encoding, and regional formatting for the entire system.\n\n"
                "Ensure the selected locale is uncommented in `/etc/locale.gen` and compiled with `locale-gen`."
            ),
        ),
        ConfigItem(
            label="Message Fallback Priority (LANGUAGE)",
            key="LANGUAGE",
            scope="DEFAULT",
            type_="string",
            default="",
            group="System Language",
            extended_help=(
                "**GNU Gettext Language Fallback List (`LANGUAGE` in `/etc/locale.conf`)**\n\n"
                "Colon-separated preference list for translated UI messages (e.g. `en_GB:en_US` or `de_DE:en_US`). "
                "Leave blank to inherit from `LANG`."
            ),
        ),
        ConfigItem(
            label="Time & Date Format (LC_TIME)",
            key="LC_TIME",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides date and clock format (e.g. 24-hour vs 12-hour, date ordering).",
        ),
        ConfigItem(
            label="Numeric Format (LC_NUMERIC)",
            key="LC_NUMERIC",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides numeric format and decimal separator (point vs comma).",
        ),
        ConfigItem(
            label="Monetary Format (LC_MONETARY)",
            key="LC_MONETARY",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides currency formatting and monetary symbols.",
        ),
        ConfigItem(
            label="Paper Dimensions (LC_PAPER)",
            key="LC_PAPER",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides default paper size standard (A4 vs Letter).",
        ),
        ConfigItem(
            label="Measurement Units (LC_MEASUREMENT)",
            key="LC_MEASUREMENT",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides units of measurement (Metric vs Imperial).",
        ),
        ConfigItem(
            label="Collation & Sorting (LC_COLLATE)",
            key="LC_COLLATE",
            scope="DEFAULT",
            type_="picker",
            options=_LC_COLLATE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Controls alphabetical sorting order of filenames and text (`C` or `C.UTF-8` for byte-order sorting).",
        ),
        ConfigItem(
            label="System Messages & UI (LC_MESSAGES)",
            key="LC_MESSAGES",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Controls the language of system messages, prompts, and application UI text.",
        ),
        ConfigItem(
            label="Address Format (LC_ADDRESS)",
            key="LC_ADDRESS",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides conventions used to format postal addresses and country identifiers.",
        ),
        ConfigItem(
            label="Telephone Format (LC_TELEPHONE)",
            key="LC_TELEPHONE",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides conventions used to format telephone numbers.",
        ),
        ConfigItem(
            label="Name Format (LC_NAME)",
            key="LC_NAME",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides conventions used to format personal names, honorifics, and salutations.",
        ),
        ConfigItem(
            label="Character Classification (LC_CTYPE)",
            key="LC_CTYPE",
            scope="DEFAULT",
            type_="picker",
            options=_LC_CTYPE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Controls character classification and case conversion rules (upper/lowercase matching).",
        ),
        ConfigItem(
            label="Locale Metadata (LC_IDENTIFICATION)",
            key="LC_IDENTIFICATION",
            scope="DEFAULT",
            type_="picker",
            options=_LOCALE_OVERRIDE_OPTIONS,
            default="unset",
            group="Regional Overrides",
            extended_help="Overrides metadata describing the locale definition itself.",
        ),
        ConfigItem(
            label="Interactive LANG Selection (fzf)",
            key="action_set_lang",
            scope="DEFAULT",
            type_="action",
            default=_CMD_SET_LANG,
            force_interactive=True,
            group="Quick Actions",
            extended_help="Fuzzy search and apply system `LANG` from enabled `/etc/locale.gen` entries without erasing existing `LC_*` overrides.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 2: KEYBOARD & CONSOLE (/etc/vconsole.conf)
    # -------------------------------------------------------------------------
    2: [
        ConfigItem(
            label="TTY Console Keymap (KEYMAP)",
            key="KEYMAP",
            scope="DEFAULT",
            type_="picker",
            options=_KEYMAP_OPTIONS,
            default="us",
            group="Virtual Console (TTY)",
            extended_help=(
                "**Virtual Console Keyboard Layout (`KEYMAP` in `/etc/vconsole.conf`)**\n\n"
                "Sets the keyboard mapping used in Linux TTY terminals and early boot. "
                "Populated dynamically from `/usr/share/kbd/keymaps`."
            ),
        ),
        ConfigItem(
            label="Secondary Toggle Keymap (KEYMAP_TOGGLE)",
            key="KEYMAP_TOGGLE",
            scope="DEFAULT",
            type_="picker",
            options=_KEYMAP_TOGGLE_OPTIONS,
            default="unset",
            group="Virtual Console (TTY)",
            extended_help=(
                "**Secondary Console Keymap (`KEYMAP_TOGGLE` in `/etc/vconsole.conf`)**\n\n"
                "Optional second TTY keymap toggled alongside `KEYMAP` in the Linux virtual console."
            ),
        ),
        ConfigItem(
            label="Virtual Console Font (FONT)",
            key="FONT",
            scope="DEFAULT",
            type_="picker",
            options=_FONT_OPTIONS,
            default="unset",
            group="Virtual Console (TTY)",
            extended_help=(
                "**Virtual Console Font (`FONT` in `/etc/vconsole.conf`)**\n\n"
                "Populated dynamically from installed fonts in `/usr/share/kbd/consolefonts`. "
                "Select `unset` to use the kernel's built-in font."
            ),
        ),
        ConfigItem(
            label="Wayland / XKB Layout (XKBLAYOUT)",
            key="XKBLAYOUT",
            scope="DEFAULT",
            type_="string",
            default="us",
            group="Wayland / XKB Keyboard Layout",
            extended_help=(
                "**System XKB Layout (`XKBLAYOUT` in `/etc/vconsole.conf`)**\n\n"
                "Comma-separated Wayland/xkbcommon layout code(s) (e.g. `us`, `gb`, `de`, `us,ru`).\n\n"
                "Sets the system, early-boot, and display-manager default without generating `/etc/X11` files. "
                "For live Hyprland session overrides, configure `input { kb_layout = ... }` in Hyprland's config."
            ),
        ),
        ConfigItem(
            label="Wayland / XKB Model (XKBMODEL)",
            key="XKBMODEL",
            scope="DEFAULT",
            type_="string",
            default="pc105",
            group="Wayland / XKB Keyboard Layout",
            extended_help="Keyboard hardware model identifier stored in `/etc/vconsole.conf` (standard: `pc105`).",
        ),
        ConfigItem(
            label="Wayland / XKB Variant (XKBVARIANT)",
            key="XKBVARIANT",
            scope="DEFAULT",
            type_="string",
            default="",
            group="Wayland / XKB Keyboard Layout",
            extended_help="Keyboard layout variant (e.g. `intl`, `altgr-intl`, `dvorak`, `colemak`, `nodeadkeys`).",
        ),
        ConfigItem(
            label="Wayland / XKB Options (XKBOPTIONS)",
            key="XKBOPTIONS",
            scope="DEFAULT",
            type_="string",
            default="",
            group="Wayland / XKB Keyboard Layout",
            extended_help=(
                "**Wayland / XKB Modifier Options (`XKBOPTIONS` in `/etc/vconsole.conf`)**\n\n"
                "Comma-separated xkbcommon options (e.g. `caps:escape`, `caps:swapescape`, "
                "`grp:alt_shift_toggle`, `compose:ralt`)."
            ),
        ),
        ConfigItem(
            label="Interactive TTY Keymap Search (fzf)",
            key="action_set_keymap",
            scope="DEFAULT",
            type_="action",
            default=_CMD_SET_KEYMAP,
            force_interactive=True,
            group="Quick Actions",
            extended_help="Fuzzy search and apply TTY keymap via `localectl --no-convert set-keymap` without altering `XKB*` settings.",
        ),
        ConfigItem(
            label="Interactive Wayland / XKB Layout Search (fzf)",
            key="action_set_xkb_layout",
            scope="DEFAULT",
            type_="action",
            default=_CMD_SET_XKB_LAYOUT,
            force_interactive=True,
            group="Quick Actions",
            extended_help="Fuzzy search and write `XKBLAYOUT` directly into `/etc/vconsole.conf` without generating `/etc/X11` config.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 3: POPULAR LOCALES (/etc/locale.gen)
    # -------------------------------------------------------------------------
    3: [
        ConfigItem(
            label="American English (en_US.UTF-8)",
            key="en_US.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=True,
            group="Popular Locales",
            extended_help="Standard American English UTF-8 locale.",
        ),
        ConfigItem(
            label="British English (en_GB.UTF-8)",
            key="en_GB.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="British English UTF-8 locale.",
        ),
        ConfigItem(
            label="German / Deutschland (de_DE.UTF-8)",
            key="de_DE.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Standard German UTF-8 locale.",
        ),
        ConfigItem(
            label="French / France (fr_FR.UTF-8)",
            key="fr_FR.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Standard French UTF-8 locale.",
        ),
        ConfigItem(
            label="Spanish / España (es_ES.UTF-8)",
            key="es_ES.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Standard Spanish UTF-8 locale.",
        ),
        ConfigItem(
            label="Italian / Italia (it_IT.UTF-8)",
            key="it_IT.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Standard Italian UTF-8 locale.",
        ),
        ConfigItem(
            label="Japanese / 日本語 (ja_JP.UTF-8)",
            key="ja_JP.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Standard Japanese UTF-8 locale.",
        ),
        ConfigItem(
            label="Simplified Chinese / 简体中文 (zh_CN.UTF-8)",
            key="zh_CN.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Simplified Chinese UTF-8 locale.",
        ),
        ConfigItem(
            label="Traditional Chinese / 繁體中文 (zh_TW.UTF-8)",
            key="zh_TW.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Traditional Chinese UTF-8 locale.",
        ),
        ConfigItem(
            label="Korean / 한국어 (ko_KR.UTF-8)",
            key="ko_KR.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Standard Korean UTF-8 locale.",
        ),
        ConfigItem(
            label="Brazilian Portuguese (pt_BR.UTF-8)",
            key="pt_BR.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Brazilian Portuguese UTF-8 locale.",
        ),
        ConfigItem(
            label="Russian / Россия (ru_RU.UTF-8)",
            key="ru_RU.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Standard Russian UTF-8 locale.",
        ),
        ConfigItem(
            label="Indian English (en_IN)",
            key="en_IN UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Popular Locales",
            extended_help="Indian English UTF-8 locale.",
        ),
        ConfigItem(
            label="Search & Toggle Any Locale in /etc/locale.gen (fzf)",
            key="action_toggle_any_locale",
            scope="DEFAULT",
            type_="action",
            default=_CMD_TOGGLE_ANY_LOCALE,
            force_interactive=True,
            group="Quick Actions",
            extended_help=(
                "**Universal Locale Search (`fzf -m`)**\n\n"
                "Fuzzy-search all glibc locale definitions in `/etc/locale.gen` (use Tab to multi-select) "
                "and toggle them atomically in place. Remember to run `locale-gen` in System Actions afterward."
            ),
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 4: WORLD LOCALES (/etc/locale.gen)
    # -------------------------------------------------------------------------
    4: [
        ConfigItem(
            label="Australian English (en_AU.UTF-8)",
            key="en_AU.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="English Variants",
            extended_help="Australian English UTF-8 locale.",
        ),
        ConfigItem(
            label="Canadian English (en_CA.UTF-8)",
            key="en_CA.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="English Variants",
            extended_help="Canadian English UTF-8 locale.",
        ),
        ConfigItem(
            label="Irish English (en_IE.UTF-8)",
            key="en_IE.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="English Variants",
            extended_help="Irish English UTF-8 locale.",
        ),
        ConfigItem(
            label="New Zealand English (en_NZ.UTF-8)",
            key="en_NZ.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="English Variants",
            extended_help="New Zealand English UTF-8 locale.",
        ),
        ConfigItem(
            label="Singapore English (en_SG.UTF-8)",
            key="en_SG.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="English Variants",
            extended_help="Singapore English UTF-8 locale.",
        ),
        ConfigItem(
            label="Portuguese / Portugal (pt_PT.UTF-8)",
            key="pt_PT.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Portuguese UTF-8 locale.",
        ),
        ConfigItem(
            label="Dutch / Nederland (nl_NL.UTF-8)",
            key="nl_NL.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Dutch UTF-8 locale.",
        ),
        ConfigItem(
            label="Polish / Polska (pl_PL.UTF-8)",
            key="pl_PL.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Polish UTF-8 locale.",
        ),
        ConfigItem(
            label="Swedish / Sverige (sv_SE.UTF-8)",
            key="sv_SE.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Swedish UTF-8 locale.",
        ),
        ConfigItem(
            label="Norwegian / Norge (nb_NO.UTF-8)",
            key="nb_NO.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Norwegian Bokmål UTF-8 locale.",
        ),
        ConfigItem(
            label="Danish / Danmark (da_DK.UTF-8)",
            key="da_DK.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Danish UTF-8 locale.",
        ),
        ConfigItem(
            label="Finnish / Suomi (fi_FI.UTF-8)",
            key="fi_FI.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Finnish UTF-8 locale.",
        ),
        ConfigItem(
            label="Greek / Ελλάδα (el_GR.UTF-8)",
            key="el_GR.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Greek UTF-8 locale.",
        ),
        ConfigItem(
            label="Czech / Česko (cs_CZ.UTF-8)",
            key="cs_CZ.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Czech UTF-8 locale.",
        ),
        ConfigItem(
            label="Hungarian / Magyarország (hu_HU.UTF-8)",
            key="hu_HU.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Hungarian UTF-8 locale.",
        ),
        ConfigItem(
            label="Ukrainian / Україна (uk_UA.UTF-8)",
            key="uk_UA.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="European Locales",
            extended_help="Ukrainian UTF-8 locale.",
        ),
        ConfigItem(
            label="Hindi / हिन्दी (hi_IN)",
            key="hi_IN UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Asian & Middle East",
            extended_help="Hindi UTF-8 locale.",
        ),
        ConfigItem(
            label="Arabic / Saudi Arabia (ar_SA.UTF-8)",
            key="ar_SA.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Asian & Middle East",
            extended_help="Arabic UTF-8 locale.",
        ),
        ConfigItem(
            label="Hebrew / Israel (he_IL.UTF-8)",
            key="he_IL.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Asian & Middle East",
            extended_help="Hebrew UTF-8 locale.",
        ),
        ConfigItem(
            label="Turkish / Türkiye (tr_TR.UTF-8)",
            key="tr_TR.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Asian & Middle East",
            extended_help="Turkish UTF-8 locale.",
        ),
        ConfigItem(
            label="Vietnamese / Việt Nam (vi_VN)",
            key="vi_VN UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Asian & Middle East",
            extended_help="Vietnamese UTF-8 locale.",
        ),
        ConfigItem(
            label="Thai / ประเทศไทย (th_TH.UTF-8)",
            key="th_TH.UTF-8 UTF-8",
            scope="DEFAULT",
            type_="bool",
            default=False,
            group="Asian & Middle East",
            extended_help="Thai UTF-8 locale.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 5: SYSTEM ACTIONS & DIAGNOSTICS
    # -------------------------------------------------------------------------
    5: [
        ConfigItem(
            label="Compile Locales (locale-gen)",
            key="action_locale_gen",
            scope="DEFAULT",
            type_="action",
            default=_CMD_LOCALE_GEN,
            force_interactive=True,
            group="Maintenance Actions",
            extended_help="Executes `locale-gen` interactively to compile all enabled locales in `/etc/locale.gen` into `/usr/lib/locale/locale-archive`.",
        ),
        ConfigItem(
            label="Apply Console Keymap & Font Now (systemd-vconsole-setup)",
            key="action_apply_vconsole",
            scope="DEFAULT",
            type_="action",
            default=_CMD_APPLY_VCONSOLE,
            force_interactive=True,
            group="Maintenance Actions",
            extended_help="Restarts `systemd-vconsole-setup.service` to apply `/etc/vconsole.conf` keymap and font settings to TTYs immediately.",
        ),
        ConfigItem(
            label="List Compiled Locales (locale -a)",
            key="action_list_locales",
            scope="DEFAULT",
            type_="action",
            default=_CMD_LIST_LOCALES,
            force_interactive=True,
            group="System Diagnostics",
            extended_help="Lists all compiled glibc locale archives currently installed on the system (`locale -a`).",
        ),
        ConfigItem(
            label="View Active Locale Status (localectl)",
            key="action_view_localectl",
            scope="DEFAULT",
            type_="action",
            default=_CMD_VIEW_LOCALECTL,
            force_interactive=True,
            group="System Diagnostics",
            extended_help="Displays the active system locale, TTY keymap, and XKB layout state (`localectl --no-pager status`).",
        ),
        ConfigItem(
            label="View Timedate Status (timedatectl)",
            key="action_view_timedatectl",
            scope="DEFAULT",
            type_="action",
            default=_CMD_VIEW_TIMEDATECTL,
            force_interactive=True,
            group="System Diagnostics",
            extended_help="Displays system clock synchronization, NTP status, and RTC mode (`timedatectl --no-pager status`).",
        ),
        ConfigItem(
            label="View Timesyncd NTP Status (timedatectl)",
            key="action_view_timesync",
            scope="DEFAULT",
            type_="action",
            default=_CMD_VIEW_TIMESYNC,
            force_interactive=True,
            group="System Diagnostics",
            extended_help="Displays NTP network time synchronization metrics, server address, offset, and jitter (`timedatectl --no-pager timesync-status`).",
        ),
        ConfigItem(
            label="View Timesyncd Properties (timedatectl show-timesync)",
            key="action_view_show_timesync",
            scope="DEFAULT",
            type_="action",
            default=_CMD_VIEW_SHOW_TIMESYNC,
            force_interactive=True,
            group="System Diagnostics",
            extended_help="Displays complete `systemd-timesyncd` D-Bus properties including active servers, fallback servers, and poll intervals.",
        ),
        ConfigItem(
            label="View Shell Environment Locales (locale)",
            key="action_view_shell_locale",
            scope="DEFAULT",
            type_="action",
            default=_CMD_VIEW_SHELL_LOCALE,
            force_interactive=True,
            group="System Diagnostics",
            extended_help="Displays all currently active locale environment variables in the active shell environment (`locale`).",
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
        sys.exit(subprocess.run([sys.executable, str(main_router), str(script_path)] + sys.argv[1:]).returncode)
    else:
        print(f"[-] Error: Main Dusky TUI router not found at {main_router}", file=sys.stderr)
        sys.exit(1)
