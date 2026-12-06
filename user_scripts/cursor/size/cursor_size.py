#!/usr/bin/env python3
"""Hyprland cursor-size adjuster — unified with cursor_core.

Increases, decreases, sets, or resets the compositor cursor size while keeping
every desktop layer strictly synchronized (Hyprland compositor, gsettings,
systemd/D-Bus session environment, Hyprland Lua config, cursor.conf,
default/index.theme, and GTK 3/4 settings.ini).

All mutating operations acquire the shared exclusive lock BEFORE reading live
state so rapid key repeats and Matugen color builds can never race.

Target stack: Arch Linux (rolling), Linux >= 7.3, Wayland + Hyprland >= 0.57,
Python >= 3.14.

Usage:
    cursor_size.py + | -                 # grow / shrink by --step
    cursor_size.py up | down              # aliases
    cursor_size.py --set 32               # jump to an absolute size
    cursor_size.py --reset                # back to the configured default
    cursor_size.py --get                  # print current size, change nothing
"""

import argparse
import contextlib
import logging
import os
import sys
from pathlib import Path

# Import shared cursor core from parent directory (~/user_scripts/cursor).
_CURSOR_ROOT = Path(__file__).resolve().parents[1]
if str(_CURSOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_CURSOR_ROOT))

import cursor_core as core

# ---------------------------------------------------------------------------
# Defaults (all overridable via CLI flags or CURSOR_SIZE_* env vars)
# ---------------------------------------------------------------------------

DEFAULT_STEP = 2
DEFAULT_MIN = 8
DEFAULT_MAX = 96
NOTIFY_TAG = "hypr_cursor_size"

log = logging.getLogger("dusky_cursor")


# ---------------------------------------------------------------------------
# Theme & size resolution
# ---------------------------------------------------------------------------


def detect_theme(explicit: str | None, gs_theme: str | None) -> str:
    """Detect the active runtime cursor theme (A/B slot or stock theme).

    Precedence:
      1. Explicit --theme / $CURSOR_THEME
      2. Authoritative cursor.conf preference
      3. Live gsettings (only if actually installed on disk, avoiding schema defaults)
      4. Persisted Hyprland Lua configs (user override > shipped base)
      5. Process environment fallback
    """
    if explicit:
        return core.resolve_runtime_theme(explicit.strip(), gs_theme=gs_theme)

    conf_theme, _ = core.load_conf_theme_size()
    if conf_theme:
        resolved = core.resolve_runtime_theme(conf_theme, gs_theme=gs_theme)
        log.debug("theme %r (resolved %r) from %s", conf_theme, resolved, core.CURSOR_CONF)
        return resolved

    if gs_theme:
        resolved = core.resolve_runtime_theme(gs_theme, gs_theme=gs_theme)
        if core.theme_is_valid_installed(resolved):
            log.debug("theme %r (resolved %r) from gsettings", gs_theme, resolved)
            return resolved
        log.debug("ignoring uninstalled gsettings theme %r", gs_theme)

    for path in (core.USER_ENV_LUA, core.BASE_ENV_LUA):
        vals = core.lua_env_values(path)
        for key in ("HYPRCURSOR_THEME", "XCURSOR_THEME"):
            if val := vals.get(key):
                resolved = core.resolve_runtime_theme(val, gs_theme=gs_theme)
                log.debug("theme %r (resolved %r) from %s", val, resolved, path)
                return resolved

    for var in ("HYPRCURSOR_THEME", "XCURSOR_THEME"):
        val = os.environ.get(var, "").strip()
        if val:
            resolved = core.resolve_runtime_theme(val, gs_theme=gs_theme)
            log.debug("theme %r (resolved %r) from $%s", val, resolved, var)
            return resolved

    raise RuntimeError(
        "Could not detect cursor theme from cursor.conf, gsettings, "
        "Hyprland Lua config, or environment. Pass --theme <name>."
    )


