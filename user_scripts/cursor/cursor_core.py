#!/usr/bin/env python3
"""Shared cursor state, locking, discovery, and multi-layer publication helpers.

Used by dusky_cursor.py, cursor_size.py, and tui_cursor.py so theme/size
resolution, A/B slot handling, concurrency locks, and layer updates stay
strictly consistent across the entire cursor subsystem.

Target stack: Arch Linux (rolling), Linux >= 7.3, Wayland + Hyprland >= 0.57,
Python >= 3.14.
"""

import contextlib
import fcntl
import logging
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

# Share the GTK settings lock with the color publisher (theme_files.py).
_THEME_GLOBAL_DIR = Path(__file__).resolve().parents[1] / "theme_matugen" / "global"
if str(_THEME_GLOBAL_DIR) not in sys.path:
    sys.path.insert(0, str(_THEME_GLOBAL_DIR))

from theme_files import merge_groups, publication_lock

log = logging.getLogger("dusky_cursor")
log.addHandler(logging.NullHandler())

# ---------------------------------------------------------------------------
# XDG locations (runtime discovery, zero hardcoded usernames/paths)
# ---------------------------------------------------------------------------


def _xdg(var: str, fallback: Path) -> Path:
    val = os.environ.get(var, "").strip()
    return Path(val) if val.startswith("/") else fallback


HOME = Path.home()
CONFIG_HOME = _xdg("XDG_CONFIG_HOME", HOME / ".config")
CACHE_HOME = _xdg("XDG_CACHE_HOME", HOME / ".cache")
DATA_HOME = _xdg("XDG_DATA_HOME", HOME / ".local" / "share")
RUNTIME_DIR = _xdg("XDG_RUNTIME_DIR", CACHE_HOME)

ICONS_DIR = DATA_HOME / "icons"
DEFAULT_INDEX_THEME = ICONS_DIR / "default" / "index.theme"
LEGACY_DEFAULT_INDEX = HOME / ".icons" / "default" / "index.theme"
DUSKY_CURSOR_SCRIPT = Path(__file__).resolve().parent / "color" / "dusky_cursor.py"
CURSOR_CONF = CONFIG_HOME / "dusky" / "settings" / "cursor.conf"
USER_ENV_LUA = CONFIG_HOME / "hypr" / "edit_here" / "source" / "environment_variables.lua"
BASE_ENV_LUA = CONFIG_HOME / "hypr" / "source" / "environment_variables.lua"
MATUGEN_ENV = CONFIG_HOME / "matugen" / "generated" / "dusky_cursor.env"
MATUGEN_TUI_JSON = CONFIG_HOME / "matugen" / "generated" / "dusky_tui.json"
WORK_DIR = CACHE_HOME / "dusky-cursor"
HOOK_LOG = WORK_DIR / "hook.log"
LOCK_FILE = RUNTIME_DIR / "dusky-cursor.lock"

# ---------------------------------------------------------------------------
# Constants & regexes
# ---------------------------------------------------------------------------

LOGICAL_THEME = "Dusky"
SLOTS: tuple[str, str] = ("Dusky-A", "Dusky-B")
SLOT_SET: frozenset[str] = frozenset(SLOTS)
DEFAULT_SOURCE_THEME = "Bibata-Modern-Classic"
# Dusky's index.theme must NOT inherit the source theme: Hyprland walks
# inherited dirs in sorted order ("Bibata-..." < "Dusky-*" would shadow Dusky).
THEME_INHERITS = "hicolor"
FINGERPRINT_NAME = ".dusky-fingerprint.json"

DEFAULT_FALLBACK_SIZE = 20  # Native Bibata-Modern-Classic size (18 is not native)
MAX_CURSOR_SIZE = 256
LOCK_TIMEOUT_S = 30.0
LOG_MAX_BYTES = 256 << 10

XCUR_MAGIC = 0x72756358  # "Xcur" little-endian
XCUR_IMAGE_TYPE = 0xFFFD0002
XCUR_FILE_HEADER = 16
XCUR_IMAGE_HEADER = 36
XCUR_MAX_DIM = 0x7FFF
XCUR_MAX_TOC = 4096

GSETTINGS_SCHEMA = "org.gnome.desktop.interface"
ENV_KEYS: tuple[str, ...] = (
    "XCURSOR_SIZE",
    "HYPRCURSOR_SIZE",
    "XCURSOR_THEME",
    "HYPRCURSOR_THEME",
)

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")
THEME_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
ENV_LINE_RE = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)")
INT_RE = re.compile(r"[0-9]{1,4}")
_INI_HEADER_RE = re.compile(r"\s*(?:\[[^\]\r\n]+\])+\s*")

