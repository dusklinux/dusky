#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ==============================================================================
#  MASTER GAME RUNNER ENGINE
# ------------------------------------------------------------------------------
#  Target platform : Arch Linux (rolling, 2026 spec) / Linux >= 7.3
#  Interpreter     : CPython >= 3.15.0rc3 (GIL or free-threaded build)
#  Session         : Wayland / Hyprland -- no X11 session
#  Dependencies    : stdlib only.  `rich` is an optional presentation upgrade.
#
#  Design rules enforced throughout this file:
#    * ZERO legacy: no Python <3.15 shims, no X11-session fallbacks, no
#      SysV/OpenRC paths, no deprecated Vulkan/Wine environment variables.
#    * ZERO subprocess in hot paths: kernel state is read from procfs/sysfs.
#      `mountpoint`, `lspci`, `vulkaninfo`, `fuser` are never required.
#    * ZERO hardcoded game identity: every game fact comes from TOML.
#    * Deterministic teardown: cgroup v2 `cgroup.kill` + pidfd supervision.
#    * Every external process is bounded by a timeout and a kill escalation.
# ==============================================================================
"""Master Game Runner Engine - declarative launcher for Arch Linux / Wayland."""

lazy import argparse
lazy import configparser
import errno
import fcntl
lazy import hashlib
lazy import json
import math
import os
import re
import resource
import select
import selectors
lazy import shlex
import shutil
import signal
lazy import socket
import stat
lazy import struct
import subprocess
import sys
import tempfile
import time
lazy import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import IntEnum, StrEnum
from functools import cache
from pathlib import Path
from typing import Any, Final, Self
lazy from io import StringIO
lazy from string import Template
lazy import traceback

# ------------------------------------------------------------------------------
# CPython 3.15 is the deployment floor; no older-interpreter compatibility path.
# ------------------------------------------------------------------------------
if sys.version_info < (3, 15):  # pragma: no cover - environment guard
    raise SystemExit(f"master_runner requires CPython >= 3.15 (running {sys.version.split()[0]})")

ENGINE_NAME: Final = "Master Game Runner Engine"
ENGINE_SLUG: Final = "master-runner"
ENGINE_VERSION: Final = "3.0.0"
ENGINE_UA: Final = f"{ENGINE_SLUG}/{ENGINE_VERSION}"

SELF_PATH: Final = Path(__file__).resolve()
SELF_DIR: Final = SELF_PATH.parent


# ==============================================================================
# SECTION 0 -- XDG base directories (canonical resolution, never guessed twice)
# ==============================================================================
def _xdg(var: str, default: Path) -> Path:
    raw = os.environ.get(var, "").strip()
    if raw:
        p = Path(raw).expanduser()
        if p.is_absolute():
            return p
    return default


HOME: Final = Path(os.environ.get("HOME") or os.path.expanduser("~")).resolve()
XDG_CONFIG_HOME: Final = _xdg("XDG_CONFIG_HOME", HOME / ".config")
XDG_DATA_HOME: Final = _xdg("XDG_DATA_HOME", HOME / ".local/share")
XDG_STATE_HOME: Final = _xdg("XDG_STATE_HOME", HOME / ".local/state")
XDG_CACHE_HOME: Final = _xdg("XDG_CACHE_HOME", HOME / ".cache")
XDG_RUNTIME_DIR: Final = _xdg("XDG_RUNTIME_DIR", Path("/run/user") / str(os.getuid()))

# Configuration search order: $XDG_CONFIG_HOME/master-runner, then alongside the
# script (portable / git-checkout mode). The first hit that actually contains a
# config.toml or profiles wins; otherwise init-config uses the script directory.
_CONFIG_CANDIDATES: Final = (XDG_CONFIG_HOME / ENGINE_SLUG, SELF_DIR)


def _resolve_root() -> Path:
    override = os.environ.get("MASTER_RUNNER_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    for cand in _CONFIG_CANDIDATES:
        if (cand / "config.toml").is_file() or (cand / "profiles").is_dir():
            return cand.resolve()
    return SELF_DIR


ROOT_DIR: Final = _resolve_root()
GLOBAL_CONFIG_PATH: Final = ROOT_DIR / "config.toml"
PRESETS_DIR: Final = ROOT_DIR / "presets"
PROFILES_DIR: Final = ROOT_DIR / "profiles"
LIB_DIR: Final = SELF_DIR / "lib"
RUNNER_SHIM_SRC: Final = LIB_DIR / "runner_shim.c"
STATE_DIR: Final = XDG_STATE_HOME / ENGINE_SLUG
CACHE_DIR: Final = XDG_CACHE_HOME / ENGINE_SLUG
RUNNER_SHIM_BIN: Final = CACHE_DIR / "runner_shim.so"
RUNTIME_DIR: Final = XDG_RUNTIME_DIR / ENGINE_SLUG

SYSFS_DRM: Final = Path("/sys/class/drm")
SYSFS_CGROUP: Final = Path("/sys/fs/cgroup")
PROC: Final = Path("/proc")


# ==============================================================================
# SECTION 1 -- Console / logging
#
# `rich` is imported lazily: importing it costs ~35 ms and ~9 MB RSS which is
# pure waste for `run`, `mount` and desktop-file launches. The plain renderer is
# a first-class citizen, not a degraded fallback.
# ==============================================================================
class Verbosity(IntEnum):
    QUIET = 0
    NORMAL = 1
    VERBOSE = 2
    TRACE = 3


class Ansi(StrEnum):
    RESET = "\x1b[0m"
    DIM = "\x1b[2m"
    BOLD = "\x1b[1m"
    RED = "\x1b[31m"
    GREEN = "\x1b[32m"
    YELLOW = "\x1b[33m"
    BLUE = "\x1b[34m"
    MAGENTA = "\x1b[35m"
    CYAN = "\x1b[36m"


class Log:
    """Minimal, allocation-light logger with an optional rich backend."""

    level: Verbosity = Verbosity.NORMAL
    _rich: Any = None
    _rich_probed: bool = False
    _color: bool = sys.stderr.isatty() and os.environ.get("NO_COLOR") is None

    @classmethod
    def console(cls) -> Any:
        """Return a rich Console or None. Import is performed at most once."""
        if not cls._rich_probed:
            cls._rich_probed = True
            if os.environ.get("MASTER_RUNNER_PLAIN") == "1":
                cls._rich = None
            else:
                try:
                    from rich.console import Console

                    cls._rich = Console(highlight=False, soft_wrap=False)
                except ImportError:
                    cls._rich = None
        return cls._rich

    @classmethod
    def _emit(cls, sigil: str, colour: Ansi, msg: str) -> None:
        # Diagnostics ALWAYS go to stderr so that `--json`, `env` and any other
        # machine-readable stdout payload stays byte-clean and pipeable.
        stream = sys.stderr
        if cls._color:
            stream.write(f"{colour}{sigil}{Ansi.RESET} {msg}\n")
        else:
            stream.write(f"{sigil} {msg}\n")
        stream.flush()

    @classmethod
    def info(cls, msg: str) -> None:
        if cls.level >= Verbosity.NORMAL:
            cls._emit("::", Ansi.CYAN, msg)

    @classmethod
    def ok(cls, msg: str) -> None:
        if cls.level >= Verbosity.NORMAL:
            cls._emit(" +", Ansi.GREEN, msg)

    @classmethod
    def warn(cls, msg: str) -> None:
        if cls.level >= Verbosity.NORMAL:
            cls._emit(" !", Ansi.YELLOW, msg)

    @classmethod
    def error(cls, msg: str) -> None:
        cls._emit(" x", Ansi.RED, msg)

    @classmethod
    def debug(cls, msg: str) -> None:
        if cls.level >= Verbosity.VERBOSE:
            cls._emit(" ~", Ansi.MAGENTA, msg)

    @classmethod
    def trace(cls, msg: str) -> None:
        if cls.level >= Verbosity.TRACE:
            cls._emit(" .", Ansi.DIM, msg)


# ==============================================================================
# SECTION 2 -- Bounded process execution helpers
#
# Every helper below is non-throwing and time-bounded. A hung `hyprctl` or a
# wedged FUSE helper must never stall the launcher.
# ==============================================================================
@dataclass(frozen=True, slots=True)
class Ran:
    rc: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def message(self) -> str:
        return (self.err.strip() or self.out.strip() or f"exit {self.rc}")[:512]


def run_cmd(
    argv: Sequence[str],
    *,
    timeout: float = 15.0,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    stdin_data: str | None = None,
) -> Ran:
    """Bounded helper; report OS errors as rc=127 and unwind on fatal signals."""
    if not argv:
        return Ran(127, "", "empty command")
    Log.trace("exec " + shlex.join(argv))
    try:
        with subprocess.Popen(
            list(argv), stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", start_new_session=True,
            env=dict(env) if env is not None else None,
            cwd=os.fspath(cwd) if cwd is not None else None,
        ) as proc:
            try:
                out, err = proc.communicate(stdin_data, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                try:
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    # A child that escaped the process group may still hold a
                    # captured pipe. Do not let that defeat our timeout.
                    with suppress(OSError):
                        proc.kill()
                    for stream in (proc.stdout, proc.stderr):
                        if stream is not None:
                            stream.close()
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                    out = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                    err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                return Ran(124, out or "", (err or "") + f"\ntimeout after {timeout}s: {argv[0]}")
            except BaseException:
                # A Ctrl-C during wineboot, a hook or an installer must not
                # leave its private subprocess session running in the prefix.
                with suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    for stream in (proc.stdout, proc.stderr):
                        if stream is not None:
                            stream.close()
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                raise
            return Ran(proc.returncode, out or "", err or "")
    except (OSError, ValueError) as exc:
        return Ran(127, "", f"{argv[0]}: {exc}")


@cache
def have(binary: str) -> bool:
    return shutil.which(binary) is not None


def ensure_runner_shim() -> Path | None:
    """Compile the optional shim without exposing a partial shared object."""
    if not RUNNER_SHIM_SRC.is_file():
        return RUNNER_SHIM_BIN if RUNNER_SHIM_BIN.is_file() else None
    with file_lock(RUNTIME_DIR / "runner-shim-build.lock"):
        needs_compile = (
            not RUNNER_SHIM_BIN.is_file()
            or RUNNER_SHIM_SRC.stat().st_mtime > RUNNER_SHIM_BIN.stat().st_mtime
        )
        if needs_compile:
            if not have("gcc"):
                return None
            RUNNER_SHIM_BIN.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="runner_shim-", suffix=".so", dir=RUNNER_SHIM_BIN.parent)
            os.close(fd)
            try:
                cmd = ["gcc", "-O3", "-fPIC", "-shared", "-Wall", "-Wextra",
                       str(RUNNER_SHIM_SRC), "-o", tmp, "-ldl"]
                res = run_cmd(cmd, timeout=120)
                if not res.ok:
                    Log.warn(f"failed to compile runner_shim: {res.message}")
                    return None
                os.replace(tmp, RUNNER_SHIM_BIN)
            finally:
                Path(tmp).unlink(missing_ok=True)
    return RUNNER_SHIM_BIN if RUNNER_SHIM_BIN.is_file() else None


def read_text(path: str | os.PathLike[str], limit: int = 1 << 20) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def read_first_line(path: str | os.PathLike[str]) -> str:
    return read_text(path, 4096).split("\n", 1)[0].strip()


def read_int(path: str | os.PathLike[str], default: int = 0) -> int:
    txt = read_first_line(path)
    try:
        return int(txt, 0) if txt else default
    except ValueError:
        return default


def notify(title: str, body: str, *, urgency: str = "normal", icon: str = "input-gaming",
           tag: str = ENGINE_SLUG) -> None:
    """Bounded best-effort notification; replaces prior ones via a tag."""
    if not have("notify-send"):
        return
    with suppress(Exception):
        run_cmd(
            [
                "notify-send", "--app-name", ENGINE_NAME, "--urgency", urgency,
                "--icon", icon, "--hint", f"string:x-canonical-private-synchronous:{tag}",
                title, body,
            ],
            timeout=2.0,
        )


# ==============================================================================
# SECTION 3 -- Kernel surface: procfs / sysfs / cgroup v2
# ==============================================================================
@dataclass(frozen=True, slots=True)
class MountEntry:
    mount_id: int
    parent_id: int
    dev: str
    root: str
    target: Path
    opts: str
    fstype: str
    source: str
    super_opts: str


class MountTable:
    """Snapshot of /proc/self/mountinfo.

    Replaces every `mountpoint(1)` fork. One 8-64 KiB read answers mount status
    for an arbitrary number of profiles, which is the single largest latency win
    in the interactive dashboard.
    """

    __slots__ = ("_by_target", "_stamp")

    def __init__(self) -> None:
        self._by_target: dict[str, MountEntry] = {}
        self._stamp: float = 0.0
        self.refresh()

    def refresh(self) -> Self:
        table: dict[str, MountEntry] = {}
        try:
            with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.rstrip("\n").split(" ")
                    try:
                        sep = parts.index("-")
                    except ValueError:
                        continue
                    if sep + 3 > len(parts) or sep < 6:
                        continue
                    target = _unoctal(parts[4])
                    entry = MountEntry(
                        mount_id=int(parts[0]),
                        parent_id=int(parts[1]),
                        dev=parts[2],
                        root=_unoctal(parts[3]),
                        target=Path(target),
                        opts=parts[5],
                        fstype=parts[sep + 1],
                        source=_unoctal(parts[sep + 2]),
                        super_opts=parts[sep + 3] if sep + 3 < len(parts) else "",
                    )
                    # Later entries shadow earlier ones (over-mounts).
                    table[target] = entry
        except OSError as exc:
            Log.debug(f"mountinfo unreadable: {exc}")
        self._by_target = table
        self._stamp = time.monotonic()
        return self

    def get(self, path: Path) -> MountEntry | None:
        return self._by_target.get(os.path.normpath(str(path)))

    def is_mount(self, path: Path) -> bool:
        return self.get(path) is not None

    def fstype(self, path: Path) -> str:
        e = self.get(path)
        return e.fstype if e else ""

    def fstype_for(self, path: Path) -> str:
        """Return the filesystem type backing `path` via longest mount-prefix match."""
        cur = Path(os.path.realpath(str(path)))
        while True:
            entry = self._by_target.get(str(cur))
            if entry is not None:
                return entry.fstype
            if cur.parent == cur:
                return ""
            cur = cur.parent

    def children_of(self, path: Path) -> list[MountEntry]:
        prefix = os.path.normpath(str(path)).rstrip("/") + "/"
        return [e for t, e in self._by_target.items() if t.startswith(prefix)]

    @property
    def age(self) -> float:
        return time.monotonic() - self._stamp


def _unoctal(field_: str) -> str:
    """mountinfo escapes space/tab/newline/backslash as \\OOO octal."""
    if "\\" not in field_:
        return field_
    out: list[str] = []
    i = 0
    n = len(field_)
    while i < n:
        c = field_[i]
        if c == "\\" and i + 3 < n and field_[i + 1 : i + 4].isdigit():
            out.append(chr(int(field_[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(c)
            i += 1
    return "".join(out)


def mount_table(force: bool = False) -> MountTable:
    """Process-wide mount snapshot with a 250 ms coherence window."""
    global _MOUNT_TABLE
    if _MOUNT_TABLE is None:
        _MOUNT_TABLE = MountTable()
    elif force or _MOUNT_TABLE.age > 0.25:
        _MOUNT_TABLE.refresh()
    return _MOUNT_TABLE


_MOUNT_TABLE: MountTable | None = None


def fuse_alive(path: Path) -> bool:
    """True when a FUSE mount point answers a bounded statfs probe.

    A crashed dwarfs/fuse-overlayfs daemon leaves the mount in the namespace but
    every syscall returns ENOTCONN ("Transport endpoint is not connected"). That
    is the canonical stale-mount signature and it must be recovered, not ignored.
    A hung daemon is different: abort reconciliation without detaching its mount.
    """
    result = run_cmd(["stat", "-f", "--", str(path)], timeout=3.0)
    if result.rc == 124:
        raise ConfigError(f"FUSE mount {path} did not answer statfs within 3 seconds; "
                          "leaving it mounted for investigation")
    if result.rc == 127:
        raise ConfigError(f"cannot probe FUSE mount {path}: {result.message}")
    return result.ok


@dataclass(frozen=True, slots=True)
class MemInfo:
    total_kib: int
    available_kib: int

    @classmethod
    def read(cls) -> Self:
        total = 0
        avail: int | None = None
        for line in read_text("/proc/meminfo", 8192).splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail = int(line.split()[1])
                break
        if not total:
            raise ConfigError("cannot determine physical memory from /proc/meminfo")
        return cls(total, avail if avail is not None else total // 2)


def cpu_count() -> int:
    # os.process_cpu_count() honours sched_setaffinity / cpuset cgroups.
    return os.process_cpu_count() or os.cpu_count() or 1


def kernel_release() -> tuple[int, ...]:
    rel = os.uname().release.split("-", 1)[0]
    out: list[int] = []
    for chunk in rel.split("."):
        digits = "".join(c for c in chunk if c.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out) or (0,)


def sysctl_read(name: str) -> str:
    return read_first_line(Path("/proc/sys") / name.replace(".", "/"))


def cgroup_of(pid: int) -> Path | None:
    """Resolve the unified (v2) cgroup directory of `pid`, or None."""
    for line in read_text(f"/proc/{pid}/cgroup", 65536).splitlines():
        hier, _, rest = line.partition(":")
        if hier != "0":
            continue
        _, _, path = rest.partition(":")
        path = path.strip()
        if path.startswith("/"):
            cg = SYSFS_CGROUP / path.lstrip("/")
            return cg if cg.is_dir() else None
    return None


def cgroup_kill(cg: Path) -> bool:
    """Atomically SIGKILL an entire cgroup subtree (kernel >= 5.14: cgroup.kill).

    This is race-free: unlike killpg or /proc scraping it cannot miss a process
    that forks while we are iterating, because the kernel freezes the subtree
    for the duration of the kill.
    """
    killer = cg / "cgroup.kill"
    try:
        with open(killer, "w", encoding="ascii") as fh:
            fh.write("1")
        return True
    except OSError as exc:
        Log.debug(f"cgroup.kill({cg}) failed: {exc}")
        return False


def cgroup_pids(cg: Path) -> list[int]:
    pids: list[int] = []
    for procs in cg.rglob("cgroup.procs"):
        for tok in read_text(procs, 1 << 20).split():
            with suppress(ValueError):
                pids.append(int(tok))
    return sorted(set(pids))


def raise_nofile() -> tuple[int, int]:
    """Raise RLIMIT_NOFILE to the hard cap.

    Required by WINEESYNC (one eventfd per NT sync object). Harmless and useful
    under ntsync/fsync as well because DXVK, PipeWire and gamescope all keep a
    large descriptor working set.
    """
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = hard if hard != resource.RLIM_INFINITY else 1 << 20
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            return target, hard
        return soft, hard
    except (OSError, ValueError) as exc:
        Log.debug(f"RLIMIT_NOFILE unchanged: {exc}")
        return resource.getrlimit(resource.RLIMIT_NOFILE)


# ==============================================================================
# SECTION 4 -- Native D-Bus client (no python-dbus, no GLib)
#
# ROOT CAUSE FIXED HERE:
#   Calling `busctl --user call org.freedesktop.ScreenSaver ... Inhibit` and
#   keeping only the returned cookie is a NO-OP. Every screensaver service
#   (GNOME, KDE, hypridle, swayidle-dbus, xfce4-power-manager) watches
#   NameOwnerChanged for the caller's unique bus name and drops all inhibitors
#   the instant that connection closes -- which is immediately, because busctl
#   exits. The inhibitor therefore never survives one microsecond.
#
#   The only correct implementations are (a) hold the D-Bus connection open for
#   the whole session, or (b) hold the logind inhibitor file descriptor. This
#   client does both, in ~200 lines of stdlib, with zero external processes.
# ==============================================================================
_ALIGN: Final[frozendict[str, int]] = frozendict({
    "y": 1, "b": 4, "n": 2, "q": 2, "i": 4, "u": 4, "x": 8, "t": 8,
    "d": 8, "s": 4, "o": 4, "g": 1, "v": 1, "h": 4, "a": 4, "(": 8, "{": 8,
})


class DBusError(RuntimeError):
    pass


def _sig_end(sig: str, i: int) -> int:
    c = sig[i]
    if c == "a":
        return _sig_end(sig, i + 1)
    if c in "({":
        close = ")" if c == "(" else "}"
        depth, j = 1, i + 1
        while depth and j < len(sig):
            if sig[j] == c:
                depth += 1
            elif sig[j] == close:
                depth -= 1
            j += 1
        return j
    return i + 1


def _sig_split(sig: str) -> list[str]:
    out, i = [], 0
    while i < len(sig):
        j = _sig_end(sig, i)
        out.append(sig[i:j])
        i = j
    return out


class _Writer:
    __slots__ = ("buf",)

    def __init__(self) -> None:
        self.buf = bytearray()

    def align(self, n: int) -> None:
        pad = (-len(self.buf)) % n
        if pad:
            self.buf += b"\0" * pad

    def write(self, sig: str, val: Any) -> None:
        t = sig[0]
        match t:
            case "y":
                self.buf += struct.pack("<B", int(val) & 0xFF)
            case "b":
                self.align(4)
                self.buf += struct.pack("<I", 1 if val else 0)
            case "n":
                self.align(2)
                self.buf += struct.pack("<h", int(val))
            case "q":
                self.align(2)
                self.buf += struct.pack("<H", int(val))
            case "i":
                self.align(4)
                self.buf += struct.pack("<i", int(val))
            case "u" | "h":
                self.align(4)
                self.buf += struct.pack("<I", int(val))
            case "x":
                self.align(8)
                self.buf += struct.pack("<q", int(val))
            case "t":
                self.align(8)
                self.buf += struct.pack("<Q", int(val))
            case "d":
                self.align(8)
                self.buf += struct.pack("<d", float(val))
            case "s" | "o":
                enc = str(val).encode("utf-8")
                self.align(4)
                self.buf += struct.pack("<I", len(enc)) + enc + b"\0"
            case "g":
                enc = str(val).encode("ascii")
                self.buf += struct.pack("<B", len(enc)) + enc + b"\0"
            case "v":
                vsig, vval = val
                self.write("g", vsig)
                self.write(vsig, vval)
            case "a":
                elem = sig[1:]
                self.align(4)
                len_at = len(self.buf)
                self.buf += b"\0\0\0\0"
                self.align(_ALIGN.get(elem[0], 1))
                start = len(self.buf)
                if elem.startswith("{"):
                    for k, v in dict(val).items():
                        self.align(8)
                        inner = _sig_split(elem[1:-1])
                        self.write(inner[0], k)
                        self.write(inner[1], v)
                else:
                    for item in val:
                        self.write(elem, item)
                size = len(self.buf) - start
                self.buf[len_at : len_at + 4] = struct.pack("<I", size)
            case "(":
                self.align(8)
                for s, v in zip(_sig_split(sig[1:-1]), val, strict=True):
                    self.write(s, v)
            case _:
                raise DBusError(f"unsupported signature element {sig!r}")


class _Reader:
    __slots__ = ("data", "pos", "fds", "claimed_fds")

    def __init__(self, data: bytes, fds: Sequence[int] = ()) -> None:
        self.data = data
        self.pos = 0
        self.fds = list(fds)
        self.claimed_fds: set[int] = set()

    def align(self, n: int) -> None:
        self.pos += (-self.pos) % n

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise DBusError("short read")
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def read(self, sig: str) -> Any:
        t = sig[0]
        match t:
            case "y":
                return struct.unpack("<B", self.take(1))[0]
            case "b":
                self.align(4)
                return bool(struct.unpack("<I", self.take(4))[0])
            case "n":
                self.align(2)
                return struct.unpack("<h", self.take(2))[0]
            case "q":
                self.align(2)
                return struct.unpack("<H", self.take(2))[0]
            case "i":
                self.align(4)
                return struct.unpack("<i", self.take(4))[0]
            case "u":
                self.align(4)
                return struct.unpack("<I", self.take(4))[0]
            case "h":
                self.align(4)
                idx = struct.unpack("<I", self.take(4))[0]
                if idx >= len(self.fds):
                    raise DBusError("invalid UNIX file descriptor index")
                fd = self.fds[idx]
                self.claimed_fds.add(fd)
                return fd
            case "x":
                self.align(8)
                return struct.unpack("<q", self.take(8))[0]
            case "t":
                self.align(8)
                return struct.unpack("<Q", self.take(8))[0]
            case "d":
                self.align(8)
                return struct.unpack("<d", self.take(8))[0]
            case "s" | "o":
                self.align(4)
                n = struct.unpack("<I", self.take(4))[0]
                s = self.take(n).decode("utf-8", "replace")
                self.take(1)
                return s
            case "g":
                n = struct.unpack("<B", self.take(1))[0]
                s = self.take(n).decode("ascii", "replace")
                self.take(1)
                return s
            case "v":
                vsig = self.read("g")
                return self.read(vsig) if vsig else None
            case "a":
                elem = sig[1:]
                self.align(4)
                nbytes = struct.unpack("<I", self.take(4))[0]
                self.align(_ALIGN.get(elem[0], 1))
                end = self.pos + nbytes
                items: list[Any] = []
                while self.pos < end:
                    if elem.startswith("{"):
                        self.align(8)
                        inner = _sig_split(elem[1:-1])
                        items.append((self.read(inner[0]), self.read(inner[1])))
                    else:
                        items.append(self.read(elem))
                self.pos = end
                return dict(items) if elem.startswith("{") else items
            case "(":
                self.align(8)
                return tuple(self.read(s) for s in _sig_split(sig[1:-1]))
            case _:
                raise DBusError(f"unsupported signature element {sig!r}")


class DBusConnection:
    """A long-lived, blocking D-Bus client connection.

    Holding this object open is what makes an Inhibit call actually inhibit.
    """

    HDR_PATH, HDR_IFACE, HDR_MEMBER = 1, 2, 3
    HDR_ERRNAME, HDR_REPLY, HDR_DEST = 4, 5, 6
    HDR_SENDER, HDR_SIG, HDR_FDS = 7, 8, 9

    __slots__ = ("_sock", "_serial", "unique_name")

    def __init__(self, address: str) -> None:
        self._serial = 0
        self.unique_name = ""
        self._sock = self._connect(address)
        try:
            self._auth()
            self.unique_name = self.call(
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "Hello", "", (), reply_sig="s",
            )[0]
        except Exception:
            self._sock.close()
            raise

    # -- construction -----------------------------------------------------
    @staticmethod
    def _connect(address: str) -> socket.socket:
        last: Exception | None = None
        for unit in address.split(";"):
            unit = unit.strip()
            if not unit.startswith("unix:"):
                continue
            kv = dict(
                part.split("=", 1)
                for part in unit[len("unix:") :].split(",")
                if "=" in part
            )
            if "path" in kv:
                target = kv["path"]
            elif "abstract" in kv:
                target = "\0" + kv["abstract"]
            else:
                continue
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(3.0)
            try:
                s.connect(target)
                return s
            except OSError as exc:
                last = exc
                s.close()
        raise DBusError(f"cannot reach bus {address!r}: {last}")

    def _auth(self) -> None:
        s = self._sock
        s.sendall(b"\0")
        uid_hex = str(os.getuid()).encode("ascii").hex().encode("ascii")
        s.sendall(b"AUTH EXTERNAL " + uid_hex + b"\r\n")
        if not self._readline().startswith("OK"):
            raise DBusError("EXTERNAL auth rejected")
        s.sendall(b"NEGOTIATE_UNIX_FD\r\n")
        if not self._readline().startswith("AGREE_UNIX_FD"):
            Log.trace("bus refused unix fd passing")
        s.sendall(b"BEGIN\r\n")

    def _readline(self) -> str:
        buf = bytearray()
        while not buf.endswith(b"\r\n"):
            ch = self._sock.recv(1)
            if not ch:
                raise DBusError("bus closed during auth")
            buf += ch
        return buf[:-2].decode("ascii", "replace")

    # -- io ---------------------------------------------------------------
    def _recv_exact(self, n: int, want_fds: bool, deadline: float) -> tuple[bytes, list[int]]:
        chunks = bytearray()
        fds: list[int] = []
        try:
            while len(chunks) < n:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DBusError("timeout receiving bus reply")
                self._sock.settimeout(remaining)
                if want_fds:
                    data, anc, flags, _addr = self._sock.recvmsg(
                        n - len(chunks), socket.CMSG_SPACE(16 * 4), socket.MSG_CMSG_CLOEXEC
                    )
                    for level, ctype, cdata in anc:
                        if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
                            usable = len(cdata) - (len(cdata) % 4)
                            fds.extend(struct.unpack(f"={usable // 4}i", cdata[:usable]))
                    if flags & socket.MSG_CTRUNC:
                        raise DBusError("truncated bus file descriptors")
                else:
                    data = self._sock.recv(n - len(chunks))
                if not data:
                    raise DBusError("bus connection closed")
                chunks += data
            return chunks.take_bytes(), fds
        except BaseException:
            for fd in fds:
                os.close(fd)
            raise

    def call(
        self,
        dest: str,
        path: str,
        iface: str,
        member: str,
        sig: str,
        args: Sequence[Any],
        *,
        reply_sig: str = "",
        timeout: float = 4.0,
    ) -> tuple[Any, ...]:
        self._serial += 1
        serial = self._serial

        body = _Writer()
        for s, v in zip(_sig_split(sig), args, strict=True):
            body.write(s, v)

        fields: list[tuple[int, tuple[str, Any]]] = [
            (self.HDR_PATH, ("o", path)),
            (self.HDR_DEST, ("s", dest)),
            (self.HDR_IFACE, ("s", iface)),
            (self.HDR_MEMBER, ("s", member)),
        ]
        if sig:
            fields.append((self.HDR_SIG, ("g", sig)))

        hdr = _Writer()
        hdr.buf += struct.pack("<BBBB", ord("l"), 1, 0, 1)
        hdr.buf += struct.pack("<II", len(body.buf), serial)
        hdr.write("a(yv)", fields)
        hdr.align(8)

        deadline = time.monotonic() + timeout
        self._sock.settimeout(timeout)
        hdr.buf += body.buf
        self._sock.sendall(hdr.buf.take_bytes())
        while True:
            if time.monotonic() > deadline:
                raise DBusError(f"timeout waiting for reply to {member}")
            head, fds = self._recv_exact(16, True, deadline)
            transferred: set[int] = set()
            try:
                if head[0:1] != b"l":
                    raise DBusError("big-endian bus messages are not supported")
                mtype = head[1]
                # Fixed header layout (little-endian):
                #   [0] endian [1] type [2] flags [3] protocol
                #   [4:8] body length  [8:12] serial  [12:16] header-array length
                body_len = struct.unpack("<I", head[4:8])[0]
                arr_len = struct.unpack("<I", head[12:16])[0]
                rest_len = arr_len + ((-arr_len) % 8) + body_len
                rest, more_fds = self._recv_exact(rest_len, True, deadline)
                fds.extend(more_fds)

                rdr = _Reader(head + rest, fds)
                rdr.pos = 12
                hdr_fields = rdr.read("a(yv)")
                rdr.align(8)

                rdr.claimed_fds.clear()
                reply_serial = None
                body_sig = ""
                err_name = ""
                for code, val in hdr_fields:
                    if code == self.HDR_REPLY:
                        reply_serial = val
                    elif code == self.HDR_SIG:
                        body_sig = val or ""
                    elif code == self.HDR_ERRNAME:
                        err_name = val or ""

                if reply_serial != serial:
                    continue  # signal or unrelated traffic; keep draining

                if mtype == 3:  # METHOD_ERROR
                    detail = ""
                    with suppress(DBusError):
                        if body_sig.startswith("s"):
                            detail = rdr.read("s")
                    raise DBusError(f"{err_name}: {detail}")

                want = reply_sig or body_sig
                if not want:
                    return ()
                result = tuple(rdr.read(s) for s in _sig_split(want))
                transferred = rdr.claimed_fds
                return result
            finally:
                for fd in fds:
                    if fd not in transferred:
                        with suppress(OSError):
                            os.close(fd)

    def close(self) -> None:
        with suppress(OSError):
            self._sock.close()


def session_bus_address() -> str:
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
    return addr or f"unix:path={XDG_RUNTIME_DIR / 'bus'}"


def system_bus_address() -> str:
    addr = os.environ.get("DBUS_SYSTEM_BUS_ADDRESS", "").strip()
    return addr or "unix:path=/run/dbus/system_bus_socket"


class IdleInhibitor:
    """Composite idle/sleep inhibitor with correct connection lifetime.

    Layer 1 -- logind (system bus): returns a UNIX fd; the lock is released by
               the kernel when the fd closes, so it is crash-proof.
    Layer 2 -- org.freedesktop.ScreenSaver (session bus): the cookie is only
               valid while the connection lives, so the connection is retained.

    Both are best-effort and independent; failure of either is non-fatal.
    """

    __slots__ = ("_stack", "_active")

    def __init__(self) -> None:
        self._stack = ExitStack()
        self._active: list[str] = []

    @property
    def active(self) -> list[str]:
        return list(self._active)

    def acquire(self, who: str, why: str, *, block_sleep: bool = True) -> None:
        self._logind(who, why, block_sleep)
        self._screensaver(who, why)
        if self._active:
            Log.debug("idle inhibition: " + ", ".join(self._active))
        else:
            Log.debug("idle inhibition unavailable (no logind / screensaver service)")

    def _logind(self, who: str, why: str, block_sleep: bool) -> None:
        what = "idle:sleep:handle-lid-switch" if block_sleep else "idle"
        try:
            conn = DBusConnection(system_bus_address())
        except (DBusError, OSError, TimeoutError) as exc:
            Log.trace(f"logind unreachable: {exc}")
            return
        try:
            (fd,) = conn.call(
                "org.freedesktop.login1", "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager", "Inhibit", "ssss",
                (what, who, why, "block"), reply_sig="h",
            )
        except (DBusError, OSError, TimeoutError) as exc:
            Log.trace(f"logind Inhibit refused: {exc}")
            return
        finally:
            conn.close()
        if isinstance(fd, int) and fd >= 0:
            os.set_inheritable(fd, False)
            self._stack.callback(lambda fd_=fd: _close_fd(fd_))
            self._active.append(f"logind[{what}]")

    def _screensaver(self, who: str, why: str) -> None:
        try:
            conn = DBusConnection(session_bus_address())
        except (DBusError, OSError, TimeoutError) as exc:
            Log.trace(f"session bus unreachable: {exc}")
            return
        for dest, path in (
            ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver"),
            ("org.freedesktop.ScreenSaver", "/ScreenSaver"),
        ):
            try:
                (cookie,) = conn.call(
                    dest, path, "org.freedesktop.ScreenSaver", "Inhibit",
                    "ss", (who, why), reply_sig="u",
                )
            except (DBusError, OSError, TimeoutError):
                continue
            # The connection MUST outlive the cookie -- this is the whole point.
            self._stack.callback(conn.close)
            self._stack.callback(
                lambda c=cookie, d=dest, p=path: _uninhibit(conn, d, p, c)
            )
            self._active.append(f"screensaver[cookie={cookie}]")
            return
        conn.close()

    def release(self) -> None:
        self._stack.close()
        self._active.clear()


def _close_fd(fd: int) -> None:
    with suppress(OSError):
        os.close(fd)


def _uninhibit(conn: DBusConnection, dest: str, path: str, cookie: int) -> None:
    with suppress(Exception):
        conn.call(dest, path, "org.freedesktop.ScreenSaver", "UnInhibit", "u", (cookie,))


# ==============================================================================
# SECTION 5 -- GPU + Vulkan ICD topology (pure sysfs, zero subprocess)
# ==============================================================================
PCI_CLASS_DISPLAY: Final = 0x03
VENDOR_NAMES: Final[frozendict[int, str]] = frozendict({
    0x8086: "Intel", 0x1002: "AMD", 0x1022: "AMD", 0x10DE: "NVIDIA",
    0x1AF4: "Red Hat VirtIO", 0x1414: "Microsoft", 0x15AD: "VMware",
    0x1A03: "ASPEED", 0x102B: "Matrox", 0x1D17: "Zhaoxin",
})

# Mesa/proprietary Vulkan ICD shared-object -> canonical vendor tag. Matching on
# `library_path` (not on the manifest file name) is the only reliable method:
# distro packaging renames manifests, but the .so name is an upstream contract.
ICD_LIB_VENDOR: Final[tuple[tuple[str, str], ...]] = (
    ("libvulkan_radeon", "amd"),          # RADV
    ("libvulkan_amdgpu", "amd"),
    ("amdvlk", "amd"),
    ("libvulkan_intel_hasvk", "intel"),   # legacy gen8/9 -- still upstream
    ("libvulkan_intel", "intel"),         # ANV (i915 + xe KMD)
    ("libGLX_nvidia", "nvidia"),
    ("libnvidia-vulkan", "nvidia"),
    ("libvulkan_nouveau", "nouveau"),
    ("libvulkan_virtio", "virtio"),
    ("libvulkan_lvp", "lvp"),             # lavapipe (software)
    ("libvulkan_freedreno", "freedreno"),
    ("libvulkan_panfrost", "panfrost"),
    ("libvulkan_asahi", "asahi"),
    ("libvulkan_powervr", "powervr"),
)

KMS_DRIVER_VENDOR: Final[frozendict[str, str]] = frozendict({
    "amdgpu": "amd", "radeon": "amd",
    "i915": "intel", "xe": "intel",
    "nvidia": "nvidia", "nvidia-drm": "nvidia", "nvidia_drm": "nvidia",
    "nouveau": "nouveau", "nova": "nouveau", "nova_core": "nouveau", "nova_drm": "nouveau",
    "virtio_gpu": "virtio", "vmwgfx": "vmware", "simpledrm": "simple",
})

_NON_3D_DRIVERS: Final[frozenset[str]] = frozenset({
    "", "simpledrm", "vesadrm", "ofdrm", "efifb", "simple-framebuffer",
    "vkms", "ast", "mgag200", "vfio-pci",
})


@dataclass(frozen=True, slots=True)
class VulkanICD:
    manifest: Path
    library: str
    api_version: str
    vendor: str
    is_32bit: bool

    @classmethod
    def parse(cls, manifest: Path) -> Self | None:
        try:
            doc = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        icd = doc.get("ICD") or {}
        lib = str(icd.get("library_path", ""))
        if not lib:
            return None
        base = os.path.basename(lib)
        vendor = "unknown"
        for needle, tag in ICD_LIB_VENDOR:
            if needle in base:
                vendor = tag
                break
        name = manifest.name.lower()
        is32 = ".i686." in name or "32" in name.replace("x86_64", "") or "i386" in name
        return cls(
            manifest=manifest,
            library=base,
            api_version=str(icd.get("api_version", "")),
            vendor=vendor,
            is_32bit=is32,
        )


@cache
def vulkan_icd_dirs() -> tuple[Path, ...]:
    """Canonical loader search path per the Vulkan-Loader driver spec.

    Order matters: higher-precedence directories come first, exactly matching
    `LoaderDriverInterface.md` -> "Driver Discovery on Linux".
    """
    dirs: list[Path] = []

    def add(base: str | os.PathLike[str]) -> None:
        p = Path(base) / "vulkan" / "icd.d"
        if p.is_dir() and p not in dirs:
            dirs.append(p)

    add(XDG_CONFIG_HOME)
    for d in (os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(":"):
        if d:
            add(d)
    add("/etc")
    add(XDG_DATA_HOME)
    for d in (
        os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    ).split(":"):
        if d:
            add(d)
    return tuple(dirs)


@cache
def vulkan_icds() -> tuple[VulkanICD, ...]:
    found: list[VulkanICD] = []
    seen: set[str] = set()
    for d in vulkan_icd_dirs():
        with suppress(OSError):
            for manifest in sorted(d.glob("*.json")):
                real = str(manifest.resolve())
                if real in seen:
                    continue
                seen.add(real)
                icd = VulkanICD.parse(manifest)
                if icd:
                    found.append(icd)
    return tuple(found)


@cache
def inactive_vulkan_icds() -> tuple[VulkanICD, ...]:
    """Discover disabled/renamed Vulkan ICD manifests (e.g. `nvidia_icd.json_inactive`)."""
    found: list[VulkanICD] = []
    seen: set[str] = set()
    for d in vulkan_icd_dirs():
        with suppress(OSError):
            for manifest in sorted(d.iterdir()):
                name = manifest.name.lower()
                if not manifest.is_file() or name.endswith(".json"):
                    continue
                if ".json" not in name:
                    continue
                real = str(manifest.resolve())
                if real in seen:
                    continue
                seen.add(real)
                icd = VulkanICD.parse(manifest)
                if icd:
                    found.append(icd)
    return tuple(found)


@cache
def egl_vendor_dirs() -> tuple[Path, ...]:
    dirs: list[Path] = []
    for base in (XDG_CONFIG_HOME / "glvnd" / "egl_vendor.d",
                 Path("/etc/glvnd/egl_vendor.d"),
                 Path("/usr/share/glvnd/egl_vendor.d")):
        if base.is_dir() and base not in dirs:
            dirs.append(base)
    return tuple(dirs)


@cache
def inactive_egl_vendors() -> tuple[Path, ...]:
    """Discover disabled/renamed GLVND EGL vendor manifests (e.g. `10_nvidia.json_inactive`)."""
    found: list[Path] = []
    seen: set[str] = set()
    for d in egl_vendor_dirs():
        with suppress(OSError):
            for manifest in sorted(d.iterdir()):
                name = manifest.name.lower()
                if not manifest.is_file() or name.endswith(".json") or ".json" not in name:
                    continue
                real = str(manifest.resolve())
                if real not in seen:
                    seen.add(real)
                    found.append(manifest)
    return tuple(found)


def find_nvidia_egl_manifest() -> Path | None:
    """Return an active GLVND NVIDIA EGL vendor manifest if present."""
    for d in egl_vendor_dirs():
        direct = d / "10_nvidia.json"
        if direct.is_file():
            return direct
        with suppress(OSError):
            for cand in sorted(d.glob("*nvidia*.json")):
                if cand.is_file():
                    return cand
    return None


def _nvidia_manifest_content(inactive: Path | None, fallback_doc: Mapping[str, Any]) -> str:
    if inactive is not None:
        with suppress(OSError, ValueError):
            raw = inactive.read_text(encoding="utf-8")
            doc = json.loads(raw)
            if isinstance(doc, dict) and isinstance(doc.get("ICD"), dict) and doc["ICD"].get("library_path"):
                return raw if raw.endswith("\n") else raw + "\n"
    return json.dumps(dict(fallback_doc), indent=4) + "\n"


def _nvidia_lib_present(soname: str) -> bool:
    for libdir in ("/usr/lib", "/usr/lib64", "/usr/lib/x86_64-linux-gnu"):
        if (Path(libdir) / soname).is_file():
            return True
    return False


def nvidia_egl_library_present() -> bool:
    """True if `libEGL_nvidia.so.0` is installed on the system."""
    return _nvidia_lib_present("libEGL_nvidia.so.0")


def cached_nvidia_egl_manifest() -> Path:
    return CACHE_DIR / "glvnd" / "10_nvidia.json"


def ensure_nvidia_egl_manifest() -> Path | None:
    """Return an active NVIDIA EGL manifest, materializing a user-cached copy if disabled."""
    active = find_nvidia_egl_manifest()
    if active is not None:
        return active
    inactive = next((p for p in inactive_egl_vendors() if "nvidia" in p.name.lower()), None)
    if inactive is None and not nvidia_egl_library_present():
        return None
    content = _nvidia_manifest_content(
        inactive,
        {"file_format_version": "1.0.0", "ICD": {"library_path": "libEGL_nvidia.so.0"}},
    )
    target = cached_nvidia_egl_manifest()
    _atomic_write_cache(target, content)
    return target


def nvidia_vulkan_library_present() -> bool:
    """True if `libGLX_nvidia.so.0` is installed on the system."""
    return _nvidia_lib_present("libGLX_nvidia.so.0")


def cached_nvidia_vulkan_manifest() -> Path:
    return CACHE_DIR / "vulkan" / "nvidia_icd.json"


def _nvidia_vulkan_manifest_content() -> str | None:
    inactive = next((i.manifest for i in inactive_vulkan_icds() if i.vendor == "nvidia"), None)
    if inactive is None and not nvidia_vulkan_library_present():
        return None
    return _nvidia_manifest_content(
        inactive,
        {
            "file_format_version": "1.0.1",
            "ICD": {"library_path": "libGLX_nvidia.so.0", "api_version": "1.4.357"},
        },
    )


def ensure_nvidia_vulkan_manifest() -> Path | None:
    """Return an active NVIDIA Vulkan ICD manifest, materializing a user-cached copy if disabled."""
    active = next((i.manifest for i in vulkan_icds() if i.vendor == "nvidia"), None)
    if active is not None:
        return active
    content = _nvidia_vulkan_manifest_content()
    if content is None:
        return None
    target = cached_nvidia_vulkan_manifest()
    _atomic_write_cache(target, content)
    return target


@cache
def _nvidia_glx_wine_dir() -> Path | None:
    """Discover NVIDIA's `nvidia/wine` directory via dlinfo(RTLD_DI_LINKMAP) on libGLX_nvidia.so.0."""
    import ctypes

    class _LinkMap(ctypes.Structure):
        _fields_ = [
            ("l_addr", ctypes.c_void_p),
            ("l_name", ctypes.c_char_p),
            ("l_ld", ctypes.c_void_p),
        ]

    libdl = None
    for libname in (None, "libdl.so.2"):
        try:
            cand = ctypes.CDLL(libname)
            if hasattr(cand, "dlinfo"):
                libdl = cand
                break
        except OSError:
            continue
    if libdl is None:
        return None
    try:
        libglx = ctypes.CDLL("libGLX_nvidia.so.0")
    except OSError:
        return None
    dlinfo = libdl.dlinfo
    dlinfo.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
    dlinfo.restype = ctypes.c_int
    link_map_ptr = ctypes.POINTER(_LinkMap)()
    if dlinfo(libglx._handle, 2, ctypes.addressof(link_map_ptr)) != 0 or not link_map_ptr:
        return None
    l_name = link_map_ptr.contents.l_name
    if not l_name:
        return None
    try:
        real = Path(os.path.realpath(os.fsdecode(l_name)))
    except (OSError, UnicodeDecodeError):
        return None
    cand = real.parent / "nvidia" / "wine"
    return cand if cand.is_dir() else None


@cache
def nvidia_wine_dirs() -> tuple[Path, ...]:
    """Return discovered NVIDIA Wine DLL directories (dynamic LinkMap first, static fallback)."""
    found: list[Path] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    if dyn := _nvidia_glx_wine_dir():
        candidates.append(dyn)
    candidates.extend(NVIDIA_WINE_DIRS)
    for d in candidates:
        if not d.is_dir():
            continue
        real = str(d.resolve())
        if real not in seen:
            seen.add(real)
            found.append(d)
    return tuple(found)


@dataclass(frozen=True, slots=True)
class Gpu:
    card: str                 # "card1"
    render_node: str          # "/dev/dri/renderD129" or ""
    primary_node: str         # "/dev/dri/card1"
    pci_addr: str             # "0000:01:00.0"
    vendor_id: int
    device_id: int
    subsystem: str
    driver: str               # kernel module actually bound
    boot_vga: bool
    revision: str
    model: str
    vulkan_name: str = ""
    device_uuid: str = ""

    @property
    def vendor(self) -> str:
        return KMS_DRIVER_VENDOR.get(self.driver) or {
            0x8086: "intel", 0x1002: "amd", 0x1022: "amd", 0x10DE: "nvidia",
            0x1AF4: "virtio",
        }.get(self.vendor_id, "unknown")

    @property
    def vendor_name(self) -> str:
        return VENDOR_NAMES.get(self.vendor_id, f"0x{self.vendor_id:04x}")

    @property
    def is_nvidia(self) -> bool:
        return self.vendor == "nvidia"

    @property
    def is_amd(self) -> bool:
        return self.vendor == "amd"

    @property
    def is_intel(self) -> bool:
        return self.vendor == "intel"

    @property
    def is_software(self) -> bool:
        return self.driver in _NON_3D_DRIVERS or self.vendor == "unknown"

    @property
    def dri_prime(self) -> str:
        """Canonical Mesa DRI_PRIME tag: `pci-0000_01_00_0`.

        Passing a raw `0000:01:00.0` (as many launchers do) silently fails: Mesa
        parses the value with `sscanf("pci-%04x_%02x_%02x_%01x")` and falls back
        to device index 0, i.e. the wrong GPU.
        """
        return "pci-" + self.pci_addr.replace(":", "_").replace(".", "_")

    @property
    def vk_device_select(self) -> str:
        """MESA_VK_DEVICE_SELECT / gamescope --prefer-vk-device form."""
        return f"{self.vendor_id:04x}:{self.device_id:04x}"

    @property
    def sysfs(self) -> Path:
        return Path("/sys/bus/pci/devices") / self.pci_addr

    @property
    def is_pci_root_bus(self) -> bool:
        """True when the GPU sits directly on PCI bus 00 (typical x86 iGPU)."""
        if self.pci_addr.startswith("0000:00:"):
            return True
        with suppress(OSError):
            if self.sysfs.exists():
                parent_name = self.sysfs.resolve().parent.name
                return not bool(re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", parent_name))
        return False

    def icds(self, *, include_32bit: bool = True, prefer_modern: bool = True) -> list[VulkanICD]:
        out = [i for i in vulkan_icds() if i.vendor == self.vendor]
        if not include_32bit:
            out = [i for i in out if not i.is_32bit]
        if prefer_modern and len(out) > 1:
            if self.vendor == "intel":
                anv = [i for i in out if "libvulkan_intel_hasvk" not in i.library]
                if anv:
                    out = anv
            elif self.vendor == "amd":
                radv = [i for i in out if "libvulkan_radeon" in i.library]
                if radv:
                    out = radv
        return out

    def icd_files(self, *, include_32bit: bool = True, prefer_modern: bool = True) -> str:
        return ":".join(
            str(i.manifest)
            for i in self.icds(include_32bit=include_32bit, prefer_modern=prefer_modern)
        )

    def describe(self) -> str:
        role = "boot-vga" if self.boot_vga else "non-boot-vga"
        return f"{self.model} [{self.pci_addr} {self.driver} {role}]"


@cache
def _pci_ids_db() -> dict[tuple[int, int], str]:
    """Lazily parse hwdata's pci.ids for display-class devices only.

    Full parse of pci.ids is ~1.3 MB / 30k lines; we stop as soon as every
    vendor we actually care about has been resolved, so worst case is one linear
    scan and typically far less.
    """
    wanted_vendors = {g.vendor_id for g in _enumerate_gpus_raw()}
    wanted = {(g.vendor_id, g.device_id) for g in _enumerate_gpus_raw()}
    if not wanted:
        return {}
    out: dict[tuple[int, int], str] = {}
    for src in ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids"):
        if not os.path.isfile(src):
            continue
        try:
            with open(src, "r", encoding="utf-8", errors="replace") as fh:
                cur = -1
                for line in fh:
                    if not line or line[0] == "#":
                        continue
                    if line[0] != "\t":
                        with suppress(ValueError):
                            cur = int(line[:4], 16)
                        if cur not in wanted_vendors:
                            cur = -1
                        continue
                    if cur < 0 or line[1] == "\t":
                        continue
                    with suppress(ValueError):
                        did = int(line[1:5], 16)
                        if (cur, did) in wanted:
                            out[(cur, did)] = line[5:].strip()
                            if len(out) == len(wanted):
                                return out
        except OSError:
            continue
    return out


def _enumerate_gpus_raw() -> tuple[Gpu, ...]:
    global _GPU_RAW
    if _GPU_RAW is not None:
        return _GPU_RAW
    gpus: list[Gpu] = []
    seen: set[str] = set()
    try:
        cards = sorted(
            (p for p in SYSFS_DRM.iterdir() if re.fullmatch(r"card\d+", p.name)),
            key=lambda p: int(p.name[4:]),
        )
    except OSError:
        cards = []
    for card in cards:
        dev = card / "device"
        try:
            pci_dir = dev.resolve(strict=True)
        except OSError:
            continue
        # Walk up until a node exposing PCI `vendor` is reached (handles the
        # extra `drm/` and USB/platform indirections on some SoCs).
        probe: Path | None = pci_dir
        for _ in range(8):
            if probe is None:
                break
            if (probe / "vendor").is_file() and (probe / "class").is_file():
                break
            probe = probe.parent if probe.parent != probe else None
        if probe is None or not (probe / "vendor").is_file():
            continue
        addr = probe.name
        if addr in seen:
            continue
        klass = read_int(probe / "class")
        if (klass >> 16) != PCI_CLASS_DISPLAY:
            continue
        seen.add(addr)
        driver = ""
        with suppress(OSError):
            driver = os.path.basename(os.readlink(probe / "driver"))
        if not driver:
            for ln in read_text(card / "device/uevent", 4096).splitlines():
                if ln.startswith("DRIVER="):
                    driver = ln.partition("=")[2].strip()
                    break
        render = ""
        with suppress(OSError):
            for entry in (card.parent).iterdir():
                if entry.name.startswith("renderD"):
                    with suppress(OSError):
                        if entry.resolve().parent.name == card.name or (
                            (entry / "device").resolve() == pci_dir
                        ):
                            render = f"/dev/dri/{entry.name}"
                            break
        vid = read_int(probe / "vendor")
        did = read_int(probe / "device")
        gpus.append(
            Gpu(
                card=card.name,
                render_node=render,
                primary_node=f"/dev/dri/{card.name}",
                pci_addr=addr,
                vendor_id=vid,
                device_id=did,
                subsystem=f"{read_int(probe / 'subsystem_vendor'):04x}:"
                          f"{read_int(probe / 'subsystem_device'):04x}",
                driver=driver,
                boot_vga=read_int(probe / "boot_vga") == 1,
                revision=read_first_line(probe / "revision"),
                model="",
            )
        )
    _GPU_RAW = tuple(gpus)
    return _GPU_RAW


_GPU_RAW: tuple[Gpu, ...] | None = None
VULKAN_DEVICE_CACHE: Final[Path] = CACHE_DIR / "vulkan_devices.json"


def _atomic_write_cache(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def _gpu_driver_stamp(gpu: Gpu) -> str:
    """Zero-subprocess driver fingerprint to invalidate cached Vulkan info on upgrades."""
    if gpu.is_nvidia:
        ver = read_first_line("/sys/module/nvidia/version")
        if ver:
            return f"nvidia:{ver}"
    parts: list[str] = [gpu.driver]
    for icd in gpu.icds(include_32bit=False) or gpu.icds():
        with suppress(OSError):
            parts.append(f"{icd.manifest.name}:{icd.manifest.stat().st_mtime_ns}")
        for libdir in ("/usr/lib", "/usr/lib64"):
            lib = Path(libdir) / icd.library
            if lib.is_file():
                with suppress(OSError):
                    parts.append(f"{icd.library}:{lib.stat().st_mtime_ns}")
                break
    return "|".join(parts)


def _read_cached_vulkan_devices() -> dict[tuple[int, int], tuple[str, str, str]]:
    if not VULKAN_DEVICE_CACHE.is_file():
        return {}
    try:
        doc = json.loads(VULKAN_DEVICE_CACHE.read_text(encoding="utf-8"))
        out: dict[tuple[int, int], tuple[str, str, str]] = {}
        for k, v in doc.items():
            if ":" in k and isinstance(v, (list, tuple)) and len(v) >= 2:
                vid_s, did_s = k.split(":", 1)
                stamp = str(v[2]) if len(v) >= 3 else ""
                out[(int(vid_s, 16), int(did_s, 16))] = (str(v[0]), str(v[1]), stamp)
        return out
    except (OSError, ValueError):
        return {}


def _write_cached_vulkan_device(vid: int, did: int, name: str, uuid: str, stamp: str) -> None:
    data = _read_cached_vulkan_devices()
    data[(vid, did)] = (name, uuid, stamp)
    doc = {f"{k[0]:04x}:{k[1]:04x}": [v[0], v[1], v[2]] for k, v in sorted(data.items())}
    with suppress(OSError):
        _atomic_write_cache(VULKAN_DEVICE_CACHE, json.dumps(doc, indent=2) + "\n")


def _log_vulkan_loader_errors(stderr_text: str) -> None:
    """Surface genuine Vulkan loader errors while dropping noisy non-host ICD warnings."""
    for line in stderr_text.splitlines():
        line = line.strip()
        if "ERROR" in line:
            Log.debug(f"vulkaninfo: {line}")


def _isolated_vulkan_probe_env(
    gpu: Gpu,
    icds: str,
    stack: ExitStack,
) -> tuple[dict[str, str], str, bool]:
    """Prepare an isolated env and VK_DRIVER_FILES string for probing `gpu` with vulkaninfo."""
    env = dict(os.environ)
    used_cached_nv = False
    if gpu.is_nvidia:
        nv_egl = find_nvidia_egl_manifest()
        if nv_egl is not None:
            env["__EGL_VENDOR_LIBRARY_FILENAMES"] = str(nv_egl)
        elif cached_nvidia_egl_manifest().is_file():
            env["__EGL_VENDOR_LIBRARY_FILENAMES"] = str(cached_nvidia_egl_manifest())
        elif any("nvidia" in p.name.lower() for p in inactive_egl_vendors()) or nvidia_egl_library_present():
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mr-vk-")))
            tmp_egl = tmp_dir / "10_nvidia.json"
            inactive_egl = next((p for p in inactive_egl_vendors() if "nvidia" in p.name.lower()), None)
            tmp_egl.write_text(
                _nvidia_manifest_content(
                    inactive_egl,
                    {"file_format_version": "1.0.0", "ICD": {"library_path": "libEGL_nvidia.so.0"}},
                ),
                encoding="utf-8",
            )
            env["__EGL_VENDOR_LIBRARY_FILENAMES"] = str(tmp_egl)
        if not icds and gpu.driver in ("nvidia", "nvidia-drm", "nvidia_drm"):
            if cached_nvidia_vulkan_manifest().is_file():
                icds = str(cached_nvidia_vulkan_manifest())
                used_cached_nv = True
            elif (vk_content := _nvidia_vulkan_manifest_content()) is not None:
                tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mr-vk-")))
                tmp_vk = tmp_dir / "nvidia_icd.json"
                tmp_vk.write_text(vk_content, encoding="utf-8")
                icds = str(tmp_vk)
                used_cached_nv = True
    else:
        env["DISABLE_LAYER_NV_OPTIMUS_1"] = "1"
        env["DISABLE_LAYER_NV_PRESENT_1"] = "1"
        env["__NV_PRIME_RENDER_OFFLOAD"] = "0"
        for cand in ("/usr/share/glvnd/egl_vendor.d/50_mesa.json", "/etc/glvnd/egl_vendor.d/50_mesa.json"):
            if os.path.isfile(cand):
                env["__EGL_VENDOR_LIBRARY_FILENAMES"] = cand
                break
    if icds:
        env["VK_DRIVER_FILES"] = icds
    return env, icds, used_cached_nv


def resolve_gpu_vulkan_info(gpu: Gpu) -> tuple[str, str]:
    """Resolve Vulkan device name and UUID for a concrete GPU without waking suspended devices.

    First checks persistent on-disk cache (validated against the active driver stamp).
    If absent or stale, runs `vulkaninfo --summary` isolated strictly to this GPU's
    driver ICDs via `VK_DRIVER_FILES`, ensuring sleeping dGPUs are never woken.
    """
    key = (gpu.vendor_id, gpu.device_id)
    stamp = _gpu_driver_stamp(gpu)
    cached = _read_cached_vulkan_devices()
    if key in cached and cached[key][2] == stamp and stamp:
        return (cached[key][0], cached[key][1])
    if not have("vulkaninfo"):
        return ("", "")

    with ExitStack() as stack:
        env, icds, _ = _isolated_vulkan_probe_env(gpu, gpu.icd_files(), stack)
        if not icds:
            return ("", "")
        res = run_cmd(["vulkaninfo", "--summary"], env=env, timeout=4.0)
    if res.err:
        _log_vulkan_loader_errors(res.err)
    if not res.ok:
        return ("", "")

    cur_vid: int | None = None
    cur_did: int | None = None
    cur_name: str = ""
    cur_uuid: str = ""
    for line in res.out.splitlines():
        line = line.strip()
        if line.startswith("GPU") and line.endswith(":"):
            if cur_vid == gpu.vendor_id and cur_did == gpu.device_id and cur_name:
                break
            cur_vid = cur_did = None
            cur_name = cur_uuid = ""
        elif "vendorID" in line and "=" in line:
            with suppress(ValueError):
                cur_vid = int(line.split("=")[1].strip(), 16)
        elif "deviceID" in line and "=" in line:
            with suppress(ValueError):
                cur_did = int(line.split("=")[1].strip(), 16)
        elif "deviceName" in line and "=" in line:
            cur_name = line.split("=", 1)[1].strip()
        elif "deviceUUID" in line and "=" in line:
            cur_uuid = line.split("=", 1)[1].strip().replace("-", "")

    if cur_vid == gpu.vendor_id and cur_did == gpu.device_id and cur_name:
        _write_cached_vulkan_device(cur_vid, cur_did, cur_name, cur_uuid, stamp)
        return (cur_name, cur_uuid)

    return ("", "")


@cache
def gpus() -> tuple[Gpu, ...]:
    """Full GPU topology with human-readable model names (pure sysfs, zero subprocess)."""
    db = _pci_ids_db()
    cached_vk = _read_cached_vulkan_devices()
    out: list[Gpu] = []
    for g in _enumerate_gpus_raw():
        model = db.get((g.vendor_id, g.device_id), "")
        if not model:
            model = f"{g.vendor_name} display {g.device_id:04x}"
        entry = cached_vk.get((g.vendor_id, g.device_id))
        stamp = _gpu_driver_stamp(g) if entry is not None else ""
        vk_name, vk_uuid = (entry[0], entry[1]) if (entry is not None and entry[2] == stamp and stamp) else ("", "")
        out.append(replace(g, model=model, vulkan_name=vk_name, device_uuid=vk_uuid))
    # Deterministic ordering: boot VGA first, then PCI address.
    out.sort(key=lambda g: (not g.boot_vga, g.pci_addr))
    return tuple(out)


class GpuSelection(StrEnum):
    AUTO = "auto"
    DISCRETE = "discrete"
    INTEGRATED = "integrated"
    NVIDIA = "nvidia"
    AMD = "amd"
    INTEL = "intel"
    PRIMARY = "primary"


def enum_or[E: StrEnum](cls: type[E], raw: Any, fallback: E) -> E:
    """Value-lookup coercion for StrEnum.

    Constructing by value also handles non-string input and provides a single
    explicit failure path for invalid configuration values.
    """
    try:
        return cls(str(raw))
    except ValueError:
        if str(raw):
            Log.warn(f"invalid {cls.__name__} value {raw!r}; using {fallback}")
        return fallback


def _compositor_primary_gpu(devs: Sequence[Gpu]) -> Gpu | None:
    """Resolve Hyprland/Aquamarine's primary GPU from AQ_DRM_DEVICES when set."""
    raw = os.environ.get("AQ_DRM_DEVICES", "").strip()
    if not raw:
        return None
    first = raw.split(":", 1)[0].strip()
    if not first:
        return None
    real = os.path.realpath(first)
    return next(
        (g for g in devs if g.primary_node and g.primary_node in (first, real)),
        None,
    )


def _classify_gpus(devs: Sequence[Gpu]) -> tuple[Gpu, Gpu | None, Gpu | None]:
    """Classify (primary, integrated, discrete) using AQ_DRM_DEVICES + PCI topology."""
    boot_primary = next((g for g in devs if g.boot_vga), devs[0])
    primary = _compositor_primary_gpu(devs) or boot_primary
    if len(devs) == 1:
        return primary, devs[0], devs[0]

    # Integrated/discrete reflect hardware topology (PCI root bus + boot_vga),
    # independent of AQ_DRM_DEVICES which controls compositor primary selection.
    integrated = next((g for g in devs if g.is_pci_root_bus and not g.is_nvidia), None)
    if integrated is None and not boot_primary.is_nvidia:
        if any(g is not boot_primary for g in devs):
            integrated = boot_primary
    if integrated is None:
        integrated = next((g for g in devs if g.is_intel), None)

    discrete = next((g for g in devs if g.is_nvidia), None)
    if discrete is None:
        discrete = next(
            (g for g in devs if g is not integrated and not g.is_pci_root_bus),
            None,
        )
    if discrete is None and integrated is not None:
        discrete = next((g for g in devs if g is not integrated), None)
    return primary, integrated, discrete


def select_gpu(mode: str, *, prefer_vendor: str = "") -> Gpu | None:
    """Resolve a policy string into a concrete device.

    Supports:
      - Semantic roles: 'auto', 'discrete', 'integrated', 'primary'
      - Vendor names:   'nvidia', 'amd', 'intel'
      - Explicit PCI:   '10de:25a0', '0000:01:00.0', 'pci-0000_01_00_0'
      - Device names:   'card0', 'card1', or numeric index '0', '1'
    """
    devs = [g for g in gpus() if not g.is_software]
    if not devs:
        return None

    m = mode.strip().lower()
    for g in devs:
        if m in (g.card.lower(), g.pci_addr.lower(), g.dri_prime.lower()):
            return g
        if m.endswith(g.pci_addr.lower()):
            return g
        if ":" in m:
            parts = m.split(":")
            if len(parts) == 2:
                with suppress(ValueError):
                    v = int(parts[0], 16)
                    d = int(parts[1], 16)
                    if v == g.vendor_id and d == g.device_id:
                        return g
    if m.isdigit():
        idx = int(m)
        if 0 <= idx < len(devs):
            return devs[idx]

    primary, integrated, discrete = _classify_gpus(devs)
    match enum_or(GpuSelection, m, GpuSelection.AUTO):
        case GpuSelection.PRIMARY:
            return primary
        case GpuSelection.INTEGRATED:
            if integrated is None:
                Log.warn("integrated GPU requested but no identifiable integrated GPU was found")
            return integrated
        case GpuSelection.DISCRETE:
            if discrete is None:
                Log.warn("discrete GPU requested but no identifiable discrete GPU was found")
            return discrete
        case GpuSelection.NVIDIA:
            return next((g for g in devs if g.is_nvidia), None)
        case GpuSelection.AMD:
            return next((g for g in devs if g.is_amd), None)
        case GpuSelection.INTEL:
            return next((g for g in devs if g.is_intel), None)
        case _:
            if prefer_vendor:
                hit = next((g for g in devs if g.vendor == prefer_vendor), None)
                if hit:
                    return hit
            return discrete or primary


def ntsync_available() -> bool:
    """`/dev/ntsync` exists and is usable by this user.

    ntsync landed in mainline 6.14; Wine >= 10.16 and Proton 11 use it by
    default. Presence of the node is necessary and sufficient for Wine to pick
    it up -- there is no probing ioctl worth issuing here.
    """
    try:
        st = os.stat("/dev/ntsync")
    except OSError:
        return False
    return stat.S_ISCHR(st.st_mode) and os.access("/dev/ntsync", os.R_OK | os.W_OK)


# ==============================================================================
# SECTION 6 -- Display topology (Wayland only)
# ==============================================================================
@dataclass(frozen=True, slots=True)
class Output:
    name: str
    width: int
    height: int
    refresh_hz: float
    scale: float
    focused: bool
    vrr: bool
    hdr: bool

    @property
    def logical_width(self) -> int:
        return int(self.width / self.scale) if self.scale else self.width

    @property
    def logical_height(self) -> int:
        return int(self.height / self.scale) if self.scale else self.height


def _outputs_hyprland() -> list[Output]:
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    payload = ""
    if sig:
        # Talk to the Hyprland IPC socket directly: no hyprctl fork, ~0.3 ms.
        for base in (XDG_RUNTIME_DIR / "hypr",):
            sock_path = base / sig / ".socket.sock"
            if not sock_path.exists():
                continue
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(1.0)
                    s.connect(str(sock_path))
                    s.sendall(b"j/monitors")
                    chunks = []
                    while data := s.recv(65536):
                        chunks.append(data)
                payload = b"".join(chunks).decode("utf-8", "replace")
                break
            except OSError:
                continue
    if not payload and have("hyprctl"):
        payload = run_cmd(["hyprctl", "monitors", "-j"], timeout=1.5).out
    if not payload:
        return []
    try:
        doc = json.loads(payload)
    except ValueError:
        return []
    outs: list[Output] = []
    for m in doc:
        outs.append(
            Output(
                name=str(m.get("name", "")),
                width=int(m.get("width", 0) or 0),
                height=int(m.get("height", 0) or 0),
                refresh_hz=float(m.get("refreshRate", 0) or 0),
                scale=float(m.get("scale", 1) or 1),
                focused=bool(m.get("focused")),
                vrr=bool(m.get("vrr")),
                hdr="hdr" in str(m.get("colorManagementPreset") or "").lower(),
            )
        )
    return outs


@cache
def outputs() -> tuple[Output, ...]:
    if not os.environ.get("WAYLAND_DISPLAY"):
        Log.debug("no WAYLAND_DISPLAY: display topology unavailable")
    try:
        return tuple(_outputs_hyprland())
    except Exception as exc:
        Log.trace(f"Hyprland output discovery failed: {exc}")
        return ()


def active_output() -> Output:
    outs = outputs()
    if not outs:
        return Output("virtual", 1920, 1080, 60.0, 1.0, True, False, False)
    return next((o for o in outs if o.focused), outs[0])

# ==============================================================================
# SECTION 7 -- Declarative configuration hierarchy
#
#   global config.toml  ->  preset chain (`extends`, recursive)  ->  profile
#   ->  conditional [when.*] overlays  ->  CLI --set overrides
#
# Merge is structural and copy-on-write: only the branches that actually differ
# are duplicated. `copy.deepcopy` of the whole tree per profile (as in the
# previous engine) is O(profiles x tree) allocations on every dashboard repaint.
# ==============================================================================
type TomlDict = dict[str, Any]


def deep_merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> TomlDict:
    """Recursive dict merge. Lists REPLACE (never append) so a profile can
    always clear an inherited list; scalars replace."""
    out: TomlDict = dict(base)
    for k, v in over.items():
        cur = out.get(k)
        if isinstance(cur, Mapping) and isinstance(v, Mapping):
            out[k] = deep_merge(cur, v)
        elif isinstance(v, list):
            out[k] = list(v)
        elif isinstance(v, Mapping):
            out[k] = dict(v)
        else:
            out[k] = v
    return out


def expand_str(value: str, ctx: Mapping[str, str]) -> str:
    """Expand $VAR / ${VAR} from `ctx`, leaving unmatched tokens intact."""
    try:
        res = Template(value).safe_substitute(ctx)
        return os.path.expanduser(res) if res.startswith("~") else res
    except Exception:
        return value


def expand_tree(node: Any, ctx: Mapping[str, str]) -> Any:
    match node:
        case str():
            return expand_str(node, ctx)
        case dict():
            return {k: expand_tree(v, ctx) for k, v in node.items()}
        case list():
            return [expand_tree(v, ctx) for v in node]
        case _:
            return node


def load_toml(path: Path) -> TomlDict:
    if not path.is_file():
        return {}
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: malformed TOML -- {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


class ConfigError(RuntimeError):
    pass


def dotted_set(tree: TomlDict, dotted: str, raw: str) -> None:
    """Apply `--set graphics.gamescope.width=1280` with TOML-ish coercion."""
    keys = dotted.split(".")
    node = tree
    for k in keys[:-1]:
        nxt = node.get(k)
        if not isinstance(nxt, dict):
            nxt = {}
            node[k] = nxt
        node = nxt
    node[keys[-1]] = coerce_scalar(raw)


def coerce_scalar(raw: str) -> Any:
    low = raw.strip().lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "none", ""):
        return ""
    if raw.strip().startswith("["):
        try:
            return tomllib.loads("value = " + raw)["value"]
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"invalid array override {raw!r}: {exc}") from exc
    with suppress(ValueError):
        return int(raw, 0)
    with suppress(ValueError):
        return float(raw)
    return raw


DEFAULT_CONFIG_TOML: Final = '''\
# ==============================================================================
#  Master Game Runner Engine -- global defaults
#  Every key here can be overridden by a preset, a profile, or `--set k.v=x`.
# ==============================================================================
schema = 3

# Declarative config patches (JSON, INI, CFG) applied dynamically before launch.
# Supports template tokens: {width}, {height}, {refresh}, {display_mode}, {display_mode_lower}, {gpu_name}, {user}, {game_dir}, {root_dir}, {prefix_dir}
config_patches        = []

[runner]
auto_mount            = true      # mount DwarFS/overlay before launch
auto_unmount_on_exit  = true
mount_timeout_s       = 20.0      # readiness poll budget per FUSE layer
use_systemd_scope     = true      # launch inside a transient user scope (cgroup v2)
scope_slice           = "app-games.slice"
inhibit_idle          = true
inhibit_sleep         = true
notifications         = true
kill_grace_s          = 8.0       # SIGTERM -> SIGKILL escalation window
enable_io_shim        = true      # preload runner_shim.so where needed
shim_readonly_assets = false     # opt-in: O_RDWR opens of static asset names become read-only

[storage]
dwarfs_cache_percent  = 25        # percent of MemAvailable, clamped 64 MiB..8 GiB
dwarfs_workers        = 0         # 0 = min(8, cpus/2)
dwarfs_tidy_strategy  = "time"
dwarfs_tidy_interval  = "5m"
dwarfs_tidy_max_age   = "30m"
dwarfs_seq_detector   = 4
dwarfs_readahead      = "0"
dwarfs_preload_all    = false
dwarfs_preload_category = ""      # e.g. "hotness" for mkdwarfs --categorize=hotness
dwarfs_block_allocator = "mmap"
auto_clean_workdir    = true

[graphics]
gpu                   = "auto"    # auto: primary with gamescope, otherwise discrete; explicit roles/vendors supported
vulkan_icd            = "auto"    # auto|nvidia|radv|amdvlk|anv|hasvk|intel
radv_perftest         = ""        # RADV debugging/tuning (e.g. sam, rt, aco)
raytracing            = false     # DXR / raytracing via VKD3D / RADV
hdr                   = false
gl_threaded           = true
low_latency           = false     # opt-in NVIDIA __GL_MaxFramesAllowed=1
vsync                 = "default" # default|on|off|mailbox
shader_cache          = true
shader_cache_size_gb  = 12

[graphics.gamescope]
enabled               = false
backend               = "wayland" # wayland|drm|headless
mode                  = "borderless"  # borderless|fullscreen|windowed
width                 = 0         # 0 -> follow output
height                = 0
output_width          = 0
output_height         = 0
refresh_rate          = 0
unfocused_refresh     = 0         # -o <hz> when unfocused (0 = uncapped)
scaler                = ""        # auto|integer|fit|fill|stretch
filter                = ""        # linear|nearest|fsr|nis|pixel
fsr_sharpness         = 5         # 0 (sharpest) .. 20 (softest)
adaptive_sync         = false
immediate_flips       = false     # DRM backend only
force_grab_cursor     = false     # --force-grab-cursor
grab_keyboard         = false     # -g
realtime              = true      # --rt
hdr                   = false
hdr_itm               = false     # --hdr-itm-enabled (SDR to HDR inverse tone mapping)
mangoapp              = true      # use --mangoapp instead of MANGOHUD=1 inside
extra_args            = []

[performance]
gamemode              = true
mangohud              = false
mangohud_preset       = ""
fps_limit             = 0
cpu_affinity          = ""        # "" | "0-7" | "pcores" | "smt-off"
scope_cpu_weight      = 0         # 0 = leave to systemd default (100)
scope_io_weight       = 0
scope_memory_high     = ""        # e.g. "24G"

[audio]
driver                = "pipewire"
quantum               = 1024      # frames; 0 = leave PipeWire default untouched
rate                  = 48000     # Hz; 0 = leave PipeWire default untouched
openal_driver         = ""        # auto; bundled OpenAL may not support PipeWire directly

[input]
sdl_gamecontrollerconfig = ""
raw_input             = true

[runtime]
type                  = "native"  # native|wine|proton|umu|script

[runtime.wine]
wine_binary           = "wine"
arch                  = "win64"
prefix_dir            = "prefix"
sync_mode             = "auto"    # auto|ntsync|fsync|esync|server
debug                 = "-all"
large_address_aware   = true
dxvk                  = true
dxvk_config           = ""
vkd3d                 = true
vkd3d_config          = ""
dxvk_nvapi            = false     # false | true | "auto"
dpi                   = 0         # 0 = untouched | "auto" | integer DPI
desktop_integration   = "preserve" # preserve | isolated | home
hide_wine             = false
reprovision           = false
disable_menubuilder   = true
dll_overrides         = {}
redistributables      = []
winetricks            = []

[runtime.umu]
use_umu               = "auto"    # auto | always | never (for runtime.type="proton")
game_id               = ""
store                 = "none"
proton                = "GE-Proton"
verb                  = "waitforexitandrun"
protonfixes           = true

[sandbox]
enabled               = false
sandbox_home          = ""
bind_gpu              = true
bind_audio            = true
bind_wayland          = true
bind_network          = false
isolate_home          = true

[hooks]
pre_mount   = []
post_mount  = []
pre_launch  = []
post_launch = []
post_unmount = []
'''

@cache
def _default_config() -> TomlDict:
    return tomllib.loads(DEFAULT_CONFIG_TOML)


DEFAULT_PRESETS: Final[frozendict[str, str]] = frozendict({
    "base_native": '''\
# Native ELF game: no translation layer, pure Wayland.
[runtime]
type = "native"

[performance]
gamemode = true
''',
    "base_unity_native": '''\
extends = "base_native"

[graphics]
gl_threaded = true

[input]
raw_input = true

[env]
UNITY_DISABLE_AUTOREDUCE = "1"
''',
    "base_wine_dxvk": '''\
# Wine / DXVK baseline for Win64 titles.
[runtime]
type = "wine"

[runtime.wine]
arch = "win64"
sync_mode = "auto"
large_address_aware = true
dxvk = true
vkd3d = true
disable_menubuilder = true
dll_overrides = { "winemenubuilder.exe" = "", "mscoree" = "", "mshtml" = "" }

[performance]
gamemode = true
''',
    "base_unreal_engine_5": '''\
extends = "base_wine_dxvk"

# UE5 hammers vm.max_map_count and benefits from a large shader cache.
[graphics]
shader_cache_size_gb = 24

[runtime.wine]
vkd3d = true
vkd3d_config = "force_static_cbv"
large_address_aware = true

[performance]
gamemode = true
''',
    "base_proton": '''\
extends = "base_wine_dxvk"

# Discovered Proton build; uses umu-run automatically when installed or launches
# the local Proton script directly when umu-run is absent.
[runtime]
type = "proton"

[runtime.wine]
arch = "win64"
sync_mode = "auto"
dxvk = true
vkd3d = true
dxvk_nvapi = "auto"

[runtime.umu]
use_umu = "auto"
proton = "GE-Proton"
store = "none"
game_id = ""
verb = "waitforexitandrun"
protonfixes = true
''',
    "base_proton_umu": '''\
extends = "base_proton"

# Strict UMU mode: runs Proton inside the Steam Linux Runtime via umu-run.
[runtime]
type = "umu"

[runtime.wine]
wine_binary = "umu-run"

[runtime.umu]
use_umu = "always"
proton = "GE-Proton"
store = "none"
game_id = ""
verb = "waitforexitandrun"
protonfixes = true
''',
    "handheld_720p": '''\
[graphics.gamescope]
enabled = true
width = 1280
height = 720
output_width = 1280
output_height = 720
filter = "fsr"
fsr_sharpness = 5
mode = "fullscreen"

[performance]
fps_limit = 60
mangohud = true
''',
})


@dataclass(slots=True)
class Profile:
    pid: str
    path: Path
    cfg: TomlDict

    def sect(self, *keys: str) -> TomlDict:
        node: Any = self.cfg
        for k in keys:
            node = node.get(k) if isinstance(node, Mapping) else None
            if node is None:
                return {}
        return dict(node) if isinstance(node, Mapping) else {}

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.cfg
        for k in dotted.split("."):
            if not isinstance(node, Mapping) or k not in node:
                return default
            node = node[k]
        return node

    @property
    def name(self) -> str:
        return str(self.get("meta.name") or self.pid)

    @property
    def icon(self) -> str:
        return str(self.get("meta.icon") or "input-gaming")

    @property
    def runtime(self) -> str:
        return str(self.get("runtime.type") or "native")

    @property
    def installed_hint(self) -> str:
        return str(self.get("paths.game_dir") or "")


def profile_gpu(prof: Profile, *, under_gamescope: bool) -> Gpu | None:
    """Keep automatic nested composition on the primary GPU.

    Forcing a discrete compositor introduces a cross-GPU presentation path;
    explicit selections remain available for systems where that path works.
    """
    mode = str(prof.get("graphics.gpu", "auto")).strip().lower() or "auto"
    return select_gpu("primary" if under_gamescope and mode == "auto" else mode)


class ProfileManager:
    """Loader + cache for the whole declarative hierarchy."""

    __slots__ = ("root", "profiles_dir", "presets_dir", "_global", "_cache", "_preset_cache")

    def __init__(self, root: Path = ROOT_DIR) -> None:
        self.root = root
        self.profiles_dir = root / "profiles"
        self.presets_dir = root / "presets"
        self._global: TomlDict | None = None
        self._cache: dict[str, Profile] = {}
        self._preset_cache: dict[str, TomlDict] = {}

    # -- discovery --------------------------------------------------------
    @property
    def global_config(self) -> TomlDict:
        if self._global is None:
            user = load_toml(self.root / "config.toml")
            self._global = deep_merge(_default_config(), user)
        return self._global

    def discover_profiles(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        with suppress(OSError):
            for p in sorted(self.profiles_dir.glob("*.toml")):
                if not p.name.startswith("_"):
                    out[p.stem] = p
        return out

    def discover_presets(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        with suppress(OSError):
            for p in sorted(self.presets_dir.glob("*.toml")):
                out[p.stem] = p
        for name in DEFAULT_PRESETS:
            out.setdefault(name, self.presets_dir / f"{name}.toml")
        return out

    # -- preset chain -----------------------------------------------------
    def preset(self, name: str, _seen: frozenset[str] = frozenset()) -> TomlDict:
        if name in self._preset_cache:
            return self._preset_cache[name]
        if name in _seen:
            raise ConfigError(
                "circular preset inheritance: " + " -> ".join([*_seen, name])
            )
        path = self.presets_dir / f"{name}.toml"
        if path.is_file():
            data = load_toml(path)
        elif name in DEFAULT_PRESETS:
            data = tomllib.loads(DEFAULT_PRESETS[name])
        else:
            raise ConfigError(f"unknown preset {name!r} (looked in {self.presets_dir})")
        parent = data.get("extends")
        if isinstance(parent, str) and parent:
            data = deep_merge(self.preset(parent, _seen | {name}), data)
        elif isinstance(parent, list):
            merged: TomlDict = {}
            for p in parent:
                merged = deep_merge(merged, self.preset(str(p), _seen | {name}))
            data = deep_merge(merged, data)
        self._preset_cache[name] = data
        return data

    # -- profile ----------------------------------------------------------
    def load(
        self,
        ident: str,
        *,
        overrides: Mapping[str, Any] | None = None,
        use_cache: bool = True,
    ) -> Profile:
        key = ident if not overrides else f"{ident}#{id(overrides)}"
        if use_cache and not overrides and key in self._cache:
            return self._cache[key]

        cand = Path(ident).expanduser()
        if cand.is_file():
            path, pid = cand.resolve(), cand.stem
        else:
            pid = ident
            path = self.profiles_dir / f"{pid}.toml"
            if not path.is_file():
                raise ConfigError(
                    f"profile {pid!r} not found -- expected {path}"
                )
        raw = load_toml(path)

        cfg = dict(self.global_config)
        ext = raw.get("extends")
        if isinstance(ext, str) and ext:
            cfg = deep_merge(cfg, self.preset(ext))
        elif isinstance(ext, list):
            for p in ext:
                cfg = deep_merge(cfg, self.preset(str(p)))
        cfg = deep_merge(cfg, raw)

        # Conditional overlays evaluated against live hardware/session facts.
        cfg = self._apply_conditionals(cfg)

        if overrides:
            cfg = deep_merge(cfg, overrides)

        if cfg.get("schema") != 3:
            raise ConfigError(f"[{pid}] unsupported schema {cfg.get('schema')!r}; expected 3")

        def check_types(node: Mapping[str, Any], defaults: Mapping[str, Any], prefix: str = "") -> None:
            for key, value in node.items():
                field_name = f"{prefix}.{key}" if prefix else key
                if key not in defaults:
                    if prefix == "runtime.wine.dll_overrides" or \
                            (not prefix and key in ("extends", "meta", "paths", "env")):
                        continue
                    raise ConfigError(f"[{pid}] unknown configuration key {field_name}")
                if field_name == "runtime.wine.dxvk_nvapi":
                    if not (isinstance(value, bool) or (isinstance(value, str) and value.strip().lower() == "auto")):
                        raise ConfigError(f"[{pid}] {field_name} must be a boolean or 'auto'")
                    continue
                if field_name == "runtime.wine.dpi":
                    if not (type(value) is int or (isinstance(value, str) and value.strip().lower() == "auto")):
                        raise ConfigError(f"[{pid}] {field_name} must be an integer or 'auto'")
                    continue
                expected = defaults[key]
                if isinstance(expected, Mapping):
                    if not isinstance(value, Mapping):
                        raise ConfigError(f"[{pid}] {field_name} must be a table")
                    check_types(value, expected, field_name)
                elif isinstance(expected, bool) and not isinstance(value, bool):
                    raise ConfigError(f"[{pid}] {field_name} must be a boolean")
                elif isinstance(expected, int) and not isinstance(expected, bool) and type(value) is not int:
                    raise ConfigError(f"[{pid}] {field_name} must be an integer")
                elif isinstance(expected, float) and (type(value) not in (int, float) or not math.isfinite(value)):
                    raise ConfigError(f"[{pid}] {field_name} must be a finite number")
                elif isinstance(expected, str) and not isinstance(value, str):
                    raise ConfigError(f"[{pid}] {field_name} must be a string")
                elif isinstance(expected, list) and not isinstance(value, list):
                    raise ConfigError(f"[{pid}] {field_name} must be an array")

        check_types(cfg, _default_config())
        runtime = cfg["runtime"]["type"]
        if runtime not in ("native", "script", "wine", "proton", "umu"):
            raise ConfigError(f"[{pid}] unsupported runtime.type {runtime!r}")
        for section in ("hooks", "runtime.wine", "graphics.gamescope"):
            node = cfg
            for part in section.split("."):
                node = node[part]
            for key, value in node.items():
                if isinstance(value, list) and not all(isinstance(item, str) for item in value):
                    raise ConfigError(f"[{pid}] {section}.{key} must be an array of strings")
        wine_cfg = cfg["runtime"]["wine"]
        if runtime in ("umu", "proton"):
            if wine_cfg["arch"] != "win64":
                raise ConfigError(f"[{pid}] Proton/UMU requires runtime.wine.arch='win64'")
            if wine_cfg["redistributables"] or wine_cfg["winetricks"]:
                raise ConfigError(f"[{pid}] automatic redistributables/winetricks provisioning is only supported for runtime.type='wine'; provision the Proton/UMU prefix separately")
            if cfg["sandbox"]["enabled"]:
                raise ConfigError(f"[{pid}] sandbox.enabled is incompatible with runtime.type={runtime!r} (UMU/Proton uses Steam pressure-vessel; use [env] HOME for save isolation)")
        for idx, patch_entry in enumerate(cfg.get("config_patches") or []):
            if not isinstance(patch_entry, Mapping):
                raise ConfigError(f"[{pid}] config_patches[{idx}] must be a table")
            if unknown_p := set(patch_entry) - {"file", "format", "set", "delete"}:
                raise ConfigError(f"[{pid}] unknown config_patches[{idx}] key(s): {', '.join(sorted(unknown_p))}")
            if "file" in patch_entry and not isinstance(patch_entry["file"], str):
                raise ConfigError(f"[{pid}] config_patches[{idx}].file must be a string")
            if "format" in patch_entry and str(patch_entry["format"]).lower() not in {"json", "ini", "cfg"}:
                raise ConfigError(f"[{pid}] invalid config_patches[{idx}].format: {patch_entry['format']!r}")
            if "set" in patch_entry:
                pset = patch_entry["set"]
                if not isinstance(pset, Mapping) or not all(isinstance(k, str) for k in pset):
                    raise ConfigError(f"[{pid}] config_patches[{idx}].set must be a table")
            if "delete" in patch_entry:
                pdel = patch_entry["delete"]
                if not isinstance(pdel, str) and not (isinstance(pdel, list) and all(isinstance(x, str) for x in pdel)):
                    raise ConfigError(f"[{pid}] config_patches[{idx}].delete must be a string or array of strings")
        for section in ("meta", "paths", "env"):
            if section in cfg and not isinstance(cfg[section], Mapping):
                raise ConfigError(f"[{pid}] {section} must be a table")
        path_cfg = cfg.get("paths") or {}
        allowed_paths = {"game_dir", "executable", "dwarfs_image", "dwarfs_mount",
                         "overlay_dir", "overlay_storage", "overlay_work",
                         "working_dir", "arguments"}
        if unknown := set(path_cfg) - allowed_paths:
            raise ConfigError(f"[{pid}] unknown paths key(s): {', '.join(sorted(unknown))}")
        for key in ("game_dir", "executable", "dwarfs_image", "dwarfs_mount",
                    "overlay_dir", "overlay_storage", "overlay_work", "working_dir"):
            value = path_cfg.get(key)
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"[{pid}] paths.{key} must be a string")
        for key in ("enabled", "hidden"):
            value = (cfg.get("meta") or {}).get(key)
            if value is not None and not isinstance(value, bool):
                raise ConfigError(f"[{pid}] meta.{key} must be a boolean")
        arguments = path_cfg.get("arguments", [])
        if not isinstance(arguments, list) or not all(isinstance(x, str) for x in arguments):
            raise ConfigError(f"[{pid}] paths.arguments must be an array of strings")
        overrides_cfg = cfg.get("runtime", {}).get("wine", {}).get("dll_overrides", {})
        if not isinstance(overrides_cfg, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in overrides_cfg.items()
        ):
            raise ConfigError(f"[{pid}] runtime.wine.dll_overrides must map names to strings")
        if cfg["runtime"]["wine"]["sync_mode"] not in SyncMode:
            raise ConfigError(f"[{pid}] invalid runtime.wine.sync_mode")
        for field_name, allowed in (
            ("graphics.vsync", {"default", "on", "off", "mailbox"}),
            ("graphics.gamescope.backend", {"wayland", "drm", "headless"}),
            ("graphics.gamescope.mode", {"borderless", "fullscreen", "windowed"}),
            ("runtime.wine.arch", {"win32", "win64"}),
            ("runtime.wine.desktop_integration", {"preserve", "isolated", "home"}),
            ("runtime.umu.use_umu", {"auto", "always", "never"}),
            ("runtime.umu.verb", {"waitforexitandrun", "run", "runinprefix"}),
            ("runtime.umu.store", {
                "", "none", "steam", "epic", "egs", "gog", "heroic",
                "ea", "humble", "itchio", "ubisoft", "battlenet",
                "amazon", "zoomplatform",
            }),
        ):
            node: Any = cfg
            for part in field_name.split("."):
                node = node.get(part) if isinstance(node, Mapping) else None
            if node is not None and node not in allowed:
                raise ConfigError(f"[{pid}] invalid {field_name}: {node!r}")
        gs_cfg = cfg.get("graphics", {}).get("gamescope", {})
        if gs_cfg.get("immediate_flips") and gs_cfg.get("backend") != "drm":
            raise ConfigError(f"[{pid}] gamescope immediate_flips requires backend='drm'")
        for field_name in ("performance.fps_limit", "runner.kill_grace_s", "runner.mount_timeout_s",
                           "audio.quantum", "audio.rate", "graphics.shader_cache_size_gb",
                           "storage.dwarfs_workers", "storage.dwarfs_seq_detector",
                           "runtime.wine.dpi",
                           "graphics.gamescope.width", "graphics.gamescope.height",
                           "graphics.gamescope.output_width", "graphics.gamescope.output_height",
                           "graphics.gamescope.refresh_rate", "graphics.gamescope.unfocused_refresh"):
            node: Any = cfg
            for key in field_name.split("."):
                node = node.get(key) if isinstance(node, Mapping) else None
            if isinstance(node, (int, float)) and not isinstance(node, bool) and node < 0:
                raise ConfigError(f"[{pid}] {field_name} cannot be negative")

        meta = dict(cfg.get("meta") or {})
        meta.setdefault("id", pid)
        meta.setdefault("name", pid.replace("_", " ").title())
        cfg["meta"] = meta

        game_dir = str((cfg.get("paths") or {}).get("game_dir") or "")
        base_ctx = {
            "ROOT": str(self.root),
            "HOME": str(HOME),
            "USER": os.environ.get("USER") or HOME.name,
            "XDG_DATA_HOME": str(XDG_DATA_HOME),
            "XDG_CONFIG_HOME": str(XDG_CONFIG_HOME),
            "XDG_CACHE_HOME": str(XDG_CACHE_HOME),
            "XDG_STATE_HOME": str(XDG_STATE_HOME),
            "XDG_RUNTIME_DIR": str(XDG_RUNTIME_DIR),
            "STATE_DIR": str(STATE_DIR),
            "CACHE_DIR": str(CACHE_DIR),
        }
        if zram := os.environ.get("ZRAM", "").strip():
            base_ctx["ZRAM"] = zram
        ctx = dict(base_ctx)
        ctx["PROFILE_ID"] = pid
        ctx["GAME_ID"] = pid
        ctx["GAME_DIR"] = expand_str(game_dir, base_ctx)
        cfg = expand_tree(cfg, ctx)

        prof = Profile(pid=pid, path=path, cfg=cfg)
        if use_cache and not overrides:
            self._cache[key] = prof
        return prof

    def _apply_conditionals(self, cfg: TomlDict) -> TomlDict:
        """Merge `[when.<predicate>]` tables when the predicate holds.

        Supported predicates (composable, all evaluated in declaration order):
          when.nvidia / when.amd / when.intel   -- vendor present in topology
          when.hybrid / when.single_gpu
          when.ntsync                            -- /dev/ntsync usable
          when.hdr_output                        -- focused output reports HDR
          when.hyprland / when.gamescope
        """
        when = cfg.pop("when", None)
        if not isinstance(when, Mapping):
            return cfg
        devs = gpus()
        facts = {
            "nvidia": any(g.is_nvidia for g in devs),
            "amd": any(g.is_amd for g in devs),
            "intel": any(g.is_intel for g in devs),
            "hybrid": len([g for g in devs if not g.is_software]) > 1,
            "single_gpu": len([g for g in devs if not g.is_software]) <= 1,
            "ntsync": ntsync_available(),
            "hdr_output": active_output().hdr,
            "hyprland": bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")),
            "gamescope": have("gamescope"),
        }
        for key, overlay in when.items():
            if not isinstance(overlay, Mapping):
                raise ConfigError(f"[when.{key}] must be a table")
            negate = key.startswith("not_")
            probe = key[4:] if negate else key
            value = facts.get(probe)
            if value is None:
                raise ConfigError(f"unknown conditional predicate [when.{key}]")
            if bool(value) != negate:
                cfg = deep_merge(cfg, overlay)
        return cfg


# ==============================================================================
# SECTION 8 -- Path model
# ==============================================================================
@dataclass(frozen=True, slots=True)
class GamePaths:
    game_dir: Path
    dwarfs_image: Path | None
    dwarfs_mount: Path
    overlay_dir: Path
    overlay_upper: Path
    overlay_work: Path
    prefix_dir: Path
    executable: str
    working_dir: str

    @property
    def uses_dwarfs(self) -> bool:
        return self.dwarfs_image is not None

    @property
    def root(self) -> Path:
        """Directory the game actually runs out of."""
        return self.overlay_dir if self.uses_dwarfs else self.game_dir


def resolve_paths(prof: Profile) -> GamePaths:
    pcfg = prof.sect("paths")
    raw_dir = str(pcfg.get("game_dir") or "").strip()
    if not raw_dir:
        raise ConfigError(
            f"[{prof.pid}] paths.game_dir is mandatory (an empty value would "
            "silently resolve to the current working directory)"
        )
    game_dir = Path(raw_dir).expanduser()
    if not game_dir.is_absolute():
        game_dir = prof.path.parent / game_dir
    game_dir = game_dir.resolve()

    def under(value: str, default: str) -> Path:
        p = Path(str(value or default)).expanduser()
        return p if p.is_absolute() else (game_dir / p)

    img_raw = str(pcfg.get("dwarfs_image") or "").strip()
    image: Path | None = None
    if img_raw:
        image = under(img_raw, "")
        if not image.is_file():
            # A profile may declare a glob (release repacks rename the image).
            matches = sorted(game_dir.glob(img_raw)) if not os.path.isabs(img_raw) else []
            image = matches[0] if matches else image

    wine_cfg = prof.sect("runtime", "wine")
    paths = GamePaths(
        game_dir=game_dir,
        dwarfs_image=image,
        dwarfs_mount=under(pcfg.get("dwarfs_mount"), ".mnt/dwarfs").resolve(),
        overlay_dir=under(pcfg.get("overlay_dir"), ".mnt/root").resolve(),
        overlay_upper=under(pcfg.get("overlay_storage"), ".mnt/upper"),
        overlay_work=under(pcfg.get("overlay_work"), ".mnt/work"),
        prefix_dir=under(wine_cfg.get("prefix_dir"), "prefix"),
        executable=str(pcfg.get("executable") or "").strip(),
        working_dir=str(pcfg.get("working_dir") or "").strip(),
    )
    if paths.dwarfs_image is not None:
        storage_dirs = [p.resolve() for p in (paths.dwarfs_mount, paths.overlay_dir,
                                             paths.overlay_upper, paths.overlay_work)]
        for i, directory in enumerate(storage_dirs):
            if any(directory.is_relative_to(other) or other.is_relative_to(directory)
                   for other in storage_dirs[i + 1:]):
                raise ConfigError("DwarFS, union, upper and work directories must not overlap")
        work = paths.overlay_work.resolve()
        game = paths.game_dir.resolve()
        protected = (paths.game_dir.resolve(), paths.overlay_upper.resolve(),
                     paths.overlay_dir.resolve(), paths.dwarfs_mount.resolve(),
                     paths.prefix_dir.resolve())
        cursor = paths.overlay_work
        symlink_component = False
        while cursor != cursor.parent:
            if cursor.is_symlink():
                symlink_component = True
                break
            cursor = cursor.parent
        if (not paths.overlay_work.name.endswith("work")
                or symlink_component
                or not work.is_relative_to(game)
                or any(work == p or work in p.parents for p in protected)):
            raise ConfigError(f"unsafe overlay_work path: {paths.overlay_work}")
    return paths


def profile_installed(prof: Profile) -> bool:
    """Cheap, bounded availability probe -- never walks the whole game tree."""
    try:
        p = resolve_paths(prof)
    except ConfigError:
        return False
    try:
        if not p.game_dir.is_dir():
            return False
    except OSError:
        return False
    if p.dwarfs_image is not None:
        try:
            return p.dwarfs_image.is_file() and p.dwarfs_image.stat().st_size > 0
        except OSError:
            return False
    if p.executable:
        for cand in (p.overlay_dir / p.executable, p.game_dir / p.executable):
            with suppress(OSError):
                if cand.is_file():
                    return True
        # Bounded fallback: only the first two directory levels are scanned.
        name = os.path.basename(p.executable)
        with suppress(OSError):
            for depth1 in p.game_dir.iterdir():
                if depth1.name == name and depth1.is_file():
                    return True
                if depth1.is_dir():
                    with suppress(OSError):
                        if (depth1 / name).is_file():
                            return True
        return False
    with suppress(OSError):
        return next(p.game_dir.iterdir(), None) is not None
    return False


# ==============================================================================
# SECTION 9 -- Mount engine (DwarFS + rootless union)
# ==============================================================================
def _dur_ok(value: str, default: str) -> str:
    return value if re.fullmatch(r"\d+(ms|s|m|h)?", str(value or "")) else default


class MountState(StrEnum):
    UNMOUNTED = "unmounted"
    PARTIAL = "partial"
    MOUNTED = "mounted"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class MountStatus:
    dwarfs: bool
    overlay: bool
    stale: tuple[Path, ...]

    @property
    def state(self) -> MountState:
        if self.stale:
            return MountState.STALE
        if self.dwarfs and self.overlay:
            return MountState.MOUNTED
        if self.dwarfs or self.overlay:
            return MountState.PARTIAL
        return MountState.UNMOUNTED


class MountEngine:
    """DwarFS (read-only, compressed) + fuse-overlayfs (rootless writable union).

    Recovery model
    --------------
    Every operation begins by *reconciling* the observed kernel state with the
    desired state instead of blindly tearing everything down. A crashed FUSE
    daemon (ENOTCONN) is detected, lazily detached and re-mounted; a half-built
    stack (dwarfs up, overlay down) is completed rather than restarted.
    """

    FSTYPE_DWARFS: Final = ("fuse.dwarfs", "fuse.dwarfs2", "fuse")
    FSTYPE_OVERLAY: Final = ("fuse.fuse-overlayfs", "fuse-overlayfs", "overlay")

    # -- inspection -------------------------------------------------------
    @staticmethod
    def status(paths: GamePaths, *, refresh: bool = False) -> MountStatus:
        if not paths.uses_dwarfs:
            return MountStatus(False, False, ())
        tbl = mount_table(force=refresh)
        stale: list[Path] = []
        results: list[bool] = []
        for mp in (paths.dwarfs_mount, paths.overlay_dir):
            entry = tbl.get(mp)
            if entry is None:
                results.append(False)
                continue
            MountEngine._check_entry(paths, mp, entry)
            if fuse_alive(mp):
                results.append(True)
            else:
                results.append(False)
                stale.append(mp)
        return MountStatus(results[0], results[1], tuple(stale))

    @staticmethod
    def _check_entry(paths: GamePaths, mp: Path, entry: MountEntry) -> None:
        expected = (MountEngine.FSTYPE_DWARFS if mp == paths.dwarfs_mount
                    else MountEngine.FSTYPE_OVERLAY)
        if entry.fstype not in expected or (entry.fstype == "fuse" and
                "dwarfs" not in entry.source.lower()):
            raise ConfigError(f"refusing foreign mount at {mp}: {entry.fstype} from {entry.source}")

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _wait_ready(mp: Path, timeout: float) -> bool:
        """Poll mountinfo until the FUSE daemon has published its superblock.

        `dwarfs`/`fuse-overlayfs` daemonise and return 0 *before* the mount is
        visible; launching immediately after exec is a real race that manifests
        as ENOENT on the game executable.
        """
        deadline = time.monotonic() + timeout
        delay = 0.005
        while time.monotonic() < deadline:
            if mount_table(force=True).is_mount(mp) and fuse_alive(mp):
                return True
            time.sleep(delay)
            delay = min(delay * 1.6, 0.25)
        return False

    @classmethod
    def _detach(cls, mp: Path, *, lazy: bool = False) -> bool:
        if not mount_table(force=True).is_mount(mp):
            return True
        args = ["fusermount3", "-u"]
        if lazy:
            args.append("-z")
        args.append(str(mp))
        r = run_cmd(args, timeout=10.0)
        if not mount_table(force=True).is_mount(mp):
            return True
        # umount(8) works for FUSE mounts owned by the caller on modern util-linux.
        r2 = run_cmd(["umount", *(["-l"] if lazy else []), str(mp)], timeout=10.0)
        if not mount_table(force=True).is_mount(mp):
            return True
        Log.debug(f"detach {mp}: {r.message} / {r2.message}")
        return not mount_table(force=True).is_mount(mp)

    @staticmethod
    def _dwarfs_argv(paths: GamePaths, cfg: Mapping[str, Any]) -> list[str] | None:
        mem = MemInfo.read()
        pct = max(1, min(90, int(cfg.get("dwarfs_cache_percent", 25) or 25)))
        cache_kib = mem.available_kib * pct // 100
        cache_kib = max(64 * 1024, min(cache_kib, 8 * 1024 * 1024))
        workers = int(cfg.get("dwarfs_workers", 0) or 0) or max(2, min(8, cpu_count() // 2))

        bundled = paths.game_dir / "files" / "dwarfs-binary"
        argv: list[str]
        if have("dwarfs"):
            argv = ["dwarfs"]
        elif bundled.is_file():
            if not os.access(bundled, os.X_OK):
                with suppress(OSError):
                    bundled.chmod(bundled.stat().st_mode | 0o111)
                if not os.access(bundled, os.X_OK):
                    Log.error(f"bundled DwarFS binary is not executable: {bundled}")
                    return None
            argv = [str(bundled), "--tool=dwarfs"]
        else:
            return None

        argv += [str(paths.dwarfs_image), str(paths.dwarfs_mount)]
        opts: list[str] = [
            f"cachesize={cache_kib}k",
            f"workers={workers}",
            f"block_allocator={cfg.get('dwarfs_block_allocator', 'mmap')}",
            f"seq_detector={int(cfg.get('dwarfs_seq_detector', 4) or 4)}",
            "cache_files",
            "clone_fd",        # per-thread /dev/fuse fd: removes the FUSE lock convoy
            "auto_unmount",    # kernel detaches if the daemon dies -> no ENOTCONN leak
            "noatime",
            "ro",
        ]
        strategy = str(cfg.get("dwarfs_tidy_strategy", "time") or "none")
        if strategy in ("time", "swap"):
            opts.append(f"tidy_strategy={strategy}")
            opts.append("tidy_interval=" + _dur_ok(cfg.get("dwarfs_tidy_interval"), "5m"))
            if strategy == "time":
                opts.append("tidy_max_age=" + _dur_ok(cfg.get("dwarfs_tidy_max_age"), "10m"))
        readahead = str(cfg.get("dwarfs_readahead", "") or "").strip()
        if readahead and readahead != "0":
            opts.append(f"readahead={readahead}")
        category = str(cfg.get("dwarfs_preload_category", "") or "").strip()
        if category:
            opts.append(f"preload_category={category}")
        elif cfg.get("dwarfs_preload_all"):
            opts.append("preload_all")
        for o in opts:
            argv += ["-o", o]
        return argv

    @staticmethod
    def _overlay_argv(paths: GamePaths) -> list[str]:
        # The caller supplies these temporary relative symlinks. The overlay
        # parser splits lowerdir on ':' and consumes backslashes twice; quoted
        # absolute paths cannot represent all valid Linux directory names.
        return [
            "fuse-overlayfs",
            "-o", "lowerdir=lower",
            "-o", "upperdir=upper",
            "-o", "workdir=work",
            "-o", "noacl",
            str(paths.overlay_dir),
        ]

    # -- operations -------------------------------------------------------
    @classmethod
    def mount(cls, prof: Profile, paths: GamePaths, *, dry_run: bool = False) -> bool:
        if not paths.uses_dwarfs:
            return True
        if dry_run:
            return cls._mount_impl(prof, paths, dry_run=True)
        # Roll back only layers created by this attempt. This also covers a
        # helper publishing its mount before failing or being interrupted.
        before = {mp: mount_table(force=True).get(mp)
                  for mp in (paths.overlay_dir, paths.dwarfs_mount)}
        completed = False
        try:
            completed = cls._mount_impl(prof, paths)
            return completed
        finally:
            if not completed:
                with fatal_signal_guard(ignore=True):
                    for mp, previous in before.items():
                        entry = mount_table(force=True).get(mp)
                        if entry is None or (previous and entry.mount_id == previous.mount_id):
                            continue
                        cls._check_entry(paths, mp, entry)
                        if not cls._detach(mp):
                            Log.error(f"mount rollback could not detach {mp}")
                            break  # Do not detach a lower still used by its union.

    @classmethod
    def _mount_impl(cls, prof: Profile, paths: GamePaths, *, dry_run: bool = False) -> bool:
        storage = prof.sect("storage")
        timeout = float(prof.get("runner.mount_timeout_s", 20.0))
        st = cls.status(paths, refresh=True)

        if dry_run:
            Log.info(f"[dry-run] mount {paths.dwarfs_image} at {paths.overlay_dir} (current: {st.state})")
            return True

        if st.stale:
            Log.warn(
                "stale FUSE endpoint(s) detected: "
                + ", ".join(str(p) for p in st.stale)
                + " -- recovering"
            )
            # A stale lower invalidates the union even if its statfs answers.
            targets = ([paths.overlay_dir, paths.dwarfs_mount]
                       if paths.dwarfs_mount in st.stale else list(reversed(st.stale)))
            for mp in targets:
                if not cls._detach(mp, lazy=True):
                    raise ConfigError(f"could not recover stale mount {mp}")
            st = cls.status(paths, refresh=True)

        if st.overlay and not st.dwarfs:
            if not cls._detach(paths.overlay_dir):
                raise ConfigError("cannot rebuild lower while its union is still mounted")
            st = cls.status(paths, refresh=True)

        if st.state is MountState.MOUNTED:
            Log.debug(f"[{prof.pid}] already mounted at {paths.overlay_dir}")
            return True
        if not paths.dwarfs_image.is_file():
            Log.error(f"DwarFS image missing: {paths.dwarfs_image}")
            return False

        for d in (paths.dwarfs_mount, paths.overlay_upper, paths.overlay_work,
                  paths.overlay_dir):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                Log.error(f"cannot create {d}: {exc}")
                return False

        # overlayfs requires upperdir and workdir on the SAME filesystem.
        try:
            if paths.overlay_upper.stat().st_dev != paths.overlay_work.stat().st_dev:
                Log.error(
                    "overlay upperdir and workdir are on different filesystems "
                    f"({paths.overlay_upper} vs {paths.overlay_work}) -- "
                    "the union mount cannot be created"
                )
                return False
        except OSError as exc:
            Log.error(f"overlay dirs unusable: {exc}")
            return False

        # A workdir left over from an unclean shutdown makes fuse-overlayfs
        # refuse to mount; it is by definition disposable state.
        if not st.overlay and prof.get("storage.auto_clean_workdir", True):
            cls._purge_workdir(paths.overlay_work)

        if not st.dwarfs:
            argv = cls._dwarfs_argv(paths, storage)
            if argv is None:
                Log.error(
                    "no DwarFS driver: install `dwarfs-bin` / `dwarfs` from AUR or ship "
                    "files/dwarfs-binary with the game"
                )
                return False
            Log.info(
                f"dwarfs: {paths.dwarfs_image.name} -> {paths.dwarfs_mount} "
                f"({_human_kib(_cachesize_of(argv))} cache)"
            )
            r = run_cmd(argv, timeout=60.0)
            if not r.ok:
                Log.error(f"dwarfs mount failed: {r.message}")
                return False
            if not cls._wait_ready(paths.dwarfs_mount, timeout):
                Log.error(f"dwarfs mount did not become ready within {timeout}s")
                return False

        if not st.overlay:
            if not have("fuse-overlayfs"):
                Log.error("fuse-overlayfs not installed (pacman -S fuse-overlayfs)")
                return False
            argv = cls._overlay_argv(paths)
            Log.info(f"fuse-overlayfs: union -> {paths.overlay_dir}")
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="overlay-paths-", dir=RUNTIME_DIR) as tmp:
                for name, target in (("lower", paths.dwarfs_mount),
                                     ("upper", paths.overlay_upper),
                                     ("work", paths.overlay_work)):
                    (Path(tmp) / name).symlink_to(target, target_is_directory=True)
                r = run_cmd(argv, cwd=tmp, timeout=30.0)
            if not r.ok:
                Log.error(f"fuse-overlayfs mount failed: {r.message}")
                return False
            if not cls._wait_ready(paths.overlay_dir, timeout):
                Log.error(f"union mount did not become ready within {timeout}s")
                return False

        Log.ok(f"{prof.name} mounted at {paths.overlay_dir}")
        return True

    @classmethod
    def unmount(cls, prof: Profile, paths: GamePaths, *, dry_run: bool = False,
                quiet: bool = False) -> bool:
        if not paths.uses_dwarfs:
            return True
        if dry_run:
            Log.info(f"[dry-run] unmount {paths.overlay_dir} then {paths.dwarfs_mount}")
            return True
        ok = True
        # Strict order: union first (it holds the lower open), then the image.
        for mp in (paths.overlay_dir, paths.dwarfs_mount):
            entry = mount_table(force=True).get(mp)
            if entry is None:
                continue
            cls._check_entry(paths, mp, entry)
            if not cls._detach(mp):
                ok = False
                Log.warn(f"could not detach {mp}; leaving the remaining stack intact")
                break
        if ok and prof.get("storage.auto_clean_workdir", True):
            if not mount_table(force=True).is_mount(paths.overlay_dir):
                cls._purge_workdir(paths.overlay_work)
        if ok and not quiet:
            Log.ok(f"{prof.name} unmounted")
        return ok

    @staticmethod
    def _purge_workdir(work: Path) -> None:
        """Remove the overlay workdir contents only -- never the mount point."""
        # resolve_paths() enforces that overlay_work lives inside game_dir,
        # has no symlink components, does not overlap other storage dirs, and
        # ends with 'work'. Re-verify basic invariants + mount table here.
        if not work.name.endswith("work") or work.is_symlink():
            raise ConfigError(f"unsafe overlay work directory: {work}")
        if not work.is_dir():
            return
        table = mount_table(force=True)
        if table.is_mount(work) or table.children_of(work):
            Log.debug(f"refusing to purge {work}: it contains a mount point")
            return
        with suppress(OSError):
            for child in work.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)


def _cachesize_of(argv: Sequence[str]) -> int:
    for i, tok in enumerate(argv):
        if tok.startswith("cachesize="):
            with suppress(ValueError):
                return int(tok.split("=", 1)[1].rstrip("k"))
        if tok == "-o" and i + 1 < len(argv) and argv[i + 1].startswith("cachesize="):
            with suppress(ValueError):
                return int(argv[i + 1].split("=", 1)[1].rstrip("k"))
    return 0


def _human_kib(kib: int) -> str:
    if kib >= 1 << 20:
        return f"{kib / (1 << 20):.1f} GiB"
    if kib >= 1 << 10:
        return f"{kib / (1 << 10):.0f} MiB"
    return f"{kib} KiB"

# ==============================================================================
# SECTION 10 -- Wine / Proton prefix engine
# ==============================================================================
@contextmanager
def file_lock(path: Path, *, timeout: float = 120.0) -> Iterator[None]:
    """Advisory exclusive lock. Two launches sharing a prefix corrupt it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o644)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() > deadline:
                    raise TimeoutError(f"storage or prefix is in use by another session: {path}") from exc
                Log.debug(f"waiting for session lock {path}")
                time.sleep(0.25)
        os.truncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def mount_lock_keys(paths: GamePaths) -> list[str]:
    if not paths.uses_dwarfs:
        return []
    return sorted({"mount-" + _slug(os.path.realpath(mp)) for mp in
                   (paths.dwarfs_mount, paths.overlay_dir,
                    paths.overlay_upper, paths.overlay_work)})


class SyncMode(StrEnum):
    AUTO = "auto"
    NTSYNC = "ntsync"
    FSYNC = "fsync"
    ESYNC = "esync"
    SERVER = "server"


NVIDIA_WINE_DIRS: Final = (
    Path("/usr/lib/nvidia/wine"),
    Path("/usr/lib32/nvidia/wine"),
    Path("/usr/lib/x86_64-linux-gnu/nvidia/wine"),
    Path("/opt/nvidia/wine"),
)
# nvngx.dll + _nvngx.dll implement DLSS SR/RR; nvngx_dlssg.dll implements DLSS
# Frame Generation. nvofapi64.dll is managed exclusively by dxvk-nvapi.
NVNGX_DLLS: Final = ("nvngx.dll", "_nvngx.dll", "nvngx_dlssg.dll")
# FAT/exFAT/ISO9660 cannot represent POSIX symlinks required by Wine/Proton.
DISALLOWED_PREFIX_FSTYPES: Final = frozenset({
    "vfat", "exfat", "fat", "msdos", "umsdos", "iso9660",
})
WARN_PREFIX_FSTYPES: Final = frozenset({"ntfs", "ntfs3", "fuseblk"})


def is_disallowed_fs(path: Path) -> str | None:
    """Return the backing fstype if `path` resides on a symlink-incapable volume."""
    fstype = mount_table().fstype_for(path)
    return fstype if fstype in DISALLOWED_PREFIX_FSTYPES else None


def is_warn_fs(path: Path) -> str | None:
    """Return the backing fstype if `path` resides on an NTFS/FUSE block volume."""
    fstype = mount_table().fstype_for(path)
    return fstype if fstype in WARN_PREFIX_FSTYPES else None


def check_prefix_location(prefix_path: Path) -> None:
    """Reject symlink-incapable filesystems and unusable prefix/parent permissions."""
    exists = prefix_path.exists()
    probe = prefix_path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if bad_fs := is_disallowed_fs(probe):
        raise ConfigError(
            f"cannot create Wine/Proton prefix on {bad_fs!r} filesystem ({prefix_path}): "
            "POSIX symbolic links are not supported"
        )
    if warn_fs := is_warn_fs(probe):
        Log.warn(f"Wine/Proton prefix {prefix_path} is on {warn_fs!r}; POSIX permissions/case semantics may misbehave")
    try:
        st = os.lstat(probe)
    except OSError as exc:
        raise ConfigError(f"cannot inspect prefix location {probe}: {exc}") from exc
    if exists:
        if st.st_uid != os.getuid() or (st.st_mode & 0o700) != 0o700:
            raise ConfigError(
                f"existing prefix {prefix_path} must be owned by uid {os.getuid()} with rwx permissions"
            )
    elif not os.access(probe, os.W_OK | os.X_OK):
        raise ConfigError(f"prefix parent directory {probe} is not writable by uid {os.getuid()}")


def _natural_sort_key(text: str) -> list[tuple[int, int | str]]:
    return [
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in re.split(r"(\d+)", text)
        if tok
    ]


@dataclass(frozen=True, slots=True)
class ProtonBuild:
    name: str
    path: Path
    files_dir: Path | None
    wine_bin: Path | None
    wineserver_bin: Path | None
    is_ge: bool

    @property
    def proton_script(self) -> Path:
        return self.path / "proton"

    @classmethod
    def from_dir(cls, directory: Path) -> Self | None:
        script = directory / "proton"
        if not script.is_file():
            return None
        files_dir: Path | None = None
        wine_bin: Path | None = None
        wineserver_bin: Path | None = None
        for sub in ("files", "dist"):
            cand = directory / sub
            wb = cand / "bin" / "wine"
            if wb.is_file():
                files_dir = cand
                wine_bin = wb
                ws = cand / "bin" / "wineserver"
                if ws.is_file():
                    wineserver_bin = ws
                break
        return cls(
            name=directory.name,
            path=directory,
            files_dir=files_dir,
            wine_bin=wine_bin,
            wineserver_bin=wineserver_bin,
            is_ge="ge-proton" in directory.name.lower(),
        )


def _steam_library_common_dirs() -> list[Path]:
    """Locate Steam `steamapps/common` directories without external tools."""
    roots: list[Path] = []
    for base in (XDG_DATA_HOME / "Steam", HOME / ".steam" / "steam", HOME / ".steam" / "root"):
        if base.is_dir():
            roots.append(base)
    libs: list[Path] = []
    seen: set[str] = set()

    def add_common(p: Path) -> None:
        if not p.is_dir():
            return
        real = str(p.resolve())
        if real not in seen:
            seen.add(real)
            libs.append(p)

    for root in roots:
        add_common(root / "steamapps" / "common")
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            txt = read_text(vdf, 1 << 20)
            for match in re.finditer(r'"path"\s+"([^"]+)"', txt):
                lib_path = Path(match.group(1).replace("\\\\", "\\"))
                add_common(lib_path / "steamapps" / "common")
    return libs


def find_steam_client_dir() -> Path:
    """Return an existing Steam root directory, or default `$XDG_DATA_HOME/Steam`."""
    for cand in (XDG_DATA_HOME / "Steam", HOME / ".steam" / "steam", HOME / ".steam" / "root"):
        if cand.is_dir():
            return cand
    return XDG_DATA_HOME / "Steam"


@cache
def discover_proton_builds() -> tuple[ProtonBuild, ...]:
    """Discover installed Proton / GE-Proton builds across standard XDG, system, and Steam paths."""
    search_dirs: list[Path] = [
        XDG_DATA_HOME / "Steam" / "compatibilitytools.d",
        HOME / ".steam" / "root" / "compatibilitytools.d",
        Path("/usr/share/steam/compatibilitytools.d"),
        *_steam_library_common_dirs(),
    ]
    builds: list[ProtonBuild] = []
    seen: set[str] = set()
    for base in search_dirs:
        if not base.is_dir():
            continue
        with suppress(OSError):
            for entry in base.iterdir():
                if not entry.is_dir():
                    continue
                if base.name == "common" and "proton" not in entry.name.lower():
                    continue
                real = str(entry.resolve())
                if real in seen:
                    continue
                build = ProtonBuild.from_dir(entry)
                if build is not None:
                    seen.add(real)
                    builds.append(build)
    # Prefer GE-Proton builds first, then newest version by natural sort.
    builds.sort(key=lambda b: (b.is_ge, _natural_sort_key(b.name)), reverse=True)
    return tuple(builds)


def resolve_proton_build(spec: str = "GE-Proton") -> ProtonBuild | None:
    """Resolve a Proton selector (`GE-Proton`, `GE-Proton11-6`, `auto`, or path) to a build."""
    raw = (spec or "").strip()
    if raw and ("/" in raw or raw.startswith("~")):
        p = Path(raw).expanduser()
        if p.is_file() and p.name == "proton":
            p = p.parent
        if p.is_dir():
            return ProtonBuild.from_dir(p.resolve())
        return None

    builds = discover_proton_builds()
    if not builds:
        return None
    low = raw.lower()
    if low in ("", "auto", "ge-proton", "ge-proton-latest"):
        return next((b for b in builds if b.is_ge), builds[0])

    arch = os.uname().machine.lower()
    exact_candidates = {low, f"{low}-{arch}"}
    for b in builds:
        if b.name.lower() in exact_candidates:
            return b
    for b in builds:
        if b.name.lower().startswith(low):
            return b
    return None


def is_winewayland_available(wine_bin: str, *, proton_build: ProtonBuild | None = None) -> bool:
    """Verify whether the resolved Wine/Proton installation ships `winewayland.drv`."""
    rel_drivers = (
        "lib64/wine/x86_64-windows/winewayland.drv",
        "lib/wine/x86_64-windows/winewayland.drv",
        "lib64/wine/i386-windows/winewayland.drv",
        "lib/wine/i386-windows/winewayland.drv",
        "lib32/wine/i386-windows/winewayland.drv",
    )
    if proton_build is not None:
        if proton_build.files_dir is None:
            return True
        return any((proton_build.files_dir / rel).is_file() for rel in rel_drivers)

    resolved = shutil.which(wine_bin) or wine_bin
    wine_path = Path(resolved)
    if not wine_path.is_file():
        return True
    base = wine_path.resolve().parent.parent
    # Only enforce when the target looks like an actual Wine installation tree
    # (allows lightweight test stubs like /tmp/fake-wine to pass).
    if not any((base / d).is_dir() for d in ("lib/wine", "lib64/wine", "lib32/wine")):
        return True
    return any((base / rel).is_file() for rel in rel_drivers)


def _find_translator_dir(tech: str, arch: str) -> Path | None:
    """Locate DLL translator directory: system `/usr/share` first, then Proton builds, then Lutris."""
    # 1. System-wide pacman/AUR packages (/usr/share/dxvk, /usr/share/vkd3d-proton, etc.)
    sys_names = [tech]
    if tech == "vkd3d":
        sys_names = ["vkd3d-proton", "vkd3d"]
    sub_names = [arch]
    if arch == "x32":
        sub_names.extend(["x86", "i386", "i386-windows"])
    else:
        sub_names.extend(["x86_64-windows"])
    for sname in sys_names:
        for sub in sub_names:
            cand = Path(f"/usr/share/{sname}") / sub
            if cand.is_dir():
                return cand

    # 2. Discovered Proton / GE-Proton builds (both arch-nested and flat lib64/lib layouts)
    proton_techs = ("vkd3d-proton", "vkd3d") if tech == "vkd3d" else (
        ("nvapi", "dxvk-nvapi") if tech == "dxvk-nvapi" else (tech,)
    )
    win_arch = "x86_64-windows" if arch == "x64" else "i386-windows"
    lib_dirs = ("lib64", "lib") if arch == "x64" else ("lib", "lib32")
    for build in discover_proton_builds():
        if build.files_dir is None:
            continue
        for ptech in proton_techs:
            for libdir in lib_dirs:
                base = build.files_dir / libdir / "wine" / ptech
                for sub in (win_arch, arch):
                    cand = base / sub
                    if cand.is_dir():
                        return cand
                # Flat Proton layout: files/lib64/wine/<tech> (x64) or files/lib[32]/wine/<tech> (x32)
                if base.is_dir() and any(base.glob("*.dll")):
                    has_lib64 = (build.files_dir / "lib64").is_dir()
                    if (arch == "x64" and libdir == "lib64") or (
                        arch == "x32" and (libdir == "lib32" or (libdir == "lib" and has_lib64))
                    ):
                        return base

    # 3. Lutris runtimes ($XDG_DATA_HOME/lutris/runtime/<tech>/<ver>/<arch>)
    lutris_base = XDG_DATA_HOME / "lutris/runtime" / tech
    if lutris_base.is_dir():
        dirs = sorted(
            (d for d in lutris_base.iterdir() if d.is_dir()),
            key=lambda d: _natural_sort_key(d.name),
            reverse=True,
        )
        for d in dirs:
            for sub in (arch, "x86" if arch == "x32" else "x64"):
                cand = d / sub
                if cand.is_dir():
                    return cand

    return None


class WinePrefix:
    """Prefix lifecycle: creation, repair, provisioning, NVAPI/DLSS wiring."""

    __slots__ = ("path", "wine_bin", "server_bin", "arch")

    def __init__(self, path: Path, wine_bin: str = "wine", arch: str = "win64") -> None:
        self.path = path
        self.wine_bin = wine_bin
        self.arch = arch
        self.server_bin = self._sibling(wine_bin, "wineserver")

    # -- layout -----------------------------------------------------------
    @staticmethod
    def _sibling(wine_bin: str, name: str) -> str:
        resolved = shutil.which(wine_bin) or wine_bin
        cand = Path(resolved).parent / name
        return str(cand) if cand.is_file() else name

    @property
    def pfx(self) -> Path:
        """Proton nests the real prefix under `pfx/`; Wine does not."""
        nested = self.path / "pfx"
        return nested if (nested / "system.reg").is_file() or nested.is_dir() else self.path

    def pfx_for_runtime(self, runtime: str, *, uses_umu: bool = False) -> Path:
        """Return the active prefix directory for a given runtime mode."""
        if runtime == "proton" and not uses_umu:
            return self.path / "pfx"
        return self.pfx

    @property
    def initialised(self) -> bool:
        return (self.pfx / "system.reg").is_file() and (self.pfx / "user.reg").is_file()

    def is_wine_only_prefix(self) -> bool:
        """True if this directory is a standalone Wine prefix never managed by Proton/UMU."""
        if (self.path / "pfx").is_dir():
            return False
        if not (self.path / "user.reg").is_file():
            return False
        return not any((self.path / marker).exists() for marker in ("tracked_files", "version"))

    def _user_reg_has(self, wanted: Mapping[tuple[str, str], str]) -> bool:
        """Read-only fast check against user.reg to skip redundant wine reg spawns."""
        reg_path = self.pfx / "user.reg"
        if not reg_path.is_file():
            return False
        remaining = {(sec.lower(), name.lower()): val.lower() for (sec, name), val in wanted.items()}
        current_sec = ""
        try:
            with open(reg_path, "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line:
                        continue
                    if line.startswith("["):
                        close = line.find("]")
                        if close > 1:
                            current_sec = line[1:close].replace("\\\\", "\\").lower()
                        continue
                    if current_sec and line.startswith('"'):
                        eq = line.find('"=')
                        if eq > 1:
                            key = (current_sec, line[1:eq].lower())
                            if key in remaining:
                                if line[eq + 2 :].strip().lower() == remaining[key]:
                                    remaining.pop(key)
                                    if not remaining:
                                        return True
                                else:
                                    return False
        except OSError:
            return False
        return not remaining

    def _apply_reg_batch(self, entries: Sequence[tuple[str, str, str]], env: Mapping[str, str]) -> bool:
        """Apply multiple HKCU registry values in one UTF-16 `wine regedit /S` invocation."""
        sections: dict[str, list[str]] = {}
        for section, name, formatted_val in entries:
            sections.setdefault(section, []).append(f'"{name}"={formatted_val}')
        body = ["Windows Registry Editor Version 5.00", ""]
        for section, lines in sections.items():
            body.append(f"[{section}]")
            body.extend(lines)
            body.append("")
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="winekeys-", suffix=".reg", dir=RUNTIME_DIR)
        try:
            # UTF-16 with BOM keeps non-ASCII paths/strings intact under Wine regedit.
            with os.fdopen(fd, "w", encoding="utf-16") as fh:
                fh.write("\r\n".join(body))
            res = run_cmd([self.wine_bin, "regedit", "/S", tmp], env=env, timeout=45.0)
            if not res.ok:
                Log.trace(f"regedit /S failed: {res.message}")
                return False
            self.serverwait(env)
            return True
        finally:
            Path(tmp).unlink(missing_ok=True)

    @property
    def drive_c(self) -> Path:
        return self.pfx / "drive_c"

    @property
    def stamp(self) -> Path:
        return self.path / ".master-runner-provision.json"

    def base_env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["WINEPREFIX"] = str(self.pfx)
        env["WINEARCH"] = self.arch
        env["WINEDEBUG"] = "-all"
        env.setdefault("WINE_SKIP_GECKO_INSTALLATION", "1")
        env.setdefault("WINE_SKIP_MONO_INSTALLATION", "1")
        env.pop("DISPLAY", None)
        env.pop("WINEDLLOVERRIDES", None)
        if extra:
            env.update(extra)
        return env

    def serverwait(self, env: Mapping[str, str], timeout: float = 180.0) -> None:
        r = run_cmd([self.server_bin, "-w"], env=env, timeout=timeout)
        if not r.ok:
            raise ConfigError(f"wineserver wait failed: {r.message}")

    # -- repair -----------------------------------------------------------
    def prune_broken_symlinks(self) -> int:
        """Remove dangling symlinks left behind by DLL/driver/Proton upgrades."""
        removed = 0
        targets = [
            self.drive_c / "windows" / "system32",
            self.drive_c / "windows" / "syswow64",
            self.drive_c / "windows" / "globalization" / "ICU",
            self.drive_c / "openxr",
            self.pfx / "dosdevices",
        ]
        for d in targets:
            if not d.is_dir():
                continue
            with suppress(OSError):
                for item in d.iterdir():
                    if not item.is_symlink():
                        continue
                    try:
                        os.stat(item)
                    except OSError as exc:
                        if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                            with suppress(OSError):
                                item.unlink()
                                removed += 1
        return removed

    def unify_user_dirs(self) -> None:
        """Make Wine (`$USER`) and Proton (`steamuser`) share one profile."""
        users = self.drive_c / "users"
        if not users.is_dir():
            return
        me = os.environ.get("USER") or HOME.name
        mine, steam = users / me, users / "steamuser"

        def dangling(p: Path) -> bool:
            return p.is_symlink() and not p.exists()

        with suppress(OSError):
            if dangling(steam):
                steam.unlink()
            if dangling(mine):
                mine.unlink()
            mine_real = mine.is_dir() and not mine.is_symlink()
            steam_real = steam.is_dir() and not steam.is_symlink()
            if mine_real and not steam.exists():
                steam.symlink_to(me, target_is_directory=True)
            elif steam_real and not mine.exists():
                mine.symlink_to("steamuser", target_is_directory=True)

    def configure_desktop_integration(self, mode: str) -> None:
        """Control whether Wine user shell folders link to `$HOME` or stay inside the prefix."""
        if mode == "preserve":
            return
        users = self.drive_c / "users"
        if not users.is_dir():
            return
        folders = (
            ("Desktop", "Desktop"),
            ("Documents", "Documents"),
            ("Downloads", "Downloads"),
            ("Music", "Music"),
            ("Pictures", "Pictures"),
            ("Videos", "Videos"),
            ("Templates", "Templates"),
            ("AppData/Roaming/Microsoft/Windows/Templates", "Templates"),
        )
        prefix_real = self.pfx.resolve()
        for user_dir in users.iterdir():
            if not user_dir.is_dir() or user_dir.is_symlink() or user_dir.name in ("Public", "Default"):
                continue
            for rel, home_name in folders:
                target = user_dir / rel
                backup = target.with_name(target.name + ".winecfg")
                if mode == "isolated":
                    if not target.is_symlink():
                        continue
                    with suppress(OSError):
                        resolved = target.resolve()
                        if resolved.is_relative_to(prefix_real):
                            continue
                        target.unlink()
                        if backup.is_dir():
                            backup.rename(target)
                        else:
                            target.mkdir(parents=True, exist_ok=True)
                elif mode == "home":
                    src = HOME / home_name
                    if not src.is_dir():
                        continue
                    with suppress(OSError):
                        if target.is_symlink() and target.resolve() == src.resolve():
                            continue
                        if target.is_symlink():
                            target.unlink()
                        elif target.is_dir():
                            try:
                                target.rmdir()
                            except OSError:
                                if not backup.exists():
                                    target.rename(backup)
                                else:
                                    continue
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.symlink_to(src, target_is_directory=True)

    def suppress_crash_dialogs(self, env: Mapping[str, str]) -> None:
        """Disable WineDbg's crash dialog and winemenubuilder without redundant Wine spawns."""
        wanted = {
            (r"Software\Wine\WineDbg", "ShowCrashDialog"): "dword:00000000",
            (r"Software\Wine\DllOverrides", "winemenubuilder.exe"): '""',
        }
        if self._user_reg_has(wanted):
            return
        self._apply_reg_batch(
            [
                (r"HKEY_CURRENT_USER\Software\Wine\WineDbg", "ShowCrashDialog", "dword:00000000"),
                (r"HKEY_CURRENT_USER\Software\Wine\DllOverrides", "winemenubuilder.exe", '""'),
            ],
            env,
        )

    def apply_dpi(self, dpi: int, env: Mapping[str, str]) -> None:
        """Apply explicit Wine DPI scaling when requested (dpi > 0), fast-pathing via user.reg."""
        if dpi <= 0:
            return
        dword = f"dword:{dpi:08x}"
        wanted = {
            (r"Software\Wine\Fonts", "LogPixels"): dword,
            (r"Control Panel\Desktop", "LogPixels"): dword,
        }
        if self._user_reg_has(wanted):
            return
        self._apply_reg_batch(
            [
                (r"HKEY_CURRENT_USER\Software\Wine\Fonts", "LogPixels", dword),
                (r"HKEY_CURRENT_USER\Control Panel\Desktop", "LogPixels", dword),
            ],
            env,
        )

    def clean_stale_crash_markers(self) -> int:
        """Remove lingering crash reporter markers that cause games to boot into safe mode."""
        users = self.drive_c / "users"
        if not users.is_dir():
            return 0
        removed = 0
        with suppress(OSError):
            for u in users.iterdir():
                if not u.is_dir() or u.is_symlink() or u.name in ("Public", "Default"):
                    continue
                appdata = u / "AppData" / "Local"
                if not appdata.is_dir():
                    continue
                for marker in appdata.glob("**/~CrashRpt.ini"):
                    with suppress(OSError):
                        marker.unlink()
                        removed += 1
        return removed

    def link_translators(
        self,
        *,
        want_dxvk: bool = True,
        want_vkd3d: bool = True,
        want_nvapi: bool | str = False,
        want_dlss: bool | str = False,
    ) -> int:
        """Symlink runtime translators (DXVK, VKD3D, DXVK-NVAPI, DLSS) into prefix."""
        sys32 = self.drive_c / "windows" / "system32"
        syswow = self.drive_c / "windows" / "syswow64"
        if not sys32.is_dir():
            return 0
        targets = [("x32" if self.arch == "win32" else "x64", sys32)]
        if self.arch == "win64" and syswow.is_dir():
            targets.append(("x32", syswow))
        linked = 0
        manifest = self.path / ".master-runner-dlls.json"
        managed: dict[str, str] = {}
        with suppress(OSError, ValueError, TypeError):
            managed = dict(json.loads(manifest.read_text(encoding="utf-8")))
        previous_managed = dict(managed)

        nv_dirs = nvidia_wine_dirs()
        known_roots = (
            Path("/usr/share/dxvk"),
            Path("/usr/share/vkd3d"),
            Path("/usr/share/vkd3d-proton"),
            Path("/usr/share/dxvk-nvapi"),
            Path("/usr/share/steam/compatibilitytools.d"),
            XDG_DATA_HOME / "lutris/runtime",
            XDG_DATA_HOME / "Steam/compatibilitytools.d",
            *nv_dirs,
            *NVIDIA_WINE_DIRS,
        )

        def install(src: Path, dst: Path) -> None:
            nonlocal linked
            key = str(dst)
            source = str(src.resolve())
            if dst.is_symlink() and os.path.realpath(dst) == source:
                managed[key] = source
                return
            fd, tmp = tempfile.mkstemp(prefix=f".{dst.name}.", dir=dst.parent)
            os.close(fd)
            temporary = Path(tmp)
            temporary.unlink()
            backup = dst.with_name(dst.name + ".master-runner-orig")
            moved_original = False
            try:
                temporary.symlink_to(src)
                if dst.exists() or dst.is_symlink():
                    if not dst.is_symlink():
                        if backup.exists():
                            raise ConfigError(f"DLL backup already exists; refusing to replace {dst}")
                        dst.rename(backup)
                        moved_original = True
                    elif key not in managed:
                        old_target = Path(os.path.realpath(dst))
                        if not any(old_target.is_relative_to(base) for base in known_roots):
                            raise ConfigError(f"unmanaged DLL symlink at {dst}; refusing to replace it")
                    elif os.path.realpath(dst) != managed[key]:
                        raise ConfigError(f"managed DLL was replaced externally: {dst}")
                os.replace(temporary, dst)
            except BaseException:
                if moved_original:
                    backup.rename(dst)
                raise
            finally:
                temporary.unlink(missing_ok=True)
            managed[key] = source
            linked += 1
            _write_atomic(manifest, json.dumps(managed, indent=2) + "\n", backup=False)

        def disable(names: Sequence[str], directory: Path) -> None:
            for name in names:
                dst = directory / name
                key = str(dst)
                if key not in managed:
                    continue
                if (not dst.exists() and not dst.is_symlink()) or (
                        dst.is_symlink() and os.path.realpath(dst) == managed[key]):
                    dst.unlink(missing_ok=True)
                    backup = dst.with_name(dst.name + ".master-runner-orig")
                    if backup.exists():
                        backup.rename(dst)
                    managed.pop(key, None)

        # 1. DXVK (D3D9, D3D10, D3D11, DXGI -> Vulkan)
        if want_dxvk:
            for arch, target_dir in targets:
                dxvk_src = _find_translator_dir("dxvk", arch)
                if target_dir == sys32 and (dxvk_src is None or not any(
                        (dxvk_src / dll).is_file() for dll in ("d3d11.dll", "dxgi.dll", "d3d9.dll"))):
                    raise ConfigError(f"requested DXVK runtime is missing for {arch}; install it before launching")
                if dxvk_src:
                    for dll in ("d3d11.dll", "dxgi.dll", "d3d9.dll", "d3d10core.dll", "d3d8.dll"):
                        src = dxvk_src / dll
                        if src.is_file():
                            install(src, target_dir / dll)
        else:
            for _, directory in targets:
                disable(("d3d11.dll", "dxgi.dll", "d3d9.dll", "d3d10core.dll", "d3d8.dll"), directory)

        # 2. VKD3D (D3D12 -> Vulkan)
        if want_vkd3d:
            for arch, target_dir in targets:
                vkd3d_src = _find_translator_dir("vkd3d", arch)
                if target_dir == sys32 and (vkd3d_src is None or not (vkd3d_src / "d3d12.dll").is_file()):
                    raise ConfigError(f"requested VKD3D runtime is missing for {arch}; install it before launching")
                if vkd3d_src:
                    for dll in ("d3d12.dll", "d3d12core.dll"):
                        src = vkd3d_src / dll
                        if src.is_file():
                            install(src, target_dir / dll)
        else:
            for _, directory in targets:
                disable(("d3d12.dll", "d3d12core.dll"), directory)

        # 3. DXVK-NVAPI (strict when True, opportunistic when "auto")
        nvapi_auto = isinstance(want_nvapi, str) and want_nvapi.lower() == "auto"
        nvapi_on = bool(want_nvapi) and not (isinstance(want_nvapi, str) and want_nvapi.lower() == "false")
        if nvapi_on:
            for arch, target_dir in targets:
                nvapi_src = _find_translator_dir("dxvk-nvapi", arch)
                missing_primary = target_dir == sys32 and (
                    nvapi_src is None or not any((nvapi_src / dll).is_file() for dll in ("nvapi64.dll", "nvapi.dll"))
                )
                if missing_primary:
                    if nvapi_auto:
                        Log.debug(f"dxvk-nvapi=auto: runtime missing for {arch}; skipping")
                        break
                    raise ConfigError(f"requested DXVK-NVAPI runtime is missing for {arch}; install it before launching")
                if nvapi_src:
                    for dll in ("nvapi64.dll", "nvofapi64.dll", "nvml.dll", "nvapi.dll"):
                        src = nvapi_src / dll
                        if src.is_file():
                            install(src, target_dir / dll)
        else:
            for _, directory in targets:
                disable(("nvapi64.dll", "nvofapi64.dll", "nvml.dll", "nvapi.dll"), directory)

        # 4. NVIDIA DLSS (nvngx.dll / _nvngx.dll / nvngx_dlssg.dll)
        dlss_on = bool(want_dlss) and not (isinstance(want_dlss, str) and want_dlss.lower() == "false")
        if dlss_on:
            for src_dir in nv_dirs:
                source32 = "lib32" in src_dir.parts
                if self.arch == "win32" and not source32:
                    continue
                dst_dir = (sys32 if self.arch == "win32" else syswow) if source32 else sys32
                if not dst_dir.is_dir():
                    continue
                for dll in NVNGX_DLLS:
                    src = src_dir / dll
                    if src.is_file():
                        install(src, dst_dir / dll)
        else:
            for _, directory in targets:
                disable(NVNGX_DLLS, directory)

        if managed != previous_managed:
            _write_atomic(manifest, json.dumps(managed, indent=2) + "\n", backup=False)

        if linked:
            Log.debug(f"linked {linked} runtime translator libraries into the prefix")
        return linked

    # -- provisioning -----------------------------------------------------
    def provision(
        self,
        *,
        root_dir: Path,
        redistributables: Sequence[str],
        winetricks: Sequence[str],
        launch_env: Mapping[str, str] | None = None,
        want_dxvk: bool = True,
        want_vkd3d: bool = True,
        want_nvapi: bool | str = False,
        want_dlss: bool | str = False,
        dpi: int = 0,
        desktop_integration: str = "preserve",
        force: bool = False,
        dry_run: bool = False,
    ) -> None:
        def fingerprint(path: Path) -> tuple[str, int, int] | None:
            with suppress(OSError):
                info = path.stat()
                return (str(path.resolve()), info.st_size, info.st_mtime_ns)
            return None

        wine_path = Path(shutil.which(self.wine_bin) or self.wine_bin)
        redist_files: list[tuple[str, int, int] | None] = []
        for rel in redistributables:
            path = Path(rel) if os.path.isabs(rel) else root_dir / rel
            if path.is_file():
                redist_files.append(fingerprint(path))
            elif not os.path.isabs(rel):
                redist_files.extend(fingerprint(p) for p in sorted(root_dir.glob(rel)) if p.is_file())
        want_hash = hashlib.blake2b(
            json.dumps(
                {
                    "redist": list(redistributables),
                    "redist_files": sorted(x for x in redist_files if x is not None),
                    "verbs": list(winetricks),
                    "arch": self.arch,
                    "engine": ENGINE_VERSION,
                    "wine": fingerprint(wine_path),
                    "format": 2,
                },
                sort_keys=True,
            ).encode(),
            digest_size=16,
        ).hexdigest()

        if dry_run:
            if not self.initialised:
                Log.info(f"[dry-run] wineboot -u in {self.path}")
            Log.info(f"[dry-run] provision {len(redistributables)} redists, "
                     f"{len(winetricks)} winetricks verbs if required")
            return

        with file_lock(RUNTIME_DIR / f"prefix-{_slug(str(self.path))}.lock"):
            check_prefix_location(self.path)
            registry = read_text(self.pfx / "system.reg", 4096)
            for line in registry.splitlines()[:5]:
                if line.startswith("#arch=") and line.removeprefix("#arch=") != self.arch:
                    raise ConfigError(
                        f"prefix architecture {line.removeprefix('#arch=')} does not match "
                        f"configured {self.arch}: {self.pfx}"
                    )
            have_hash = ""
            with suppress(OSError, ValueError):
                have_hash = str(json.loads(self.stamp.read_text(encoding="utf-8")).get("hash", ""))
            needs_boot = not self.initialised
            needs_provision = force or have_hash != want_hash
            env = self.base_env(launch_env)
            self.path.mkdir(parents=True, exist_ok=True)

            if needs_boot:
                Log.info(f"initialising Wine prefix at {self.path}")
                boot = run_cmd([self.wine_bin, "wineboot", "-u"], env=env, timeout=300.0)
                if not boot.ok:
                    raise ConfigError(f"wineboot failed: {boot.message}")
                self.serverwait(env)
                if not self.initialised:
                    raise ConfigError(f"wineboot did not initialize {self.path}")

            pruned = self.prune_broken_symlinks()
            if pruned:
                Log.debug(f"pruned {pruned} dangling prefix symlinks")
            self.unify_user_dirs()
            self.configure_desktop_integration(desktop_integration)
            self.suppress_crash_dialogs(env)
            if dpi > 0:
                self.apply_dpi(dpi, env)
            self.clean_stale_crash_markers()

            if needs_provision:
                self._install_redists(env, root_dir, redistributables)
                self._run_winetricks(env, root_dir, winetricks)
                self.suppress_crash_dialogs(env)
                self.serverwait(env)

            self.link_translators(
                want_dxvk=want_dxvk,
                want_vkd3d=want_vkd3d,
                want_nvapi=want_nvapi,
                want_dlss=want_dlss,
            )
            if needs_provision:
                _write_atomic(self.stamp, json.dumps({
                    "hash": want_hash, "engine": ENGINE_VERSION,
                    "at": time.time(), "wine": self.wine_bin,
                }, indent=1) + "\n", backup=False)
                Log.ok("prefix provisioning complete")

    def _install_redists(self, env: Mapping[str, str], root: Path,
                         declared: Sequence[str]) -> None:
        seen: list[Path] = []
        for rel in declared:
            cand = (root / rel) if not os.path.isabs(rel) else Path(rel)
            if cand.is_file():
                found = [cand]
            else:
                matches = sorted(root.glob(rel)) if not os.path.isabs(rel) else []
                if not matches and not os.path.isabs(rel):
                    matches = sorted(root.rglob(rel))
                found = [m for m in matches if m.is_file()]
            if not found:
                raise ConfigError(f"required redistributable missing: {rel}")
            seen.extend(found)
        for installer in dict.fromkeys(seen):
            low = installer.name.lower()
            if low.endswith(".msi"):
                argv = [self.wine_bin, "msiexec", "/i", str(installer), "/qn", "/norestart"]
            elif "vc_redist" in low or "vcredist" in low or "windowsdesktop" in low:
                flags = ["/quiet", "/norestart"]
                argv = [self.wine_bin, str(installer), *flags]
            elif "dxsetup" in low:
                flags = ["/silent"]
                argv = [self.wine_bin, str(installer), *flags]
            elif "oalinst" in low or "openal" in low:
                flags = ["/silent"]
                argv = [self.wine_bin, str(installer), *flags]
            else:
                flags = ["/S"]
                argv = [self.wine_bin, str(installer), *flags]
            Log.info(f"provisioning runtime: {installer.name}")
            r = run_cmd(argv, env=env, timeout=900.0)
            accepted = {0, 194, 105, 102} if "vc_redist" in low or "vcredist" in low else {0}
            if r.rc not in accepted:
                raise ConfigError(f"redistributable {installer.name} failed: {r.message}")
            self.serverwait(env)

    def _run_winetricks(self, env: Mapping[str, str], root: Path,
                        verbs: Sequence[str]) -> None:
        if not verbs:
            return
        bundled = root / "winetricks"
        argv0: list[str]
        if bundled.is_file():
            argv0 = ["bash", str(bundled)]
        elif have("winetricks"):
            argv0 = ["winetricks"]
        else:
            raise ConfigError(f"winetricks unavailable for required verbs: {' '.join(verbs)}")
        env = dict(env, WINE=self.wine_bin, WINESERVER=self.server_bin)
        for verb in verbs:
            Log.info(f"winetricks: {verb}")
            r = run_cmd([*argv0, "--unattended", verb], env=env, timeout=1800.0)
            if not r.ok:
                raise ConfigError(f"winetricks {verb} exited {r.rc}: {r.message}")
            self.serverwait(env)

    def shutdown(self) -> None:
        env = self.base_env()
        killed = run_cmd([self.server_bin, "-k"], env=env, timeout=15.0)
        waited = run_cmd([self.server_bin, "-w"], env=env, timeout=15.0)
        if not waited.ok:
            Log.warn(f"Wine prefix shutdown incomplete: {waited.message}; kill result: {killed.message}")

    def shutdown_proton(self, proton_build: ProtonBuild | None) -> None:
        """Stop any lingering wineserver inside a direct Proton `pfx/` prefix."""
        if proton_build is None or proton_build.wineserver_bin is None:
            return
        pfx = self.path / "pfx"
        if not (pfx / "system.reg").is_file():
            return
        env = dict(os.environ, WINEPREFIX=str(pfx), WINEARCH="win64", WINEDEBUG="-all")
        ws = str(proton_build.wineserver_bin)
        killed = run_cmd([ws, "-k"], env=env, timeout=15.0)
        waited = run_cmd([ws, "-w"], env=env, timeout=15.0)
        if not waited.ok:
            Log.warn(f"Proton prefix shutdown incomplete: {waited.message}; kill result: {killed.message}")

    def set_graphics_driver(self, driver: str, env: Mapping[str, str]) -> None:
        """Select Wine's GDI backend for this prefix, fast-pathing via user.reg."""
        if self._user_reg_has({(r"Software\Wine\Drivers", "Graphics"): f'"{driver}"'}):
            return
        if not self._apply_reg_batch(
            [(r"HKEY_CURRENT_USER\Software\Wine\Drivers", "Graphics", f'"{driver}"')],
            env,
        ):
            raise ConfigError(f"could not select Wine {driver} graphics driver")


def _slug(text: str) -> str:
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


# ==============================================================================
# SECTION 11 -- Environment matrix
# ==============================================================================
class EnvironmentBuilder:
    """Pure, deterministic construction of the child environment.

    Performs zero filesystem writes, compilations, or prefix mutations so `env`
    and `--dry-run` stay strictly side-effect-free. Live materialization (cache
    directories, shim compilation, cached NVIDIA EGL manifest, Wine/Proton
    prefix preparation) is deferred to `GameSession._materialize()`.

    Ordering contract (later stages may read earlier ones):
      1. inherited environ + initial profile [env] (single expansion)
      2. runtime shims (native/script Mono or DwarFS readonly assets)
      3. session / Wayland
      4. audio / input
      5. GPU / Vulkan / GLVND matrix
      6. shader caches (recorded, not created)
      7. Wine / Proton / UMU
      8. overlays + frame pacing
      9. final profile [env] precedence (excluding merged composite keys)
    """

    _MERGED_ENV_KEYS: Final = frozenset({
        "WINEDLLOVERRIDES", "VKD3D_CONFIG", "DXVK_CONFIG", "LD_PRELOAD",
    })

    def __init__(self, prof: Profile, paths: GamePaths, *, dry_run: bool,
                 config_root: Path = ROOT_DIR) -> None:
        self.p = prof
        self.paths = paths
        self.dry_run = dry_run
        self.config_root = config_root
        self.env: dict[str, str] = dict(os.environ)
        self.gpu: Gpu | None = None
        self.prefix: WinePrefix | None = None
        self.proton_build: ProtonBuild | None = None
        self.use_umu: bool = False
        self.shim_path: Path | None = None
        self.shim_needed: bool = False
        self.cache_dirs: list[Path] = []
        self.needs_nvidia_egl_cache: bool = False
        self.nvidia_egl_manifest: Path | None = None
        self.needs_nvidia_vk_cache: bool = False
        self.nvidia_vk_manifest: Path | None = None
        self.steam_client_dir: Path | None = None
        self.resolved_dpi: int = 0
        self.want_dxvk: bool = False
        self.want_vkd3d: bool = False
        self.want_nvapi: bool | str = False
        self.want_dlss: bool | str = False
        self.wine_wayland_ok: bool = True
        self.notes: dict[str, str] = {}
        self._resolved_profile_env: dict[str, str] = {}

    # -- helpers ----------------------------------------------------------
    def _set(self, key: str, value: Any) -> None:
        self.env[key] = str(value)

    def _drop(self, *keys: str) -> None:
        for k in keys:
            self.env.pop(k, None)

    def _plan_cache(self, path: Path) -> Path:
        if path not in self.cache_dirs:
            self.cache_dirs.append(path)
        return path

    # -- stages -----------------------------------------------------------
    def stage_profile_env(self, *, final: bool = False) -> None:
        if not final:
            custom = self.p.sect("env")
            base_env = dict(os.environ)
            self._resolved_profile_env = {
                str(k): expand_str(str(v), base_env) for k, v in custom.items()
            }
        for key, value in self._resolved_profile_env.items():
            if final and key in self._MERGED_ENV_KEYS:
                continue
            if key == "LD_PRELOAD":
                libs = [s for s in value.replace(":", " ").split() if s]
                valid = []
                for lib in libs:
                    if os.path.isabs(lib) and not Path(lib).exists():
                        Log.warn(f"LD_PRELOAD library missing: {lib}")
                        continue
                    valid.append(lib)
                current = [s for s in self.env.get("LD_PRELOAD", "").replace(":", " ").split() if s]
                self.env["LD_PRELOAD"] = ":".join(dict.fromkeys([*valid, *current]))
            elif key in ("PATH", "LD_LIBRARY_PATH") and value.startswith(":"):
                if not final:
                    self.env[key] = self.env.get(key, "") + value
            else:
                self.env[key] = value

    def stage_session(self, *, under_gamescope: bool) -> None:
        wl = self.env.get("WAYLAND_DISPLAY")
        backend = str(self.p.get("graphics.gamescope.backend", "wayland"))
        if not wl and (not under_gamescope or backend == "wayland"):
            Log.warn("WAYLAND_DISPLAY is unset -- this engine targets a Wayland session")
        self._drop("DISPLAY")
        self._set("SDL_VIDEODRIVER", "wayland")
        self._set("SDL_VIDEO_DRIVER", "wayland")
        self._set("CLUTTER_BACKEND", "wayland")
        self._set("GDK_BACKEND", "wayland")
        self._set("QT_QPA_PLATFORM", "wayland")
        self._set("XDG_SESSION_TYPE", "wayland")
        self._set("PROTON_ENABLE_WAYLAND", "1")
        self._set("MOZ_ENABLE_WAYLAND", "1")
        self.notes["session"] = "gamescope-wayland" if under_gamescope else "wayland"
        if under_gamescope:
            self._set("ENABLE_GAMESCOPE_WSI", "1")

        out = active_output()
        if out.width and out.height:
            self._set("MASTER_RUNNER_DISPLAY_WIDTH", str(out.width))
            self._set("MASTER_RUNNER_DISPLAY_HEIGHT", str(out.height))
            self._set("MASTER_RUNNER_DISPLAY_REFRESH", str(int(round(out.refresh_hz))))
            self._set("MASTER_RUNNER_DISPLAY_SCALE", str(out.scale))
            self._set("MASTER_RUNNER_DISPLAY_NAME", out.name)

        if bool(self.p.get("input.raw_input", True)):
            self._set("SDL_MOUSE_RELATIVE_MODE_WARP", "0")
            self._set("SDL_JOYSTICK_HIDAPI", "1")

    def stage_audio(self) -> None:
        audio = self.p.sect("audio")
        driver = str(audio.get("driver", "pipewire"))
        if driver != "pipewire":
            self.notes["audio"] = driver
            return
        raw_q = audio.get("quantum", 1024)
        raw_r = audio.get("rate", 48000)
        quantum = int(raw_q) if raw_q is not None else 1024
        rate = int(raw_r) if raw_r is not None else 48000
        if quantum > 0 and rate > 0:
            self._set("PIPEWIRE_LATENCY", f"{quantum}/{rate}")
            self._set("PIPEWIRE_RATE", f"1/{rate}")
            self._set("PULSE_LATENCY_MSEC", str(max(10, round(quantum * 1000 / rate))))
            self.notes["audio"] = f"pipewire {quantum}/{rate}"
        elif rate > 0:
            self._drop("PIPEWIRE_LATENCY", "PULSE_LATENCY_MSEC")
            self._set("PIPEWIRE_RATE", f"1/{rate}")
            self.notes["audio"] = f"pipewire default/{rate}"
        else:
            self._drop("PIPEWIRE_LATENCY", "PIPEWIRE_RATE", "PULSE_LATENCY_MSEC")
            self.notes["audio"] = "pipewire default"
        if audio.get("openal_driver"):
            self._set("ALSOFT_DRIVERS", str(audio["openal_driver"]))

    def stage_input(self) -> None:
        raw = str(self.p.get("input.sdl_gamecontrollerconfig", "") or "").strip()
        candidates: list[Path] = []
        if raw:
            p = Path(expand_str(raw, self.env)).expanduser()
            if p.is_file():
                candidates.append(p)
            else:
                self._set("SDL_GAMECONTROLLERCONFIG", raw)
                return
        candidates += [
            self.paths.game_dir / "gamecontrollerdb.txt",
            XDG_CONFIG_HOME / "gamecontrollerdb.txt",
            Path("/usr/share/gamecontrollerdb/gamecontrollerdb.txt"),
            Path("/usr/share/SDL2/gamecontrollerdb.txt"),
        ]
        for db in candidates:
            if db.is_file():
                self._set("SDL_GAMECONTROLLERCONFIG_FILE", str(db))
                return

    @staticmethod
    def _find_mesa_egl() -> str:
        candidates = (
            Path("/usr/share/glvnd/egl_vendor.d/50_mesa.json"),
            Path("/etc/glvnd/egl_vendor.d/50_mesa.json"),
        )
        for c in candidates:
            if c.is_file():
                return str(c)
        d = Path("/usr/share/glvnd/egl_vendor.d")
        if d.is_dir():
            for p in sorted(d.glob("*mesa*.json")):
                if p.is_file():
                    return str(p)
        return ""

    @staticmethod
    def _find_vaapi_driver(vendor: str) -> str:
        dri_dirs = (Path("/usr/lib/dri"), Path("/usr/lib64/dri"))

        def _has(drv: str) -> bool:
            return any((d / f"{drv}_drv_video.so").is_file() for d in dri_dirs)

        if vendor == "intel":
            if _has("iHD"):
                return "iHD"
            if _has("i965"):
                return "i965"
        elif vendor == "amd":
            if _has("radeonsi"):
                return "radeonsi"
        elif vendor == "nvidia":
            if _has("nvidia"):
                return "nvidia"
            if _has("nouveau"):
                return "nouveau"
        return ""

    @staticmethod
    def _resolve_icds(gpu: Gpu, icd_override: str) -> list[VulkanICD]:
        if not icd_override or icd_override == "auto":
            return gpu.icds(prefer_modern=True)
        all_icds = vulkan_icds()
        if icd_override in ("anv", "intel"):
            return [i for i in all_icds if i.vendor == "intel" and "hasvk" not in i.library.lower()]
        if icd_override == "hasvk":
            return [i for i in all_icds if "hasvk" in i.library.lower()]
        if icd_override == "radv":
            return [i for i in all_icds if "libvulkan_radeon" in i.library.lower()]
        if icd_override == "amdvlk":
            return [i for i in all_icds if "amdvlk" in i.library.lower() or "libvulkan_amdgpu" in i.library.lower()]
        if icd_override == "amd":
            radv = [i for i in all_icds if "libvulkan_radeon" in i.library.lower()]
            return radv or [i for i in all_icds if i.vendor == "amd"]
        if icd_override == "nvidia":
            return [i for i in all_icds if i.vendor == "nvidia"]
        return [
            i for i in all_icds
            if icd_override in i.vendor
            or icd_override in i.manifest.name.lower()
            or icd_override in i.library.lower()
        ]

    def stage_gpu(self, *, under_gamescope: bool) -> None:
        gfx = self.p.sect("graphics")
        mode = str(gfx.get("gpu", "auto")).strip().lower() or "auto"
        devs = [g for g in gpus() if not g.is_software]
        if not devs:
            Log.warn("no display-class PCI device found; leaving GPU env untouched")
            return

        rt = self.p.runtime
        is_wine_rt = rt in ("wine", "proton", "umu")
        wcfg = self.p.sect("runtime", "wine")
        needs_vulkan = (not is_wine_rt) or bool(wcfg.get("dxvk", True)) or bool(wcfg.get("vkd3d", True))

        gpu = profile_gpu(self.p, under_gamescope=under_gamescope)
        if gpu is None:
            Log.warn(f"graphics.gpu={mode!r} matched no device; falling back to auto")
            gpu = select_gpu("primary" if under_gamescope else "auto")
        if gpu is None:
            return

        icd_override = str(gfx.get("vulkan_icd", "auto") or "auto").strip().lower()
        icds = self._resolve_icds(gpu, icd_override)
        using_cached_nv_vk = False

        def _can_cache_nvidia_vk(dev: Gpu) -> bool:
            if not dev.is_nvidia or dev.driver not in ("nvidia", "nvidia-drm", "nvidia_drm"):
                return False
            if icd_override not in ("auto", "nvidia"):
                return False
            has_vk_src = (
                any(i.vendor == "nvidia" for i in inactive_vulkan_icds())
                or nvidia_vulkan_library_present()
            )
            has_egl_src = (
                find_nvidia_egl_manifest() is not None
                or any("nvidia" in p.name.lower() for p in inactive_egl_vendors())
                or nvidia_egl_library_present()
            )
            return has_vk_src and has_egl_src

        if needs_vulkan and not icds:
            if _can_cache_nvidia_vk(gpu):
                using_cached_nv_vk = True
                self.needs_nvidia_vk_cache = True
                self.nvidia_vk_manifest = cached_nvidia_vulkan_manifest()
            else:
                inactive = [i for i in inactive_vulkan_icds() if i.vendor == gpu.vendor]
                hint = (
                    f" (disabled manifest: {', '.join(str(i.manifest) for i in inactive)})"
                    if inactive else ""
                )
                if mode == "auto" and icd_override == "auto" and not under_gamescope:
                    fallback = next(
                        (d for d in devs if d is not gpu and (d.icds(prefer_modern=True) or _can_cache_nvidia_vk(d))),
                        None,
                    )
                    if fallback is not None:
                        Log.warn(
                            f"GPU {gpu.describe()} has no active Vulkan ICD{hint}; "
                            f"falling back to {fallback.describe()}"
                        )
                        gpu = fallback
                        icds = gpu.icds(prefer_modern=True)
                        if not icds and _can_cache_nvidia_vk(gpu):
                            using_cached_nv_vk = True
                            self.needs_nvidia_vk_cache = True
                            self.nvidia_vk_manifest = cached_nvidia_vulkan_manifest()
                    else:
                        Log.warn(
                            f"no Vulkan ICD manifest matched vendor {gpu.vendor!r}{hint} -- "
                            "leaving loader discovery untouched"
                        )
                elif is_wine_rt:
                    raise ConfigError(
                        f"[{self.p.pid}] selected GPU {gpu.describe()} has no active Vulkan ICD{hint}; "
                        "restore its Vulkan ICD, choose another --gpu, or set dxvk=false and vkd3d=false for WineD3D"
                    )
                else:
                    Log.warn(
                        f"no Vulkan ICD manifest matched vendor {gpu.vendor!r} "
                        f"(override={icd_override!r}){hint} -- leaving loader discovery untouched"
                    )

        self.gpu = gpu
        hybrid = len(devs) > 1
        Log.info(f"GPU: {gpu.describe()}")
        self.notes["gpu"] = gpu.describe()

        # --- Vulkan driver resolution -------------------------------------
        self._drop(
            "VK_DRIVER_FILES", "MESA_VK_DEVICE_SELECT",
            "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE",
            "DXVK_FILTER_DEVICE_NAME", "VKD3D_FILTER_DEVICE_NAME",
            "DXVK_FILTER_DEVICE_UUID",
        )
        if needs_vulkan:
            if icds:
                self._set("VK_DRIVER_FILES", ":".join(str(i.manifest) for i in icds))
                self.notes["vulkan"] = ", ".join(sorted({i.library for i in icds}))
            elif using_cached_nv_vk and self.nvidia_vk_manifest is not None:
                self._set("VK_DRIVER_FILES", str(self.nvidia_vk_manifest))
                inactive_nv = [i.library for i in inactive_vulkan_icds() if i.vendor == "nvidia"]
                lib_label = ", ".join(sorted(set(inactive_nv))) if inactive_nv else "libGLX_nvidia.so.0"
                self.notes["vulkan"] = f"{lib_label} (user-cached)"
            if hybrid:
                self._set("MESA_VK_DEVICE_SELECT", gpu.vk_device_select)
                self._set("MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE", "1")
                if icds or using_cached_nv_vk:
                    vk_name = gpu.vulkan_name
                    vk_uuid = gpu.device_uuid
                    if not vk_name or not vk_uuid:
                        res_name, res_uuid = resolve_gpu_vulkan_info(gpu)
                        vk_name = vk_name or res_name
                        vk_uuid = vk_uuid or res_uuid
                    if vk_name:
                        self._set("DXVK_FILTER_DEVICE_NAME", vk_name)
                        self._set("VKD3D_FILTER_DEVICE_NAME", vk_name)
                    if vk_uuid:
                        self._set("DXVK_FILTER_DEVICE_UUID", vk_uuid)
        else:
            self.notes["vulkan"] = "disabled (WineD3D/OpenGL)"

        # --- vendor specifics ---------------------------------------------
        self._drop(
            "__NV_PRIME_RENDER_OFFLOAD", "__GLX_VENDOR_LIBRARY_NAME",
            "__VK_LAYER_NV_optimus", "DRI_PRIME", "MESA_LOADER_DRIVER_OVERRIDE",
            "AMD_VULKAN_ICD", "__NV_PRIME_RENDER_OFFLOAD_PROVIDER",
            "__EGL_VENDOR_LIBRARY_FILENAMES", "DISABLE_LAYER_NV_OPTIMUS_1",
            "DISABLE_LAYER_NV_PRESENT_1", "PROTON_HIDE_NVIDIA_GPU",
            "LIBVA_DRIVER_NAME", "VDPAU_DRIVER", "__GL_MaxFramesAllowed",
            "__GL_SYNC_TO_VBLANK", "vblank_mode", "MESA_VK_WSI_PRESENT_MODE",
        )
        va_drv = self._find_vaapi_driver(gpu.vendor)
        if va_drv:
            self._set("LIBVA_DRIVER_NAME", va_drv)
        has_nvidia = any(g.is_nvidia for g in devs)
        match gpu.vendor:
            case "nvidia":
                if hybrid:
                    # PRIME render offload for Vulkan + GLX + Wayland GLVND EGL.
                    # DRI_PRIME is Mesa-only and deliberately NOT set.
                    self._set("__NV_PRIME_RENDER_OFFLOAD", "1")
                    self._set("__GLX_VENDOR_LIBRARY_NAME", "nvidia")
                    self._set("__VK_LAYER_NV_optimus", "NVIDIA_only")
                nv_egl = find_nvidia_egl_manifest()
                if nv_egl is not None:
                    if hybrid:
                        self.nvidia_egl_manifest = nv_egl
                        self._set("__EGL_VENDOR_LIBRARY_FILENAMES", str(nv_egl))
                elif any("nvidia" in p.name.lower() for p in inactive_egl_vendors()) or nvidia_egl_library_present():
                    # libGLX_nvidia Vulkan ICD also requires an active GLVND EGL
                    # vendor manifest during loader negotiation even on single-GPU.
                    if hybrid or using_cached_nv_vk:
                        self.needs_nvidia_egl_cache = True
                        self.nvidia_egl_manifest = cached_nvidia_egl_manifest()
                        self._set("__EGL_VENDOR_LIBRARY_FILENAMES", str(self.nvidia_egl_manifest))
                self._set("__GL_THREADED_OPTIMIZATIONS",
                          "1" if gfx.get("gl_threaded", True) else "0")
                if bool(gfx.get("low_latency", False)):
                    self._set("__GL_MaxFramesAllowed", "1")
                self._set("__GL_SHADER_DISK_CACHE", "1")
                self._set("__GL_SHADER_DISK_CACHE_SKIP_CLEANUP", "1")
                self._set("NVD_BACKEND", "direct")
                if str(gfx.get("vsync", "default")) == "off":
                    self._set("__GL_SYNC_TO_VBLANK", "0")
                elif str(gfx.get("vsync", "default")) == "on":
                    self._set("__GL_SYNC_TO_VBLANK", "1")
            case "amd":
                if icd_override != "amdvlk" and any("amdvlk" in i.library for i in vulkan_icds()):
                    self._set("AMD_VULKAN_ICD", "RADV")
                if hybrid:
                    self._set("DRI_PRIME", gpu.dri_prime)
                self._set("mesa_glthread",
                          "true" if gfx.get("gl_threaded", True) else "false")
                perftest = str(self.p.get("graphics.radv_perftest", "") or "")
                if perftest:
                    self._set("RADV_PERFTEST", perftest)
                if has_nvidia:
                    self._set("__NV_PRIME_RENDER_OFFLOAD", "0")
                    self._set("DISABLE_LAYER_NV_OPTIMUS_1", "1")
                    self._set("DISABLE_LAYER_NV_PRESENT_1", "1")
                    self._set("PROTON_HIDE_NVIDIA_GPU", "1")
                    mesa_egl = self._find_mesa_egl()
                    if mesa_egl:
                        self._set("__EGL_VENDOR_LIBRARY_FILENAMES", mesa_egl)
            case "intel":
                self._set("mesa_glthread",
                          "true" if gfx.get("gl_threaded", True) else "false")
                if hybrid:
                    self._set("DRI_PRIME", gpu.dri_prime)
                if has_nvidia:
                    self._set("__NV_PRIME_RENDER_OFFLOAD", "0")
                    self._set("DISABLE_LAYER_NV_OPTIMUS_1", "1")
                    self._set("DISABLE_LAYER_NV_PRESENT_1", "1")
                    self._set("PROTON_HIDE_NVIDIA_GPU", "1")
                    mesa_egl = self._find_mesa_egl()
                    if mesa_egl:
                        self._set("__EGL_VENDOR_LIBRARY_FILENAMES", mesa_egl)
            case _:
                if hybrid:
                    self._set("DRI_PRIME", gpu.dri_prime)
                if has_nvidia:
                    self._set("__NV_PRIME_RENDER_OFFLOAD", "0")
                    self._set("DISABLE_LAYER_NV_OPTIMUS_1", "1")
                    self._set("DISABLE_LAYER_NV_PRESENT_1", "1")
                    self._set("PROTON_HIDE_NVIDIA_GPU", "1")
                    mesa_egl = self._find_mesa_egl()
                    if mesa_egl:
                        self._set("__EGL_VENDOR_LIBRARY_FILENAMES", mesa_egl)

        if bool(gfx.get("hdr", False)):
            self._set("DXVK_HDR", "1")
            self._set("ENABLE_HDR_WSI", "1")
            self._set("PROTON_ENABLE_HDR", "1")
            if not under_gamescope:
                Log.warn(
                    "graphics.hdr is on but gamescope is disabled -- HDR metadata "
                    "will only reach the display if the compositor implements "
                    "the colour-management-v1 protocol for this client"
                )

        match str(gfx.get("vsync", "default")):
            case "off":
                self._set("vblank_mode", "0")
                self._set("MESA_VK_WSI_PRESENT_MODE", "immediate")
            case "on":
                self._set("vblank_mode", "3")
                self._set("MESA_VK_WSI_PRESENT_MODE", "fifo")
            case "mailbox":
                self._set("vblank_mode", "0")
                self._set("MESA_VK_WSI_PRESENT_MODE", "mailbox")

    def stage_shader_cache(self) -> None:
        if not bool(self.p.get("graphics.shader_cache", True)):
            self._set("MESA_SHADER_CACHE_DISABLE", "true")
            self._set("__GL_SHADER_DISK_CACHE", "0")
            return
        size_gb = int(self.p.get("graphics.shader_cache_size_gb", 12) or 12)
        base = CACHE_DIR / "shaders" / self.p.pid
        self._set("MESA_SHADER_CACHE_DIR", str(self._plan_cache(base / "mesa")))
        self._set("MESA_SHADER_CACHE_MAX_SIZE", f"{size_gb}G")
        self._set("__GL_SHADER_DISK_CACHE_PATH", str(self._plan_cache(base / "nvidia")))
        self._set("__GL_SHADER_DISK_CACHE_SIZE", str(size_gb * (1 << 30)))
        self._set("DXVK_STATE_CACHE_PATH", str(self._plan_cache(base / "dxvk")))
        self._set("VKD3D_SHADER_CACHE_PATH", str(self._plan_cache(base / "vkd3d")))

    @staticmethod
    def _merge_dxvk_config(base_cfg: str, over_cfg: str) -> str:
        """Merge semicolon-delimited DXVK_CONFIG entries with `over_cfg` taking precedence."""
        merged: dict[str, str] = {}
        order: list[str] = []
        for source in (base_cfg, over_cfg):
            for chunk in source.split(";"):
                tok = chunk.strip()
                if not tok:
                    continue
                if "=" in tok:
                    k, _, v = tok.partition("=")
                    key = k.strip()
                    if key not in merged:
                        order.append(key)
                    merged[key] = f"{key} = {v.strip()}"
                else:
                    if tok not in merged:
                        order.append(tok)
                    merged[tok] = tok
        return "; ".join(merged[k] for k in order)

    def stage_wine(self, *, under_gamescope: bool) -> None:
        rt = str(self.p.get("runtime.type", "native"))
        if rt not in ("wine", "proton", "umu"):
            return
        wcfg = self.p.sect("runtime", "wine")
        umu = self.p.sect("runtime", "umu")
        wine_bin = str(wcfg.get("wine_binary") or "wine")
        umu_launcher = "umu-run" if wine_bin == "wine" else wine_bin

        # ---- Proton vs UMU resolution ------------------------------------
        if rt == "umu":
            self.use_umu = True
        elif rt == "proton":
            policy = str(umu.get("use_umu", "auto") or "auto").strip().lower()
            if policy == "always":
                self.use_umu = True
            elif policy == "never":
                self.use_umu = False
            else:
                self.use_umu = have(umu_launcher)
        else:
            self.use_umu = False

        proton_spec = str(umu.get("proton") or "GE-Proton").strip()
        if rt in ("proton", "umu"):
            if self.use_umu:
                if not have(umu_launcher):
                    raise ConfigError(f"[{self.p.pid}] {umu_launcher} is required for {rt}")
                self.proton_build = resolve_proton_build(proton_spec)
            else:
                self.proton_build = resolve_proton_build(proton_spec)
                if self.proton_build is None:
                    raise ConfigError(
                        f"[{self.p.pid}] Proton build {proton_spec!r} not found "
                        "(install GE-Proton/Proton or umu-launcher)"
                    )

        prefix = WinePrefix(
            self.paths.prefix_dir,
            umu_launcher if self.use_umu else wine_bin,
            str(wcfg.get("arch", "win64")),
        )
        self.prefix = prefix

        if bad_fs := is_disallowed_fs(prefix.path):
            Log.warn(f"Wine/Proton prefix {prefix.path} is on {bad_fs!r}; POSIX symlinks are unsupported")
        if rt in ("proton", "umu") and prefix.is_wine_only_prefix():
            raise ConfigError(
                f"[{self.p.pid}] {prefix.path} is an existing standalone Wine prefix; "
                "refusing to upgrade it in place with Proton/UMU -- set a separate prefix_dir"
            )

        # ---- Wayland driver availability ---------------------------------
        self.wine_wayland_ok = is_winewayland_available(
            wine_bin,
            proton_build=self.proton_build if rt in ("proton", "umu") else None,
        )
        if not self.wine_wayland_ok:
            raise ConfigError(
                f"[{self.p.pid}] selected Wine/Proton build does not ship winewayland.drv"
            )
        if rt == "wine" and not under_gamescope and not self.env.get("WAYLAND_DISPLAY"):
            raise ConfigError(f"[{self.p.pid}] native Wine Wayland requested without WAYLAND_DISPLAY")

        # ---- Prefix / compatdata contract --------------------------------
        if rt == "wine":
            self._set("WINEPREFIX", str(prefix.pfx))
            self._set("WINEARCH", prefix.arch)
            self.notes["wine display"] = "Wayland"
        elif self.use_umu:
            self._set("WINEPREFIX", str(prefix.path))
            self._set("WINEARCH", "win64")
            self.notes["wine display"] = "UMU/Proton (Wayland)"
        else:
            # Direct Proton owns `<STEAM_COMPAT_DATA_PATH>/pfx`; drop raw WINEPREFIX.
            self._drop("WINEPREFIX")
            self._set("STEAM_COMPAT_DATA_PATH", str(prefix.path))
            self.steam_client_dir = find_steam_client_dir()
            self._set("STEAM_COMPAT_CLIENT_INSTALL_PATH", str(self.steam_client_dir))
            self._set("STEAM_COMPAT_INSTALL_PATH", str(self.paths.root))
            self._set("WINEARCH", "win64")
            self.notes["wine display"] = f"Proton ({self.proton_build.name}, Wayland)" if self.proton_build else "Proton (Wayland)"

        debug = str(wcfg.get("debug", "-all"))
        self._set("WINEDEBUG", debug)
        if debug in ("-all", ""):
            self._set("DXVK_LOG_LEVEL", "none")
            self._set("VKD3D_DEBUG", "none")
            self._set("WINEDLLOVERRIDES_LOGLEVEL", "0")
        elif "+all" in debug or "debug" in debug:
            self._set("DXVK_LOG_LEVEL", "debug")
            self._set("VKD3D_DEBUG", "warn")
        else:
            self._set("DXVK_LOG_LEVEL", "warn")

        if bool(wcfg.get("large_address_aware", True)):
            self._set("WINE_LARGE_ADDRESS_AWARE", "1")
        self._set("WINE_SKIP_GECKO_INSTALLATION", "1")
        self._set("WINE_SKIP_MONO_INSTALLATION", "1")

        # ---- DPI resolution (applied during live Wine prefix prep) -------
        dpi_raw = wcfg.get("dpi", 0)
        if isinstance(dpi_raw, str) and dpi_raw.strip().lower() == "auto":
            self.resolved_dpi = max(96, int(round(96 * active_output().scale)))
        else:
            self.resolved_dpi = int(dpi_raw or 0)

        # ---- synchronisation primitive selection -------------------------
        mode = enum_or(SyncMode, wcfg.get("sync_mode", "auto"), SyncMode.AUTO)
        if mode is SyncMode.AUTO:
            mode = SyncMode.NTSYNC if ntsync_available() else SyncMode.FSYNC
        self._drop(
            "WINENTSYNC", "WINEFSYNC", "WINEESYNC",
            "PROTON_USE_NTSYNC", "PROTON_NO_NTSYNC",
            "PROTON_NO_FSYNC", "PROTON_NO_ESYNC",
        )
        match mode:
            case SyncMode.NTSYNC:
                if not ntsync_available():
                    Log.warn(
                        "sync_mode=ntsync but /dev/ntsync is absent -- load it with "
                        "`sudo modprobe ntsync` (kernel >= 6.14) or use fsync"
                    )
                # Leave PROTON_NO_FSYNC / PROTON_NO_ESYNC unset so Proton builds
                # without ntsync support fall back cleanly to fsync instead of server sync.
                self._set("WINENTSYNC", "1")
                self._set("PROTON_USE_NTSYNC", "1")
            case SyncMode.FSYNC:
                self._set("WINEFSYNC", "1")
                self._set("PROTON_NO_NTSYNC", "1")
                self._set("PROTON_NO_FSYNC", "0")
                self._set("PROTON_NO_ESYNC", "1")
            case SyncMode.ESYNC:
                self._set("WINEESYNC", "1")
                self._set("PROTON_NO_NTSYNC", "1")
                self._set("PROTON_NO_ESYNC", "0")
                self._set("PROTON_NO_FSYNC", "1")
                soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
                if soft < 500_000:
                    Log.warn(
                        f"esync with RLIMIT_NOFILE={soft} will hit `eventfd: "
                        "Too many open files` in heavy titles"
                    )
            case SyncMode.SERVER:
                self._set("PROTON_NO_NTSYNC", "1")
                self._set("PROTON_NO_FSYNC", "1")
                self._set("PROTON_NO_ESYNC", "1")
        self.notes["sync"] = str(mode)

        # ---- DXVK / VKD3D / NVAPI intent ---------------------------------
        want_dxvk = bool(wcfg.get("dxvk", True))
        want_vkd3d = bool(wcfg.get("vkd3d", True))
        nvapi_raw = wcfg.get("dxvk_nvapi", False)
        nvapi_auto = isinstance(nvapi_raw, str) and nvapi_raw.strip().lower() == "auto"
        nvapi_requested = nvapi_auto or bool(nvapi_raw)
        nvidia_active = bool(self.gpu and self.gpu.is_nvidia)
        nvapi_eligible = nvapi_requested and nvidia_active and (want_dxvk or want_vkd3d or not nvapi_auto)

        nvapi_active = nvapi_eligible
        if nvapi_eligible and nvapi_auto and rt == "wine":
            arch_tag = "x32" if prefix.arch == "win32" else "x64"
            if _find_translator_dir("dxvk-nvapi", arch_tag) is None:
                nvapi_active = False

        self.want_dxvk = want_dxvk
        self.want_vkd3d = want_vkd3d
        self.want_nvapi = ("auto" if nvapi_auto else True) if nvapi_active else False
        self.want_dlss = ("auto" if nvapi_auto else True) if nvapi_active else False

        # ---- DLL overrides (parsed, merged, grouped) ---------------------
        overrides: dict[str, str] = {}
        inherited = self.env.get("WINEDLLOVERRIDES", "")
        for chunk in inherited.split(";"):
            if "=" in chunk:
                lhs, _, rhs = chunk.partition("=")
                mode_v = rhs.strip()
                for dll_k in lhs.split(","):
                    if dll_k.strip():
                        overrides[dll_k.strip()] = mode_v
        if bool(wcfg.get("disable_menubuilder", True)):
            overrides["winemenubuilder.exe"] = ""
        dxvk_dlls = ("dxgi", "d3d11", "d3d9", "d3d10core", "d3d8")
        vkd3d_dlls = ("d3d12", "d3d12core")
        if want_dxvk:
            for dll in dxvk_dlls:
                overrides.setdefault(dll, "n,b")
        else:
            for dll in dxvk_dlls:
                overrides[dll] = "b"
        if want_vkd3d:
            for dll in vkd3d_dlls:
                overrides.setdefault(dll, "n,b")
        else:
            for dll in vkd3d_dlls:
                overrides[dll] = "b"
        declared = wcfg.get("dll_overrides")
        if isinstance(declared, Mapping):
            for k, v in declared.items():
                k_str, v_str = str(k), str(v)
                if k_str in (*dxvk_dlls, *vkd3d_dlls) and v_str == "n":
                    v_str = "n,b"
                overrides[k_str] = v_str
        if not want_dxvk:
            overrides.update({dll: "b" for dll in dxvk_dlls})
        if not want_vkd3d:
            overrides.update({dll: "b" for dll in vkd3d_dlls})
        if nvapi_active:
            overrides.update({"nvapi": "n", "nvapi64": "n", "nvml": "n", "nvofapi64": "n"})
        if overrides:
            buckets: dict[str, list[str]] = {}
            for dll, val in overrides.items():
                norm = val.replace(" ", "").replace("builtin", "b").replace("native", "n").replace("disabled", "")
                if norm == "d":
                    norm = ""
                buckets.setdefault(norm, []).append(dll)
            self._set(
                "WINEDLLOVERRIDES",
                ";".join(f"{','.join(sorted(dlls))}={m}" for m, dlls in sorted(buckets.items())),
            )

        # ---- DXVK / VKD3D / NVAPI environment ----------------------------
        self._set("PROTON_DXVK_D3D8", "1" if want_dxvk else "0")
        if not want_dxvk:
            self._set("PROTON_USE_WINED3D", "1")
        else:
            self._drop("PROTON_USE_WINED3D")
            merged_dxvk = self._merge_dxvk_config(
                str(wcfg.get("dxvk_config", "") or ""),
                self._resolved_profile_env.get("DXVK_CONFIG", self.env.get("DXVK_CONFIG", "")),
            )
            if merged_dxvk:
                self._set("DXVK_CONFIG", merged_dxvk)
        if want_vkd3d:
            cfg_tokens = [t.strip() for t in str(wcfg.get("vkd3d_config", "")).split(",") if t.strip()]
            cfg_tokens += [t.strip() for t in self.env.get("VKD3D_CONFIG", "").split(",") if t.strip()]
            if bool(self.p.get("graphics.raytracing", False)):
                cfg_tokens += ["dxr", "dxr11"]
            if cfg_tokens:
                self._set("VKD3D_CONFIG", ",".join(dict.fromkeys(cfg_tokens)))

        self._drop(
            "DXVK_ENABLE_NVAPI", "DXVK_NVAPIHACK",
            "PROTON_ENABLE_NVAPI", "PROTON_DISABLE_NVAPI",
            "PROTON_ENABLE_NGX_UPDATER", "DXVK_NVAPI_DRS_NGX_DLSS_SR_OVERRIDE",
        )
        if nvapi_active:
            self._set("DXVK_ENABLE_NVAPI", "1")
            self._set("DXVK_NVAPIHACK", "0")
            self._set("PROTON_ENABLE_NVAPI", "1")
            self._set("PROTON_HIDE_NVIDIA_GPU", "0")
            if rt in ("proton", "umu"):
                self._set("PROTON_ENABLE_NGX_UPDATER", "1")
        elif nvapi_requested and not nvidia_active:
            Log.debug("dxvk_nvapi requested but active GPU is not NVIDIA -- skipping NVAPI")
            self._set("PROTON_HIDE_NVIDIA_GPU", "1")
            if rt in ("proton", "umu"):
                self._set("PROTON_DISABLE_NVAPI", "1")
        elif rt in ("proton", "umu") and nvidia_active:
            self._set("PROTON_DISABLE_NVAPI", "1")

        if bool(wcfg.get("hide_wine", False)):
            self._set("WINE_HIDE_VERSION", "1")

        # ---- Proton / UMU metadata ---------------------------------------
        if rt in ("proton", "umu"):
            game_id = str(umu.get("game_id") or f"umu-{self.p.pid}")
            self._set("GAMEID", game_id)
            self._set("STORE", str(umu.get("store") or "none"))
            self._set("PROTON_VERB", str(umu.get("verb") or "waitforexitandrun"))
            if not bool(umu.get("protonfixes", True)):
                self._set("PROTONFIXES_DISABLE", "1")
            if self.use_umu:
                self.env.setdefault("UMU_FOLDERS_PATH", str(XDG_DATA_HOME))
                if self.env.get("LC_ALL"):
                    self.env.setdefault("HOST_LC_ALL", self.env["LC_ALL"])
                if proton_spec:
                    self._set("PROTONPATH", str(self.proton_build.path) if self.proton_build else proton_spec)
                if Log.level >= Verbosity.VERBOSE or "+all" in debug:
                    self._set("UMU_LOG", "debug")
                elif debug == "":
                    self._set("UMU_LOG", "warning")
                else:
                    self._set("UMU_LOG", "1")

    def stage_overlays(self, *, under_gamescope: bool) -> None:
        perf = self.p.sect("performance")
        fps = int(perf.get("fps_limit", 0) or 0)
        mangohud = bool(perf.get("mangohud", False))
        mangoapp = under_gamescope and bool(
            self.p.get("graphics.gamescope.mangoapp", True)
        ) and have("mangoapp")
        preset = str(perf.get("mangohud_preset", "") or "")

        is_wine_rt = self.p.runtime in ("wine", "proton", "umu")
        want_dxvk = bool(self.p.get("runtime.wine.dxvk", True)) if is_wine_rt else False
        want_vkd3d = bool(self.p.get("runtime.wine.vkd3d", True)) if is_wine_rt else False
        uses_vk_translator = is_wine_rt and (want_dxvk or want_vkd3d)
        is_wined3d = is_wine_rt and not want_dxvk and not want_vkd3d

        if mangohud and mangoapp:
            self._drop("MANGOHUD", "MANGOHUD_CONFIG")
            if preset:
                self._set("MANGOHUD_PRESET", preset)
        elif mangohud:
            self._set("MANGOHUD", "1")
            if preset:
                self._set("MANGOHUD_PRESET", preset)
            bits = [f"fps_limit={fps}"] if (fps > 0 and not uses_vk_translator) else []
            if bits:
                self._set("MANGOHUD_CONFIG", ",".join(bits))
            else:
                self._drop("MANGOHUD_CONFIG")
        elif (fps > 0 and not under_gamescope and (self.p.runtime == "native" or is_wined3d)
              and have("mangohud")):
            self._set("MANGOHUD", "1")
            self._set("MANGOHUD_CONFIG", f"fps_limit={fps},no_display")
        else:
            self._drop("MANGOHUD", "MANGOHUD_CONFIG")

        dxvk_cfg_low = self.env.get("DXVK_CONFIG", "").lower()
        has_dxvk_cfg_cap = "maxframerate" in dxvk_cfg_low
        if fps > 0 and want_dxvk and not has_dxvk_cfg_cap:
            self._set("DXVK_FRAME_RATE", str(fps))
        else:
            self._drop("DXVK_FRAME_RATE")
        if fps > 0 and want_vkd3d:
            self._set("VKD3D_FRAME_RATE", str(fps))
        else:
            self._drop("VKD3D_FRAME_RATE")

        game_id = self.env.get("GAMEID", self.p.pid)
        self.env.setdefault("SteamGameId", game_id)
        if game_id.isdigit():
            self.env.setdefault("SteamAppId", game_id)
        elif game_id.startswith("umu-") and game_id[4:].isdigit():
            self.env.setdefault("SteamAppId", game_id[4:])
        else:
            self.env.setdefault("SteamAppId", "0")

        self._set("MASTER_RUNNER_PROFILE", self.p.pid)
        self._set("MASTER_RUNNER_VERSION", ENGINE_VERSION)
        self._set("MASTER_RUNNER_GAME_DIR", str(self.paths.game_dir))
        self._set("MASTER_RUNNER_ROOT", str(self.paths.root))
        self._set("MASTER_RUNNER_GAME_ROOT", str(self.paths.root))
        self._set("MASTER_RUNNER_CONFIG_ROOT", str(self.config_root))
        self._set("MASTER_RUNNER_DIR", str(SELF_PATH.parent))
        self._set("MASTER_RUNNER_LIB_DIR", str(SELF_PATH.parent / "lib"))
        if is_wine_rt and self.paths.prefix_dir:
            self._set("MASTER_RUNNER_PREFIX_DIR", str(self.paths.prefix_dir))
        self._set("MASTER_RUNNER_UNDER_GAMESCOPE", "1" if under_gamescope else "0")

    def stage_runtime_shims(self) -> None:
        if not bool(self.p.get("runner.enable_io_shim", True)):
            return
        # Mono inode shimming is strictly for native Linux Mono/FNA/Unity titles.
        mono_game = self.p.runtime in ("native", "script") and self._is_mono_game()
        readonly_assets = bool(self.p.get("runner.shim_readonly_assets", False))
        self.shim_needed = mono_game or (self.paths.uses_dwarfs and readonly_assets)
        if not self.shim_needed:
            return
        if mono_game:
            self._set("MASTER_RUNNER_SHIM_MONO_INODES", "1")
        if readonly_assets:
            self._set("MASTER_RUNNER_SHIM_READONLY_ASSETS", "1")
        if RUNNER_SHIM_SRC.is_file() or RUNNER_SHIM_BIN.is_file():
            self.shim_path = RUNNER_SHIM_BIN
            cur = self.env.get("LD_PRELOAD", "")
            if str(RUNNER_SHIM_BIN) not in cur.split(":"):
                self.env["LD_PRELOAD"] = f"{RUNNER_SHIM_BIN}:{cur}" if cur else str(RUNNER_SHIM_BIN)
                Log.debug(f"planned runner shim: {RUNNER_SHIM_BIN.name}")

    def _is_mono_game(self) -> bool:
        root = self.paths.root
        if (root / "mscorlib.dll").is_file() or (root / "FNA.dll").is_file():
            return True
        with suppress(OSError):
            if any(root.glob("*_Data/Managed/mscorlib.dll")):
                return True
            for depth in (0, 1, 2):
                pat = ("/".join(["*"] * depth) + "/libmono*.so*") if depth else "libmono*.so*"
                if any(root.glob(pat)):
                    return True
        tree = self.paths.game_dir / "files" / "dwarfs-tree"
        if tree.is_file():
            with suppress(OSError):
                content = tree.read_text(encoding="utf-8", errors="ignore")
                if any(marker in content for marker in ("mscorlib.dll", "FNA.dll", "libmono")):
                    return True
        return False

    def build(self, *, under_gamescope: bool) -> dict[str, str]:
        self.stage_profile_env()
        self.stage_runtime_shims()
        self.stage_session(under_gamescope=under_gamescope)
        self.stage_audio()
        self.stage_input()
        self.stage_gpu(under_gamescope=under_gamescope)
        self.stage_shader_cache()
        self.stage_wine(under_gamescope=under_gamescope)
        self.stage_overlays(under_gamescope=under_gamescope)
        self.stage_profile_env(final=True)
        return dict(self.env)

# ==============================================================================
# SECTION 12 -- Command pipeline construction
#
# Layer order, outermost first:
#   systemd-run --scope        (cgroup v2 delegation, resource limits)
#     bwrap                    (filesystem/network isolation)
#       gamemoderun            (governor, GPU perf level, nice, ioprio)
#         gamescope            (micro-compositor; owns scaling + frame pacing)
#           mangohud           (only when gamescope is NOT used)
#             taskset          (CPU affinity)
#               wine/umu/native
# ==============================================================================
def _int0(v: Any) -> int:
    with suppress(TypeError, ValueError):
        return int(v)
    return 0


def _parse_cpu_ranges(spec: str, online: Sequence[int]) -> list[int]:
    out: list[int] = []
    allowed = set(online)
    for chunk in spec.replace(" ", "").split(","):
        if not chunk:
            continue
        if "-" in chunk:
            a, _, b = chunk.partition("-")
            with suppress(ValueError):
                lo, hi = int(a), int(b)
                out.extend(cpu for cpu in online if lo <= cpu <= hi)
        else:
            with suppress(ValueError):
                out.append(int(chunk))
    return [c for c in dict.fromkeys(out) if c in allowed]


def parse_affinity(spec: str) -> list[int]:
    """Parse `0-7,16-23`, `pcores` or `smt-off` into a CPU list."""
    spec = spec.strip().lower()
    if not spec:
        return []
    online = sorted(os.sched_getaffinity(0))
    if spec == "pcores":
        # Intel hybrid kernels expose the exact P-core mask via /sys/devices/cpu_core/cpus.
        pcore_mask = read_first_line("/sys/devices/cpu_core/cpus")
        if pcore_mask:
            parsed = _parse_cpu_ranges(pcore_mask, online)
            if parsed:
                return parsed
        # Vendor-neutral fallback: highest cpuinfo_max_freq group.
        freqs: dict[int, int] = {}
        for cpu in online:
            f = read_int(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/cpuinfo_max_freq")
            if f:
                freqs[cpu] = f
        if not freqs:
            return online
        top = max(freqs.values())
        return [c for c in online if freqs.get(c, 0) >= top * 0.95] or online
    if spec == "smt-off":
        keep: list[int] = []
        seen: set[str] = set()
        for cpu in online:
            sib = read_first_line(
                f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"
            )
            key = sib or str(cpu)
            if key not in seen:
                seen.add(key)
                keep.append(cpu)
        return keep or online
    return _parse_cpu_ranges(spec, online)


class ConfigPatcher:
    """Dynamic declarative configuration patcher for game settings files.

    Eliminates the need for per-game pre-launch scripts. Allows profiles to
    declaratively patch JSON, INI, and Key-Value configuration files before
    launch, injecting dynamic screen geometry, display modes, and GPU bindings.
    """

    @staticmethod
    def apply(
        prof: Profile,
        paths: GamePaths,
        *,
        env: Mapping[str, str],
        under_gamescope: bool = False,
        use_umu: bool = False,
        selected_gpu: Gpu | None = None,
        dry_run: bool = False,
    ) -> None:
        patches = prof.get("config_patches")
        if not patches or not isinstance(patches, list):
            return

        out = active_output()
        outw = int(env.get("MASTER_RUNNER_DISPLAY_WIDTH") or out.width or 1920)
        outh = int(env.get("MASTER_RUNNER_DISPLAY_HEIGHT") or out.height or 1080)
        r = int(env.get("MASTER_RUNNER_DISPLAY_REFRESH") or round(out.refresh_hz) or 60)
        if under_gamescope:
            gs = prof.sect("graphics", "gamescope")
            gs_outw = _int0(gs.get("output_width")) or outw
            gs_outh = _int0(gs.get("output_height")) or outh
            w = min(_int0(gs.get("width")) or gs_outw, gs_outw)
            h = min(_int0(gs.get("height")) or gs_outh, gs_outh)
            r = _int0(gs.get("refresh_rate")) or r
        else:
            w, h = outw, outh
        selected = selected_gpu or profile_gpu(prof, under_gamescope=under_gamescope)
        gpu = str(env.get("DXVK_FILTER_DEVICE_NAME") or env.get("VKD3D_FILTER_DEVICE_NAME")
                  or (selected.vulkan_name or selected.model if selected else "Unknown GPU"))

        mode_wayland = "Borderless" if under_gamescope else "Window"
        mode_wayland_lower = mode_wayland.lower()
        rt = prof.runtime
        is_wine = rt in ("wine", "proton", "umu")
        pfx_root = (
            WinePrefix(paths.prefix_dir).pfx_for_runtime(rt, uses_umu=use_umu)
            if is_wine else Path("")
        )

        context: dict[str, str] = {
            "width": str(w),
            "height": str(h),
            "refresh": str(r),
            "display_mode": mode_wayland,
            "display_mode_lower": mode_wayland_lower,
            "gpu_name": gpu,
            "game_dir": str(paths.game_dir),
            "root_dir": str(paths.root),
            "prefix_dir": str(pfx_root if is_wine else ""),
            "user": "steamuser" if (rt == "proton" and not use_umu) else (os.environ.get("USER") or HOME.name),
        }

        for patch in patches:
            if not isinstance(patch, Mapping):
                continue
            ConfigPatcher._apply_one(
                patch, paths, context,
                runtime=rt, use_umu=use_umu, dry_run=dry_run,
            )

    @staticmethod
    def _resolve_targets(
        pattern: str,
        paths: GamePaths,
        *,
        runtime: str,
        use_umu: bool = False,
    ) -> list[Path]:
        p = Path(pattern)
        if p.is_absolute():
            return [p]

        is_wine = runtime in ("wine", "proton", "umu")
        if is_wine:
            prefix = WinePrefix(paths.prefix_dir).pfx_for_runtime(runtime, uses_umu=use_umu)
            users_dir = prefix / "drive_c" / "users"
            norm = pattern.replace("\\", "/")
            if norm.startswith("AppData/"):
                sub = norm[8:].lstrip("/")
                targets: list[Path] = []
                if users_dir.is_dir():
                    for u in users_dir.iterdir():
                        if u.is_dir() and not u.is_symlink() and u.name not in ("Public", "Default"):
                            targets.append(u / "AppData" / sub)
                if not targets:
                    default_user = (
                        "steamuser"
                        if (runtime == "proton" and not use_umu)
                        else (os.environ.get("USER") or HOME.name)
                    )
                    targets.append(users_dir / default_user / "AppData" / sub)
                return targets
            if norm.startswith("drive_c/"):
                return [prefix / norm]
            if norm.startswith("users/"):
                return [prefix / "drive_c" / norm]

        return [paths.game_dir / pattern]

    @staticmethod
    def _format_val(val: Any, context: dict[str, str], orig: Any = None) -> Any:
        if isinstance(val, str):
            try:
                formatted = val.format(**context)
            except KeyError:
                formatted = val
            if isinstance(orig, bool):
                if formatted.lower() in ("true", "1", "yes"):
                    return True
                if formatted.lower() in ("false", "0", "no"):
                    return False
            elif isinstance(orig, int) and not isinstance(orig, bool):
                with suppress(ValueError):
                    return int(formatted)
            elif isinstance(orig, float):
                with suppress(ValueError):
                    return float(formatted)
            return formatted
        return val

    @staticmethod
    def _apply_one(
        patch: Mapping[str, Any],
        paths: GamePaths,
        context: dict[str, str],
        *,
        runtime: str,
        use_umu: bool = False,
        dry_run: bool,
    ) -> None:
        file_pat = str(patch.get("file") or "")
        fmt = str(patch.get("format") or "json").lower()
        set_map = patch.get("set") or {}

        if file_pat and isinstance(set_map, Mapping):
            targets = ConfigPatcher._resolve_targets(file_pat, paths, runtime=runtime, use_umu=use_umu)
            for target in targets:
                if fmt == "json":
                    ConfigPatcher._patch_json(target, set_map, context, dry_run=dry_run)
                elif fmt in ("ini", "cfg"):
                    ConfigPatcher._patch_ini(target, set_map, context, dry_run=dry_run)
                else:
                    raise ConfigError(f"unsupported patch format {fmt!r}")

        del_patterns = patch.get("delete") or []
        if isinstance(del_patterns, str):
            del_patterns = [del_patterns]
        for dp in del_patterns:
            for t in ConfigPatcher._resolve_targets(str(dp), paths, runtime=runtime, use_umu=use_umu):
                if t.is_file():
                    if dry_run:
                        Log.info(f"[dry-run] delete: {t}")
                    else:
                        t.unlink()
                        Log.debug(f"deleted file: {t}")

    @staticmethod
    def _patch_json(target: Path, set_map: Mapping[str, Any], context: dict[str, str], dry_run: bool) -> None:
        data: dict[str, Any] = {}
        if target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ConfigError(f"cannot patch invalid JSON {target}: {exc}") from exc
            if not isinstance(data, dict):
                raise ConfigError(f"cannot patch non-object JSON {target}")

        for k, v in set_map.items():
            keys = k.split(".")
            cur = data
            for subk in keys[:-1]:
                if subk not in cur or not isinstance(cur[subk], dict):
                    cur[subk] = {}
                cur = cur[subk]
            last_key = keys[-1]
            orig_val = cur.get(last_key)
            new_val = ConfigPatcher._format_val(v, context, orig_val)
            cur[last_key] = new_val

        if dry_run:
            Log.info(f"[dry-run] patch json {target} with {len(set_map)} keys")
        else:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                _write_atomic(target, json.dumps(data, indent=2) + "\n")
                Log.debug(f"patched json: {target}")
            except OSError as exc:
                raise ConfigError(f"failed to patch {target}: {exc}") from exc

    @staticmethod
    def _patch_ini(target: Path, set_map: Mapping[str, Any], context: dict[str, str], dry_run: bool) -> None:
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        if target.is_file():
            try:
                cp.read(target, encoding="utf-8")
            except (OSError, configparser.Error) as exc:
                raise ConfigError(f"cannot patch invalid INI {target}: {exc}") from exc

        for k, v in set_map.items():
            if "." in k:
                sec, _, opt = k.partition(".")
            else:
                sec, opt = "DEFAULT", k
            if not cp.has_section(sec) and sec != "DEFAULT":
                cp.add_section(sec)
            orig = cp.get(sec, opt, fallback=None)
            formatted = str(ConfigPatcher._format_val(v, context, orig))
            cp.set(sec, opt, formatted)

        if dry_run:
            Log.info(f"[dry-run] patch ini {target} with {len(set_map)} keys")
        else:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                buffer = StringIO()
                cp.write(buffer, space_around_delimiters=False)
                _write_atomic(target, buffer.getvalue())
                Log.debug(f"patched ini: {target}")
            except OSError as exc:
                raise ConfigError(f"failed to patch {target}: {exc}") from exc


def _write_atomic(target: Path, content: str, *, backup: bool = True) -> None:
    """Replace a settings file without exposing a truncated intermediate file."""
    if target.is_symlink():
        raise ConfigError(f"refusing to replace symlinked settings file: {target}")
    if target.is_file():
        if target.read_text(encoding="utf-8") == content:
            return
        if backup:
            bak = target.with_name(target.name + ".master-runner.bak")
            if not bak.exists():
                with open(target, "rb") as src, open(bak, "xb") as dst:
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
                bak.chmod(stat.S_IMODE(target.stat().st_mode))
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        if target.exists():
            os.fchmod(fd, stat.S_IMODE(target.stat().st_mode))
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, target)
    finally:
        with suppress(OSError):
            os.unlink(name)


class PipelineBuilder:
    def __init__(self, prof: Profile, paths: GamePaths, extra_args: Sequence[str],
                 *, dry_run: bool = False) -> None:
        self.p = prof
        self.paths = paths
        self.extra_args = list(extra_args)
        self.dry_run = dry_run

    # -- gamescope --------------------------------------------------------
    @property
    def gamescope_enabled(self) -> bool:
        want = bool(self.p.get("graphics.gamescope.enabled", False))
        if want and not have("gamescope"):
            raise ConfigError(f"[{self.p.pid}] gamescope requested but not installed")
        return want

    def gamescope_argv(self, *, selected_gpu: Gpu | None = None) -> list[str]:
        gs = self.p.sect("graphics", "gamescope")
        perf = self.p.sect("performance")
        out = active_output()
        backend = str(gs.get("backend", "wayland"))
        if bool(gs.get("immediate_flips", False)) and backend != "drm":
            raise ConfigError("gamescope immediate_flips requires the DRM backend")

        outw = _int0(gs.get("output_width")) or out.width or 1920
        outh = _int0(gs.get("output_height")) or out.height or 1080
        inw = _int0(gs.get("width")) or outw
        inh = _int0(gs.get("height")) or outh
        inw, inh = min(inw, outw), min(inh, outh)

        if out.scale and out.scale != 1.0:
            Log.debug(
                f"output {out.name} reports fractional scale={out.scale:g}; "
                f"passing native panel geometry {outw}x{outh} to gamescope"
            )

        fps = _int0(perf.get("fps_limit"))
        rate = _int0(gs.get("refresh_rate")) or int(round(out.refresh_hz)) or 60
        if fps > rate:
            Log.warn(f"fps_limit={fps} exceeds output refresh {rate} Hz")

        argv: list[str] = ["gamescope", "--backend", backend, "--expose-wayland"]
        argv += ["-W", str(outw), "-H", str(outh), "-w", str(inw), "-h", str(inh)]
        argv += ["-r", str(rate)]

        unfocused = _int0(gs.get("unfocused_refresh"))
        if unfocused:
            argv += ["-o", str(unfocused)]
        uses_vk_translator = (
            self.p.runtime in ("wine", "proton", "umu")
            and (bool(self.p.get("runtime.wine.dxvk", True))
                 or bool(self.p.get("runtime.wine.vkd3d", True)))
        )
        if fps > 0 and not uses_vk_translator:
            divisor = max(1, round(rate / fps))
            effective = rate / divisor
            if abs(effective - fps) >= 1:
                Log.warn(f"gamescope --framerate-limit={fps} on {rate} Hz may yield "
                         f"approximately {effective:g} FPS (refresh-rate divisor)")
            argv += ["--framerate-limit", str(fps)]

        match str(gs.get("mode", "borderless")):
            case "fullscreen":
                argv.append("-f")
            case "borderless":
                argv.append("-b")
            case _:
                pass

        filt = str(gs.get("filter", "") or "")
        if filt:
            argv += ["-F", filt]
            if filt in ("fsr", "nis"):
                raw_sharp = gs.get("fsr_sharpness")
                sharp = max(0, min(20, _int0(raw_sharp))) if raw_sharp is not None else 5
                argv += ["--sharpness", str(sharp)]
        scaler = str(gs.get("scaler", "") or "")
        if scaler:
            argv += ["-S", scaler]

        if bool(gs.get("adaptive_sync", False)):
            argv.append("--adaptive-sync")
        if bool(gs.get("immediate_flips", False)):
            if backend == "drm":
                argv.append("--immediate-flips")
            else:
                Log.debug("--immediate-flips is DRM-backend only; not emitted")
        if bool(gs.get("force_grab_cursor", False)):
            argv.append("--force-grab-cursor")
        if bool(gs.get("grab_keyboard", False)):
            argv.append("-g")
        if bool(gs.get("realtime", True)):
            argv.append("--rt")
        if bool(gs.get("hdr", False)) or bool(self.p.get("graphics.hdr", False)):
            argv.append("--hdr-enabled")
            if bool(gs.get("hdr_itm", False)):
                argv.append("--hdr-itm-enabled")

        non_sw = [g for g in gpus() if not g.is_software]
        gpu = selected_gpu or profile_gpu(self.p, under_gamescope=True)
        if gpu and len(non_sw) > 1:
            mode = str(self.p.get("graphics.gpu", "auto")).strip().lower() or "auto"
            if mode == "auto":
                Log.warn(
                    f"hybrid GPU with automatic gamescope: selecting primary GPU ({gpu.describe()}) "
                    "to avoid cross-GPU compositor fence failures; use --no-gamescope for direct dGPU "
                    "or pass an explicit --gpu to override"
                )
            argv += ["--prefer-vk-device", gpu.vk_device_select]

        if bool(self.p.get("performance.mangohud", False)) and \
                bool(gs.get("mangoapp", True)) and have("mangoapp"):
            argv.append("--mangoapp")

        argv += [str(x) for x in (gs.get("extra_args") or [])]
        argv.append("--")
        return argv

    # -- sandbox ----------------------------------------------------------
    def bwrap_argv(
        self,
        workdir: Path,
        *,
        under_gamescope: bool = False,
        shim_path: Path | None = None,
        nvidia_egl_manifest: Path | None = None,
        nvidia_vk_manifest: Path | None = None,
    ) -> list[str]:
        sb = self.p.sect("sandbox")
        argv: list[str] = [
            "bwrap",
            "--die-with-parent",
            "--unshare-uts",
            "--unshare-cgroup-try",
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/etc", "/etc",
            "--ro-bind-try", "/opt", "/opt",
            "--ro-bind-try", "/var/cache/fontconfig", "/var/cache/fontconfig",
            "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib", "/lib64",
            "--symlink", "usr/bin", "/bin",
            "--symlink", "usr/bin", "/sbin",
        ]
        if bool(sb.get("isolate_home", True)):
            home = Path(str(sb.get("sandbox_home") or
                            (XDG_DATA_HOME / "game-sandboxes" / self.p.pid))).expanduser()
            if not self.dry_run:
                home.mkdir(parents=True, exist_ok=True)
            argv += ["--bind", str(home), str(HOME)]
        else:
            argv += ["--bind", str(HOME), str(HOME)]

        bound: set[tuple[str, str]] = set()

        def add_bind(path: Path, flag: str = "--bind", *, ensure_dir: bool = False,
                     allow_missing: bool = False) -> None:
            if ensure_dir and not self.dry_run:
                with suppress(OSError):
                    path.mkdir(parents=True, exist_ok=True)
            targets = [path]
            with suppress(OSError):
                resolved = path.resolve()
                if resolved != path:
                    targets.append(resolved)
            for item in targets:
                if not item.exists() and not ensure_dir and not allow_missing:
                    continue
                key = (flag, str(item))
                if key not in bound:
                    bound.add(key)
                    argv.extend([flag, str(item), str(item)])

        add_bind(self.paths.game_dir)
        if self.paths.uses_dwarfs:
            add_bind(self.paths.overlay_dir)
        if self.p.runtime == "wine":
            add_bind(self.paths.prefix_dir, ensure_dir=True)
            for translator_root in (
                XDG_DATA_HOME / "lutris/runtime",
                XDG_DATA_HOME / "Steam/compatibilitytools.d",
            ):
                add_bind(translator_root, "--ro-bind-try")
        if bool(self.p.get("graphics.shader_cache", True)):
            add_bind(CACHE_DIR / "shaders" / self.p.pid, ensure_dir=True)
        if shim_path is not None:
            add_bind(shim_path, "--ro-bind-try", allow_missing=True)
        for manifest_path in (nvidia_egl_manifest, nvidia_vk_manifest):
            if manifest_path is not None:
                with suppress(ValueError):
                    if manifest_path.is_relative_to(CACHE_DIR):
                        add_bind(manifest_path.parent, "--ro-bind-try", allow_missing=True)

        if bool(sb.get("bind_gpu", True)):
            argv += ["--dev-bind-try", "/dev/dri", "/dev/dri"]
            for node in sorted(Path("/dev").glob("nvidia*")):
                argv += ["--dev-bind-try", str(node), str(node)]
            if os.path.exists("/dev/ntsync"):
                argv += ["--dev-bind-try", "/dev/ntsync", "/dev/ntsync"]
            argv += ["--dev-bind-try", "/dev/input", "/dev/input"]
            for node in sorted(Path("/dev").glob("hidraw*")):
                argv += ["--dev-bind-try", str(node), str(node)]
            argv += ["--ro-bind-try", "/sys/devices", "/sys/devices"]
            argv += ["--ro-bind-try", "/sys/class/drm", "/sys/class/drm"]
            argv += ["--ro-bind-try", "/sys/dev/char", "/sys/dev/char"]
            argv += ["--ro-bind-try", "/sys/bus/pci/devices", "/sys/bus/pci/devices"]

        if under_gamescope and bool(sb.get("bind_wayland", True)):
            argv += ["--bind-try", str(XDG_RUNTIME_DIR), str(XDG_RUNTIME_DIR)]
        else:
            if bool(sb.get("bind_audio", True)):
                for endpoint in (XDG_RUNTIME_DIR / "pipewire-0", XDG_RUNTIME_DIR / "pulse"):
                    if endpoint.exists():
                        argv += ["--ro-bind-try", str(endpoint), str(endpoint)]
            if bool(sb.get("bind_wayland", True)):
                wl = os.environ.get("WAYLAND_DISPLAY", "")
                if wl:
                    sock = Path(wl) if os.path.isabs(wl) else XDG_RUNTIME_DIR / wl
                    argv += ["--ro-bind-try", str(sock), str(sock)]
                bus = XDG_RUNTIME_DIR / "bus"
                argv += ["--ro-bind-try", str(bus), str(bus)]
        if not bool(sb.get("bind_network", False)):
            argv.append("--unshare-net")
        argv += ["--chdir", str(workdir), "--"]
        return argv

    # -- systemd transient scope ------------------------------------------
    @property
    def scope_unit(self) -> str:
        return f"{ENGINE_SLUG}-{_slug(str(self.p.path.resolve()))}-{os.getpid()}.scope"

    def scope_argv(self) -> list[str]:
        if not bool(self.p.get("runner.use_systemd_scope", True)):
            return []
        if not have("systemd-run"):
            raise ConfigError("systemd-run is required when runner.use_systemd_scope is enabled")
        perf = self.p.sect("performance")
        unit = self.scope_unit
        argv = [
            "systemd-run", "--user", "--scope", "--quiet", "--collect",
            "--expand-environment=no",
            f"--unit={unit}",
            f"--slice={self.p.get('runner.scope_slice', 'app-games.slice')}",
            "-p", "Delegate=yes",
            "-p", "ManagedOOMPreference=avoid",
            "-p", "OOMPolicy=continue",
        ]
        if w := _int0(perf.get("scope_cpu_weight")):
            argv += ["-p", f"CPUWeight={max(1, min(10000, w))}"]
        if w := _int0(perf.get("scope_io_weight")):
            argv += ["-p", f"IOWeight={max(1, min(10000, w))}"]
        if mh := str(perf.get("scope_memory_high", "") or ""):
            argv += ["-p", f"MemoryHigh={mh}"]
        return argv

    # -- executable resolution ---------------------------------------------
    def resolve_executable(self) -> Path:
        root = self.paths.root
        rel = self.paths.executable
        if not rel:
            raise ConfigError(f"[{self.p.pid}] paths.executable is not set")
        direct = (root / rel) if not os.path.isabs(rel) else Path(rel)
        if direct.is_file():
            return direct
        if not os.path.isabs(rel) and root.is_dir():
            target = root
            matched = True
            for part in Path(rel).parts:
                if not target.is_dir():
                    matched = False
                    break
                part_lower = part.lower()
                found = False
                try:
                    for child in target.iterdir():
                        if child.name.lower() == part_lower:
                            target = child
                            found = True
                            break
                except OSError:
                    pass
                if not found:
                    matched = False
                    break
            if matched and target.is_file():
                Log.warn(f"executable case mismatch at {rel}; using {target.relative_to(root)}")
                return target
        name = os.path.basename(rel)
        for depth in (1, 2, 3):
            pattern = "/".join(["*"] * depth) + "/" + name
            for cand in sorted(root.glob(pattern)):
                if cand.is_file():
                    Log.warn(f"executable not at {rel}; using {cand.relative_to(root)}")
                    return cand
        if self.dry_run and self.paths.uses_dwarfs:
            return direct
        raise ConfigError(
            f"[{self.p.pid}] executable {rel!r} not found under {root}"
            + (" (is the game mounted?)" if self.paths.uses_dwarfs else "")
        )

    @staticmethod
    def _windows_target(exe: Path, args: Sequence[str]) -> list[str]:
        suffix = exe.suffix.lower()
        if suffix in (".bat", ".cmd"):
            return ["cmd", "/c", str(exe), *args]
        if suffix == ".msi":
            return ["msiexec", "/i", str(exe), *args]
        if suffix == ".lnk":
            return ["start", "/unix", str(exe), *args]
        return [str(exe), *args]

    def build(
        self,
        *,
        under_gamescope: bool,
        shim_path: Path | None = None,
        proton_build: ProtonBuild | None = None,
        use_umu: bool = False,
        nvidia_egl_manifest: Path | None = None,
        nvidia_vk_manifest: Path | None = None,
        selected_gpu: Gpu | None = None,
    ) -> tuple[list[str], Path]:
        exe = self.resolve_executable()
        rt = str(self.p.get("runtime.type", "native"))
        args = [str(a) for a in (self.p.get("paths.arguments") or [])] + self.extra_args

        if self.paths.working_dir:
            workdir = (self.paths.root / self.paths.working_dir).resolve()
        else:
            workdir = exe.parent
        if not workdir.is_dir():
            workdir = self.paths.root

        inner: list[str]
        match rt:
            case "native":
                if not self.dry_run and not os.access(exe, os.X_OK):
                    try:
                        exe.chmod(exe.stat().st_mode | 0o111)
                    except OSError as exc:
                        raise ConfigError(f"[{self.p.pid}] cannot mark executable {exe}: {exc}") from exc
                inner = [str(exe), *args]
            case "script":
                inner = ["bash", str(exe), *args]
            case "umu" | "proton":
                if use_umu or rt == "umu":
                    launcher = str(self.p.get("runtime.wine.wine_binary") or "umu-run")
                    if launcher == "wine":
                        launcher = "umu-run"
                    if not self.dry_run and not have(launcher):
                        raise ConfigError(f"[{self.p.pid}] {launcher} is required for {rt}")
                    inner = [launcher, *self._windows_target(exe, args)]
                else:
                    build = proton_build or resolve_proton_build(
                        str(self.p.get("runtime.umu.proton") or "GE-Proton")
                    )
                    if build is None:
                        raise ConfigError(f"[{self.p.pid}] no Proton build found for runtime.type='proton'")
                    verb = str(self.p.get("runtime.umu.verb") or "waitforexitandrun")
                    inner = [str(build.proton_script), verb, *self._windows_target(exe, args)]
            case "wine":
                wine = str(self.p.get("runtime.wine.wine_binary") or "wine")
                base = os.path.basename(wine).lower()
                wine_target = self._windows_target(exe, args)
                if "proton" in base and "umu" not in base:
                    inner = [wine, "run", *wine_target]
                else:
                    inner = [wine, *wine_target]
            case other:
                raise ConfigError(f"[{self.p.pid}] unknown runtime.type {other!r}")

        pipeline = inner

        affinity = parse_affinity(str(self.p.get("performance.cpu_affinity", "") or ""))
        if affinity and have("taskset"):
            pipeline = ["taskset", "-c", _cpulist(affinity), *pipeline]

        is_wined3d = (
            rt in ("wine", "proton", "umu")
            and not bool(self.p.get("runtime.wine.dxvk", True))
            and not bool(self.p.get("runtime.wine.vkd3d", True))
        )
        needs_mangohud_wrapper = (
            not under_gamescope
            and have("mangohud")
            and (rt in ("native", "script") or is_wined3d)
            and (bool(self.p.get("performance.mangohud", False))
                 or _int0(self.p.get("performance.fps_limit")) > 0)
        )
        if needs_mangohud_wrapper:
            # WineD3D resolves OpenGL/EGL symbols dynamically via dlopen/dlsym;
            # native Vulkan/OpenGL games avoid unnecessary dlsym interception.
            if is_wined3d:
                pipeline = ["mangohud", "--dlsym", *pipeline]
            else:
                pipeline = ["mangohud", *pipeline]

        if bool(self.p.get("sandbox.enabled", False)):
            if rt in ("umu", "proton"):
                raise ConfigError(f"[{self.p.pid}] sandbox.enabled is incompatible with runtime.type={rt!r}")
            if have("bwrap"):
                pipeline = [
                    *self.bwrap_argv(
                        workdir,
                        under_gamescope=under_gamescope,
                        shim_path=shim_path,
                        nvidia_egl_manifest=nvidia_egl_manifest,
                        nvidia_vk_manifest=nvidia_vk_manifest,
                    ),
                    *pipeline,
                ]
            else:
                raise ConfigError(f"[{self.p.pid}] sandbox requested but bubblewrap is not installed")

        if under_gamescope:
            pipeline = [*self.gamescope_argv(selected_gpu=selected_gpu), *pipeline]

        if bool(self.p.get("performance.gamemode", True)) and have("gamemoderun"):
            pipeline = ["gamemoderun", *pipeline]

        scope = self.scope_argv()
        if scope:
            pipeline = [*scope, *pipeline]

        return pipeline, workdir


def _cpulist(cpus: Sequence[int]) -> str:
    """Compact 0,1,2,5 -> 0-2,5 (taskset accepts both; short is nicer in logs)."""
    if not cpus:
        return ""
    runs: list[str] = []
    start = prev = cpus[0]
    for c in cpus[1:]:
        if c == prev + 1:
            prev = c
            continue
        runs.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = c
    runs.append(str(start) if start == prev else f"{start}-{prev}")
    return ",".join(runs)


# ==============================================================================
# SECTION 13 -- Process supervision
#
# The supervisor waits on a pidfd and a signal self-pipe through one selector.
# This is race-free: a signal arriving between `poll()` and `wait()` is captured
# by the wakeup fd instead of being lost, and child exit is level-triggered on
# the pidfd rather than polled.
#
# Teardown escalates: SIGTERM to the cgroup/process-group -> grace ->
# cgroup.kill (atomic, freezer-backed, cannot be outrun by fork bombs).
# ==============================================================================
_FATAL_SIGNALS: Final = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


class SessionInterrupted(KeyboardInterrupt):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"caught {signal.Signals(signum).name}")


@contextmanager
def fatal_signal_guard(*, ignore: bool = False, defer: bool = False) -> Iterator[None]:
    """Unwind startup on fatal signals; let teardown finish on repeated ones."""
    pending = 0

    def handler(signum: int, frame: Any) -> None:
        nonlocal pending
        if defer:
            pending = pending or signum
        elif not ignore:
            raise SessionInterrupted(signum)

    previous = {sig: signal.getsignal(sig) for sig in _FATAL_SIGNALS}
    try:
        for sig in previous:
            signal.signal(sig, handler)
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)
    if pending:
        raise SessionInterrupted(pending)


@dataclass(slots=True)
class Supervisor:
    proc: subprocess.Popen[bytes]
    grace: float = 8.0
    scope_unit: str = ""
    interrupted: int = 0
    _own_cgroup: Path | None = None
    _child_cgroup: Path | None = None
    _cgroup_probed: bool = False
    _probe_deadline: float = 0.0
    _pgid: int = -1
    _scope_queried: bool = False

    def __post_init__(self) -> None:
        self._own_cgroup = cgroup_of(os.getpid())
        self._cgroup_probed = not bool(self.scope_unit)
        self._probe_deadline = time.monotonic() + 2.0
        with suppress(OSError):
            self._pgid = os.getpgid(self.proc.pid)

    @property
    def cgroup(self) -> Path | None:
        """The child's *private* cgroup, or None when it shares ours.

        SAFETY INVARIANT: if `systemd-run --scope` was unavailable the child
        lives in the launcher's own cgroup. Writing to that `cgroup.kill` would
        SIGKILL this process, the terminal's shell and every other member of the
        scope. The delegated-scope check below is therefore load-bearing, not a
        micro-optimisation.

        Resolution is lazy because `systemd-run` re-parents itself into the new
        scope a few milliseconds after exec; probing is bounded by a 2 s deadline.
        """
        if not self._cgroup_probed:
            cg = cgroup_of(self.proc.pid)
            if self.scope_unit and (cg is None or cg.name != self.scope_unit):
                cg = None
                if self.proc.poll() is not None and not self._scope_queried:
                    self._scope_queried = True
                    result = run_cmd(["systemctl", "--user", "show", self.scope_unit,
                                      "--property=ControlGroup", "--value"], timeout=3)
                    if result.ok and result.out.strip().startswith("/"):
                        candidate = SYSFS_CGROUP / result.out.strip().lstrip("/")
                        if candidate.name == self.scope_unit and candidate.is_dir():
                            cg = candidate
            if cg is not None and cg != self._own_cgroup and (cg / "cgroup.kill").exists():
                self._child_cgroup = cg
                self._cgroup_probed = True
                Log.debug(f"child confined to delegated cgroup {cg}")
            elif self.proc.poll() is not None or time.monotonic() >= self._probe_deadline:
                self._child_cgroup = None
                self._cgroup_probed = True
                Log.debug("child shares the launcher cgroup; using process groups")
        return self._child_cgroup

    def _workload_alive(self) -> bool:
        """Observe the owned workload after the first launcher process exits."""
        cg = self.cgroup
        if cg is not None and cg.is_dir():
            return any(_pid_running(pid) for pid in cgroup_pids(cg))
        if self._pgid <= 0:
            return self.proc.poll() is None
        for entry in PROC.iterdir():
            if not entry.name.isdecimal():
                continue
            raw = read_text(entry / "stat", 4096)
            if ") " not in raw:
                continue
            fields = raw.rsplit(") ", 1)[1].split()
            if len(fields) > 2 and fields[0] != "Z" and int(fields[2]) == self._pgid:
                return True
        return False

    def wait(self) -> int:
        """Block until the child exits or a fatal signal is received."""
        try:
            pidfd = os.pidfd_open(self.proc.pid, 0)
        except (OSError, AttributeError) as exc:
            Log.debug(f"pidfd_open unavailable ({exc}); falling back to waitpid")
            return self._wait_plain()

        rpipe, wpipe = os.pipe()
        os.set_blocking(rpipe, False)
        os.set_blocking(wpipe, False)
        prev_handlers: dict[int, Any] = {}
        prev_wakeup = -1
        sel = selectors.DefaultSelector()
        try:
            prev_wakeup = signal.set_wakeup_fd(wpipe, warn_on_full_buffer=False)
            for sig in _FATAL_SIGNALS:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _noop_handler)
            sel.register(pidfd, selectors.EVENT_READ, "child")
            sel.register(rpipe, selectors.EVENT_READ, "signal")

            leader_exited = False
            while True:
                # Capture the scope while the leader exists; short-lived
                # launchers may otherwise disappear before their children.
                cg = self.cgroup
                if leader_exited:
                    if not self._workload_alive():
                        return self.proc.returncode or 0
                    if cg is not None and (cg / "cgroup.events").is_file():
                        return self._wait_cgroup_empty(cg, rpipe)
                # Once the scope is known, pidfd/signal readiness wakes us
                # directly with zero polling.
                timeout = (0.1 if leader_exited else
                           0.05 if not self._cgroup_probed else None)
                for key, _ in sel.select(timeout=timeout):
                    if key.data == "child":
                        self._reap()
                        sel.unregister(pidfd)
                        leader_exited = True
                        continue
                    payload = os.read(rpipe, 512)
                    for raw in payload:
                        self._on_signal(raw)
                    if self.interrupted:
                        return self._teardown()
                if leader_exited and not self._workload_alive():
                    return self.proc.returncode or 0
        finally:
            sel.close()
            for sig, handler in prev_handlers.items():
                with suppress(ValueError, OSError):
                    signal.signal(sig, handler)
            with suppress(ValueError, OSError):
                signal.set_wakeup_fd(prev_wakeup)
            for fd in (pidfd, rpipe, wpipe):
                with suppress(OSError):
                    os.close(fd)

    def _wait_cgroup_empty(self, cg: Path, rpipe: int) -> int:
        """Event-driven wait on cgroup v2 `cgroup.events` via POLLPRI."""
        events_path = cg / "cgroup.events"
        try:
            ev_fd = os.open(events_path, os.O_RDONLY | os.O_CLOEXEC)
        except OSError:
            return self.proc.returncode or 0
        poller = select.poll()
        poller.register(ev_fd, select.POLLPRI | select.POLLERR)
        poller.register(rpipe, select.POLLIN)
        try:
            while True:
                try:
                    os.lseek(ev_fd, 0, os.SEEK_SET)
                    data = os.read(ev_fd, 512)
                except OSError:
                    if not self._workload_alive():
                        return self.proc.returncode or 0
                    time.sleep(0.1)
                    continue
                if b"populated 0" in data and not self._workload_alive():
                    return self.proc.returncode or 0
                for fd, _mask in poller.poll():
                    if fd == rpipe:
                        payload = os.read(rpipe, 512)
                        for raw in payload:
                            self._on_signal(raw)
                        if self.interrupted:
                            return self._teardown()
        finally:
            with suppress(OSError):
                os.close(ev_fd)

    def _on_signal(self, signum: int) -> None:
        try:
            name = signal.Signals(signum).name
        except ValueError:
            name = str(signum)
        self.interrupted = signum
        Log.warn(f"caught {name} -- shutting the session down")

    def _wait_plain(self) -> int:
        try:
            with fatal_signal_guard():
                while self.proc.poll() is None:
                    self.cgroup
                    time.sleep(0.05)
                while self._workload_alive():
                    time.sleep(0.1)
                return self.proc.returncode
        except KeyboardInterrupt as exc:
            self.interrupted = int(getattr(exc, "signum", signal.SIGINT))
            with fatal_signal_guard(ignore=True):
                return self._teardown()

    def _reap(self) -> int:
        with suppress(Exception):
            return self.proc.wait(timeout=5)
        return self.proc.returncode if self.proc.returncode is not None else 0

    def _teardown(self) -> int:
        """SIGTERM the whole tree, then cgroup.kill anything still standing."""
        self.signal_tree(signal.SIGTERM)
        deadline = time.monotonic() + self.grace
        while time.monotonic() < deadline:
            if not self._workload_alive():
                self._reap()
                return 128 + (self.interrupted or int(signal.SIGTERM))
            time.sleep(0.05)
        Log.warn(f"grace period ({self.grace:g}s) expired -- escalating to SIGKILL")
        self._hard_kill()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self._workload_alive():
            time.sleep(0.05)
        if self._workload_alive():
            Log.error("owned workload is still alive after SIGKILL; cleanup may be incomplete")
        with suppress(Exception):
            self.proc.wait(timeout=5)
        return 128 + (self.interrupted or int(signal.SIGTERM))

    def _hard_kill(self) -> None:
        cg = self.cgroup
        if cg is not None and cgroup_kill(cg):
            return
        self.signal_tree(signal.SIGKILL)

    def signal_tree(self, sig: int) -> None:
        cg = self.cgroup
        if cg is not None:
            me = os.getpid()
            pids = [p for p in cgroup_pids(cg) if p != me]
            if pids:
                for pid in pids:
                    with suppress(ProcessLookupError, PermissionError, OSError):
                        os.kill(pid, sig)
                        if sig in (signal.SIGTERM, signal.SIGKILL, signal.SIGINT):
                            with suppress(ProcessLookupError, PermissionError, OSError):
                                os.kill(pid, signal.SIGCONT)
                return
        pgid = self._pgid
        if pgid > 0 and pgid != os.getpgid(0):
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, sig)
                if sig in (signal.SIGTERM, signal.SIGKILL, signal.SIGINT):
                    with suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(pgid, signal.SIGCONT)
                return
        with suppress(ProcessLookupError, OSError):
            self.proc.send_signal(sig)
            if sig in (signal.SIGTERM, signal.SIGKILL, signal.SIGINT):
                with suppress(ProcessLookupError, OSError):
                    self.proc.send_signal(signal.SIGCONT)

    def kill_now(self) -> None:
        if self._workload_alive():
            self._hard_kill()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self._workload_alive():
                time.sleep(0.05)


def _pid_running(pid: int) -> bool:
    raw = read_text(PROC / str(pid) / "stat", 4096)
    if ") " not in raw:
        return False
    fields = raw.rsplit(") ", 1)[1].split()
    return bool(fields) and fields[0] not in ("Z", "X")


def _noop_handler(signum: int, frame: Any) -> None:  # noqa: ARG001
    """Deliberately empty: the wakeup fd carries the information."""


# ==============================================================================
# SECTION 14 -- Session runner
#
# All teardown is expressed as an ExitStack. There is no module-level mutable
# "active context" and no atexit hook, which is what made the previous engine
# skip cleanup for every game launched after the first one in the TUI (the
# `cleaned` latch was global and never reset).
# ==============================================================================
@dataclass(slots=True)
class RunOptions:
    extra_args: list[str] = field(default_factory=list)
    dry_run: bool = False
    reprovision: bool = False
    no_mount: bool = False
    keep_mounted: bool = False
    json_out: bool = False


class GameSession:
    def __init__(self, mgr: ProfileManager, prof: Profile, opts: RunOptions) -> None:
        self.mgr = mgr
        self.p = (replace(prof, cfg=deep_merge(prof.cfg, {"runtime": {"wine": {"reprovision": True}}}))
                  if opts.reprovision else prof)
        self.opts = opts
        self.paths = resolve_paths(self.p)
        self.stack = ExitStack()
        self._stage = "startup"
        self._cleanup_failed = False

    # -- hooks ------------------------------------------------------------
    def hooks(self, phase: str, env: Mapping[str, str] | None = None) -> None:
        cmds = self.p.get(f"hooks.{phase}") or []
        if not cmds:
            return
        Log.debug(f"hook[{phase}] x{len(cmds)}")
        for raw in cmds:
            cmd = str(raw)
            if self.opts.dry_run:
                Log.info(f"[dry-run] hook[{phase}]: {cmd}")
                continue
            result = run_cmd(["bash", "-o", "pipefail", "-c", cmd],
                             cwd=self.paths.game_dir if self.paths.game_dir.is_dir() else HOME,
                             env=env, timeout=600)
            if result.rc != 0:
                Log.warn(f"hook[{phase}] `{cmd}` exited {result.rc}: {result.message}")

    # -- main -------------------------------------------------------------
    def run(self) -> int:
        try:
            with fatal_signal_guard():
                rc = self._run_impl()
            return 74 if self._cleanup_failed and rc == 0 else rc
        except BaseException as exc:
            if not self.opts.dry_run:
                rc = (128 + int(getattr(exc, "signum", signal.SIGINT)) if isinstance(exc, KeyboardInterrupt) else
                      78 if isinstance(exc, ConfigError) else
                      75 if isinstance(exc, TimeoutError) else 70)
                self._record_session(rc, 0, stage=self._stage,
                                     error=str(exc) or type(exc).__name__)
            if isinstance(exc, SessionInterrupted):
                return 128 + exc.signum
            raise

    @contextmanager
    def _lifecycle(self) -> Iterator[None]:
        try:
            yield
        finally:
            with fatal_signal_guard(ignore=True):
                self.stack.close()

    def _unmount(self) -> None:
        try:
            if not MountEngine.unmount(self.p, self.paths, quiet=True):
                self._cleanup_failed = True
        except (ConfigError, OSError) as exc:
            self._cleanup_failed = True
            Log.error(f"mount cleanup failed: {exc}")
        if self._cleanup_failed:
            Log.error("mount cleanup incomplete; inspect the profile with the status command")
            self._record_session(74, 0, stage="unmount", error="mount cleanup incomplete")
        else:
            self.hooks("post_unmount")

    def _materialize(self, envb: EnvironmentBuilder, env: dict[str, str]) -> None:
        """Create caches, compile shim, prepare GLVND manifest, and provision prefix."""
        prof = self.p
        rt = prof.runtime

        for d in envb.cache_dirs:
            with suppress(OSError):
                d.mkdir(parents=True, exist_ok=True)

        if envb.steam_client_dir is not None:
            with suppress(OSError):
                envb.steam_client_dir.mkdir(parents=True, exist_ok=True)

        if envb.needs_nvidia_egl_cache:
            manifest = ensure_nvidia_egl_manifest()
            if manifest is not None:
                env["__EGL_VENDOR_LIBRARY_FILENAMES"] = str(manifest)
            else:
                env.pop("__EGL_VENDOR_LIBRARY_FILENAMES", None)

        if envb.needs_nvidia_vk_cache:
            vk_manifest = ensure_nvidia_vulkan_manifest()
            if vk_manifest is not None:
                env["VK_DRIVER_FILES"] = str(vk_manifest)
            else:
                env.pop("VK_DRIVER_FILES", None)

        if envb.shim_needed:
            compiled = ensure_runner_shim()
            if compiled is None or not compiled.is_file():
                cur = [p for p in env.get("LD_PRELOAD", "").split(":") if p and p != str(RUNNER_SHIM_BIN)]
                if cur:
                    env["LD_PRELOAD"] = ":".join(cur)
                else:
                    env.pop("LD_PRELOAD", None)
                envb.shim_path = None
            else:
                envb.shim_path = compiled

        if rt == "wine" and envb.prefix is not None:
            self.stack.callback(envb.prefix.shutdown)
            wcfg = prof.sect("runtime", "wine")
            envb.prefix.provision(
                root_dir=self.paths.root,
                redistributables=[str(x) for x in (wcfg.get("redistributables") or [])],
                winetricks=[str(x) for x in (wcfg.get("winetricks") or [])],
                launch_env=env,
                want_dxvk=envb.want_dxvk,
                want_vkd3d=envb.want_vkd3d,
                want_nvapi=envb.want_nvapi,
                want_dlss=envb.want_dlss,
                dpi=envb.resolved_dpi,
                desktop_integration=str(wcfg.get("desktop_integration", "preserve")),
                force=bool(prof.get("runtime.wine.reprovision", False)),
                dry_run=False,
            )
            envb.prefix.set_graphics_driver("wayland", env)
            envb.prefix.clean_stale_crash_markers()
        elif rt in ("proton", "umu") and envb.prefix is not None:
            check_prefix_location(envb.prefix.path)
            envb.prefix.path.mkdir(parents=True, exist_ok=True)
            if not envb.use_umu:
                self.stack.callback(
                    lambda p=envb.prefix, b=envb.proton_build: p.shutdown_proton(b)
                )
            elif not bool(prof.get("runner.use_systemd_scope", True)):
                launcher = envb.prefix.wine_bin
                kill_env = dict(env, PROTON_VERB="runinprefix")
                self.stack.callback(
                    lambda cmd=[launcher, "wineboot", "-k"], e=kill_env: run_cmd(cmd, env=e, timeout=15.0)
                )
            if (envb.prefix.path / "pfx").is_dir() or envb.prefix.initialised:
                pruned = envb.prefix.prune_broken_symlinks()
                if pruned:
                    Log.debug(f"pruned {pruned} dangling Proton prefix symlinks")
                envb.prefix.clean_stale_crash_markers()

    def _run_impl(self) -> int:
        prof, opts = self.p, self.opts
        Log.info(f"launching {prof.name} [{prof.pid}] runtime={prof.runtime}")

        with self._lifecycle():
            if not opts.dry_run:
                self._stage = "lock"
                lock_keys = ["game-" + _slug(str(self.paths.game_dir.resolve()))]
                if self.paths.uses_dwarfs:
                    lock_keys.extend(mount_lock_keys(self.paths))
                if prof.runtime in ("wine", "proton", "umu"):
                    prefix_path = (WinePrefix(self.paths.prefix_dir).pfx if prof.runtime == "wine"
                                   else self.paths.prefix_dir)
                    lock_keys.append("session-prefix-" + _slug(str(prefix_path.resolve())))
                for key in sorted(lock_keys):
                    self.stack.enter_context(file_lock(RUNTIME_DIR / f"{key}.lock", timeout=10))
            if (self.paths.uses_dwarfs and not opts.dry_run and
                    bool(prof.get("runner.auto_unmount_on_exit", True)) and
                    not opts.keep_mounted):
                self.stack.callback(self._unmount)
            self._stage = "pre-mount hook"
            self.hooks("pre_mount")
            self._stage = "mount"
            if not opts.no_mount and bool(prof.get("runner.auto_mount", True)):
                if not MountEngine.mount(prof, self.paths, dry_run=opts.dry_run):
                    Log.error("mount stage failed -- aborting")
                    if not opts.dry_run:
                        self._record_session(74, 0, stage="mount", error="mount stage failed")
                    return 74  # EX_IOERR
            self._stage = "post-mount hook"
            self.hooks("post_mount")

            pipe = PipelineBuilder(prof, self.paths, opts.extra_args, dry_run=opts.dry_run)
            under_gs = pipe.gamescope_enabled

            envb = EnvironmentBuilder(prof, self.paths, dry_run=opts.dry_run,
                                      config_root=self.mgr.root)
            self._stage = "environment"
            env = envb.build(under_gamescope=under_gs)

            self._stage = "pipeline"
            try:
                argv, workdir = pipe.build(
                    under_gamescope=under_gs,
                    shim_path=envb.shim_path,
                    proton_build=envb.proton_build,
                    use_umu=envb.use_umu,
                    nvidia_egl_manifest=envb.nvidia_egl_manifest,
                    nvidia_vk_manifest=envb.nvidia_vk_manifest,
                    selected_gpu=envb.gpu,
                )
            except ConfigError as exc:
                Log.error(str(exc))
                if not opts.dry_run:
                    self._record_session(78, 0, stage="pipeline", error=str(exc))
                return 78  # EX_CONFIG

            self._describe(argv, workdir, envb)

            if opts.dry_run:
                ConfigPatcher.apply(
                    prof,
                    self.paths,
                    env=env,
                    under_gamescope=under_gs,
                    use_umu=envb.use_umu,
                    selected_gpu=envb.gpu,
                    dry_run=True,
                )
                Log.ok("dry-run complete; nothing was executed")
                return 0

            self._stage = "prepare"
            self._materialize(envb, env)

            self._stage = "config patch"
            ConfigPatcher.apply(
                prof,
                self.paths,
                env=env,
                under_gamescope=under_gs,
                use_umu=envb.use_umu,
                selected_gpu=envb.gpu,
                dry_run=False,
            )

            self._stage = "pre-launch hook"
            self.hooks("pre_launch", env)

            self._stage = "idle inhibitor"
            if bool(prof.get("runner.inhibit_idle", True)):
                inhibitor = IdleInhibitor()
                self.stack.callback(inhibitor.release)
                inhibitor.acquire(
                    ENGINE_NAME, f"Playing {prof.name}",
                    block_sleep=bool(prof.get("runner.inhibit_sleep", True)),
                )

            if bool(prof.get("runner.notifications", True)):
                notify("Launching", prof.name, icon=prof.icon)

            self._stage = "game"
            rc, elapsed = self._spawn(argv, workdir, env)

            mins, secs = divmod(int(elapsed), 60)
            hours, mins = divmod(mins, 60)
            span = (f"{hours}h {mins}m" if hours else
                    f"{mins}m {secs}s" if mins else f"{secs}s")
            (Log.ok if rc == 0 else Log.warn)(
                f"{prof.name} exited rc={rc} after {span}"
            )
            if bool(prof.get("runner.notifications", True)):
                notify(
                    "Session ended",
                    f"{prof.name} - {span} (exit {rc})",
                    urgency="low" if rc == 0 else "normal",
                    icon=prof.icon,
                )
            self._record_session(rc, elapsed)
            self._stage = "post-launch hook"
            self.hooks("post_launch", env)

        return rc

    def _spawn(self, argv: Sequence[str], workdir: Path,
               env: Mapping[str, str]) -> tuple[int, float]:
        started = time.monotonic()
        # Python handlers defer termination until the child's cleanup callback
        # is registered, without inheriting a blocked signal mask in the game.
        with fatal_signal_guard(defer=True):
            try:
                proc = subprocess.Popen(
                    list(argv),
                    cwd=str(workdir),
                    env=dict(env),
                    stdin=subprocess.DEVNULL,
                    # process_group=0 keeps the child in our *session* (so the
                    # terminal keeps working) but in its own process group, which
                    # makes killpg() precise. start_new_session would additionally
                    # detach the controlling terminal and break Ctrl-C reporting.
                    process_group=0,
                    close_fds=True,
                )
            except FileNotFoundError:
                Log.error(f"executable not found: {argv[0]}")
                return 127, 0.0
            except PermissionError:
                Log.error(f"permission denied: {argv[0]}")
                return 126, 0.0
            except OSError as exc:
                Log.error(f"spawn failed: {exc}")
                return 71, 0.0

            scope_unit = next((token.removeprefix("--unit=") for token in argv
                               if token.startswith("--unit=")), "") if argv[0] == "systemd-run" else ""
            sup = Supervisor(proc, grace=float(self.p.get("runner.kill_grace_s", 8.0)),
                             scope_unit=scope_unit)
            self.stack.callback(sup.kill_now)
        rc = sup.wait()
        # Popen uses -signal on POSIX; expose the conventional shell status
        # consistently with systemd-run and interruptions of the runner itself.
        if rc < 0:
            rc = 128 - rc
        return rc, time.monotonic() - started

    def _describe(self, argv: Sequence[str], workdir: Path,
                  envb: EnvironmentBuilder) -> None:
        if self.opts.json_out:
            print(json.dumps({
                "profile": self.p.pid,
                "name": self.p.name,
                "runtime": self.p.runtime,
                "argv": list(argv),
                "cwd": str(workdir),
                "gpu": envb.gpu.describe() if envb.gpu else None,
                "notes": envb.notes,
                "env_delta": {
                    k: v for k, v in envb.env.items()
                    if os.environ.get(k) != v
                },
                "env_removed": sorted(set(os.environ) - set(envb.env)),
            }, indent=2))
            return
        rows = [
            ("profile", f"{self.p.name} ({self.p.pid})"),
            ("runtime", self.p.runtime),
            ("root", str(self.paths.root)),
            ("cwd", str(workdir)),
            *sorted(envb.notes.items()),
            ("pipeline", shlex.join(argv)),
        ]
        console = Log.console()
        if console is not None and Log.level >= Verbosity.NORMAL:
            from rich import box as _box
            from rich.table import Table as _Table

            t = _Table(title=f"launch plan :: {self.p.name}", box=_box.ROUNDED,
                       show_header=True, header_style="bold cyan")
            t.add_column("field", style="cyan", no_wrap=True)
            t.add_column("value", style="white", overflow="fold")
            for k, v in rows:
                t.add_row(k, str(v))
            console.print(t)
        else:
            for k, v in rows:
                Log.info(f"{k:>10}: {v}")

    def _record_session(self, rc: int, elapsed: float, *, stage: str = "game",
                        error: str = "") -> None:
        _append_session_record({
            "t": time.time(),
            "profile": self.p.pid,
            "runtime": self.p.runtime,
            "engine": ENGINE_VERSION,
            "stage": stage,
            "error": error[:512],
            "rc": rc,
            "seconds": round(elapsed, 1),
        })


def _append_session_record(row: Mapping[str, Any]) -> None:
    """Keep an audit trail bounded without masking launch failures."""
    with suppress(OSError, TimeoutError):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with file_lock(RUNTIME_DIR / "sessions.lock", timeout=5):
            log = STATE_DIR / "sessions.jsonl"
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
            if log.stat().st_size > 1 << 20:
                tail = log.read_text(encoding="utf-8").splitlines()[-2000:]
                fd, tmp = tempfile.mkstemp(prefix=".sessions-", dir=STATE_DIR)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write("\n".join(tail) + "\n")
                    os.replace(tmp, log)
                finally:
                    Path(tmp).unlink(missing_ok=True)

# ==============================================================================
# SECTION 15 -- Doctor
# ==============================================================================
class Health(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    INFO = "info"


@dataclass(frozen=True, slots=True)
class Check:
    group: str
    item: str
    state: Health
    detail: str


REQUIRED_TOOLS: Final = (
    ("fusermount3", "FUSE3 userspace unmount helper", "fuse3"),
    ("fuse-overlayfs", "rootless union filesystem", "fuse-overlayfs"),
)
OPTIONAL_TOOLS: Final = (
    ("dwarfs", "DwarFS FUSE driver", "dwarfs"),
    ("wine", "Wine-Staging runtime", "wine-staging"),
    ("wineserver", "Wine prefix coordinator", "wine-staging"),
    ("umu-run", "UMU / Proton launcher", "umu-launcher"),
    ("winetricks", "prefix provisioning verbs", "winetricks"),
    ("gamescope", "Wayland micro-compositor", "gamescope"),
    ("mangohud", "frame telemetry overlay", "mangohud"),
    ("mangoapp", "gamescope-native overlay", "mangohud"),
    ("gamemoderun", "Feral GameMode", "gamemode"),
    ("bwrap", "bubblewrap sandbox", "bubblewrap"),
    ("fzf", "fuzzy selector", "fzf"),
    ("systemd-run", "transient cgroup scope", "systemd"),
    ("notify-send", "desktop notifications", "libnotify"),
    ("taskset", "CPU affinity", "util-linux"),
)

TUNABLES: Final = (
    ("vm.max_map_count", 1048576, "DX12/UE5 map-heavy titles exhaust the default"),
    ("vm.swappiness", None, "informational"),
    ("kernel.split_lock_mitigate", None, "informational; change only after measuring a game"),
    ("fs.file-max", None, "informational"),
    ("kernel.sched_cfs_bandwidth_slice_us", None, "informational"),
)


def _probe_gpu_vulkan_health(gpu: Gpu) -> tuple[Health, str]:
    """Run an isolated `vulkaninfo --summary` probe for `doctor` diagnostics."""
    icds = ":".join(str(i.manifest) for i in gpu.icds(prefer_modern=True))
    with ExitStack() as stack:
        env, effective_icds, used_cached_nv = _isolated_vulkan_probe_env(gpu, icds, stack)
        if not effective_icds:
            return Health.WARN, "no active Vulkan ICD"
        if not have("vulkaninfo"):
            return Health.INFO, "vulkaninfo not installed"
        res = run_cmd(["vulkaninfo", "--summary"], env=env, timeout=4.0)
    if res.ok and (f"0x{gpu.device_id:04x}" in res.out.lower() or "deviceName" in res.out):
        return Health.OK, "loader negotiation ok (user-cached)" if used_cached_nv else "loader negotiation ok"
    err_lines = [ln.strip() for ln in res.err.splitlines() if "ERROR" in ln]
    detail = err_lines[0] if err_lines else res.message
    return Health.WARN, f"vulkaninfo failed: {detail[:180]}"


def collect_checks() -> list[Check]:
    out: list[Check] = []
    add = out.append
    uname = os.uname()
    krel = kernel_release()

    add(Check("kernel", "release",
              Health.OK if krel >= (7, 3) else Health.WARN,
              f"{uname.sysname} {uname.release} "
              + ("" if krel >= (7, 3) else "(engine targets >= 7.3)")))
    gil_probe = getattr(sys, "_is_gil_enabled", None)
    build_kind = "gil" if (gil_probe is None or gil_probe()) else "free-threaded"
    add(Check("python", "interpreter", Health.OK,
              f"{sys.version.split()[0]} ({build_kind} build, "
              f"{cpu_count()} usable cpus)"))

    # -- cgroup v2 ---------------------------------------------------------
    cg_type = mount_table().fstype(SYSFS_CGROUP)
    add(Check("kernel", "cgroup v2",
              Health.OK if cg_type == "cgroup2" else Health.FAIL,
              f"{SYSFS_CGROUP} is {cg_type or 'not mounted'}"))
    my_cg = cgroup_of(os.getpid())
    add(Check("kernel", "cgroup delegation",
              Health.OK if my_cg and (my_cg / "cgroup.kill").exists() else Health.WARN,
              f"{my_cg} (cgroup.kill "
              f"{'available' if my_cg and (my_cg / 'cgroup.kill').exists() else 'missing'})"))

    # -- ntsync ------------------------------------------------------------
    if ntsync_available():
        add(Check("kernel", "ntsync", Health.OK, "/dev/ntsync usable (NT sync in-kernel)"))
    elif os.path.exists("/dev/ntsync"):
        add(Check("kernel", "ntsync", Health.WARN,
                  "/dev/ntsync exists but is not rw for this user (check udev rules)"))
    else:
        add(Check("kernel", "ntsync", Health.WARN,
                  "absent -- `sudo modprobe ntsync` and add /etc/modules-load.d/ntsync.conf"))

    # -- sysctl ------------------------------------------------------------
    for name, want, why in TUNABLES:
        raw = sysctl_read(name)
        if not raw:
            continue
        if want is None:
            add(Check("sysctl", name, Health.INFO, f"{raw} -- {why}"))
            continue
        try:
            cur = int(raw)
        except ValueError:
            add(Check("sysctl", name, Health.INFO, raw))
            continue
        good = cur >= want if name == "vm.max_map_count" else cur == want
        add(Check("sysctl", name, Health.OK if good else Health.WARN,
                  f"{cur} (recommended {want}) -- {why}"))

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    add(Check("limits", "RLIMIT_NOFILE",
              Health.OK if soft >= 524288 else Health.WARN,
              f"soft={soft} hard={hard} (>=524288 required for WINEESYNC)"))

    # -- session -----------------------------------------------------------
    wl = os.environ.get("WAYLAND_DISPLAY", "")
    add(Check("session", "wayland", Health.OK if wl else Health.FAIL,
              wl or "WAYLAND_DISPLAY unset -- this engine does not support X11 sessions"))
    add(Check("session", "compositor", Health.INFO,
              os.environ.get("XDG_CURRENT_DESKTOP")
              or ("Hyprland" if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") else "unknown")))
    for o in outputs():
        add(Check("display", o.name, Health.INFO,
                  f"{o.width}x{o.height}@{o.refresh_hz:.3g}Hz scale={o.scale:g}"
                  + (" vrr" if o.vrr else "") + (" hdr" if o.hdr else "")
                  + (" [focused]" if o.focused else "")))

    # -- gpu ---------------------------------------------------------------
    devs = gpus()
    if not devs:
        add(Check("gpu", "topology", Health.FAIL, "no display-class PCI device in sysfs"))
    for g in devs:
        icds = g.icds(prefer_modern=True)
        detail = g.describe()
        if icds:
            detail += " | ICD " + ", ".join(sorted({i.library for i in icds}))
            vk_state, vk_msg = _probe_gpu_vulkan_health(g)
            state = Health.WARN if vk_state is Health.WARN else Health.OK
            detail += f" | {vk_msg}"
        else:
            inactive = [i for i in inactive_vulkan_icds() if i.vendor == g.vendor]
            if g.is_nvidia and g.driver in ("nvidia", "nvidia-drm", "nvidia_drm") and (
                inactive or nvidia_vulkan_library_present()
            ):
                vk_state, vk_msg = _probe_gpu_vulkan_health(g)
                state = Health.OK if vk_state is Health.OK else Health.WARN
                src_note = (
                    "inactive ICD: " + ", ".join(str(i.manifest) for i in inactive)
                    if inactive else "ICD: libGLX_nvidia.so.0"
                )
                detail += f" | {src_note} | {vk_msg}"
            else:
                state = Health.WARN
                if inactive:
                    detail += " | inactive ICD: " + ", ".join(str(i.manifest) for i in inactive)
                else:
                    detail += " | no Vulkan ICD matched"
        add(Check("gpu", f"{g.vendor_name} {g.card}", state, detail))
    if len([g for g in devs if not g.is_software]) > 1:
        chosen = select_gpu("discrete")
        add(Check("gpu", "hybrid policy", Health.INFO,
                  f"discrete -> {chosen.describe() if chosen else 'n/a'}; "
                  f"DRI_PRIME={chosen.dri_prime if chosen else '-'}"))
    if aq_drm := os.environ.get("AQ_DRM_DEVICES", "").strip():
        add(Check("gpu", "AQ_DRM_DEVICES", Health.INFO, aq_drm))
    pci_root = Path("/sys/bus/pci/devices")
    if pci_root.is_dir():
        with suppress(OSError):
            for node in sorted(pci_root.iterdir()):
                if (read_int(node / "class") >> 16) != PCI_CLASS_DISPLAY:
                    continue
                drv_link = node / "driver"
                if drv_link.is_symlink() and drv_link.resolve().name == "vfio-pci":
                    add(Check("gpu", f"vfio {node.name}", Health.INFO,
                              "bound to vfio-pci (unavailable for gaming)"))
    for asus_attr in (
        Path("/sys/devices/virtual/firmware-attributes/asus-armoury/attributes/dgpu_disable/current_value"),
        Path("/sys/devices/platform/asus-nb-wmi/dgpu_disable"),
    ):
        if asus_attr.is_file() and read_first_line(asus_attr) == "1":
            add(Check("gpu", "asus dgpu_disable", Health.INFO,
                      f"1 ({asus_attr}; firmware dGPU power gate active)"))
            break
    gpu_disable_state = Path("/var/lib/gpu-disable/state.json")
    if gpu_disable_state.is_file():
        with suppress(OSError, ValueError):
            st_doc = json.loads(gpu_disable_state.read_text(encoding="utf-8"))
            if isinstance(st_doc, dict) and st_doc.get("action") == "disabled":
                disabled_slots = ", ".join(str(s) for s in (st_doc.get("slots") or ())) or "unknown"
                add(Check("gpu", "gpu-disable-toggle", Health.INFO,
                          f"disabled slots={disabled_slots} (dGPU hidden/staged)"))
    for icd in vulkan_icds():
        add(Check("vulkan", icd.manifest.name, Health.INFO,
                  f"{icd.library} api={icd.api_version} vendor={icd.vendor}"
                  + (" [32-bit]" if icd.is_32bit else "")))
    for icd in inactive_vulkan_icds():
        if icd.vendor == "nvidia":
            msg = (
                f"disabled manifest ({icd.library}, vendor={icd.vendor}) -- "
                "runner will use a user-cached copy for NVIDIA offload"
            )
        else:
            msg = (
                f"disabled manifest ({icd.library}, vendor={icd.vendor}) -- "
                "rename back to .json to re-enable Vulkan on this GPU"
            )
        add(Check("vulkan", icd.manifest.name, Health.WARN, msg))
    for egl_path in inactive_egl_vendors():
        add(Check("egl", egl_path.name, Health.WARN,
                  f"disabled GLVND EGL vendor manifest ({egl_path}) -- "
                  "runner will use a user-cached copy for hybrid NVIDIA offload"))

    # -- nvidia specifics --------------------------------------------------
    if any(g.is_nvidia for g in devs):
        modeset_raw = read_first_line("/sys/module/nvidia_drm/parameters/modeset").upper()
        ver_raw = read_first_line("/sys/module/nvidia/version")
        ver_match = re.prefixmatch(r"^(\d+)", ver_raw)
        has_card = any(g.is_nvidia and g.card.startswith("card") for g in devs)
        cmdline = read_first_line("/proc/cmdline")
        cmdline_off = bool(re.search(r"\bnvidia[-_]drm\.modeset=0\b", cmdline))
        modeset_active = (
            modeset_raw in ("Y", "1") if modeset_raw in ("Y", "1", "N", "0")
            else (not cmdline_off and bool(
                (ver_match and int(ver_match.group(1)) >= 560 and has_card)
                or re.search(r"\bnvidia[-_]drm\.modeset=1\b", cmdline)
            ))
        )
        is_secondary = any(g.boot_vga for g in devs if not g.is_nvidia)
        if modeset_active:
            modeset_status = Health.OK
            modeset_msg = f"active (driver {ver_raw or '>=560'})"
        else:
            modeset_status = Health.WARN if is_secondary else Health.FAIL
            modeset_msg = f"modeset={modeset_raw or 'unset'} " + (
                "(recommended Y; secondary offload active)"
                if is_secondary else "(must be Y for primary Wayland)"
            )
        add(Check("nvidia", "drm modeset", modeset_status, modeset_msg))
        fbdev = read_first_line("/sys/module/nvidia_drm/parameters/fbdev")
        add(Check("nvidia", "drm fbdev", Health.INFO, f"nvidia_drm.fbdev={fbdev or 'unset'}"))
        nv_dirs = nvidia_wine_dirs()
        ngx_dir = next((d for d in nv_dirs if (d / "nvngx.dll").is_file()), None)
        add(Check("nvidia", "nvngx (DLSS)",
                  Health.OK if ngx_dir else Health.WARN,
                  f"found in {ngx_dir}" if ngx_dir
                  else "missing -- install nvidia-utils >= 550 for DLSS in Wine"))

    # -- runtimes & translators --------------------------------------------
    protons = discover_proton_builds()
    if protons:
        add(Check("runtime", "proton builds", Health.OK,
                  ", ".join(f"{b.name} ({b.path.parent.name})" for b in protons[:6])))
    else:
        add(Check("runtime", "proton builds", Health.INFO,
                  "none found in compatibilitytools.d or Steam libraries"))
    for tech in ("dxvk", "vkd3d", "dxvk-nvapi"):
        found_dir = _find_translator_dir(tech, "x64")
        add(Check("runtime", f"{tech} (x64)",
                  Health.OK if found_dir else Health.INFO,
                  str(found_dir) if found_dir else "not found"))

    # -- tools -------------------------------------------------------------
    for binary, desc, pkg in REQUIRED_TOOLS:
        path = shutil.which(binary)
        add(Check("tools", binary, Health.OK if path else Health.FAIL,
                  path or f"REQUIRED -- pacman -S {pkg}"))
    for binary, desc, pkg in OPTIONAL_TOOLS:
        path = shutil.which(binary)
        add(Check("tools", binary, Health.OK if path else Health.INFO,
                  path or f"optional ({desc}) -- pacman -S {pkg}"))
    if gs_bin := shutil.which("gamescope"):
        if have("getcap"):
            cap = run_cmd(["getcap", gs_bin], timeout=2.0)
            has_nice = cap.ok and "cap_sys_nice" in cap.out
            add(Check("tools", "gamescope cap_sys_nice",
                      Health.OK if has_nice else Health.INFO,
                      cap.out.strip() if has_nice else "unset (--rt requires cap_sys_nice=eip)"))

    # -- audio / dbus ------------------------------------------------------
    pw = XDG_RUNTIME_DIR / "pipewire-0"
    add(Check("audio", "pipewire", Health.OK if pw.exists() else Health.WARN,
              str(pw) if pw.exists() else "socket absent -- is pipewire.service running?"))
    for label, addr in (("session", session_bus_address()), ("system", system_bus_address())):
        try:
            conn = DBusConnection(addr)
            add(Check("dbus", f"{label} bus", Health.OK, f"connected as {conn.unique_name}"))
            conn.close()
        except (DBusError, OSError) as exc:
            add(Check("dbus", f"{label} bus", Health.WARN, str(exc)))

    # -- storage -----------------------------------------------------------
    mem = MemInfo.read()
    add(Check("memory", "available", Health.INFO,
              f"{_human_kib(mem.available_kib)} of {_human_kib(mem.total_kib)}"))
    add(Check("engine", "config root", Health.OK if ROOT_DIR.is_dir() else Health.WARN,
              str(ROOT_DIR)))
    return out


def doctor(*, fix: bool, as_json: bool) -> int:
    if fix:
        current = sysctl_read("vm.max_map_count")
        if current.isdecimal() and int(current) < 1048576:
            Log.info("raising vm.max_map_count to the recommended minimum")
            r = run_cmd(["sudo", "-n", "sysctl", "-w", "vm.max_map_count=1048576"], timeout=15)
            (Log.ok if r.ok else Log.warn)(f"sysctl vm.max_map_count: {r.message if not r.ok else 'ok'}")
        if not os.path.exists("/dev/ntsync"):
            r = run_cmd(["sudo", "-n", "modprobe", "ntsync"], timeout=15)
            (Log.ok if r.ok else Log.warn)(
                "modprobe ntsync: " + ("loaded" if r.ok else r.message)
            )

    checks = collect_checks()
    if as_json:
        print(json.dumps(
            [{"group": c.group, "item": c.item, "state": str(c.state),
              "detail": c.detail} for c in checks],
            indent=2,
        ))
    else:
        _render_checks(checks)
    return 1 if any(c.state is Health.FAIL for c in checks) else 0


_HEALTH_STYLE: Final = frozendict({
    Health.OK: ("bold green", Ansi.GREEN, "OK  "),
    Health.WARN: ("bold yellow", Ansi.YELLOW, "WARN"),
    Health.FAIL: ("bold red", Ansi.RED, "FAIL"),
    Health.INFO: ("dim", Ansi.DIM, "  · "),
})


def _render_checks(checks: Sequence[Check]) -> None:
    console = Log.console()
    if console is None:
        group = ""
        for c in checks:
            if c.group != group:
                group = c.group
                print(f"\n[{group}]")
            _, ansi, label = _HEALTH_STYLE[c.state]
            print(f"  {ansi}{label}{Ansi.RESET}  {c.item:<26} {c.detail}")
        return
    from rich import box as _box
    from rich.table import Table as _Table

    t = _Table(title=f"{ENGINE_NAME} {ENGINE_VERSION} :: system diagnostics",
               box=_box.ROUNDED, header_style="bold cyan")
    t.add_column("group", style="cyan", no_wrap=True)
    t.add_column("component", style="white", no_wrap=True)
    t.add_column("state", justify="center", no_wrap=True)
    t.add_column("detail", style="dim", overflow="fold")
    last = ""
    for c in checks:
        style, _, label = _HEALTH_STYLE[c.state]
        t.add_row("" if c.group == last else c.group, c.item,
                  f"[{style}]{label.strip()}[/{style}]", c.detail)
        last = c.group
    console.print(t)


# ==============================================================================
# SECTION 16 -- Validation
# ==============================================================================
def validate(mgr: ProfileManager, targets: Sequence[str] | str | None, *, as_json: bool) -> int:
    if isinstance(targets, str):
        ids = [targets]
    elif targets:
        ids = list(targets)
    else:
        ids = list(mgr.discover_profiles())
    if not ids:
        Log.warn(f"no profiles in {mgr.profiles_dir}")
        return 0
    rows: list[dict[str, Any]] = []
    bad = 0
    for pid in ids:
        row: dict[str, Any] = {"id": pid}
        try:
            prof = mgr.load(pid)
            paths = resolve_paths(prof)
            st = MountEngine.status(paths)
            row |= {
                "name": prof.name,
                "extends": prof.cfg.get("extends", ""),
                "runtime": prof.runtime,
                "game_dir": str(paths.game_dir),
                "game_dir_exists": paths.game_dir.is_dir(),
                "dwarfs": str(paths.dwarfs_image) if paths.dwarfs_image else "",
                "dwarfs_present": bool(paths.dwarfs_image and paths.dwarfs_image.is_file()),
                "executable": paths.executable,
                "mount": str(st.state),
                "installed": profile_installed(prof),
                "configuration": "valid",
                "status": "valid",
            }
            problems: list[str] = []
            if not paths.game_dir.is_dir():
                problems.append("game_dir missing")
            if paths.dwarfs_image is not None and not paths.dwarfs_image.is_file():
                problems.append("dwarfs_image declared but absent")
            if not paths.executable and prof.runtime != "script":
                problems.append("paths.executable unset")
            elif paths.game_dir.is_dir() and (paths.dwarfs_image is None or paths.dwarfs_image.is_file()) and not profile_installed(prof):
                problems.append("executable not found")
            if prof.runtime in ("umu", "proton"):
                umu_cfg = prof.sect("runtime", "umu")
                launcher = str(prof.get("runtime.wine.wine_binary") or "umu-run")
                if launcher == "wine":
                    launcher = "umu-run"
                policy = str(umu_cfg.get("use_umu", "auto") or "auto").strip().lower()
                needs_umu = prof.runtime == "umu" or policy == "always"
                uses_umu = needs_umu or (policy == "auto" and shutil.which(launcher) is not None)
                if uses_umu:
                    if shutil.which(launcher) is None:
                        problems.append(f"runtime launcher missing: {launcher}")
                else:
                    proton_spec = str(umu_cfg.get("proton") or "GE-Proton").strip()
                    if resolve_proton_build(proton_spec) is None:
                        problems.append(f"Proton build not found: {proton_spec} (and {launcher} not installed)")
            elif prof.runtime == "wine" and shutil.which(str(prof.get("runtime.wine.wine_binary") or "wine")) is None:
                problems.append("Wine launcher missing")
            if prof.get("graphics.gamescope.enabled", False) and not have("gamescope"):
                problems.append("gamescope requested but not installed")
            if prof.get("sandbox.enabled", False) and not have("bwrap"):
                problems.append("sandbox requested but bubblewrap is not installed")
            ext = prof.cfg.get("extends")
            for name in ([ext] if isinstance(ext, str) else list(ext or [])):
                if name and name not in mgr.discover_presets():
                    problems.append(f"unknown preset {name}")
            if problems:
                row["status"] = "unavailable"
                row["problems"] = problems
                bad += 1
        except (ConfigError, OSError) as exc:
            row |= {"status": "error", "problems": [str(exc)]}
            bad += 1
        rows.append(row)

    if as_json:
        print(json.dumps(rows, indent=2))
        return 1 if bad else 0

    console = Log.console()
    if console is None:
        for r in rows:
            mark = {"valid": "OK  ", "unavailable": "WARN", "error": "FAIL"}[r["status"]]
            print(f"{mark}  {r['id']:<24} {r.get('name', ''):<28} "
                  f"{r.get('mount', '-'):<10} {'; '.join(r.get('problems', []))}")
    else:
        from rich import box as _box
        from rich.table import Table as _Table

        t = _Table(title="profile validation matrix", box=_box.ROUNDED,
                   header_style="bold cyan")
        for col in ("id", "title", "preset", "runtime", "dwarfs", "mount", "state"):
            t.add_column(col, overflow="fold")
        for r in rows:
            colour = {"valid": "green", "unavailable": "yellow", "error": "red"}[r["status"]]
            t.add_row(
                r["id"], str(r.get("name", "")), str(r.get("extends", "") or "-"),
                str(r.get("runtime", "-")),
                "yes" if r.get("dwarfs_present") else ("declared" if r.get("dwarfs") else "-"),
                str(r.get("mount", "-")),
                f"[{colour}]{r['status']}[/{colour}]"
                + (("\n" + "\n".join(r.get("problems", []))) if r.get("problems") else ""),
            )
        console.print(t)
    return 1 if bad else 0


# ==============================================================================
# SECTION 17 -- Scaffolder
# ==============================================================================
_NOISE_RE: Final = re.compile(
    r"[-_. ]+(?:jc141|fitgirl|dodi|elamigos|gog|steam|repack|rip|multi\d*|"
    r"v?\d+(?:\.\d+)+[a-z0-9]*|build\d+|proper|readnfo)\b.*$",
    re.IGNORECASE,
)
ENGINE_FINGERPRINTS: Final = (
    ("unreal5", ("Engine/Binaries/Win64", "UE5", ".uproject", "Engine/Content/Slate")),
    ("unity", ("UnityPlayer.so", "UnityPlayer.dll", "globalgamemanagers", "GameAssembly")),
    ("godot", (".pck", "godot")),
    ("source", ("hl2_", "bin/engine.so")),
)


class Scaffolder:
    @staticmethod
    def analyse(target: Path) -> dict[str, Any]:
        """Fingerprint a game directory without walking it exhaustively."""
        facts: dict[str, Any] = {
            "dwarfs": "", "engine": "", "windows": False, "native": False,
            "exe": "", "vc_redist": False, "listing": "",
        }
        with suppress(OSError):
            for depth in (0, 1, 2):
                pat = ("/".join(["*"] * depth) + "/*.dwarfs") if depth else "*.dwarfs"
                for dw in sorted(target.glob(pat)):
                    if dw.is_file():
                        facts["dwarfs"] = str(dw.relative_to(target))
                        break
                if facts["dwarfs"]:
                    break
        # DwarFS repacks ship a manifest of the packed tree; use it instead of
        # mounting the image just to look inside.
        listing = ""
        for name in ("dwarfs-tree", "filelist.txt", "contents.txt"):
            with suppress(OSError):
                for depth in (0, 1, 2):
                    pat = ("/".join(["*"] * depth) + "/" + name) if depth else name
                    for f in sorted(target.glob(pat)):
                        if f.is_file():
                            listing = read_text(f, 1 << 20)
                            break
                    if listing:
                        break
            if listing:
                break
        facts["listing"] = listing[:4096]

        haystack = listing
        with suppress(OSError):
            for depth in (1, 2, 3):
                for p in target.glob("/".join(["*"] * depth)):
                    haystack += "\n" + p.name

        for engine, needles in ENGINE_FINGERPRINTS:
            if any(n.lower() in haystack.lower() for n in needles):
                facts["engine"] = engine
                break
        facts["windows"] = ".exe" in haystack.lower()
        facts["vc_redist"] = "vc_redist" in haystack.lower() or "vcredist" in haystack.lower()

        # Prefer an executable named after the directory, then the largest .exe.
        cands: list[tuple[bool, int, Path]] = []
        stem = target.name.lower()
        with suppress(OSError):
            for depth in (1, 2, 3):
                for p in target.glob("/".join(["*"] * depth)):
                    low = p.name.lower()
                    if p.suffix.lower() not in (".exe", ".x86_64", ".bin", ".sh"):
                        continue
                    if low.startswith(("unins", "vc_redist", "vcredist", "dxsetup",
                                       "oalinst", "crashreport", "setup")):
                        continue
                    try:
                        if not p.is_file():
                            continue
                        size = p.stat().st_size
                    except OSError:
                        continue
                    cands.append((stem not in p.stem.lower(), -size, p))
        if cands:
            cands.sort(key=lambda t: (t[0], t[1], str(t[2])))
            best = cands[0][2]
            facts["exe"] = str(best.relative_to(target))
            facts["native"] = best.suffix.lower() != ".exe"
        elif listing:
            # Extract executable candidates from DwarFS manifest listings.
            tree_cands: list[tuple[bool, int, str]] = []
            for raw_line in listing.splitlines():
                rel = raw_line.strip().lstrip("./")
                if not rel or rel.endswith("/"):
                    continue
                p_rel = Path(rel)
                low = p_rel.name.lower()
                if p_rel.suffix.lower() not in (".exe", ".x86_64", ".bin", ".sh"):
                    continue
                if low.startswith(("unins", "vc_redist", "vcredist", "dxsetup",
                                   "oalinst", "crashreport", "setup", "ue4prereq", "ueprereq")):
                    continue
                tree_cands.append((stem not in p_rel.stem.lower(), len(p_rel.parts), rel))
            if tree_cands:
                tree_cands.sort()
                best_rel = tree_cands[0][2]
                facts["exe"] = best_rel
                facts["native"] = Path(best_rel).suffix.lower() != ".exe"
        return facts

    @classmethod
    def scaffold(
        cls, mgr: ProfileManager, target: Path, *, pid: str | None, name: str | None,
        preset: str | None, runtime_choice: str | None = None,
        out: Path | None, overwrite: bool, install: bool,
    ) -> Path:
        target = target.expanduser().resolve()
        if not target.is_dir():
            raise ConfigError(f"{target} is not a directory")
        folder = target.name
        pid = pid or (re.sub(r"[^a-z0-9]+", "_", _NOISE_RE.sub("", folder).lower()).strip("_")
                      or "game")
        name = name or _NOISE_RE.sub("", folder).replace(".", " ").replace("_", " ") \
            .replace("-", " ").strip().title() or pid

        f = cls.analyse(target)
        engine = f["engine"]
        windows = bool(f["windows"]) and not f["native"]
        protons = discover_proton_builds()

        if runtime_choice:
            runtime = runtime_choice
        elif preset in ("base_proton",):
            runtime = "proton"
        elif preset in ("base_proton_umu",):
            runtime = "umu"
        elif windows:
            runtime = "proton" if (protons or have("umu-run")) and engine != "unreal5" else "wine"
        else:
            runtime = "native"

        if preset:
            chosen = preset
        elif runtime == "proton":
            chosen = "base_proton"
        elif runtime == "umu":
            chosen = "base_proton_umu"
        elif runtime == "wine":
            chosen = "base_unreal_engine_5" if engine == "unreal5" else "base_wine_dxvk"
        elif engine == "unity":
            chosen = "base_unity_native"
        else:
            chosen = "base_native"

        exe = f["exe"] or ("game.exe" if runtime in ("wine", "proton", "umu") else f"{pid}.x86_64")

        lines = [
            "# " + "=" * 76,
            f"#  {name}",
            f"#  scaffolded by {ENGINE_NAME} {ENGINE_VERSION} on "
            + time.strftime("%Y-%m-%d"),
            "# " + "=" * 76,
            "",
            f'extends = "{chosen}"',
            "",
            "[meta]",
            f'id = "{pid}"',
            f'name = "{_toml_str(name)}"',
            'icon = "input-gaming"',
            f'genre = "{engine or "unknown"}"',
            f'description = "Auto-scaffolded profile for {_toml_str(name)}."',
            "",
            "[paths]",
            f'game_dir = "{_toml_str(str(target))}"',
        ]
        if f["dwarfs"]:
            lines += [
                f'dwarfs_image = "{_toml_str(f["dwarfs"])}"',
                'dwarfs_mount = ".mnt/dwarfs"',
                'overlay_dir = ".mnt/root"',
                'overlay_storage = ".mnt/upper"',
                'overlay_work = ".mnt/work"',
            ]
        lines += [
            f'executable = "{_toml_str(exe)}"',
            "arguments = []",
            "",
            "[runtime]",
            f'type = "{runtime}"',
        ]
        if runtime == "wine":
            prefix = "files/prefix" if (target / "files" / "prefix").is_dir() else "prefix"
            redist = '["**/VC_redist.x64.exe"]' if f["vc_redist"] else "[]"
            lines += [
                "",
                "[runtime.wine]",
                f'prefix_dir = "{prefix}"',
                'arch = "win64"',
                'sync_mode = "auto"        # ntsync when /dev/ntsync exists',
                "dxvk = true",
                f"vkd3d = {'true' if engine == 'unreal5' else 'false'}",
                'dxvk_nvapi = "auto"',
                'desktop_integration = "isolated"',
                f"redistributables = {redist}",
                "winetricks = []",
            ]
        elif runtime in ("proton", "umu"):
            prefix = "files/compatdata" if (target / "files").is_dir() else "compatdata"
            proton_name = protons[0].name if protons else "GE-Proton"
            lines += [
                "",
                "[runtime.wine]",
                f'prefix_dir = "{prefix}"',
                'arch = "win64"',
                'sync_mode = "auto"',
                "dxvk = true",
                f"vkd3d = {'true' if engine == 'unreal5' else 'false'}",
                'dxvk_nvapi = "auto"',
                "",
                "[runtime.umu]",
                f'use_umu = "{"always" if runtime == "umu" else "auto"}"',
                f'proton = "{_toml_str(proton_name)}"',
                'store = "none"',
                'verb = "waitforexitandrun"',
            ]
        lines += [
            "",
            "# Conditional overlays -- merged only when the predicate holds.",
            "# [when.nvidia.runtime.wine]",
            '# dxvk_nvapi = "auto"',
            "# [when.hybrid.graphics]",
            '# gpu = "discrete"',
            "",
        ]
        out = out or (mgr.profiles_dir / f"{pid}.toml")
        if out.exists() and not overwrite:
            raise ConfigError(f"{out} exists (use --overwrite)")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines), encoding="utf-8")
        Log.ok(f"wrote {out}")
        Log.info(f"detected: engine={engine or 'n/a'} runtime={runtime} "
                 f"dwarfs={'yes' if f['dwarfs'] else 'no'} exe={exe}")
        if install:
            install_desktop(mgr, pid)
        return out


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)[1:-1].replace("\x7f", r"\u007f")


# ==============================================================================
# SECTION 18 -- Desktop integration
# ==============================================================================
def _desktop_arg(value: str) -> str:
    """Desktop Entry Exec quoting is distinct from shell quoting."""
    escaped = value.replace("%", "%%")
    for char in ("\\", '"', "`", "$"):
        escaped = escaped.replace(char, "\\" + char)
    return '"' + escaped + '"'


def install_desktop(mgr: ProfileManager, pid: str) -> Path:
    prof = mgr.load(pid)
    apps = XDG_DATA_HOME / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    target = apps / f"{ENGINE_SLUG}-{pid}.desktop"
    prefix = " ".join(_desktop_arg(x) for x in
                      (sys.executable, str(SELF_PATH), "--root", str(mgr.root)))
    exec_line = f"{prefix} run {_desktop_arg(pid)}"
    gpu_mode = str(prof.get("graphics.gpu", "auto")).strip().lower() or "auto"
    under_gs = bool(prof.get("graphics.gamescope.enabled", False))
    prefers_dgpu = (
        gpu_mode in ("discrete", "nvidia", "amd")
        or (gpu_mode == "auto" and not under_gs)
    )
    body = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={prof.name.replace(chr(10), ' ')}",
        f"Comment={str(prof.get('meta.description') or f'Launch {prof.name}').replace(chr(10), ' ')}",
        f"Exec={exec_line}",
        f"TryExec={sys.executable}",
        f"Icon={prof.icon}",
        "Terminal=false",
        "Categories=Game;",
        "StartupNotify=true",
        f"X-MasterRunner-Profile={pid}",
    ]
    if prefers_dgpu:
        body += ["PrefersNonDefaultGPU=true"]
    body += [
        "",
        "Actions=Mount;Unmount;",
        "",
        "[Desktop Action Mount]",
        "Name=Mount game data",
        f"Exec={prefix} mount {_desktop_arg(pid)}",
        "",
        "[Desktop Action Unmount]",
        "Name=Unmount game data",
        f"Exec={prefix} unmount {_desktop_arg(pid)}",
        "",
    ]
    target.write_text("\n".join(body), encoding="utf-8")
    target.chmod(0o755)
    if have("update-desktop-database"):
        run_cmd(["update-desktop-database", str(apps)], timeout=20)
    Log.ok(f"installed {target}")
    return target


# ==============================================================================
# SECTION 19 -- Selection helpers (targets, FZF)
# ==============================================================================
def catalogue(mgr: ProfileManager, *, show_all: bool) -> list[Profile]:
    profs: list[Profile] = []
    for pid in mgr.discover_profiles():
        try:
            profs.append(mgr.load(pid))
        except ConfigError as exc:
            Log.warn(f"skipping {pid}: {exc}")
    if not show_all:
        profs = [p for p in profs if profile_installed(p)]
    profs.sort(key=lambda p: p.name.lower())
    return profs


def resolve_targets(spec: Sequence[str], pool: Sequence[Profile]) -> list[str]:
    """Accept ids, names, 1-based indices, ranges (`2-5`) and `all`."""
    if not spec:
        return []
    joined = " ".join(spec).strip()
    if joined.lower() in ("all", "*"):
        return [p.pid for p in pool]
    by_id = {p.pid.lower(): p.pid for p in pool}
    by_name = {p.name.lower(): p.pid for p in pool}
    out: list[str] = []
    for tok in re.split(r"[\s,]+", joined):
        if not tok:
            continue
        if m := re.fullmatch(r"(\d+)\s*[-.]{1,2}\s*(\d+)", tok):
            lo, hi = sorted((int(m[1]), int(m[2])))
            for i in range(lo, hi + 1):
                if 1 <= i <= len(pool):
                    out.append(pool[i - 1].pid)
            continue
        if tok.isdigit():
            i = int(tok)
            if 1 <= i <= len(pool):
                out.append(pool[i - 1].pid)
            continue
        low = tok.lower()
        if low in by_id:
            out.append(by_id[low])
        elif low in by_name:
            out.append(by_name[low])
        else:
            partial = [p.pid for p in pool if low in p.pid.lower() or low in p.name.lower()]
            if len(partial) == 1:
                out.append(partial[0])
            elif partial:
                Log.warn(f"{tok!r} is ambiguous: {', '.join(partial)}")
            else:
                Log.warn(f"no profile matches {tok!r}")
    return list(dict.fromkeys(out))


def _fzf_theme() -> list[str]:
    theme = XDG_CONFIG_HOME / "matugen/generated/dusky_tui.json"
    if theme.is_file():
        with suppress(OSError, ValueError):
            d = json.loads(theme.read_text(encoding="utf-8"))
            spec = ",".join(
                f"{k}:{v}" for k, v in {
                    "bg": d.get("bg", "-1"), "fg": d.get("fg", "-1"),
                    "bg+": d.get("muted", "-1"), "fg+": d.get("fg", "-1"),
                    "hl": d.get("error", "-1"), "hl+": d.get("error", "-1"),
                    "header": d.get("accent", "-1"), "info": d.get("warning", "-1"),
                    "pointer": d.get("success", "-1"), "marker": d.get("success", "-1"),
                    "prompt": d.get("accent", "-1"), "border": d.get("muted", "-1"),
                    "label": d.get("accent", "-1"), "spinner": d.get("accent", "-1"),
                }.items()
            )
            return ["--color", spec]
    return ["--color", "border:dim,label:cyan,prompt:cyan,pointer:green,marker:green"]


def _fzf_rows(profs: Sequence[Profile]) -> str:
    rows: list[str] = []
    for i, p in enumerate(profs, 1):
        try:
            st = MountEngine.status(resolve_paths(p)).state
        except ConfigError:
            st = MountState.UNMOUNTED
        gpu = str(p.get("graphics.gpu", "auto"))
        gs = "gs" if p.get("graphics.gamescope.enabled") else "  "
        rows.append(
            f"{p.pid}\t{i:>3} │ {p.name[:32]:<32} │ {p.runtime:<7} │ "
            f"{gpu:<10} │ {gs} │ {str(st):<9} │ {p.get('meta.genre', '') or ''}"
        )
    return "\n".join(rows)


def fzf_pick(profs: Sequence[Profile], *, multi: bool, verb: str) -> list[str]:
    if not have("fzf"):
        Log.warn("fzf not installed")
        return []
    if not profs:
        return []
    argv = [
        "fzf", "--ansi", "--delimiter=\t", "--with-nth=2",
        "--layout=reverse", "--height=60%", "--border=rounded",
        f"--border-label= {verb.upper()} ",
        "--border-label-pos=bottom:3", "--highlight-line",
        "--pointer=▌", "--marker=┃", "--info=inline-right",
        "--prompt", f"{verb} > ",
        "--header",
        ("TAB multi-select · ENTER confirm · ESC cancel" if multi
         else "ENTER launch · ESC cancel"),
        *_fzf_theme(),
    ]
    if multi:
        argv += ["-m", "--bind=tab:toggle+down", "--bind=btab:toggle+up",
                 "--bind=ctrl-a:select-all", "--bind=ctrl-d:deselect-all"]
    r = run_cmd(argv, stdin_data=_fzf_rows(profs), timeout=3600.0)
    if not r.ok:
        return []
    return [ln.split("\t", 1)[0].strip() for ln in r.out.splitlines() if ln.strip()]


# ==============================================================================
# SECTION 20 -- Interactive dashboard
# ==============================================================================
def dashboard(mgr: ProfileManager, *, show_all: bool) -> int:
    console = Log.console()
    if console is None:
        Log.error("the interactive dashboard requires `rich` (pacman -S python-rich)")
        return 1
    from rich import box as _box
    from rich.panel import Panel
    from rich.prompt import Prompt
    from rich.table import Table as _Table

    while True:
        outputs.cache_clear()
        console.clear()
        console.print(Panel.fit(
            f"[bold cyan]{ENGINE_NAME}[/bold cyan] [dim]v{ENGINE_VERSION}[/dim]\n"
            f"[dim]{os.uname().release} · "
            f"{'ntsync' if ntsync_available() else 'fsync'} · "
            f"{len([g for g in gpus() if not g.is_software])} GPU · "
            f"{active_output().width}x{active_output().height}"
            f"@{active_output().refresh_hz:.3g}Hz[/dim]",
            border_style="cyan", box=_box.ROUNDED,
        ))
        mount_table(force=True)
        installed = catalogue(mgr, show_all=False)
        every = catalogue(mgr, show_all=True)
        hidden = len(every) - len(installed)
        pool = every if show_all else installed

        if not pool:
            console.print(Panel(
                f"[yellow]No installed games detected.[/yellow]\n"
                f"[dim]{hidden} profile(s) declared but their game_dir / dwarfs_image "
                f"are not present on disk.\nPress [a] to reveal them, or run "
                f"`{SELF_PATH.name} init <dir>` to scaffold a new profile.[/dim]",
                title="catalogue", border_style="yellow", box=_box.ROUNDED))
        else:
            t = _Table(
                title=(f"{len(installed)} installed"
                       + (f" · {hidden} hidden" if hidden and not show_all else "")
                       + (" · showing all" if show_all else "")),
                box=_box.ROUNDED, header_style="bold cyan",
            )
            t.add_column("#", justify="right", style="bold cyan")
            t.add_column("title", style="white")
            t.add_column("id", style="dim")
            t.add_column("runtime", style="magenta")
            t.add_column("gpu", style="green")
            t.add_column("mount", justify="center")
            for i, p in enumerate(pool, 1):
                try:
                    st = MountEngine.status(resolve_paths(p)).state
                except ConfigError:
                    st = MountState.UNMOUNTED
                badge = {
                    MountState.MOUNTED: "[bold green]mounted[/bold green]",
                    MountState.PARTIAL: "[yellow]partial[/yellow]",
                    MountState.STALE: "[bold red]stale[/bold red]",
                    MountState.UNMOUNTED: "[dim]-[/dim]",
                }[st]
                t.add_row(str(i), p.name, p.pid, p.runtime,
                          str(p.get("graphics.gpu", "auto")), badge)
            console.print(t)

        console.print(
            "\n[bold]commands[/bold]  "
            "[cyan]<n>[/cyan] launch  "
            "[cyan]f[/cyan] fuzzy find  "
            "[yellow]m[/yellow] mount  [yellow]u[/yellow] unmount  "
            "[magenta]d[/magenta] doctor  [magenta]v[/magenta] validate  "
            "[cyan]a[/cyan] toggle hidden  [red]q[/red] quit"
        )
        try:
            choice = Prompt.ask("\n[bold green]>[/bold green]", default="q").strip()
        except (EOFError, KeyboardInterrupt):
            return 0

        low = choice.lower()
        if low in ("q", "quit", "exit"):
            return 0
        if low in ("a", "all"):
            show_all = not show_all
            continue
        if low in ("d", "doctor"):
            doctor(fix=False, as_json=False)
            Prompt.ask("\n[dim]enter to continue[/dim]", default="")
            continue
        if low in ("v", "validate"):
            validate(mgr, None, as_json=False)
            Prompt.ask("\n[dim]enter to continue[/dim]", default="")
            continue
        if low in ("f", "/", "s"):
            picks = fzf_pick(pool, multi=False, verb="launch")
            if picks:
                _launch_many(mgr, picks, RunOptions())
                Prompt.ask("\n[dim]enter to continue[/dim]", default="")
            continue
        if low == "m" or low.startswith("m "):
            rest = choice[1:].strip()
            targets = resolve_targets([rest], pool) if rest else fzf_pick(
                pool, multi=True, verb="mount")
            cmd_mount(mgr, targets, show_all=True, dry_run=False, unmount=False)
            Prompt.ask("\n[dim]enter to continue[/dim]", default="")
            continue
        if low == "u" or low.startswith("u "):
            rest = choice[1:].strip()
            targets = resolve_targets([rest], pool) if rest else fzf_pick(
                pool, multi=True, verb="unmount")
            cmd_mount(mgr, targets, show_all=True, dry_run=False, unmount=True)
            Prompt.ask("\n[dim]enter to continue[/dim]", default="")
            continue
        targets = resolve_targets([choice], pool)
        if targets:
            _launch_many(mgr, targets[:1], RunOptions())
            Prompt.ask("\n[dim]enter to continue[/dim]", default="")


def _launch_many(mgr: ProfileManager, pids: Sequence[str], opts: RunOptions) -> int:
    rc = 0
    for pid in pids:
        session: GameSession | None = None
        try:
            outputs.cache_clear()
            gpus.cache_clear()
            vulkan_icds.cache_clear()
            inactive_vulkan_icds.cache_clear()
            inactive_egl_vendors.cache_clear()
            discover_proton_builds.cache_clear()
            prof = mgr.load(pid, use_cache=False)
            session = GameSession(mgr, prof, opts)
            rc = session.run() or rc
        except ConfigError as exc:
            Log.error(str(exc))
            if session is None and not opts.dry_run:
                _append_session_record({"t": time.time(), "profile": pid,
                                        "engine": ENGINE_VERSION, "stage": "profile",
                                        "error": str(exc)[:512], "rc": 78, "seconds": 0})
            rc = 78
        except TimeoutError as exc:
            Log.error(str(exc))
            if not opts.dry_run:
                _append_session_record({"t": time.time(), "profile": pid,
                                        "engine": ENGINE_VERSION, "stage": "lock",
                                        "error": str(exc)[:512], "rc": 75, "seconds": 0})
            rc = 75
        except Exception as exc:  # last-resort guard: never kill the dashboard
            Log.error(f"unhandled error running {pid}: {exc!r}")
            if Log.level >= Verbosity.VERBOSE:
                traceback.print_exc()
            rc = 70
    return rc

# ==============================================================================
# SECTION 21 -- Listing / status
# ==============================================================================
def resolve_profile_icon(prof: Profile, paths: GamePaths | None = None) -> str:
    """Resolve a profile's icon with a bounded 2-level game_dir fallback."""
    icon = (prof.icon or "").strip() or "applications-games"
    if not icon.startswith("/") or Path(icon).is_file():
        return icon
    game_dir = paths.game_dir if paths is not None else None
    if game_dir is None:
        with suppress(ConfigError):
            game_dir = resolve_paths(prof).game_dir
    if game_dir is not None and game_dir.is_dir():
        for name in ("icon.png", "icon.ico", "icon.svg", "steam.png"):
            cand = game_dir / name
            if cand.is_file():
                return str(cand)
        for pat in ("*.ico", "*.png", "*.svg"):
            with suppress(OSError):
                for depth in (0, 1):
                    glob_pat = f"*/{pat}" if depth else pat
                    for match in sorted(game_dir.glob(glob_pat)):
                        if match.is_file():
                            return str(match)
    return "applications-games"


def cmd_list(mgr: ProfileManager, *, show_all: bool, as_json: bool) -> int:
    profs = catalogue(mgr, show_all=show_all)
    every = catalogue(mgr, show_all=True)
    hidden = len(every) - len([p for p in every if profile_installed(p)])
    if as_json:
        mount_table(force=True)
        rows = []
        for p in profs:
            paths = None
            mstate = "unmounted"
            uses_dwarfs = False
            with suppress(ConfigError, OSError):
                paths = resolve_paths(p)
                uses_dwarfs = paths.uses_dwarfs
                mstate = str(MountEngine.status(paths).state)
            rows.append({
                "id": p.pid,
                "name": p.name,
                "runtime": p.runtime,
                "extends": p.cfg.get("extends", ""),
                "game_dir": str(p.get("paths.game_dir", "")),
                "installed": profile_installed(p),
                "icon": resolve_profile_icon(p, paths),
                "gpu": str(p.get("graphics.gpu", "auto") or "auto"),
                "genre": str(p.get("meta.genre", "") or ""),
                "mount_state": mstate,
                "uses_dwarfs": uses_dwarfs,
            })
        print(json.dumps(rows, indent=2))
        return 0
    console = Log.console()
    if console is None:
        for p in profs:
            flag = "*" if profile_installed(p) else " "
            print(f"{flag} {p.pid:<26} {p.name:<32} {p.runtime:<8} "
                  f"{p.cfg.get('extends', '') or '-'}")
        if hidden and not show_all:
            print(f"\n{hidden} not-installed profile(s) hidden; use --all")
        return 0
    from rich import box as _box
    from rich.table import Table as _Table

    t = _Table(title=f"profiles in {mgr.profiles_dir}", box=_box.ROUNDED,
               header_style="bold cyan")
    for col in ("id", "title", "preset", "runtime", "game_dir", "state"):
        t.add_column(col, overflow="fold")
    for p in profs:
        ok = profile_installed(p)
        t.add_row(p.pid, p.name, str(p.cfg.get("extends", "") or "-"), p.runtime,
                  str(p.get("paths.game_dir", "")),
                  "[green]installed[/green]" if ok else "[dim]absent[/dim]")
    console.print(t)
    presets = mgr.discover_presets()
    pt = _Table(title="preset archetypes", box=_box.ROUNDED, header_style="bold cyan")
    pt.add_column("preset", style="blue")
    pt.add_column("source", style="dim", overflow="fold")
    for name, path in sorted(presets.items()):
        pt.add_row(name, str(path) if path.is_file() else "<built-in>")
    console.print(pt)
    if hidden and not show_all:
        console.print(f"[dim]{hidden} not-installed profile(s) hidden; use --all[/dim]")
    return 0


def cmd_status(mgr: ProfileManager, *, show_all: bool, as_json: bool) -> int:
    mount_table(force=True)
    rows: list[dict[str, Any]] = []
    for p in catalogue(mgr, show_all=show_all):
        try:
            paths = resolve_paths(p)
        except ConfigError as exc:
            rows.append({"id": p.pid, "state": "error", "detail": str(exc)})
            continue
        st = MountEngine.status(paths)
        rows.append({
            "id": p.pid, "name": p.name, "state": str(st.state),
            "dwarfs": st.dwarfs, "overlay": st.overlay,
            "stale": [str(s) for s in st.stale],
            "root": str(paths.root),
        })
    if as_json:
        print(json.dumps(rows, indent=2))
        return 0
    console = Log.console()
    if console is None:
        for r in rows:
            print(f"{r.get('state', '?'):<10} {r['id']:<26} {r.get('root', '')}")
        return 0
    from rich import box as _box
    from rich.table import Table as _Table

    t = _Table(title="mount status", box=_box.ROUNDED, header_style="bold cyan")
    for col in ("id", "title", "dwarfs", "union", "state", "game root"):
        t.add_column(col, overflow="fold")
    badge = {"mounted": "[green]mounted[/green]", "partial": "[yellow]partial[/yellow]",
             "stale": "[red]stale[/red]", "unmounted": "[dim]-[/dim]",
             "error": "[red]error[/red]"}
    for r in rows:
        t.add_row(r["id"], str(r.get("name", "")),
                  "yes" if r.get("dwarfs") else "-",
                  "yes" if r.get("overlay") else "-",
                  badge.get(str(r.get("state")), str(r.get("state"))),
                  str(r.get("root", r.get("detail", ""))))
    console.print(t)
    return 0


def cmd_mount(mgr: ProfileManager, targets: Sequence[str], *, show_all: bool,
              dry_run: bool, unmount: bool) -> int:
    pool = catalogue(mgr, show_all=True) if (show_all or unmount) \
        else catalogue(mgr, show_all=False)
    pids = resolve_targets(targets, pool) if targets else fzf_pick(
        pool, multi=True, verb="unmount" if unmount else "mount")
    if not pids:
        Log.warn("nothing selected")
        return 0
    rc = 0
    for pid in pids:
        try:
            p = mgr.load(pid)
            paths = resolve_paths(p)
        except ConfigError as exc:
            Log.error(str(exc))
            rc = 78
            continue
        fn = MountEngine.unmount if unmount else MountEngine.mount
        locks = mount_lock_keys(paths)
        try:
            if dry_run:
                worked = fn(p, paths, dry_run=True)
            else:
                with ExitStack() as stack, fatal_signal_guard(defer=unmount):
                    for key in locks:
                        stack.enter_context(file_lock(RUNTIME_DIR / f"{key}.lock", timeout=10))
                    worked = fn(p, paths)
            if not worked:
                rc = 74
        except (ConfigError, TimeoutError) as exc:
            Log.error(str(exc))
            rc = 74
    return rc


def cmd_unmount_all(mgr: ProfileManager, *, dry_run: bool) -> int:
    mount_table(force=True)
    n = 0
    rc = 0
    for p in catalogue(mgr, show_all=True):
        try:
            paths = resolve_paths(p)
        except ConfigError:
            continue
        if not paths.uses_dwarfs:
            continue
        locks = mount_lock_keys(paths)
        try:
            if dry_run:
                table = mount_table(force=True)
                if not any(table.is_mount(mp) for mp in (paths.overlay_dir, paths.dwarfs_mount)):
                    continue
                Log.info(f"detaching {p.pid}")
                if not MountEngine.unmount(p, paths, dry_run=True):
                    rc = 74
            else:
                with ExitStack() as stack, fatal_signal_guard(defer=True):
                    for key in locks:
                        stack.enter_context(file_lock(RUNTIME_DIR / f"{key}.lock", timeout=10))
                    table = mount_table(force=True)
                    if not any(table.is_mount(mp) for mp in (paths.overlay_dir, paths.dwarfs_mount)):
                        continue
                    Log.info(f"detaching {p.pid}")
                    if not MountEngine.unmount(p, paths):
                        rc = 74
            n += 1
        except (ConfigError, TimeoutError) as exc:
            Log.error(str(exc))
            rc = 74
    Log.ok(f"sweep complete; {n} profile(s) touched")
    return rc


def cmd_init_config(mgr: ProfileManager, force: bool) -> int:
    mgr.root.mkdir(parents=True, exist_ok=True)
    mgr.profiles_dir.mkdir(parents=True, exist_ok=True)
    mgr.presets_dir.mkdir(parents=True, exist_ok=True)
    for d in (STATE_DIR, CACHE_DIR, RUNTIME_DIR):
        d.mkdir(parents=True, exist_ok=True)
    cfg = mgr.root / "config.toml"
    if cfg.exists() and not force:
        Log.warn(f"{cfg} exists (use --force to overwrite)")
    else:
        cfg.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
        Log.ok(f"wrote {cfg}")
    for name, body in DEFAULT_PRESETS.items():
        dst = mgr.presets_dir / f"{name}.toml"
        if dst.exists() and not force:
            continue
        dst.write_text(body, encoding="utf-8")
        Log.ok(f"wrote {dst}")
    Log.info(f"profiles directory: {mgr.profiles_dir}")
    return 0


# ==============================================================================
# SECTION 22 -- CLI
# ==============================================================================
KNOWN_COMMANDS: Final = frozenset({
    "run", "menu", "tui", "fzf", "select", "list", "ls", "status", "mount",
    "unmount", "umount", "unmount-all", "validate", "init", "init-config",
    "doctor", "desktop", "desktop-all", "install-desktop", "install-all-desktops",
    "env", "version", "help",
})


def _add_launch_override_args(p: argparse.ArgumentParser) -> None:
    """Register launch-configuration override flags shared by `run` and `env`."""
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   dest="overrides",
                   help="dotted override, e.g. --set graphics.gamescope.width=1280")
    p.add_argument("--gpu", metavar="GPU",
                   help="GPU selector: auto, discrete, integrated, primary, nvidia, amd, intel, or PCI/card ID")
    p.add_argument("--gamescope", action="store_true", default=None)
    p.add_argument("--no-gamescope", action="store_false", dest="gamescope")
    p.add_argument("--res", "--gamescope-res", dest="res", metavar="WxH", help="gamescope internal render size")
    p.add_argument("--output-res", "--gamescope-out-res", dest="output_res", metavar="WxH", help="gamescope output size")
    p.add_argument("--mode", "--gamescope-mode", dest="mode", choices=["borderless", "fullscreen", "windowed"])
    p.add_argument("--fsr", "--gamescope-fsr", dest="fsr", action="store_true", help="gamescope -F fsr")
    p.add_argument("--sharpness", "--gamescope-sharpness", dest="sharpness", type=int)
    p.add_argument("--tearing", "--gamescope-tearing", dest="tearing", action="store_true")
    p.add_argument("--vrr", action="store_true", help="gamescope --adaptive-sync")
    p.add_argument("--hdr", action="store_true")
    p.add_argument("--fps", "--fps-limit", type=int, dest="fps")
    p.add_argument("--mangohud", action="store_true", default=None)
    p.add_argument("--no-mangohud", action="store_false", dest="mangohud")
    p.add_argument("--gamemode", action="store_true", default=None)
    p.add_argument("--no-gamemode", action="store_false", dest="gamemode")
    p.add_argument("--sync", choices=[str(s) for s in SyncMode])
    p.add_argument("--wine", dest="wine_bin", metavar="BIN")
    p.add_argument("--wine-debug", metavar="CHANNELS")
    p.add_argument("--nvapi", "--dxvk-nvapi", dest="nvapi", action="store_true", help="enable DXVK-NVAPI + DLSS")
    p.add_argument("--affinity", metavar="SPEC", help="0-7 | pcores | smt-off")
    p.add_argument("--sandbox", action="store_true", default=None)
    p.add_argument("--no-sandbox", action="store_false", dest="sandbox")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=SELF_PATH.name,
        description=f"{ENGINE_NAME} {ENGINE_VERSION} - declarative Arch/Wayland game runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  %(prog)s                       interactive dashboard\n"
            "  %(prog)s <profile>             shorthand for `run <profile>`\n"
            "  %(prog)s run witcher3 --gamescope --fps 120 --set graphics.gpu=discrete\n"
            "  %(prog)s doctor --fix\n"
            "  %(prog)s init ~/Games/SomeRepack --install-desktop\n"
        ),
    )
    ap.add_argument("--version", action="version",
                    version=f"{ENGINE_NAME} {ENGINE_VERSION}")
    ap.add_argument("-v", "--verbose", action="count", default=0,
                    help="repeat for trace output")
    ap.add_argument("-q", "--quiet", action="store_true")
    ap.add_argument("--plain", action="store_true", help="disable rich rendering")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="machine-readable output where supported")
    ap.add_argument("--root", type=Path, default=None,
                    help=f"config root (default {ROOT_DIR})")
    sub = ap.add_subparsers(dest="command")

    # ---- run -------------------------------------------------------------
    r = sub.add_parser("run", help="launch a profile")
    r.add_argument("profile")
    _add_launch_override_args(r)
    r.add_argument("--reprovision", action="store_true",
                   help="force redistributable/winetricks re-run")
    r.add_argument("--no-mount", action="store_true")
    r.add_argument("--keep-mounted", action="store_true")
    r.add_argument("-n", "--dry-run", action="store_true")
    _add_json(r)
    r.add_argument("args", nargs="*",
                   help="tokens after a bare `--` are forwarded to the game")

    for name, helptext in (("menu", "interactive dashboard"), ("tui", None)):
        m = sub.add_parser(name, help=helptext or argparse.SUPPRESS)
        m.add_argument("--all", action="store_true")

    for name in ("fzf", "select"):
        f = sub.add_parser(name, help="fuzzy pick and launch" if name == "fzf"
                           else argparse.SUPPRESS)
        f.add_argument("--all", action="store_true")

    for name in ("list", "ls"):
        lp = sub.add_parser(name, help="list profiles" if name == "list"
                            else argparse.SUPPRESS)
        lp.add_argument("--all", action="store_true")
        _add_json(lp)

    s = sub.add_parser("status", help="mount / runtime status")
    s.add_argument("--all", action="store_true")
    _add_json(s)

    for name in ("mount", "unmount", "umount"):
        mp = sub.add_parser(name, help=f"{name} game data" if name != "umount"
                            else argparse.SUPPRESS)
        mp.add_argument("profiles", nargs="*")
        mp.add_argument("--all", action="store_true")
        mp.add_argument("-n", "--dry-run", action="store_true")

    ua = sub.add_parser("unmount-all", help="detach every active profile")
    ua.add_argument("-n", "--dry-run", action="store_true")

    v = sub.add_parser("validate", help="validate profile definitions")
    v.add_argument("profile", nargs="*")
    v.add_argument("--all", action="store_true")
    _add_json(v)

    i = sub.add_parser("init", help="scaffold a profile from a game directory")
    i.add_argument("path", type=Path)
    i.add_argument("--id")
    i.add_argument("--name")
    i.add_argument("--preset")
    i.add_argument("--runtime", choices=["native", "wine", "proton", "umu", "script"],
                   help="override auto-detected runtime type")
    i.add_argument("--output", type=Path)
    i.add_argument("--overwrite", action="store_true")
    i.add_argument("--install-desktop", action="store_true")

    ic = sub.add_parser("init-config", help="write default config.toml + presets")
    ic.add_argument("--force", action="store_true")

    d = sub.add_parser("doctor", help="system diagnostics")
    d.add_argument("--fix", action="store_true", help="apply sysctl/module fixes via sudo")
    _add_json(d)

    for name in ("desktop", "install-desktop"):
        dk = sub.add_parser(name, help="install a .desktop entry" if name == "desktop" else argparse.SUPPRESS)
        dk.add_argument("profile")

    for name in ("desktop-all", "install-all-desktops"):
        dka = sub.add_parser(name, help="install entries for every profile" if name == "desktop-all" else argparse.SUPPRESS)
        dka.add_argument("--all", action="store_true")

    e = sub.add_parser("env", help="print the resolved launch environment")
    e.add_argument("profile")
    _add_launch_override_args(e)
    _add_json(e)

    sub.add_parser("version", help="print engine version")
    sub.add_parser("help", help="show CLI help")

    return ap


def _add_json(p: argparse.ArgumentParser) -> None:
    """Allow `--json` on either side of the subcommand.

    `default=SUPPRESS` means the sub-parser only *sets* the attribute when the
    flag is actually present, so a global `--json` placed before the subcommand
    is never silently reset to False.
    """
    p.add_argument("--json", action="store_true", dest="as_json",
                   default=argparse.SUPPRESS,
                   help="machine-readable output")


def overrides_from_args(ns: argparse.Namespace) -> TomlDict:
    tree: TomlDict = {}

    def put(dotted: str, value: Any) -> None:
        keys = dotted.split(".")
        node = tree
        for k in keys[:-1]:
            node = node.setdefault(k, {})
        node[keys[-1]] = value

    for spec in getattr(ns, "overrides", []) or []:
        if "=" not in spec:
            raise ConfigError(f"--set expects KEY=VALUE, got {spec!r}")
        key, _, raw = spec.partition("=")
        dotted_set(tree, key.strip(), raw)

    if getattr(ns, "gpu", None):
        put("graphics.gpu", ns.gpu)
    if getattr(ns, "gamescope", None) is not None:
        put("graphics.gamescope.enabled", ns.gamescope)
    for attr, wkey, hkey in (("res", "graphics.gamescope.width", "graphics.gamescope.height"),
                             ("output_res", "graphics.gamescope.output_width",
                              "graphics.gamescope.output_height")):
        raw = getattr(ns, attr, None)
        if raw:
            m = re.fullmatch(r"(\d+)\s*[xX*]\s*(\d+)", str(raw).strip())
            if not m:
                raise ConfigError(f"--{attr.replace('_', '-')} expects WxH, got {raw!r}")
            put(wkey, int(m[1]))
            put(hkey, int(m[2]))
            put("graphics.gamescope.enabled", True)
    if getattr(ns, "mode", None):
        put("graphics.gamescope.mode", ns.mode)
        put("graphics.gamescope.enabled", True)
    if getattr(ns, "tearing", False):
        put("graphics.gamescope.immediate_flips", True)
        put("graphics.gamescope.enabled", True)
    if getattr(ns, "fsr", False):
        put("graphics.gamescope.filter", "fsr")
        put("graphics.gamescope.enabled", True)
    if getattr(ns, "sharpness", None) is not None:
        put("graphics.gamescope.fsr_sharpness", ns.sharpness)
    if getattr(ns, "vrr", False):
        put("graphics.gamescope.adaptive_sync", True)
    if getattr(ns, "hdr", False):
        put("graphics.hdr", True)
        put("graphics.gamescope.hdr", True)
    if getattr(ns, "fps", None) is not None:
        put("performance.fps_limit", ns.fps)
    if getattr(ns, "mangohud", None) is not None:
        put("performance.mangohud", ns.mangohud)
    if getattr(ns, "gamemode", None) is not None:
        put("performance.gamemode", ns.gamemode)
    if getattr(ns, "affinity", None):
        put("performance.cpu_affinity", ns.affinity)
    if getattr(ns, "sync", None):
        put("runtime.wine.sync_mode", ns.sync)
    if getattr(ns, "wine_bin", None):
        put("runtime.wine.wine_binary", ns.wine_bin)
    if getattr(ns, "wine_debug", None):
        put("runtime.wine.debug", ns.wine_debug)
    if getattr(ns, "nvapi", False):
        put("runtime.wine.dxvk_nvapi", True)
    if getattr(ns, "sandbox", None) is not None:
        put("sandbox.enabled", ns.sandbox)
    return tree


def cmd_env(mgr: ProfileManager, ns: argparse.Namespace) -> int:
    prof = mgr.load(ns.profile, overrides=overrides_from_args(ns))
    paths = resolve_paths(prof)
    pipe = PipelineBuilder(prof, paths, [], dry_run=True)
    under_gs = pipe.gamescope_enabled
    builder = EnvironmentBuilder(prof, paths, dry_run=True, config_root=mgr.root)
    env = builder.build(under_gamescope=under_gs)
    delta = {k: v for k, v in env.items() if os.environ.get(k) != v}
    removed = sorted(set(os.environ) - set(env))
    argv: list[str] = []
    with suppress(ConfigError):
        argv, _ = pipe.build(
            under_gamescope=under_gs,
            shim_path=builder.shim_path,
            proton_build=builder.proton_build,
            use_umu=builder.use_umu,
            nvidia_egl_manifest=builder.nvidia_egl_manifest,
            nvidia_vk_manifest=builder.nvidia_vk_manifest,
            selected_gpu=builder.gpu,
        )
    if ns.as_json:
        print(json.dumps({
            "env": delta,
            "unset": removed,
            "notes": builder.notes,
            "argv": argv,
            "gpu": builder.gpu.describe() if builder.gpu else None,
            "proton": str(builder.proton_build.path) if builder.proton_build else None,
            "use_umu": builder.use_umu,
        }, indent=2))
    else:
        for k in removed:
            print(f"unset {k}")
        for k in sorted(delta):
            print(f"export {k}={shlex.quote(delta[k])}")
        if argv:
            print("exec " + shlex.join(argv))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    # Bare `master_runner.py <profile>` is shorthand for `run <profile>`.
    if args and not args[0].startswith("-") and args[0] not in KNOWN_COMMANDS:
        cand = args[0]
        if (PROFILES_DIR / f"{cand}.toml").is_file() or Path(cand).is_file():
            args.insert(0, "run")

    ap = build_parser()
    ns = ap.parse_args(args)

    if ns.quiet:
        Log.level = Verbosity.QUIET
    elif ns.verbose >= 2:
        Log.level = Verbosity.TRACE
    elif ns.verbose == 1:
        Log.level = Verbosity.VERBOSE
    if ns.plain:
        os.environ["MASTER_RUNNER_PLAIN"] = "1"
        Log._rich, Log._rich_probed = None, True

    raise_nofile()
    mgr = ProfileManager(ns.root.expanduser().resolve() if ns.root else ROOT_DIR)

    try:
        match ns.command:
            case None | "menu" | "tui":
                return dashboard(mgr, show_all=getattr(ns, "all", False))

            case "fzf" | "select":
                pool = catalogue(mgr, show_all=ns.all)
                if not pool:
                    Log.warn("no installed games (try --all)")
                    return 0
                return _launch_many(mgr, fzf_pick(pool, multi=False, verb="launch"),
                                    RunOptions())

            case "list" | "ls":
                return cmd_list(mgr, show_all=ns.all, as_json=ns.as_json)

            case "status":
                return cmd_status(mgr, show_all=ns.all, as_json=ns.as_json)

            case "mount":
                return cmd_mount(mgr, ns.profiles, show_all=ns.all,
                                 dry_run=ns.dry_run, unmount=False)

            case "unmount" | "umount":
                return cmd_mount(mgr, ns.profiles, show_all=ns.all,
                                 dry_run=ns.dry_run, unmount=True)

            case "unmount-all":
                return cmd_unmount_all(mgr, dry_run=ns.dry_run)

            case "validate":
                return validate(mgr, None if getattr(ns, "all", False) else ns.profile, as_json=ns.as_json)

            case "doctor":
                return doctor(fix=ns.fix, as_json=ns.as_json)

            case "init":
                Scaffolder.scaffold(
                    mgr, ns.path, pid=ns.id, name=ns.name, preset=ns.preset,
                    runtime_choice=ns.runtime,
                    out=ns.output, overwrite=ns.overwrite, install=ns.install_desktop,
                )
                return 0

            case "init-config":
                return cmd_init_config(mgr, ns.force)

            case "desktop" | "install-desktop":
                install_desktop(mgr, ns.profile)
                return 0

            case "desktop-all" | "install-all-desktops":
                for p in catalogue(mgr, show_all=ns.all):
                    with suppress(ConfigError, OSError):
                        install_desktop(mgr, p.pid)
                return 0

            case "env":
                return cmd_env(mgr, ns)

            case "version":
                print(f"{ENGINE_NAME} {ENGINE_VERSION}")
                return 0

            case "help":
                ap.print_help()
                return 0

            case "run":
                forwarded = list(ns.args or [])
                prof = mgr.load(ns.profile, overrides=overrides_from_args(ns),
                                use_cache=False)
                opts = RunOptions(
                    extra_args=forwarded,
                    dry_run=ns.dry_run,
                    reprovision=ns.reprovision,
                    no_mount=ns.no_mount,
                    keep_mounted=ns.keep_mounted,
                    json_out=ns.as_json,
                )
                return GameSession(mgr, prof, opts).run()

            case other:
                ap.error(f"unknown command {other!r}")
                return 64
    except ConfigError as exc:
        Log.error(str(exc))
        return 78            # EX_CONFIG
    except BrokenPipeError:
        with suppress(OSError):
            sys.stdout.close()
        return 0
    except KeyboardInterrupt as exc:
        Log.warn(str(exc) or "interrupted")
        return 128 + int(getattr(exc, "signum", signal.SIGINT))
    except Exception as exc:
        Log.error(f"fatal: {exc!r}")
        if Log.level >= Verbosity.VERBOSE:
            traceback.print_exc()
        return 70            # EX_SOFTWARE


if __name__ == "__main__":
    sys.exit(main())