def resolve_bounds(args: argparse.Namespace) -> tuple[int, int, int]:
    def env_int(name: str, fallback: int) -> int:
        try:
            return int(os.environ.get(name, "").strip() or fallback)
        except ValueError:
            return fallback

    step = args.step if args.step is not None else env_int("CURSOR_SIZE_STEP", DEFAULT_STEP)
    lo = args.min_size if args.min_size is not None else env_int("CURSOR_SIZE_MIN", DEFAULT_MIN)
    hi = args.max_size if args.max_size is not None else env_int("CURSOR_SIZE_MAX", DEFAULT_MAX)
    step = max(1, step)
    lo = max(1, min(lo, core.MAX_CURSOR_SIZE))
    hi = max(1, min(hi, core.MAX_CURSOR_SIZE))
    if lo > hi:
        lo, hi = hi, lo
    return step, lo, hi


def compute_target(
    args: argparse.Namespace,
    current: int,
    step: int,
    lo: int,
    hi: int,
    native: list[int],
    runtime_theme: str,
    gs_theme: str | None,
) -> tuple[int, str, int, int]:
    """Compute target size snapped onto native sizes within [lo, hi].

    Returns (target, reason, effective_lo, effective_hi).
    """
    bounded_native = [s for s in native if lo <= s <= hi]
    eff_lo = bounded_native[0] if bounded_native else lo
    eff_hi = bounded_native[-1] if bounded_native else hi

    def snap(raw: int, sign: int) -> int:
        if bounded_native:
            return core.snap_to_native(raw, sign, bounded_native)
        return max(lo, min(hi, raw))

    if args.reset:
        default_size = core.get_default_size(theme=runtime_theme, gs_theme=gs_theme)
        return snap(default_size, 0), "reset", eff_lo, eff_hi
    if args.set is not None:
        return snap(args.set, 0), "set", eff_lo, eff_hi

    direction = args.direction or ""
    if direction in ("+", "up", "increase"):
        return snap(current + step, 1), "increase", eff_lo, eff_hi
    return snap(current - step, -1), "decrease", eff_lo, eff_hi


# ---------------------------------------------------------------------------
# CLI & main execution
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Grow/shrink the Hyprland cursor across all desktop layers.",
        epilog="Sizes snap to native theme bitmaps and clamp to [MIN, MAX].",
    )
    p.add_argument(
        "direction",
        nargs="?",
        default=None,
        choices=["+", "-", "up", "down", "increase", "decrease"],
        help="'+/up/increase' grows, '-/down/decrease' shrinks",
    )
    p.add_argument(
        "--set",
        type=int,
        metavar="N",
        default=None,
        help="jump to size N (snapped to the theme's real bitmaps)",
    )
    p.add_argument(
        "--reset",
        action="store_true",
        help="restore the configured default size (snapped to native bitmap)",
    )
    p.add_argument(
        "--get",
        action="store_true",
        help="print current size and exit (no changes)",
    )
    p.add_argument(
        "--step",
        type=int,
        default=None,
        help=f"increment in px (default {DEFAULT_STEP}, or $CURSOR_SIZE_STEP)",
    )
    p.add_argument(
        "--min",
        type=int,
        default=None,
        dest="min_size",
        help=f"lower clamp (default {DEFAULT_MIN}, or $CURSOR_SIZE_MIN)",
    )
    p.add_argument(
        "--max",
        type=int,
        default=None,
        dest="max_size",
        help=f"upper clamp (default {DEFAULT_MAX}, or $CURSOR_SIZE_MAX)",
    )
    p.add_argument(
        "--theme",
        default=None,
        help="cursor theme (default: auto-detect, or $CURSOR_THEME)",
    )
    p.add_argument("--no-notify", action="store_true", help="suppress OSD notification")
    p.add_argument(
        "--no-persist",
        action="store_true",
        help="do not modify Lua config, cursor.conf, default/index.theme, or GTK settings.ini",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="compute and print the new size without applying",
    )
    p.add_argument("--quiet", "-q", action="store_true", help="minimal output")
    p.add_argument("--verbose", "-v", action="store_true", help="debug output")
    return p.parse_args(argv)


