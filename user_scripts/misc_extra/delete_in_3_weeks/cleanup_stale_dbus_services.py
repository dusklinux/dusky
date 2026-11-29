#!/usr/bin/env python3
"""
cleanup_stale_dbus_services.py — Remove dangling Dusky D-Bus activation links

Older installs of the Python control center and the quick panel symlinked their
D-Bus activation files into ~/.local/share/dbus-1/services, pointing into
~/user_scripts/dusky_system/…  Those apps were removed upstream, but the links
stayed behind, so every D-Bus reload logs:

    Original source was unlinked while parsing service file
    '…/dbus-1/services/org.dusky.quickpanal.service'

Idempotently removes only symlinks that are BOTH dangling AND point into the
Dusky ~/user_scripts tree. Regular files and other apps' links are untouched.
Run as the desktop user. Scheduled to be safely deleted once all systems migrate.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


class C:
    GRN = "\033[1;32m"
    YLW = "\033[1;33m"
    BLU = "\033[1;34m"
    RST = "\033[0m"


def log(color: str, tag: str, msg: str) -> None:
    print(f"{color}[{tag}]{C.RST} {msg}")


def main() -> int:
    if os.geteuid() == 0:
        log(C.YLW, "SKIP", "Run as the desktop user, not root.")
        return 0

    home = Path.home()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    services = data_home / "dbus-1" / "services"
    dusky_root = (home / "user_scripts").resolve(strict=False)

    if not services.is_dir():
        log(C.BLU, "INFO", f"No {services}; nothing to clean.")
        return 0

    removed = 0
    for entry in sorted(services.iterdir()):
        if not entry.is_symlink() or entry.exists():
            continue  # not a link, or the link still resolves
        target = Path(os.readlink(entry))
        if not target.is_absolute():
            target = entry.parent / target
        target = Path(os.path.normpath(target))
        if not target.is_relative_to(dusky_root):
            continue  # dangling, but not ours
        entry.unlink()
        removed += 1
        log(C.GRN, "OK", f"Removed stale link {entry.name} -> {target}")

    if removed:
        # Let the session bus drop the stale entries right away (best effort).
        subprocess.run(
            ["busctl", "--user", "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
             "org.freedesktop.DBus", "ReloadConfig"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=10,
        )
    else:
        log(C.BLU, "INFO", "No stale Dusky D-Bus service links found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