_LUA_ENV_RE: dict[str, re.Pattern[str]] = {
    key: re.compile(
        r"""(?:hl\.env|hl_env)\s*\(\s*(["'])""" + key + r"""\1\s*,\s*(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|[^()\n]*?)\s*\)"""
    )
    for key in ENV_KEYS
}

_LUA_EXTRACT_RE: dict[str, re.Pattern[str]] = {
    key: re.compile(
        r"""(?:hl\.env|hl_env)\s*\(\s*(["'])""" + key + r"""\1\s*,\s*["']?([^"'\n,)]+?)["']?\s*\)"""
    )
    for key in ENV_KEYS
}

_UNSET = object()

# ---------------------------------------------------------------------------
# Logging & signal handling
# ---------------------------------------------------------------------------


class _TtyFormatter(logging.Formatter):
    _CODES = {
        logging.DEBUG: "34",
        logging.INFO: "32",
        logging.WARNING: "33",
        logging.ERROR: "31",
    }

    def __init__(self, color: bool) -> None:
        super().__init__()
        self._color = color

    def format(self, record: logging.LogRecord) -> str:
        tag = f"[{record.levelname}]"
        if self._color:
            tag = f"\033[0;{self._CODES.get(record.levelno, '0')}m{tag}\033[0m"
        return f"{tag} {record.getMessage()}"


def setup_logging(
    quiet: bool,
    verbose: bool,
    *,
    log_file: bool = False,
    quiet_level: int = logging.ERROR,
) -> None:
    """Configure shared stderr + optional rotating hook.log logging."""
    log.setLevel(logging.DEBUG)
    if any(not isinstance(h, logging.NullHandler) for h in log.handlers):
        return

    err = logging.StreamHandler(sys.stderr)
    err.setLevel(quiet_level if quiet else logging.DEBUG if verbose else logging.INFO)
    err.setFormatter(
        _TtyFormatter(color=sys.stderr.isatty() and not os.environ.get("NO_COLOR"))
    )
    log.addHandler(err)

    if not log_file:
        return
    try:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            if HOOK_LOG.is_file() and HOOK_LOG.stat().st_size >= LOG_MAX_BYTES:
                HOOK_LOG.replace(HOOK_LOG.with_name(f"{HOOK_LOG.name}.1"))
        fh = logging.FileHandler(HOOK_LOG, encoding="utf-8")
        fh.setLevel(logging.DEBUG if verbose else logging.INFO)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        log.addHandler(fh)
    except OSError as e:
        log.debug("hook.log unavailable: %s", e)


def install_signal_handlers() -> None:
    """Convert SIGTERM/SIGHUP into SystemExit so finally blocks clean up."""

    def _handle(signum: int, _frame: object) -> None:
        log.warning("Received signal %d; aborting cleanly", signum)
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _handle)


# ---------------------------------------------------------------------------
# Process, I/O, locking, and notifications
# ---------------------------------------------------------------------------