def _apply_size(args: argparse.Namespace, explicit_theme: str | None) -> int:
    live_theme, live_size = core.current_gsettings()
    runtime_theme = detect_theme(explicit_theme, gs_theme=live_theme)

    if not core.theme_is_valid_installed(runtime_theme):
        msg = f"Cursor theme {runtime_theme!r} is not installed or missing cursors/left_ptr"
        log.error("%s", msg)
        if not args.dry_run and not args.no_notify and not args.quiet:
            core.notify("Cursor size", msg, "critical", NOTIFY_TAG, timeout_ms=2200)
        return 1

    display_theme = core.logical_theme_name(runtime_theme)
    current = core.detect_size(
        prefer_conf=not args.no_persist,
        gs_size=live_size,
        gs_theme=live_theme,
        theme=runtime_theme,
    )
    step, lo, hi = resolve_bounds(args)
    native = core.theme_native_sizes(runtime_theme, gs_theme=live_theme)
    if native:
        log.debug("theme %r native bitmap sizes: %s", runtime_theme, native)

    target, reason, eff_lo, eff_hi = compute_target(
        args, current, step, lo, hi, native, runtime_theme, live_theme
    )

    if args.dry_run:
        log.info("Cursor %s (dry-run): %dpx -> %dpx (%s)", reason, current, target, display_theme)
        print(target)
        return 0

    theme_matches_live = live_theme is None or live_theme == runtime_theme
    size_matches_live = live_size is None or live_size == target

    if target == current and theme_matches_live and size_matches_live:
        # Even when already at target, repair any drifted persistent files (<1ms).
        if not args.no_persist:
            core.reconcile_persistent_layers(runtime_theme, target)
            conf_updates = {"SIZE": str(target)}
            if explicit_theme is not None:
                conf_updates["THEME"] = display_theme
            core.set_conf_values(conf_updates)
        edge = "maximum" if target >= eff_hi else "minimum" if target <= eff_lo else "current"
        msg = f"Cursor already at {edge}: {current}px ({display_theme})"
        log.warning("%s", msg)
        if not args.no_notify and not args.quiet:
            core.notify("Cursor size", msg, "normal", NOTIFY_TAG, timeout_ms=1800)
        return 0

    log.info(
        "Cursor %s: %dpx -> %dpx (%s [%s])",
        reason,
        current,
        target,
        display_theme,
        runtime_theme,
    )

    ok_compositor = core.apply_compositor(runtime_theme, target)
    gs_hint = None if (core.in_hyprland() and ok_compositor) else (live_theme, live_size)
    ok_gsettings = core.apply_gsettings(runtime_theme, target, current=gs_hint)
    ok_dbus = core.apply_dbus_env(runtime_theme, target)

    ok_persist = True
    if not args.no_persist:
        ok_layers = core.reconcile_persistent_layers(runtime_theme, target)
        conf_updates = {"SIZE": str(target)}
        if explicit_theme is not None:
            conf_updates["THEME"] = display_theme
        ok_conf = core.set_conf_values(conf_updates)
        ok_persist = ok_layers and ok_conf

    all_ok = ok_compositor and ok_gsettings and ok_dbus and ok_persist

    if not args.no_notify and not args.quiet:
        if all_ok:
            core.notify(
                "Cursor size", f"{display_theme} — {target}px", "low", NOTIFY_TAG, timeout_ms=1800
            )
        else:
            core.notify(
                "Cursor size",
                f"{display_theme} — {target}px (partial apply)",
                "critical",
                NOTIFY_TAG,
                timeout_ms=2200,
            )

    if not ok_compositor:
        return 1
    if not args.no_persist and not ok_persist:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    verbose = args.verbose or os.environ.get("DEBUG") == "1"
    core.setup_logging(args.quiet, verbose, log_file=False, quiet_level=logging.CRITICAL + 1)

    if args.get and (args.direction or args.set is not None or args.reset):
        log.error("--get is exclusive (no direction/--set/--reset alongside).")
        return 1
    if sum([args.set is not None, args.reset, args.direction is not None]) > 1:
        log.error("Give exactly one of: direction, --set N, --reset, --get.")
        return 1
    if not (args.get or args.direction or args.set is not None or args.reset):
        log.error("Nothing to do. Usage: cursor_size.py [+|-|up|down] [--set N] [--reset] [--get]")
        return 1

    if args.get:
        print(core.detect_size(prefer_conf=False))
        return 0

    if not args.dry_run:
        core.install_signal_handlers()

    explicit_theme = args.theme or os.environ.get("CURSOR_THEME", "").strip() or None

    try:
        ctx = contextlib.nullcontext() if args.dry_run else core.exclusive_lock()
        with ctx:
            return _apply_size(args, explicit_theme)
    except TimeoutError as e:
        log.error("%s", e)
        return 1
    except (OSError, ValueError, RuntimeError) as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