def have(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def run(cmd: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    """Run argv list without a shell; never raises on missing binary or timeout."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"{cmd[0]}: timed out")


def in_hyprland() -> bool:
    return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))


def atomic_write(path: Path, data: str | bytes) -> None:
    """POSIX atomic replace: temp file in same directory + fsync + os.replace."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o644
    with contextlib.suppress(OSError):
        if not path.is_symlink():
            mode = path.stat().st_mode & 0o777
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def exclusive_lock(path: Path = LOCK_FILE, timeout: float = LOCK_TIMEOUT_S) -> Iterator[None]:
    """Non-truncating flock with bounded deadline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"lock {path} held by another instance for >{timeout:.0f}s"
                    ) from None
                time.sleep(0.025)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def notify(
    title: str,
    body: str,
    urgency: str = "low",
    tag: str = "dusky_cursor",
    timeout_ms: int = 2200,
) -> None:
    """Single-channel desktop OSD (notify-send, fallback to hyprctl notify)."""
    if have("notify-send"):
        run(
            [
                "notify-send",
                "-a",
                title,
                "-h",
                f"string:x-canonical-private-synchronous:{tag}",
                "-u",
                urgency,
                "-t",
                str(timeout_ms),
                title,
                body,
            ],
            timeout=5.0,
        )
    elif in_hyprland() and have("hyprctl"):
        run(["hyprctl", "notify", "5", str(timeout_ms), "0", f"{title}: {body}"], timeout=5.0)


# ---------------------------------------------------------------------------
# Parsing & cursor.conf state store
# ---------------------------------------------------------------------------


def valid_hex(value: object) -> str | None:
    if isinstance(value, str) and HEX_RE.fullmatch(value.strip()):
        return value.strip().lower()
    return None


def as_size(val: str | None) -> int | None:
    if val and INT_RE.fullmatch(val):
        n = int(val)
        if 0 < n <= MAX_CURSOR_SIZE:
            return n
    return None


def parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if m := ENV_LINE_RE.fullmatch(line):
            key, val = m.groups()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                val = val[1:-1]
            out[key] = val.strip()
    return out


def read_env_file(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    return parse_env_text(text)


def _format_conf_line(key: str, val: str) -> str:
    if val.isdigit():
        return f"{key}={val}"
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"'


def set_conf_values(
    updates: dict[str, str],
    drop_keys: frozenset[str] = frozenset(),
) -> bool:
    """Atomically update/append keys and optionally drop keys in CURSOR_CONF."""
    try:
        CURSOR_CONF.parent.mkdir(parents=True, exist_ok=True)
        current = CURSOR_CONF.read_text(encoding="utf-8") if CURSOR_CONF.is_file() else ""
        drop_upper = {k.upper() for k in drop_keys}
        seen: set[str] = set()
        out_lines: list[str] = []

        for ln in current.splitlines():
            m = ENV_LINE_RE.fullmatch(ln.strip())
            if not m:
                out_lines.append(ln)
                continue
            key = m.group(1)
            if key in updates:
                if key not in seen:
                    out_lines.append(_format_conf_line(key, updates[key]))
                    seen.add(key)
                continue
            if key.upper() in drop_upper:
                continue
            out_lines.append(ln)

        for key, val in updates.items():
            if key not in seen:
                out_lines.append(_format_conf_line(key, val))

        new_text = "\n".join(out_lines) + ("\n" if out_lines else "")
        if new_text != current:
            atomic_write(CURSOR_CONF, new_text)
        return True
    except OSError as e:
        log.warning("Cannot update %s: %s", CURSOR_CONF, e)
        return False


def set_conf_key(key: str, val: str) -> bool:
    return set_conf_values({key: val})


def load_conf_theme_size() -> tuple[str | None, int | None]:
    """Load logical THEME and SIZE from cursor.conf."""
    conf = read_env_file(CURSOR_CONF)
    raw_theme = (conf.get("THEME") or "").strip() or None
    theme: str | None = None
    if raw_theme is not None:
        if THEME_NAME_RE.fullmatch(raw_theme):
            theme = logical_theme_name(raw_theme)
        else:
            log.warning("Ignoring invalid THEME %r in %s", raw_theme, CURSOR_CONF)
    size = as_size((conf.get("SIZE") or "").strip())
    return theme, size


# ---------------------------------------------------------------------------
# A/B slot management & theme discovery
# ---------------------------------------------------------------------------


def is_dusky_theme(name: str | None) -> bool:
    return name == LOGICAL_THEME or name in SLOT_SET


def logical_theme_name(name: str) -> str:
    return LOGICAL_THEME if name in SLOT_SET else name


def slot_root(slot: str) -> Path:
    return ICONS_DIR / slot


def slot_is_valid(slot: str) -> bool:
    d = slot_root(slot)
    return (d / "cursors" / "left_ptr").exists() and (d / "index.theme").is_file()


def alternate_slot(active: str | None) -> str:
    return SLOTS[1] if active == SLOTS[0] else SLOTS[0]


def icon_search_dirs() -> list[Path]:
    dirs = [ICONS_DIR, HOME / ".icons"]
    for base in os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":"):
        if base.startswith("/"):
            dirs.append(Path(base) / "icons")
    return list(dict.fromkeys(dirs))


def find_theme_dir(name: str) -> Path | None:
    """Locate an installed cursor theme root dir (XCursor or Hyprcursor)."""
    for base in icon_search_dirs():
        cand = base / name
        with contextlib.suppress(OSError):
            if cand.is_dir() and (
                (cand / "cursors").is_dir()
                or (cand / "hyprcursors").is_dir()
                or (cand / "manifest.hl").is_file()
            ):
                return cand
    return None


def find_source_cursors(name: str) -> Path | None:
    """Locate an installed XCursor theme's cursors/ directory."""
    for base in icon_search_dirs():
        cand = base / name / "cursors"
        with contextlib.suppress(OSError):
            if cand.is_dir():
                return cand
    return None


def theme_is_valid_installed(name: str) -> bool:
    """Verify a cursor theme actually exists on disk before mutating layers."""
    d = find_theme_dir(name)
    if d is None:
        return False
    if (d / "manifest.hl").is_file() or (d / "hyprcursors").is_dir():
        return True
    cursors = d / "cursors"
    if not cursors.is_dir():
        return False
    if (cursors / "left_ptr").exists():
        return True
    with contextlib.suppress(OSError):
        with os.scandir(cursors) as it:
            return any(not e.name.startswith(".") for e in it)
    return False


def discover_themes() -> list[str]:
    """Discover installed cursor themes, hiding internal A/B slots."""
    found: set[str] = set()
    for base in icon_search_dirs():
        if not base.is_dir():
            continue
        with contextlib.suppress(OSError):
            for item in base.iterdir():
                if not item.is_dir() or item.name.startswith("."):
                    continue
                if item.name in SLOT_SET or item.name in {"default", "hicolor"}:
                    continue
                if (
                    (item / "cursors").is_dir()
                    or (item / "hyprcursors").is_dir()
                    or (item / "manifest.hl").is_file()
                ):
                    found.add(item.name)

    ordered: list[str] = [LOGICAL_THEME]
    found.discard(LOGICAL_THEME)
    if DEFAULT_SOURCE_THEME in found:
        ordered.append(DEFAULT_SOURCE_THEME)
        found.remove(DEFAULT_SOURCE_THEME)
    ordered.extend(sorted(found))
    return ordered


def theme_native_sizes(theme: str, gs_theme: str | None | object = _UNSET) -> list[int]:
    """Discrete bitmap sizes shipped by an XCursor theme (from left_ptr TOC).

    Returns [] for vector (hyprcursor) themes or when undetectable.
    """
    resolved = resolve_runtime_theme(theme, gs_theme=gs_theme)
    d = find_theme_dir(resolved)
    if d is None and is_dusky_theme(theme):
        d = find_theme_dir(DEFAULT_SOURCE_THEME)
    if d is None:
        return []
    if (d / "manifest.hl").is_file() or (d / "hyprcursors").is_dir():
        return []
    try:
        raw = (d / "cursors" / "left_ptr").read_bytes()
    except OSError:
        return []
    if len(raw) < XCUR_FILE_HEADER:
        return []
    try:
        magic, hlen, _ver, ntoc = struct.unpack_from("<4I", raw, 0)
        if magic != XCUR_MAGIC or hlen < XCUR_FILE_HEADER or ntoc > XCUR_MAX_TOC:
            return []
        if hlen + ntoc * 12 > len(raw):
            return []
        sizes: set[int] = set()
        for i in range(ntoc):
            typ, subtype, _pos = struct.unpack_from("<3I", raw, hlen + i * 12)
            if typ == XCUR_IMAGE_TYPE and 0 < subtype <= MAX_CURSOR_SIZE:
                sizes.add(subtype)
        return sorted(sizes)
    except struct.error:
        return []


def snap_to_native(target: int, direction: int, native: list[int]) -> int:
    """Snap target size onto native bitmap sizes.

    direction > 0 rounds up; direction < 0 rounds down; direction == 0 picks
    nearest and breaks equidistant ties upward (so 18 snaps cleanly to 20).
    """
    if not native:
        return target
    if direction > 0:
        bigger = [s for s in native if s >= target]
        return min(bigger) if bigger else native[-1]
    if direction < 0:
        smaller = [s for s in native if s <= target]
        return max(smaller) if smaller else native[0]
    return min(native, key=lambda s: (abs(s - target), -s))


# ---------------------------------------------------------------------------
# Live & persisted state readers
# ---------------------------------------------------------------------------


def gsettings_get(key: str) -> str | None:
    if not have("gsettings"):
        return None
    r = run(["gsettings", "get", GSETTINGS_SCHEMA, key], timeout=5.0)
    if r.returncode != 0:
        return None
    return r.stdout.strip().strip("'\"") or None


def current_gsettings() -> tuple[str | None, int | None]:
    """Read cursor-theme and cursor-size from gsettings in a single fork."""
    if not have("gsettings"):
        return None, None
    r = run(["gsettings", "list-recursively", GSETTINGS_SCHEMA], timeout=5.0)
    if r.returncode != 0:
        return None, None
    theme: str | None = None
    size: int | None = None
    for line in r.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3 or parts[0] != GSETTINGS_SCHEMA:
            continue
        key, raw_val = parts[1], parts[2].strip().strip("'\"")
        if key == "cursor-theme":
            theme = raw_val or None
        elif key == "cursor-size":
            size = as_size(raw_val)
    return theme, size


def split_lua_code_comment(line: str) -> tuple[str, str]:
    """Split a Lua line at the first '--' outside string literals."""
    quote: str | None = None
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if quote is not None:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "-" and line.startswith("--", i):
            return line[:i], line[i:]
        i += 1
    return line, ""


def strip_lua_comments(text: str) -> str:
    return "\n".join(split_lua_code_comment(line)[0] for line in text.splitlines())


def lua_env_values(path: Path) -> dict[str, str]:
    """Extract live hl.env()/hl_env() cursor key values from a Lua config."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    live = strip_lua_comments(text)
    out: dict[str, str] = {}
    for key in ENV_KEYS:
        matches = list(_LUA_EXTRACT_RE[key].finditer(live))
        if matches:
            out[key] = matches[-1].group(2).strip()
    return out


def default_index_inherits() -> str | None:
    try:
        text = DEFAULT_INDEX_THEME.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"(?m)^\s*Inherits\s*=\s*(.+?)\s*$", text)
    return m.group(1).strip() if m else None


def detect_active_slot(gs_theme: str | None | object = _UNSET) -> str | None:
    """Identify the currently active valid Dusky A/B slot, if any."""
    resolved_gs = gsettings_get("cursor-theme") if gs_theme is _UNSET else gs_theme
    if isinstance(resolved_gs, str) and resolved_gs in SLOT_SET and slot_is_valid(resolved_gs):
        return resolved_gs

    lua_vals = lua_env_values(USER_ENV_LUA)
    for key in ("HYPRCURSOR_THEME", "XCURSOR_THEME"):
        val = lua_vals.get(key)
        if val in SLOT_SET and slot_is_valid(val):
            return val

    inh = default_index_inherits()
    if inh in SLOT_SET and slot_is_valid(inh):
        return inh

    valid_slots = [s for s in SLOTS if slot_is_valid(s)]
    if not valid_slots:
        return None
    if len(valid_slots) == 1:
        return valid_slots[0]

    def _slot_mtime(slot: str) -> int:
        fp = slot_root(slot) / FINGERPRINT_NAME
        with contextlib.suppress(OSError):
            return fp.stat().st_mtime_ns
        return 0

    return max(valid_slots, key=_slot_mtime)


def resolve_runtime_theme(theme: str, gs_theme: str | None | object = _UNSET) -> str:
    """Map logical 'Dusky' to the active on-disk slot; pass stock themes through."""
    if theme in SLOT_SET:
        return theme
    if theme == LOGICAL_THEME:
        return detect_active_slot(gs_theme=gs_theme) or SLOTS[0]
    return theme


def get_default_size(
    theme: str | None = None,
    gs_theme: str | None | object = _UNSET,
) -> int:
    """Reset target from shipped base Lua config, snapped to native bitmap sizes."""
    base_vals = lua_env_values(BASE_ENV_LUA)
    for key in ("HYPRCURSOR_SIZE", "XCURSOR_SIZE"):
        if size := as_size(base_vals.get(key)):
            native = theme_native_sizes(theme or DEFAULT_SOURCE_THEME, gs_theme=gs_theme)
            return snap_to_native(size, 0, native) if native else size
    return DEFAULT_FALLBACK_SIZE


def detect_size(
    prefer_conf: bool = True,
    fallback: int = DEFAULT_FALLBACK_SIZE,
    *,
    gs_size: int | None | object = _UNSET,
    gs_theme: str | None | object = _UNSET,
    theme: str | None = None,
) -> int:
    """Detect cursor size cleanly without split-brain or schema-default hijacking.

    prefer_conf=True : cursor.conf > USER_ENV_LUA > gsettings > env > snapped BASE_ENV_LUA > fallback
    prefer_conf=False: gsettings > cursor.conf > USER_ENV_LUA > env > snapped BASE_ENV_LUA > fallback
    """
    conf_theme, conf_size = load_conf_theme_size()
    if prefer_conf and conf_size is not None:
        return conf_size

    eff_theme = theme or conf_theme or DEFAULT_SOURCE_THEME

    if not prefer_conf:
        resolved_gs = (
            as_size(gsettings_get("cursor-size")) if gs_size is _UNSET else gs_size
        )
        if isinstance(resolved_gs, int):
            return resolved_gs
        if conf_size is not None:
            return conf_size

    user_vals = lua_env_values(USER_ENV_LUA)
    for key in ("HYPRCURSOR_SIZE", "XCURSOR_SIZE"):
        if size := as_size(user_vals.get(key)):
            return size

    if prefer_conf:
        resolved_gs = (
            as_size(gsettings_get("cursor-size")) if gs_size is _UNSET else gs_size
        )
        if isinstance(resolved_gs, int):
            return resolved_gs

    for var in ("HYPRCURSOR_SIZE", "XCURSOR_SIZE"):
        if size := as_size(os.environ.get(var, "").strip()):
            return size

    base_vals = lua_env_values(BASE_ENV_LUA)
    for key in ("HYPRCURSOR_SIZE", "XCURSOR_SIZE"):
        if size := as_size(base_vals.get(key)):
            native = theme_native_sizes(eff_theme, gs_theme=gs_theme)
            return snap_to_native(size, 0, native) if native else size

    return fallback


# ---------------------------------------------------------------------------
# Multi-layer publication & drift reconciliation
# ---------------------------------------------------------------------------


def apply_compositor(theme: str, size: int) -> bool:
    """Apply live cursor via hyprctl setcursor without any size nudge."""
    if not in_hyprland():
        log.debug("Not inside a Hyprland session; skipping compositor layer")
        return True
    if not theme_is_valid_installed(theme):
        log.error("Cursor theme %r is not installed or missing cursors/left_ptr", theme)
        return False
    if not have("hyprctl"):
        log.error("hyprctl not found inside a Hyprland session")
        return False

    r = run(["hyprctl", "setcursor", theme, str(size)], timeout=10.0)
    out = r.stdout.strip()
    err = r.stderr.strip()
    if r.returncode != 0 or out != "ok":
        log.error(
            "hyprctl setcursor %s %d failed (rc=%d): %s",
            theme,
            size,
            r.returncode,
            (out or err)[:200],
        )
        return False

    log.info("Compositor cursor -> %r @ %dpx", theme, size)
    return True


def apply_gsettings(
    theme: str,
    size: int,
    current: tuple[str | None, int | None] | None = None,
) -> bool:
    """Ensure gsettings matches (theme, size), skipping redundant writes."""
    if not have("gsettings"):
        log.warning("gsettings not found; skipping GTK/desktop cursor sync")
        return False

    cur_theme, cur_size = current_gsettings() if current is None else current
    ok = True
    if cur_size != size:
        r = run(["gsettings", "set", GSETTINGS_SCHEMA, "cursor-size", str(size)], timeout=5.0)
        if r.returncode != 0:
            log.warning("gsettings cursor-size failed: %s", r.stderr.strip()[:200])
            ok = False
    if cur_theme != theme:
        r = run(["gsettings", "set", GSETTINGS_SCHEMA, "cursor-theme", theme], timeout=5.0)
        if r.returncode != 0:
            log.warning("gsettings cursor-theme failed: %s", r.stderr.strip()[:200])
            ok = False
    return ok


def apply_dbus_env(theme: str, size: int) -> bool:
    """Publish all four cursor vars to the systemd/D-Bus activation environment."""
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") or not have(
        "dbus-update-activation-environment"
    ):
        return True
    r = run(
        [
            "dbus-update-activation-environment",
            "--systemd",
            f"XCURSOR_SIZE={size}",
            f"HYPRCURSOR_SIZE={size}",
            f"XCURSOR_THEME={theme}",
            f"HYPRCURSOR_THEME={theme}",
        ],
        timeout=5.0,
    )
    if r.returncode != 0:
        log.warning("dbus env update failed (rc=%d): %s", r.returncode, r.stderr.strip()[:200])
        return False
    return True


def persist_lua_env(theme: str, size: int) -> bool:
    """Upsert all four cursor hl.env() calls in USER_ENV_LUA atomically."""
    try:
        original = USER_ENV_LUA.read_text(encoding="utf-8") if USER_ENV_LUA.is_file() else ""
    except OSError as e:
        log.error("Cannot read %s: %s", USER_ENV_LUA, e)
        return False

    values = {
        "XCURSOR_SIZE": str(size),
        "HYPRCURSOR_SIZE": str(size),
        "XCURSOR_THEME": theme,
        "HYPRCURSOR_THEME": theme,
    }
    seen: set[str] = set()
    out_lines: list[str] = []
    for line in original.splitlines():
        code, comment = split_lua_code_comment(line)
        for key in ENV_KEYS:
            code, n = _LUA_ENV_RE[key].subn(f'hl.env("{key}", "{values[key]}")', code)
            if n:
                seen.add(key)
        out_lines.append(code + comment)

    text = "\n".join(out_lines)
    if text and not text.endswith("\n"):
        text += "\n"
    if not original.strip():
        text = "-- USER CONFIGURATION: environment_variables.lua (cursor vars managed by cursor_core)\n"
    missing = [k for k in ENV_KEYS if k not in seen]
    text += "".join(f'hl.env("{k}", "{values[k]}")\n' for k in missing)

    if text == original:
        return True
    try:
        atomic_write(USER_ENV_LUA, text)
    except OSError as e:
        log.error("Atomic write to %s failed: %s", USER_ENV_LUA, e)
        return False
    log.info("%s cursor vars in %s", "Appended" if missing else "Updated", USER_ENV_LUA)
    return True


def _has_stale_legacy_index() -> bool:
    """Return True if legacy ~/.icons/default/index.theme exists at a distinct location."""
    if not os.path.lexists(LEGACY_DEFAULT_INDEX):
        return False
    try:
        return LEGACY_DEFAULT_INDEX.parent.resolve() != DEFAULT_INDEX_THEME.parent.resolve()
    except OSError:
        return True


def update_default_index(theme: str) -> bool:
    """Point icons/default/index.theme at theme and remove any shadowing legacy file."""
    try:
        current = (
            DEFAULT_INDEX_THEME.read_text(encoding="utf-8")
            if DEFAULT_INDEX_THEME.is_file()
            else ""
        )
    except OSError:
        current = ""

    if not re.search(r"(?m)^\s*\[Icon Theme\]\s*$", current):
        text = f"[Icon Theme]\nName=Default\nComment=Default Cursor Theme\nInherits={theme}\n"
    else:
        text, n = re.subn(r"(?m)^\s*Inherits\s*=.*$", f"Inherits={theme}", current, count=1)
        if not n:
            text = current.rstrip("\n") + f"\nInherits={theme}\n"

    ok = True
    if text != current:
        try:
            atomic_write(DEFAULT_INDEX_THEME, text)
            log.info("Default icon theme inherits -> %s", theme)
        except OSError as e:
            log.warning("Cannot write %s: %s", DEFAULT_INDEX_THEME, e)
            ok = False

    if _has_stale_legacy_index():
        try:
            LEGACY_DEFAULT_INDEX.unlink()
            log.info("Removed shadowing legacy %s", LEGACY_DEFAULT_INDEX)
            with contextlib.suppress(OSError):
                LEGACY_DEFAULT_INDEX.parent.rmdir()
        except OSError as e:
            log.warning("Cannot remove legacy %s: %s", LEGACY_DEFAULT_INDEX, e)
            ok = False

    return ok


def update_gtk_settings(theme: str, size: int) -> bool:
    """Update gtk-3.0 and gtk-4.0 settings.ini under the shared GTK lock."""
    with publication_lock("gtk"):
        ok = True
        values = {
            "gtk-cursor-theme-name": theme,
            "gtk-cursor-theme-size": str(size),
        }
        for name in ("gtk-3.0", "gtk-4.0"):
            path = CONFIG_HOME / name / "settings.ini"
            try:
                current = path.read_text(encoding="utf-8") if path.is_file() else ""
            except OSError:
                current = ""
            text = merge_groups(current, {"Settings": values})
            if text == current:
                continue
            try:
                atomic_write(path, text)
                log.debug("Updated %s cursor -> %s @ %dpx", path, theme, size)
            except OSError as e:
                log.warning("Cannot write %s: %s", path, e)
                ok = False
        return ok


def _read_ini_section(text: str, target_section: str) -> dict[str, str]:
    """Extract key=value pairs strictly within a single simple INI section."""
    group: str | None = None
    out: dict[str, str] = {}
    for line in text.splitlines():
        if _INI_HEADER_RE.fullmatch(line):
            header = line.strip()
            group = header[1:-1] if header.count("[") == 1 else None
            continue
        if group != target_section or line.lstrip().startswith(("#", ";")):
            continue
        key, eq, val = line.partition("=")
        if eq:
            out[key.strip()] = val.strip()
    return out


def reconcile_persistent_layers(theme: str, size: int) -> bool:
    """Repair any drifted persistent config files (<1ms when already synced)."""
    ok_lua = persist_lua_env(theme, size)
    ok_idx = update_default_index(theme)
    ok_gtk = update_gtk_settings(theme, size)
    return ok_lua and ok_idx and ok_gtk


def check_persistent_layers(theme: str, size: int) -> list[str]:
    """Read-only drift check across Lua env, default/index.theme, and GTK ini."""
    drifted: list[str] = []
    size_s = str(size)

    lua_vals = lua_env_values(USER_ENV_LUA)
    want_lua = {
        "XCURSOR_SIZE": size_s,
        "HYPRCURSOR_SIZE": size_s,
        "XCURSOR_THEME": theme,
        "HYPRCURSOR_THEME": theme,
    }
    if any(lua_vals.get(k) != v for k, v in want_lua.items()):
        drifted.append(USER_ENV_LUA.name)

    if default_index_inherits() != theme:
        drifted.append("default/index.theme")

    if _has_stale_legacy_index():
        drifted.append("~/.icons/default/index.theme")

    for name in ("gtk-3.0", "gtk-4.0"):
        path = CONFIG_HOME / name / "settings.ini"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            drifted.append(f"{name}/settings.ini")
            continue
        sec = _read_ini_section(text, "Settings")
        if (
            sec.get("gtk-cursor-theme-name") != theme
            or sec.get("gtk-cursor-theme-size") != size_s
        ):
            drifted.append(f"{name}/settings.ini")

    return drifted


def apply_all(
    theme: str,
    size: int,
    persist: bool = True,
    *,
    current_gs: tuple[str | None, int | None] | None = None,
) -> bool:
    """Validate theme, then apply live compositor/gsettings/dbus and persistent layers."""
    if not theme_is_valid_installed(theme):
        log.error("Cursor theme %r is not installed or missing cursors/left_ptr", theme)
        return False

    ok_comp = apply_compositor(theme, size)
    # Hyprland sync_gsettings_theme updates gsettings synchronously during setcursor;
    # re-read once post-compositor so apply_gsettings skips redundant writes.
    gs_hint = None if (in_hyprland() and ok_comp) else current_gs
    ok_gs = apply_gsettings(theme, size, current=gs_hint)
    ok_dbus = apply_dbus_env(theme, size)
    ok_persist = reconcile_persistent_layers(theme, size) if persist else True
    return ok_comp and ok_gs and ok_dbus and ok_persist


def sync_cursor_preference(theme: str, size: int) -> tuple[bool, str]:
    """Authoritative external sync across compositor, gsettings, dbus, GTK, Lua, and cursor.conf.

    Acquires the shared exclusive lock and handles logical 'Dusky' themes by
    building an initial A/B slot via dusky_cursor.py when none exists yet.
    """
    if not isinstance(theme, str) or not theme or any(c in theme for c in "\n\r\0"):
        return False, "Cursor theme must be nonempty and contain no line breaks or NULs"
    if type(size) is not int or not (0 < size <= MAX_CURSOR_SIZE):
        return False, f"Cursor size must be an integer between 1 and {MAX_CURSOR_SIZE}"

    if is_dusky_theme(theme) and not any(slot_is_valid(slot) for slot in SLOTS):
        if not DUSKY_CURSOR_SCRIPT.is_file():
            return False, f"No built Dusky cursor slot and builder missing at {DUSKY_CURSOR_SCRIPT}"
        # Invoke before acquiring exclusive_lock so dusky_cursor.py does not deadlock on us.
        r = run(
            [
                sys.executable,
                str(DUSKY_CURSOR_SCRIPT),
                "--apply",
                "--theme",
                LOGICAL_THEME,
                "--size",
                str(size),
                "--quiet",
            ],
            timeout=60.0,
        )
        if r.returncode != 0:
            detail = (r.stderr.strip() or r.stdout.strip() or f"exit status {r.returncode}")[:300]
            return False, f"Failed to build Dusky cursor theme: {detail}"
        return True, ""

    try:
        with exclusive_lock():
            if is_dusky_theme(theme):
                if theme in SLOT_SET and slot_is_valid(theme):
                    runtime_theme = theme
                else:
                    runtime_theme = detect_active_slot()
                if runtime_theme is None:
                    return False, "No built Dusky cursor slot found; run dusky_cursor.py --apply"
            else:
                runtime_theme = theme

            if not theme_is_valid_installed(runtime_theme):
                return (
                    False,
                    f"Cursor theme {runtime_theme!r} is not installed or missing cursors/left_ptr",
                )

            logical_theme = logical_theme_name(runtime_theme)
            errors: list[str] = []

            if not apply_compositor(runtime_theme, size):
                errors.append(f"compositor update failed for {runtime_theme} @ {size}px")
            if not apply_gsettings(runtime_theme, size, current=None):
                errors.append("gsettings sync failed")
            if not apply_dbus_env(runtime_theme, size):
                errors.append("systemd/D-Bus environment update failed")
            if not persist_lua_env(runtime_theme, size):
                errors.append(f"failed to update {USER_ENV_LUA.name}")
            if not update_default_index(runtime_theme):
                errors.append("failed to update default/index.theme")
            if not update_gtk_settings(runtime_theme, size):
                errors.append("failed to update GTK settings.ini")
            if not set_conf_values({"THEME": logical_theme, "SIZE": str(size)}):
                errors.append(f"failed to update {CURSOR_CONF.name}")

            if errors:
                return False, "; ".join(errors)
            return True, ""
    except (TimeoutError, OSError) as e:
        return False, str(e)
