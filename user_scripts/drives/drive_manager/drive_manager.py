#!/usr/bin/env python3
"""
==============================================================================
 UNIVERSAL DRIVE MANAGER — PLATINUM HYBRID EDITION (2026.12 / ARCH BLEEDING-EDGE)
 ------------------------------------------------------------------------------
 Target stack : Arch Linux, Linux 7.3+ (7.4 tested), Python 3.15+,
                util-linux 2.42+, cryptsetup 2.8+, systemd 262+,
                rclone 1.76+, fusermount3 3.18+, lsof 4.99+, Wayland/Hyprland
 Runtime deps : python-rich python-keyring python-secretstorage
                util-linux coreutils cryptsetup lsof sudo systemd
 FTP deps     : rclone fuse3, user systemd manager, Secret Service

 Design:
  - Kernel-native truth sources: /proc/self/mountinfo (parent_id stack, maj:min
    match, btrfs anon-dev aware, nested submount inspection),
    /sys/class/block/*/holders + dm/uuid (live, stale, and ghost mapper
    discovery), /sys/.../queue/{rotational,discard_max_bytes}, direct
    'blkid -p' superblock verification on freshly opened dm-crypt nodes.
  - sudo boundary: 'sudo -v' primed once on the main thread, kept alive by a
    daemon thread (sudo -n -v / 60 s); every privileged command runs via
    'sudo -n' (with coreutils 'timeout' for timed calls) so a password prompt
    never collides with a cryptsetup stdin pipe. Interruptible privileged
    children are tracked and cleanly signalled via 'sudo -n kill' on Ctrl-C /
    SIGTERM / SIGHUP.
  - Interactive prompts (passphrase, FTP credentials, busy-process resolver)
    run ONLY on the main thread. Parallel workers return NEEDS_PASSPHRASE or
    NEEDS_INTERACTION for sequential main-thread completion.
  - cryptsetup 2.8+: open --type luks|bitlk --tries 1 --key-file - ;
    --allow-discards (plus --perf-no_{read,write}_workqueue for LUKS) only on
    non-rotational media; close -> 5x retry -> close --deferred (reported as
    failure until holders exit).
  - mount 2.42+: mount -i --mkdir -t <fs> -o <opts> --source <dev> --target ...;
    NTFS always uses the Linux 7.1+ in-kernel 'ntfs' driver ('ntfs3' and
    'ntfs-3g' are never used). Non-POSIX filesystems always receive invoking
    user uid/gid.
  - TRIM: fstrim dispatched as a transient systemd unit (systemd-run --collect
    --no-block, idle IO class) only when non-rotational, writable,
    discard-capable, and no discard mount option is active; cancelled safely
    during teardown.
  - CPU Accelerator: ref-counted KDF-only helper that temporarily onlines
    offlined performance cores in a single batched call during cryptsetup open.
  - Lifecycle Hooks: configurable pre_lock, post_lock, and post_unlock commands.
  - Strict exit codes: 0 ok, 1 operational/config failure, 130 user cancel.
==============================================================================
"""

import argparse
import enum
import fcntl
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NamedTuple

lazy import atexit
lazy import configparser
lazy import getpass
lazy import json
lazy import shutil
lazy from concurrent.futures import ThreadPoolExecutor, as_completed
lazy import keyring
lazy import keyring.errors
lazy import secretstorage

try:
    from rich.align import Align
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel
    from rich.prompt import Prompt
    from rich.table import Table
except ImportError as exc:
    sys.stderr.write(
        f"[ERROR] Missing Python library: {exc.name}\n"
        "        Install once: sudo pacman -S --needed python-rich python-keyring python-secretstorage\n"
    )
    sys.exit(1)

# ------------------------------------------------------------------------------
#  CONSTANTS
# ------------------------------------------------------------------------------
VERSION: Final = "2026.12.1"
DM_SETTLE_TIMEOUT: Final = 2.0          # brief dm-node appearance grace after cryptsetup open
DM_SETTLE_POLL: Final = 0.05
CRYPTSETUP_TIMEOUT: Final = 180         # argon2id on a throttled laptop can take >30 s
LSOF_TIMEOUT: Final = 15.0
FLUSHBUFS_TIMEOUT: Final = 10.0
LOCK_MAX_RETRIES: Final = 5
LOCK_RETRY_DELAY: Final = 1.0
UMOUNT_MAX_ATTEMPTS: Final = 5
SIGTERM_GRACE: Final = 5.0
KEYRING_SERVICE: Final = "drive_manager"
KEYRING_GET_TIMEOUT: Final = 10
KEYRING_SET_TIMEOUT: Final = 60
SUDO_KEEPALIVE_INTERVAL: Final = 60
MAX_PARALLEL: Final = 8
MAX_PARALLEL_KDF: Final = 2             # concurrent Argon2 opens (RAM pressure)
ATTEMPT_HISTORY_CAP: Final = 50
ATTEMPT_HISTORY_SHOW: Final = 6
HOOK_TIMEOUT: Final = 120.0

EXIT_OK: Final = 0
EXIT_FAIL: Final = 1
EXIT_CANCEL: Final = 130

NON_POSIX_FSTYPES: Final = frozenset({"ntfs", "vfat", "exfat", "msdos"})
TRIM_FSTYPES: Final = frozenset({"ext4", "xfs", "f2fs", "vfat", "exfat", "ntfs", "btrfs"})
LSOF_EXEMPT_NETWORK_FSTYPES: Final = frozenset({"nfs", "nfs4", "cifs", "smb3"})
FSTYPE_ALIASES: Final = {"fat32": "vfat", "fat": "vfat"}
PRUNE_ROOTS: Final = (Path("/mnt"), Path("/media"), Path("/run/media"), Path("/home"))
SYSFS_CPU: Final = Path("/sys/devices/system/cpu")

console = Console()
err_console = Console(stderr=True)
print_lock = threading.RLock()
KDF_SLOTS = threading.Semaphore(MAX_PARALLEL_KDF)
_lock_fd: int | None = None


class _KeyringState(enum.Enum):
    UNTRIED = enum.auto()
    UNLOCKED = enum.auto()
    UNAVAILABLE = enum.auto()


_keyring_state: _KeyringState = _KeyringState.UNTRIED
_cancel_event = threading.Event()
_active_procs_lock = threading.Lock()
_active_procs: dict[int, tuple[subprocess.Popen[bytes], bool, bool, bool]] = {}


def is_ntfs_fstype(fstype: str | None) -> bool:
    return (fstype or "").lower() == "ntfs"


# ------------------------------------------------------------------------------
#  DATA STRUCTURES
# ------------------------------------------------------------------------------
class DriveType(enum.StrEnum):
    PROTECTED = "PROTECTED"
    SIMPLE = "SIMPLE"
    FTP = "FTP"


class Outcome(enum.Enum):
    OK = enum.auto()
    FAILED = enum.auto()
    NEEDS_PASSPHRASE = enum.auto()    # worker needs interactive credential entry
    NEEDS_INTERACTION = enum.auto()   # worker hit a busy mount; main thread resolves holders


class OpenResult(enum.Enum):
    OPENED = enum.auto()
    BAD_PASSPHRASE = enum.auto()
    FATAL = enum.auto()


class UnmountResult(enum.Enum):
    OK = enum.auto()
    BUSY = enum.auto()
    FAILED = enum.auto()


class BusyResolution(enum.Enum):
    NONE = enum.auto()
    ACTED = enum.auto()
    DECLINED = enum.auto()
    DEFERRED = enum.auto()


@dataclass(slots=True, frozen=True)
class Drive:
    name: str
    type: DriveType
    mountpoint: Path
    outer_uuid: str | None
    inner_uuid: str | None
    hint: str | None
    fstype: str | None
    mount_options: tuple[str, ...]
    symlinks: tuple[Path, ...]
    post_unlock: tuple[str, ...] = ()
    pre_lock: tuple[str, ...] = ()
    post_lock: tuple[str, ...] = ()

    host: str | None = None
    port: int = 21
    remote: str | None = None

    @property
    def fs_uuid(self) -> str | None:
        """UUID of the mountable filesystem (inner for PROTECTED, outer for SIMPLE)."""
        return self.inner_uuid if self.type is DriveType.PROTECTED and self.inner_uuid else self.outer_uuid

    @property
    def mapper_name(self) -> str:
        """Deterministic dm name, identical to the systemd/udisks convention."""
        return f"luks-{self.outer_uuid}"

    @property
    def mapper_path(self) -> Path:
        return Path("/dev/mapper") / self.mapper_name


class MountEntry(NamedTuple):
    mount_id: int
    parent_id: int
    majmin: str
    root: str
    target: Path
    fstype: str
    source: str
    options: str
    super_options: str


class CryptMapping(NamedTuple):
    name: str
    dm_node: Path      # /dev/dm-N
    dm_uuid: str       # CRYPT-LUKS2-<hex>-<name> / CRYPT-BITLK-...


class DriveDevices(NamedTuple):
    outer_dev: Path | None
    mapping: CryptMapping | None
    fs_dev: Path | None


class SuperblockInfo(NamedTuple):
    fstype: str | None
    uuid: str | None
    ambivalent: bool = False


class Cmd(NamedTuple):
    rc: int
    out: str
    errtxt: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


# ------------------------------------------------------------------------------
#  LOGGING (THREAD-SAFE)
# ------------------------------------------------------------------------------
def log(msg: str) -> None:
    with print_lock:
        console.print(f"[bold blue]\\[DRIVE][/] {msg}")


def success(msg: str) -> None:
    with print_lock:
        console.print(f"[bold green]\\[SUCCESS][/] {msg}")


def warn(msg: str) -> None:
    with print_lock:
        console.print(f"[bold magenta]\\[WARN][/] {msg}")


def err(msg: str) -> None:
    with print_lock:
        err_console.print(f"[bold red]\\[ERROR][/] {msg}")


def hint_msg(msg: str) -> None:
    with print_lock:
        console.print(f"[bold yellow]\\[HINT][/] {msg}")


def cancel_exit() -> None:
    with print_lock:
        console.print()
        err("Cancelled by user.")
    sys.exit(EXIT_CANCEL)


# ------------------------------------------------------------------------------
#  SUBPROCESS PRIMITIVES & SUDO LIFECYCLE
# ------------------------------------------------------------------------------
def _signal_sudo_pids(pids: list[int], sig: str) -> None:
    if not pids:
        return
    run(
        ["sudo", "-n", "kill", f"-{sig}", *(str(p) for p in pids)],
        timeout=5, new_session=False, track=False,
    )


def _terminate_child(proc: subprocess.Popen[bytes], *, use_pg: bool, is_sudo: bool = False) -> None:
    """Stop and reap a timed-out or interrupted child, crossing sudo cleanly when privileged."""
    if proc.poll() is None:
        if is_sudo:
            _signal_sudo_pids([proc.pid], "TERM")
        elif use_pg:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            try:
                proc.terminate()
            except (ProcessLookupError, PermissionError):
                pass
    try:
        proc.communicate(timeout=2)
        return
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None:
        if is_sudo:
            _signal_sudo_pids([proc.pid], "KILL")
        elif use_pg:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            try:
                proc.kill()
            except (ProcessLookupError, PermissionError):
                pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        err(f"Timed-out child PID {proc.pid} is uninterruptible; inspect it before retrying.")


def cancel_active_processes() -> None:
    """Signal all tracked interruptible children (both sudo and unprivileged) on cancellation."""
    _cancel_event.set()
    with _active_procs_lock:
        targets = [
            (proc, use_pg, is_sudo)
            for proc, use_pg, is_sudo, interruptible in _active_procs.values()
            if interruptible and proc.poll() is None
        ]
    if not targets:
        return
    sudo_pids = [proc.pid for proc, _, is_sudo in targets if is_sudo]
    _signal_sudo_pids(sudo_pids, "TERM")
    for proc, use_pg, is_sudo in targets:
        if is_sudo or proc.poll() is not None:
            continue
        try:
            if use_pg:
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if all(proc.poll() is not None for proc, _, _ in targets):
            return
        time.sleep(0.05)
    still_sudo = [proc.pid for proc, _, is_sudo in targets if is_sudo and proc.poll() is None]
    _signal_sudo_pids(still_sudo, "KILL")
    for proc, use_pg, is_sudo in targets:
        if is_sudo or proc.poll() is not None:
            continue
        try:
            if use_pg:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError):
            pass


def run(argv: list[str], *, stdin: bytes | None = None, timeout: float | None = None,
        new_session: bool = True, env: dict[str, str] | None = None,
        is_sudo: bool = False, interruptible: bool = True, track: bool = True) -> Cmd:
    """Run argv (shell=False), always capturing output. Never raises except BaseException.

    new_session=True isolates the child in its own process group so a timeout
    can reap the whole group. sudo callers MUST pass False: the sudo ticket
    is bound to our terminal session, and a setsid child never matches it.
    """
    if track and interruptible and _cancel_event.is_set():
        return Cmd(-1, "", "cancelled")
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=new_session,
            env=env,
        )
    except OSError as e:
        return Cmd(-1, "", f"{argv[0]}: {e.strerror}")
    if track:
        with _active_procs_lock:
            _active_procs[proc.pid] = (proc, new_session, is_sudo, interruptible)
        if interruptible and _cancel_event.is_set():
            _terminate_child(proc, use_pg=new_session, is_sudo=is_sudo)
            with _active_procs_lock:
                _active_procs.pop(proc.pid, None)
            return Cmd(-1, "", "cancelled")
    try:
        out, errtxt = proc.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_child(proc, use_pg=new_session, is_sudo=is_sudo)
        return Cmd(-1, "", f"timed out after {timeout}s: {' '.join(argv)}")
    except BaseException:
        _terminate_child(proc, use_pg=new_session, is_sudo=is_sudo)
        raise
    finally:
        if track:
            with _active_procs_lock:
                _active_procs.pop(proc.pid, None)
    return Cmd(proc.returncode, out.decode(errors="replace"), errtxt.decode(errors="replace"))


class Sudo:
    """sudo timestamp lifecycle. prime() is the ONLY interactive sudo call."""
    _stop = threading.Event()
    _started = False

    @staticmethod
    def prime() -> None:
        with print_lock:
            rc = subprocess.run(["sudo", "-v"]).returncode
        if rc != 0:
            err("sudo authentication failed. Cannot proceed.")
            sys.exit(EXIT_FAIL)

    @classmethod
    def ensure(cls) -> None:
        if run(["sudo", "-n", "-v"], new_session=False, track=False).ok:
            return
        log("sudo timestamp expired; re-authenticating...")
        cls.prime()

    @classmethod
    def start_keepalive(cls) -> None:
        if cls._started:
            return
        cls._stop.clear()
        cls._started = True

        def loop() -> None:
            while not cls._stop.wait(SUDO_KEEPALIVE_INTERVAL):
                run(["sudo", "-n", "-v"], new_session=False, track=False)

        threading.Thread(target=loop, daemon=True, name="sudo-keepalive").start()

    @classmethod
    def stop(cls) -> None:
        cls._stop.set()


def sudo(argv: list[str], *, stdin: bytes | None = None, timeout: float | None = None,
         report: bool = True, interruptible: bool = False) -> Cmd:
    """Privileged call. 'sudo -n' guarantees no password prompt can ever touch stdin.

    Timed commands run under coreutils 'timeout --kill-after=5' inside the root
    context so a hung privileged child is reliably terminated.
    """
    if interruptible and _cancel_event.is_set():
        return Cmd(-1, "", "cancelled")
    if timeout is not None:
        cmd = ["sudo", "-n", "timeout", "--kill-after=5", f"{timeout:g}", *argv]
        outer_timeout: float | None = timeout + 10
    else:
        cmd = ["sudo", "-n", *argv]
        outer_timeout = None

    t0 = time.monotonic()
    res = run(cmd, stdin=stdin, timeout=outer_timeout, new_session=False,
              is_sudo=True, interruptible=interruptible)
    elapsed = time.monotonic() - t0
    if (res.rc == 1 and res.errtxt.strip() and not _cancel_event.is_set()
            and not run(["sudo", "-n", "-v"], new_session=False, track=False).ok):
        if threading.current_thread() is threading.main_thread():
            Sudo.ensure()
            t0 = time.monotonic()
            res = run(cmd, stdin=stdin, timeout=outer_timeout, new_session=False,
                      is_sudo=True, interruptible=interruptible)
            elapsed = time.monotonic() - t0
        else:
            err("sudo timestamp expired during worker execution.")
    if timeout is not None:
        if res.rc == 124 or (res.rc == 137 and elapsed >= timeout):
            res = Cmd(-1, res.out, f"timed out after {timeout}s: {' '.join(argv)}")
        elif res.rc == 137 and not _cancel_event.is_set():
            detail = res.errtxt.strip()
            msg = f"killed by SIGKILL (possible OOM) after {elapsed:.1f}s: {' '.join(argv)}"
            res = Cmd(137, res.out, f"{detail} ({msg})" if detail else msg)
    if not res.ok and report and res.errtxt.strip() and not _cancel_event.is_set():
        err(f"{escape(argv[0])} failed (rc={res.rc}): {escape(res.errtxt.strip())}")
    return res


# ------------------------------------------------------------------------------
#  ENVIRONMENT, RUNTIME DIR & INSTANCE LOCK
# ------------------------------------------------------------------------------
def prevent_root_execution() -> None:
    """Functional invariant: invoking user's UID/GID, user systemd, and Secret Service are required."""
    if os.geteuid() == 0:
        err("Do NOT run this script with sudo.")
        console.print("Running as root breaks user UID/GID mapping, user systemd units, and Secret Service.")
        console.print("Privileges are requested internally, per command, via 'sudo -n'.")
        sys.exit(EXIT_FAIL)


def check_dependencies() -> None:
    deps = (
        "sudo", "mount", "umount", "lsblk", "blkid", "cryptsetup",
        "lsof", "blockdev", "fstrim", "systemd-run", "systemctl", "timeout",
    )
    missing = [d for d in deps if shutil.which(d) is None]
    if missing:
        err(f"Missing required commands: {', '.join(missing)}")
        hint_msg("sudo pacman -S --needed util-linux coreutils cryptsetup lsof systemd")
        sys.exit(EXIT_FAIL)


def get_runtime_dir() -> Path:
    """$XDG_RUNTIME_DIR/drive_manager (tmpfs, per-user, wiped at logout)."""
    env = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if not env:
        err("XDG_RUNTIME_DIR is not set. Run from a systemd-logind session (TTY, SSH or desktop).")
        sys.exit(EXIT_FAIL)
    path = Path(env) / "drive_manager"
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except OSError as e:
        err(f"Cannot prepare runtime directory {path}: {e.strerror}")
        sys.exit(EXIT_FAIL)
    return path


def acquire_lock() -> None:
    """Exclusive kernel flock in the runtime dir; PID stamped for diagnostics."""
    global _lock_fd
    lock_path = get_runtime_dir() / "drive_manager.lock"
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    except OSError as e:
        err(f"Could not open lock file {lock_path}: {e.strerror}")
        sys.exit(EXIT_FAIL)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = ""
        try:
            holder = os.read(fd, 32).decode(errors="replace").strip()
        except OSError:
            pass
        os.close(fd)
        err(f"Another drive_manager instance is running{f' (PID {holder})' if holder else ''}.")
        sys.exit(EXIT_FAIL)
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    _lock_fd = fd  # intentionally held open: released automatically by the kernel at exit


def unit_name(kind: str, drive: Drive) -> str:
    """Stable transient systemd unit name per drive (drive.name already matches NAME_RE)."""
    return f"drive-manager-{kind}-{drive.name}.service"


# ------------------------------------------------------------------------------
#  KERNEL TRUTH SOURCES: /proc/self/mountinfo, /sys/class/block, /dev/disk/*
# ------------------------------------------------------------------------------
_OCTAL_ESC = re.compile(r"\\([0-7]{3})")


def _unescape(s: str) -> str:
    return _OCTAL_ESC.sub(lambda m: chr(int(m.group(1), 8)), s)


def device_majmin(dev: Path | None) -> str | None:
    if dev is None:
        return None
    try:
        st = os.stat(dev)
    except OSError:
        return None
    if not stat.S_ISBLK(st.st_mode):
        return None
    return f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}"


def is_ro_mount(entry: MountEntry | None) -> bool:
    if entry is None:
        return False
    return "ro" in entry.options.split(",") or "ro" in entry.super_options.split(",")


def is_dead_local_mount(entry: MountEntry, expected_fstype: str | None) -> bool:
    """True when entry is a non-FUSE /dev/* mount whose backing block node has disappeared."""
    return (
        not entry.fstype.startswith("fuse")
        and entry.source.startswith("/dev/")
        and not Path(entry.source).exists()
        and (expected_fstype is None or entry.fstype.lower() == expected_fstype.lower())
    )


class MountSnapshot:
    """Single-read /proc/self/mountinfo snapshot with memoized /dev source maj:min resolution."""

    __slots__ = ("entries", "_src_mm")

    def __init__(self, entries: list[MountEntry]) -> None:
        self.entries = entries
        self._src_mm: dict[str, str | None] = {}

    @classmethod
    def read(cls, lines: list[str] | None = None) -> "MountSnapshot":
        if lines is None:
            lines = Path("/proc/self/mountinfo").read_text().splitlines()
        out: list[MountEntry] = []
        for line in lines:
            pre, sep, post = line.partition(" - ")
            if not sep:
                continue
            pf = pre.split(" ")
            po = post.split(" ")
            if len(pf) < 6 or len(po) < 3:
                continue
            try:
                out.append(MountEntry(
                    int(pf[0]), int(pf[1]), pf[2], _unescape(pf[3]),
                    Path(_unescape(pf[4])), po[0], _unescape(po[1]), pf[5], po[2],
                ))
            except (ValueError, IndexError):
                continue
        return cls(out)

    def _source_majmin(self, source: str) -> str | None:
        if not source.startswith("/dev/"):
            return None
        if source not in self._src_mm:
            self._src_mm[source] = device_majmin(Path(source))
        return self._src_mm[source]

    def mounts_for(self, dev: Path | None) -> list[Path]:
        """Every mountpoint backed by dev (maj:min match, plus /dev source fallback for btrfs)."""
        mm = device_majmin(dev)
        if not mm:
            return []
        hits: set[Path] = set()
        for e in self.entries:
            if e.majmin == mm or self._source_majmin(e.source) == mm:
                hits.add(e.target)
        return sorted(hits)

    def entry_for(self, target: Path) -> MountEntry | None:
        """Topmost mount at target, resolved via mountinfo parent_id links (not line order)."""
        # Configured paths are already canonical; resolving a live FUSE target can hang.
        t = target.absolute()
        stack = [e for e in self.entries if e.target == t]
        if not stack:
            return None
        parents = {e.parent_id for e in stack}
        top = [e for e in stack if e.mount_id not in parents]
        return top[0] if len(top) == 1 else stack[-1]

    def child_mounts(self, parent: MountEntry) -> list[MountEntry]:
        """Nested mounts directly stacked beneath parent."""
        return [e for e in self.entries if e.parent_id == parent.mount_id and e.target != parent.target]

    def lsof_exempt_args(self, exclude_target: Path | None = None) -> list[str]:
        """'-e <mp>' flags to keep lsof from blocking on unrelated FUSE/network mounts."""
        skip = exclude_target.absolute() if exclude_target is not None else None
        targets: set[str] = set()
        for e in self.entries:
            if e.fstype.startswith("fuse") or e.fstype in LSOF_EXEMPT_NETWORK_FSTYPES:
                if skip is None or e.target != skip:
                    targets.add(str(e.target))
        args: list[str] = []
        for t in sorted(targets):
            args.extend(("-e", t))
        return args

    def matches(self, entry: MountEntry, dev: Path | None, fstype: str | None) -> bool:
        """True when entry is a managed kernel mount backed by dev with the expected fstype."""
        mm = device_majmin(dev)
        if not mm:
            return False
        if entry.majmin != mm and self._source_majmin(entry.source) != mm:
            return False
        if entry.fstype.startswith("fuse"):
            return False
        if fstype is None:
            return True
        return entry.fstype.lower() == fstype.lower()


def mount_entry_for(target: Path, snapshot: MountSnapshot | None = None) -> MountEntry | None:
    snap = snapshot if snapshot is not None else MountSnapshot.read()
    return snap.entry_for(target)


def resolve_device(uuid: str | None, *, allow_partuuid: bool = False) -> Path | None:
    if not uuid:
        return None
    for base in (("/dev/disk/by-uuid", "/dev/disk/by-partuuid") if allow_partuuid else ("/dev/disk/by-uuid",)):
        try:
            return (Path(base) / uuid).resolve(strict=True)
        except OSError:
            continue
    return None


def sysfs_block(dev: Path) -> Path | None:
    try:
        name = dev.resolve().name
    except OSError:
        return None
    node = Path("/sys/class/block") / name
    return node if node.exists() else None


def is_rotational(dev: Path | None) -> bool:
    """queue/rotational of the block device or its parent disk (dm nodes stack this natively)."""
    if dev is None:
        return False
    node = sysfs_block(dev)
    if node is None:
        return False
    real = node.resolve()
    for cand in (real / "queue" / "rotational", real.parent / "queue" / "rotational"):
        if cand.is_file():
            try:
                return cand.read_text().strip() == "1"
            except OSError:
                continue
    return False


def is_discard_supported(dev: Path | None) -> bool:
    """True when the kernel advertises discard/UNMAP support (queue/discard_max_bytes > 0)."""
    if dev is None:
        return False
    node = sysfs_block(dev)
    if node is None:
        return False
    real = node.resolve()
    for cand in (real / "queue" / "discard_max_bytes", real.parent / "queue" / "discard_max_bytes"):
        if cand.is_file():
            try:
                return int(cand.read_text().strip()) > 0
            except (OSError, ValueError):
                continue
    return False


def probe_superblock(dev: Path) -> SuperblockInfo:
    """Low-level uncached libblkid superblock probe (avoids /run/blkid/blkid.tab staleness)."""
    res = sudo(
        ["blkid", "-p", "-s", "TYPE", "-s", "UUID", "-o", "export", str(dev)],
        timeout=10, report=False, interruptible=True,
    )
    if res.rc == 8:
        return SuperblockInfo(None, None, ambivalent=True)
    if not res.ok:
        return SuperblockInfo(None, None, False)
    fstype: str | None = None
    uuid: str | None = None
    for line in res.out.splitlines():
        key, sep, val = line.partition("=")
        if not sep:
            continue
        if key == "TYPE":
            fstype = normalize_fstype(val)
        elif key == "UUID":
            uuid = val.strip() or None
    return SuperblockInfo(fstype, uuid, False)


def probe_fstype(dev: Path | None, *, privileged: bool = False) -> str | None:
    """libblkid superblock type: udev DB first (zero subprocess), uncached blkid -p or lsblk fallback."""
    if dev is None:
        return None
    mm = device_majmin(dev)
    if mm is not None:
        try:
            with open(f"/run/udev/data/b{mm}", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("E:ID_FS_TYPE="):
                        return normalize_fstype(line[13:].strip())
        except OSError:
            pass
    if privileged:
        sb = probe_superblock(dev)
        if sb.fstype:
            return sb.fstype
    res = run(["lsblk", "--noheadings", "--nodeps", "-o", "FSTYPE", str(dev)])
    if not res.ok:
        return None
    return normalize_fstype(res.out.strip() or None)


def _crypt_mapping_from_dm(dm_dir: Path) -> CryptMapping | None:
    name_f, uuid_f = dm_dir / "dm" / "name", dm_dir / "dm" / "uuid"
    if not name_f.is_file():
        return None
    try:
        uuid = uuid_f.read_text().strip() if uuid_f.is_file() else ""
        if not uuid.startswith("CRYPT-"):
            return None
        return CryptMapping(name_f.read_text().strip(), Path("/dev") / dm_dir.resolve().name, uuid)
    except OSError:
        return None


def find_crypt_mapping(drive: Drive, outer_dev: Path | None) -> CryptMapping | None:
    """Live holder of outer_dev; falls back to dm-uuid/name scan for unplugged or replugged ghosts."""
    if outer_dev is not None:
        node = sysfs_block(outer_dev)
        holders = node / "holders" if node else None
        if holders and holders.is_dir():
            for h in sorted(holders.iterdir()):
                m = _crypt_mapping_from_dm(h)
                if m:
                    return m
    if not drive.outer_uuid:
        return None
    hexuuid = drive.outer_uuid.replace("-", "").lower()
    outer_name = outer_dev.resolve().name if outer_dev is not None else None
    for dm_dir in sorted(Path("/sys/class/block").glob("dm-*")):
        m = _crypt_mapping_from_dm(dm_dir)
        if not m or not (m.name == drive.mapper_name or hexuuid in m.dm_uuid.lower()):
            continue
        if outer_name is None:
            return m
        try:
            slaves = [s.name for s in (dm_dir / "slaves").iterdir()]
        except OSError:
            continue
        # Match our current outer_dev, OR a dead ghost whose backing /dev node disappeared (unplug+replug).
        # Skip live mappings backed by a different existing block device (foreign clone).
        if outer_name in slaves or not slaves or all(not (Path("/dev") / s).exists() for s in slaves):
            return m
    return None


def wait_for_crypt_mapping(drive: Drive, outer_dev: Path,
                           timeout: float = DM_SETTLE_TIMEOUT) -> CryptMapping | None:
    """Immediate dm-node check after cryptsetup open, with brief settle grace."""
    deadline = time.monotonic() + timeout
    while True:
        mapping = find_crypt_mapping(drive, outer_dev)
        if mapping is not None and mapping.dm_node.exists():
            return mapping
        if time.monotonic() >= deadline or _cancel_event.is_set():
            return mapping
        time.sleep(DM_SETTLE_POLL)


def mapping_is_live(mapping: CryptMapping, outer_dev: Path | None = None) -> bool:
    """Pure sysfs liveness: suspended==0, backing slaves exist in /dev, and match outer_dev when known."""
    node = Path("/sys/class/block") / mapping.dm_node.name
    if not node.exists():
        return False
    susp = node / "dm" / "suspended"
    try:
        if susp.is_file() and susp.read_text().strip() != "0":
            return False
        slaves = [s.name for s in (node / "slaves").iterdir()]
    except OSError:
        return False
    if not slaves or not all((Path("/dev") / s).exists() for s in slaves):
        return False
    if outer_dev is not None:
        try:
            return outer_dev.resolve().name in slaves
        except OSError:
            return False
    return True


def resolve_drive_devices(drive: Drive) -> DriveDevices:
    """Unified device/mapping resolution shared by status, unlock, and lock."""
    if drive.type is DriveType.FTP:
        return DriveDevices(None, None, None)
    if drive.type is DriveType.SIMPLE:
        dev = resolve_device(drive.outer_uuid)
        return DriveDevices(None, None, dev)
    outer_dev = resolve_device(drive.outer_uuid, allow_partuuid=True)
    mapping = find_crypt_mapping(drive, outer_dev)
    fs_dev = mapping.dm_node if mapping is not None else None
    return DriveDevices(outer_dev, mapping, fs_dev)


# ------------------------------------------------------------------------------
#  FAILED-ATTEMPT HISTORY (tmpfs, 0600, atomic, wiped at logout)
# ------------------------------------------------------------------------------
def _attempts_path(name: str) -> Path:
    return get_runtime_dir() / f"attempts_{name}.json"


def load_attempts(name: str) -> list[str]:
    path = _attempts_path(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []


def save_attempts(name: str, attempts: list[str]) -> None:
    path = _attempts_path(name)
    tmp = path.with_suffix(".tmp")
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(attempts[-ATTEMPT_HISTORY_CAP:], f)
        os.replace(tmp, path)
    except OSError as e:
        warn(f"Could not persist attempt history: {e.strerror}")


def record_failed_attempt(name: str, secret: str) -> None:
    attempts = load_attempts(name)
    if secret not in attempts:
        attempts.append(secret)
        save_attempts(name, attempts)


def clear_attempts(name: str) -> None:
    _attempts_path(name).unlink(missing_ok=True)


# ------------------------------------------------------------------------------
#  KEYRING (SECRET SERVICE) — Wayland-only GUI check, bounded D-Bus waits
# ------------------------------------------------------------------------------
def is_gui_available() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY"))


def _secret_service_collection():
    """Default collection when keyring resolves to a Secret Service backend; None for other backends."""
    module = type(keyring.get_keyring()).__module__.lower()
    if not any(tag in module for tag in ("secretservice", "libsecret", "chainer")):
        return None
    conn = secretstorage.dbus_init()
    try:
        return secretstorage.get_default_collection(conn)
    except BaseException:
        conn.close()
        raise


def _call_with_timeout(fn, timeout: float):
    box: dict[str, object] = {}

    def worker() -> None:
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - re-raised on the caller thread
            box["error"] = e

    t = threading.Thread(target=worker, daemon=True, name="keyring-io")
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"Secret Service did not answer within {timeout}s")
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box.get("value")


def ensure_keyring_unlocked() -> bool:
    global _keyring_state
    if _keyring_state is _KeyringState.UNLOCKED:
        return True
    if _keyring_state is _KeyringState.UNAVAILABLE:
        return False

    def probe() -> bool:
        coll = _secret_service_collection()
        if coll is None:
            return True
        try:
            if not coll.is_locked():
                return True
            if not is_gui_available():
                log("Keyring is locked and no WAYLAND_DISPLAY is set. Using terminal prompt.")
                return False
            log("Keyring is locked. Requesting unlock through the desktop Secret Service prompt...")
            dismissed = coll.unlock()
            if dismissed or coll.is_locked():
                log("Keyring unlock was dismissed.")
                return False
            success("Keyring unlocked.")
            return True
        finally:
            coll.connection.close()

    try:
        timeout = KEYRING_SET_TIMEOUT if is_gui_available() else KEYRING_GET_TIMEOUT
        unlocked = bool(_call_with_timeout(probe, timeout))
        _keyring_state = _KeyringState.UNLOCKED if unlocked else _KeyringState.UNAVAILABLE
        return unlocked
    except ImportError as exc:
        _keyring_state = _KeyringState.UNAVAILABLE
        warn(f"Keyring unavailable (missing {exc.name}); using terminal prompt.")
        hint_msg("Install once: sudo pacman -S --needed python-keyring python-secretstorage")
        return False
    except Exception as exc:
        _keyring_state = _KeyringState.UNAVAILABLE
        log(f"Secret Service unavailable ({escape(type(exc).__name__)}); using terminal prompt.")
        return False


def keyring_get(name: str, timeout: float = KEYRING_GET_TIMEOUT) -> str | None:
    global _keyring_state
    if not ensure_keyring_unlocked():
        return None
    try:
        value = _call_with_timeout(lambda: keyring.get_password(KEYRING_SERVICE, name), timeout)
    except TimeoutError:
        log("Keyring lookup timed out. Falling through to terminal prompt.")
        return None
    except keyring.errors.KeyringLocked:
        _keyring_state = _KeyringState.UNAVAILABLE
        log("Keyring became locked. Falling through to terminal prompt.")
        return None
    except Exception as e:
        log(f"Keyring lookup error ({escape(type(e).__name__)}). Falling through to terminal prompt.")
        return None
    return value if isinstance(value, str) and value else None


def keyring_set(name: str, secret: str, timeout: float = KEYRING_SET_TIMEOUT) -> bool:
    global _keyring_state
    if not ensure_keyring_unlocked():
        err("Keyring locked or unavailable; credentials NOT saved.")
        return False
    try:
        _call_with_timeout(lambda: keyring.set_password(KEYRING_SERVICE, name, secret), timeout)
    except TimeoutError:
        err(f"Keyring store timed out after {timeout}s; credentials NOT saved.")
        return False
    except keyring.errors.KeyringLocked:
        _keyring_state = _KeyringState.UNAVAILABLE
        err("Keyring is locked; credentials NOT saved.")
        return False
    except Exception as e:
        err(f"Keyring store error: {escape(str(e))}")
        return False
    return True


# ------------------------------------------------------------------------------
#  PASSPHRASE PROMPT (WITH PREVIOUS ATTEMPTS PREVIEW)
# ------------------------------------------------------------------------------
def prompt_passphrase(drive: Drive) -> str:
    """MAIN THREAD ONLY. Shows hint + history panel, returns non-empty passphrase."""
    while True:
        with print_lock:
            if drive.hint:
                hint_msg(f"Hint: {escape(drive.hint)}")
            attempts = load_attempts(drive.name)
            if attempts:
                shown = attempts[-ATTEMPT_HISTORY_SHOW:]
                hidden = len(attempts) - len(shown)
                lines: list[str] = []
                if hidden:
                    lines.append(f"[dim]... {hidden} older attempt{'s' if hidden > 1 else ''} hidden ...[/]")
                lines.extend(f"[red]✗[/] {escape(a)}" for a in shown)
                console.print(Align.right(Panel(
                    "\n".join(lines), title="[yellow]Previously Tried[/]",
                    border_style="yellow", expand=False,
                )))
            secret = Prompt.ask(
                f"Enter passphrase for [bold]{escape(drive.name)}[/] "
                f"(/dev/disk/by-uuid/[bold cyan]{drive.outer_uuid}[/])",
                password=True,
            )
        secret = secret.rstrip("\r\n")
        if secret:
            return secret


# ------------------------------------------------------------------------------
#  CPU ACCELERATOR (KDF-only, ref-counted, single batched privileged toggle)
# ------------------------------------------------------------------------------
def parse_cpulist(text: str) -> list[int]:
    cpus: list[int] = []
    for part in text.strip().split(","):
        if not part:
            continue
        lo, sep, hi = part.partition("-")
        lo_i = int(lo)
        hi_i = int(hi) if sep else lo_i
        if lo_i < 0 or hi_i < lo_i:
            raise ValueError(f"invalid CPU range: {part!r}")
        cpus.extend(range(lo_i, hi_i + 1))
    return sorted(set(cpus))


class CPUAccelerator:
    """Thread-safe, ref-counted KDF accelerator that temporarily onlines offlined P-cores."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._enabled: list[int] = []
        self._atexit_registered = False

    @staticmethod
    def performance_cores() -> list[int]:
        override = os.environ.get("DRIVE_MANAGER_PCORES", "").strip()
        if override:
            try:
                return parse_cpulist(override)
            except ValueError as exc:
                warn(f"Ignoring invalid DRIVE_MANAGER_PCORES={override!r}: {exc}")
        intel = Path("/sys/devices/cpu_core/cpus")          # Intel hybrid PMU cpumask
        if intel.is_file():
            try:
                return parse_cpulist(intel.read_text())
            except (OSError, ValueError):
                pass
        perf: dict[int, int] = {}                           # AMD/other: ACPI CPPC highest_perf spread
        for node in SYSFS_CPU.glob("cpu[0-9]*"):
            f = node / "acpi_cppc" / "highest_perf"
            if f.is_file():
                try:
                    txt = f.read_text().strip()
                except OSError:
                    continue
                if txt.isdigit():
                    perf[int(node.name[3:])] = int(txt)
        if len(set(perf.values())) < 2:
            return []
        lo, hi = min(perf.values()), max(perf.values())
        if hi == 0 or (hi - lo) / hi <= 0.15:
            return []
        mid = (lo + hi) / 2
        return sorted(c for c, v in perf.items() if v >= mid)

    def __enter__(self) -> "CPUAccelerator":
        with self._lock:
            if self._active > 0:
                self._active += 1
                return self
            offline: list[int] = []
            for cpu in self.performance_cores():
                f = SYSFS_CPU / f"cpu{cpu}" / "online"
                try:
                    if f.is_file() and f.read_text().strip() == "0":
                        offline.append(cpu)
                except OSError:
                    pass
            if not offline:
                self._active += 1
                return self
            if not self._atexit_registered:
                atexit.register(self.force_restore)
                self._atexit_registered = True
            self._enabled = list(offline)  # pre-populate superset so mid-call interruption still restores
            log(f"Offline performance cores {offline}: enabling for crypto KDF...")
            cpu_args = " ".join(str(c) for c in offline)
            script = (
                f"for c in {cpu_args}; do "
                "if printf 1 > /sys/devices/system/cpu/cpu$c/online 2>/dev/null; then "
                "printf '%s\\n' \"$c\"; fi; done"
            )
            try:
                res = sudo(["sh", "-c", script], report=False)
            except BaseException:
                self._restore_locked()
                raise
            onlined = [int(line) for line in res.out.splitlines() if line.strip().isdigit()]
            self._enabled = onlined
            failed = [c for c in offline if c not in onlined]
            if failed:
                warn(f"Could not online performance cores {failed} (CONFIG_HOTPLUG_CPU disabled or locked).")
            self._active += 1
        return self

    def __exit__(self, *exc) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            if self._active == 0 and self._enabled:
                self._restore_locked()

    def force_restore(self) -> None:
        with self._lock:
            self._active = 0
            if self._enabled:
                self._restore_locked()

    def _restore_locked(self) -> None:
        log("Restoring CPU power-saving state (offlining performance cores)...")
        cpu_args = " ".join(str(c) for c in self._enabled)
        script = (
            f"for c in {cpu_args}; do "
            "for _ in 1 2 3 4 5; do "
            "printf 0 > /sys/devices/system/cpu/cpu$c/online 2>/dev/null && break; "
            "sleep 0.05; done; done"
        )
        run(["sudo", "-n", "sh", "-c", script], timeout=10, new_session=False, is_sudo=True, track=False)
        self._enabled.clear()


cpu_accel = CPUAccelerator()


# ------------------------------------------------------------------------------
#  LIFECYCLE HOOKS (post_unlock, pre_lock, post_lock)
# ------------------------------------------------------------------------------
def run_hooks(drive: Drive, stage: str, commands: tuple[str, ...]) -> bool:
    """Execute configured lifecycle commands unprivileged as the invoking user."""
    if not commands:
        return True
    all_ok = True
    log(f"Running {stage} hooks for '{drive.name}' ({len(commands)} command{'s' if len(commands) > 1 else ''})...")
    env = os.environ.copy()
    env["DRIVE_NAME"] = drive.name
    env["DRIVE_MOUNTPOINT"] = str(drive.mountpoint)
    env["DRIVE_TYPE"] = drive.type.value
    env["DRIVE_FSTYPE"] = drive.fstype or ""
    for cmd_str in commands:
        if _cancel_event.is_set():
            return False
        log(f"\\[{escape(drive.name)}] {stage}: {escape(cmd_str)}")
        try:
            res = run(["/bin/sh", "-c", cmd_str], timeout=HOOK_TIMEOUT, new_session=True, env=env)
            if res.ok:
                if res.out.strip():
                    with print_lock:
                        for line in res.out.strip().splitlines():
                            console.print(f"  [dim]│[/] {escape(line)}")
            else:
                all_ok = False
                err_text = res.errtxt.strip() or res.out.strip() or f"rc={res.rc}"
                err(f"\\[{escape(drive.name)}] {stage} hook failed: {escape(err_text)}")
        except Exception as e:
            all_ok = False
            err(f"\\[{escape(drive.name)}] {stage} hook execution error: {escape(repr(e))}")
    return all_ok


# ------------------------------------------------------------------------------
#  CRYPT CONTAINER OPERATIONS
# ------------------------------------------------------------------------------
def container_type(outer_dev: Path) -> tuple[str | None, str | None]:
    probe = probe_fstype(outer_dev, privileged=True)
    match (probe or "").lower():
        case "crypto_luks":
            return "luks", probe
        case "bitlocker":
            return "bitlk", probe
        case _:
            return None, probe


def open_container(drive: Drive, outer_dev: Path, secret: str) -> OpenResult:
    if _cancel_event.is_set():
        return OpenResult.FATAL
    ctype, probe = container_type(outer_dev)
    if ctype is None:
        err(f"'{drive.name}': no LUKS/BitLocker superblock on {outer_dev} (blkid TYPE={probe or 'none'}).")
        hint_msg(f"Verify with: lsblk -d -o NAME,FSTYPE,UUID,PARTUUID {outer_dev}")
        return OpenResult.FATAL
    argv = ["cryptsetup", "open", "--type", ctype, "--tries", "1", "--key-file", "-"]
    if not is_rotational(outer_dev):
        argv.append("--allow-discards")
        if ctype == "luks":
            argv += ["--perf-no_read_workqueue", "--perf-no_write_workqueue"]
    argv += [str(outer_dev), drive.mapper_name]
    with cpu_accel:
        with KDF_SLOTS:  # cap concurrent Argon2 memory demand; filesystem work stays parallel
            if _cancel_event.is_set():
                return OpenResult.FATAL
            res = sudo(
                argv, stdin=secret.encode(), timeout=CRYPTSETUP_TIMEOUT,
                report=False, interruptible=True,
            )
    if res.ok:
        return OpenResult.OPENED
    if _cancel_event.is_set():
        return OpenResult.FATAL
    if res.rc == 2:
        err(f"Decryption failed for '{drive.name}': passphrase rejected.")
        return OpenResult.BAD_PASSPHRASE
    if res.rc == -1:
        err(f"cryptsetup timed out for '{drive.name}': {escape(res.errtxt)}")
    else:
        err(f"cryptsetup open failed for '{drive.name}' (rc={res.rc}): {escape(res.errtxt.strip())}")
    return OpenResult.FATAL


def close_container(name: str, *, deferred: bool = False, report: bool = False) -> bool:
    argv = ["cryptsetup", "close"] + (["--deferred"] if deferred else []) + [name]
    return sudo(argv, report=report).ok


def crypt_forensics(mapping: CryptMapping) -> None:
    log(f"Forensics for /dev/mapper/{mapping.name} ({mapping.dm_node})...")
    exempt = MountSnapshot.read().lsof_exempt_args()
    res = sudo(
        ["lsof", "-w", "-n", "-P", *exempt, str(mapping.dm_node), f"/dev/mapper/{mapping.name}"],
        timeout=LSOF_TIMEOUT, report=False, interruptible=True,
    )
    if res.out.strip():
        with print_lock:
            console.print(Panel(escape(res.out.strip()), title="Processes holding the crypt node", border_style="red"))
    holders = Path("/sys/class/block") / mapping.dm_node.name / "holders"
    kernel_holders = sorted(h.name for h in holders.iterdir()) if holders.is_dir() else []
    if kernel_holders:
        hint_msg(f"Kernel block holders (LVM/RAID/another dm layer): {', '.join(kernel_holders)}")
    status = sudo(["cryptsetup", "status", mapping.name], report=False)
    if status.out.strip():
        with print_lock:
            console.print(Panel(escape(status.out.strip()), title="cryptsetup status", border_style="yellow"))
    hint_msg("Next: 'sudo dmesg | tail -n 30' ; 'findmnt --json -v' ; "
             f"'sudo cryptsetup close --deferred {mapping.name}' once the holder is gone.")


def close_container_with_retry(drive: Drive, mapping: CryptMapping, *, allow_deferred: bool = False) -> bool:
    """Close dm-crypt mapping with bounded retries; optionally request --deferred (still returns False)."""
    if close_container(mapping.name):
        return True
    for attempt in range(1, LOCK_MAX_RETRIES + 1):
        time.sleep(LOCK_RETRY_DELAY)
        if close_container(mapping.name):
            log(f"Closed crypt node {mapping.name} (attempt {attempt + 1}).")
            return True
        log(f"Close attempt {attempt}/{LOCK_MAX_RETRIES} for '{drive.name}' failed; retrying...")
    if allow_deferred:
        log(f"'{drive.name}' is still held; requesting deferred close (kernel removes it when the last opener exits)...")
        if close_container(mapping.name, deferred=True):
            err(f"'{drive.name}' is only DEFERRED-closed (still visible until holders exit); returning failure. "
                f"Verify later with: sudo cryptsetup status {mapping.name}")
            return False
        err(f"All close strategies failed for {mapping.name}.")
    else:
        err(f"Cannot close stale mapping {mapping.name}.")
    crypt_forensics(mapping)
    return False


# ------------------------------------------------------------------------------
#  UNMOUNT / BUSY-PROCESS RESOLVER (MAIN THREAD FOR PROMPTS)
# ------------------------------------------------------------------------------
def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ancestor_pids() -> set[int]:
    """PIDs from our own process up to init, so interactive lock never kills its own shell."""
    ancestors: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in ancestors:
        ancestors.add(pid)
        try:
            stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen == -1:
                break
            fields = stat_txt[rparen + 2:].split()
            pid = int(fields[1]) if len(fields) > 1 else 0
        except (OSError, ValueError):
            break
    return ancestors


def parse_lsof(out: str) -> list[dict[str, str]]:
    procs: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for line in out.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            cur = {"pid": val, "cmd": "unknown", "user": "unknown", "uid": ""}
            procs.append(cur)
        elif cur is not None and tag == "c":
            cur["cmd"] = val
        elif cur is not None and tag == "L" and val:
            cur["user"] = val
        elif cur is not None and tag == "u":
            cur["uid"] = val
            if cur["user"] == "unknown" and val:
                cur["user"] = val
    seen: set[str] = set()
    unique: list[dict[str, str]] = []
    for p in procs:
        if p["pid"] not in seen and p["pid"].isdigit():
            seen.add(p["pid"])
            unique.append(p)
    return unique


def resolve_busy_processes(mountpoint: Path, *, interactive: bool,
                           snapshot: MountSnapshot | None = None) -> BusyResolution:
    """lsof via sudo (defeats hidepid=2), skipping unrelated FUSE/network mounts. Prompts only on main thread."""
    snap = snapshot if snapshot is not None else MountSnapshot.read()
    exempt = snap.lsof_exempt_args(exclude_target=mountpoint)
    res = sudo(
        ["lsof", "-w", "-n", "-P", "-F", "pcuL", *exempt, "+f", "--", str(mountpoint)],
        timeout=LSOF_TIMEOUT, report=False, interruptible=True,
    )
    own_pid = str(os.getpid())
    procs = [p for p in parse_lsof(res.out) if p["pid"] != own_pid]
    if not procs:
        return BusyResolution.NONE
    ancestors = _ancestor_pids()
    with print_lock:
        console.print(Panel(
            "[bold red]FILESYSTEM IS BUSY[/]\n\n"
            f"The following processes hold files under [bold white]{escape(str(mountpoint))}[/].",
            title="Filesystem Locked", border_style="red",
        ))
        table = Table(show_header=True, header_style="bold yellow", border_style="yellow")
        table.add_column("COMMAND", style="cyan")
        table.add_column("PID", justify="right", style="yellow")
        table.add_column("USER")
        for p in procs:
            cmd_label = escape(p["cmd"])
            if int(p["pid"]) in ancestors:
                cmd_label += " [dim](ancestor shell)[/]"
            table.add_row(cmd_label, p["pid"], escape(p["user"]))
        console.print(table)
    if not interactive:
        hint_msg("Parallel mode: busy-process resolution is deferred to the main thread.")
        return BusyResolution.DEFERRED
    acted = False
    kill_all = False
    for p in procs:
        pid = int(p["pid"])
        if pid in ancestors:
            warn(f"Skipping ancestor {escape(p['cmd'])} (PID {pid}); 'cd' out of {escape(str(mountpoint))} and retry.")
            continue
        if not process_alive(pid):
            continue
        if not kill_all:
            with print_lock:
                ans = Prompt.ask(
                    f"Terminate [bold cyan]{escape(p['cmd'])}[/] (PID [bold yellow]{pid}[/])? \\[y/n/a=all/q=quit]",
                    choices=["y", "n", "a", "q"], default="y",
                )
            if ans == "q":
                break
            if ans == "n":
                continue
            if ans == "a":
                kill_all = True
        if not sudo(["kill", "-TERM", str(pid)], report=True).ok:
            continue
        deadline = time.monotonic() + SIGTERM_GRACE
        while process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.25)
        if process_alive(pid):
            warn(f"PID {pid} ignored SIGTERM; sending SIGKILL.")
            sudo(["kill", "-KILL", str(pid)], report=True)
            time.sleep(0.25)
        if not process_alive(pid):
            success(f"Terminated {escape(p['cmd'])} (PID {pid}).")
            acted = True
    return BusyResolution.ACTED if acted else BusyResolution.DECLINED


def unmount_path(mountpoint: Path, dev: Path | None = None, fstype: str | None = None,
                 *, interactive: bool, allow_dead_source: bool = False) -> UnmountResult:
    snapshot = MountSnapshot.read()
    occupant = snapshot.entry_for(mountpoint)
    if occupant is None:
        return UnmountResult.OK
    # Never unmount an unrelated filesystem occupying our target.
    if dev is not None or fstype is not None:
        if not snapshot.matches(occupant, dev, fstype):
            dead_match = allow_dead_source and is_dead_local_mount(occupant, fstype)
            if not dead_match:
                err(f"Refusing to unmount unrelated {occupant.fstype} filesystem at {escape(str(mountpoint))}.")
                return UnmountResult.FAILED
    log(f"Unmounting {escape(str(mountpoint))}...")
    for attempt in range(1, UMOUNT_MAX_ATTEMPTS + 1):
        res = sudo(["umount", "-i", str(mountpoint)], report=False)
        if res.ok or mount_entry_for(mountpoint) is None:
            log(f"Unmounted {escape(str(mountpoint))}.")
            return UnmountResult.OK
        if "busy" in res.errtxt.lower():
            log(f"{escape(str(mountpoint))} is busy (attempt {attempt}/{UMOUNT_MAX_ATTEMPTS}); scanning holders...")
            cur_snap = MountSnapshot.read()
            resolution = resolve_busy_processes(mountpoint, interactive=interactive, snapshot=cur_snap)
            if resolution is BusyResolution.DEFERRED:
                return UnmountResult.BUSY
            if resolution is BusyResolution.DECLINED:
                err(f"Aborted unmount of {escape(str(mountpoint))}: busy processes left running.")
                return UnmountResult.FAILED
            if resolution is BusyResolution.NONE:
                cur_occ = cur_snap.entry_for(mountpoint)
                children = cur_snap.child_mounts(cur_occ) if cur_occ is not None else []
                if children:
                    child_list = ", ".join(escape(str(c.target)) for c in children)
                    err(f"Cannot unmount {escape(str(mountpoint))}: active nested submount(s): {child_list}")
                    return UnmountResult.FAILED
                if not interactive:
                    return UnmountResult.BUSY
                log("No userspace holder found; waiting for the kernel to settle...")
        else:
            err(f"umount {escape(str(mountpoint))}: {escape(res.errtxt.strip())}")
            return UnmountResult.FAILED
        time.sleep(1)
    err(f"Failed to unmount {escape(str(mountpoint))}.")
    hint_msg(f"Inspect with: sudo lsof +f -- {mountpoint} ; findmnt --json -v --mountpoint {mountpoint}")
    return UnmountResult.FAILED


def prune_stale_dir(path: Path, keep: set[Path]) -> None:
    """rmdir the (now empty) stale mountpoint, climbing while empty and inside PRUNE_ROOTS.

    Never touches: $HOME itself, anything above PRUNE_ROOTS, configured mountpoints,
    non-empty or mounted directories, or parent directories inside $HOME.
    """
    home = Path.home().resolve()
    p = path.resolve()
    first = True
    while True:
        if p in keep or p == home or p == Path("/") or p in PRUNE_ROOTS:
            return
        if not any(p.is_relative_to(r) for r in PRUNE_ROOTS):
            return
        if not first and p.is_relative_to(home):
            return  # never climb inside the active user's home
        try:
            if p.is_symlink() or not p.is_dir() or mount_entry_for(p) or any(p.iterdir()):
                return
            try:
                p.rmdir()  # unprivileged first: mountpoints we created are ours
            except PermissionError:
                if not sudo(["rmdir", str(p)], report=False).ok:
                    return
            except OSError:
                return
        except OSError:
            return
        log(f"Pruned empty stale directory {escape(str(p))}.")
        first = False
        p = p.parent


# ------------------------------------------------------------------------------
#  INTEGRATIONS: ownership + declarative symlinks (rename-not-delete)
# ------------------------------------------------------------------------------
def reconcile_integrations(drive: Drive, entry: MountEntry | None = None) -> bool:
    """Heal $HOME mountpoint ownership (when writable) + atomic symlinks. True when healthy."""
    uid, gid = os.getuid(), os.getgid()
    home = Path.home().resolve()
    target = drive.mountpoint
    healthy = True
    if target.is_relative_to(home) and not is_ro_mount(entry):
        try:
            st = target.stat()
            if st.st_uid != uid or st.st_gid != gid:
                log(f"Adjusting ownership of {escape(str(target))} to {uid}:{gid}...")
                if not sudo(["chown", f"{uid}:{gid}", str(target)]).ok:
                    healthy = False
        except OSError as e:
            warn(f"Could not stat {escape(str(target))}: {e.strerror}")
            healthy = False
    for link in drive.symlinks:
        tmp = link.with_name(f".{link.name}.drive-manager-{os.getpid()}")
        try:
            if link.is_symlink():
                current = (link.parent / os.readlink(link)).resolve()
                if current == target.resolve():
                    continue
                log(f"Re-pointing symlink {escape(str(link))} -> {escape(str(target))}")
            elif link.exists():
                backup = link.with_name(f"{link.name}.pre-drive-manager.{time.strftime('%Y%m%d-%H%M%S')}")
                warn(f"{escape(str(link))} is a real path; moving it to {escape(str(backup))} (nothing is deleted).")
                link.rename(backup)
            else:
                link.parent.mkdir(parents=True, exist_ok=True)
            tmp.symlink_to(target)
            os.replace(tmp, link)  # atomic: no window with a dangling link
            success(f"Symlink ready: {escape(str(link))} -> {escape(str(target))}")
        except OSError as e:
            healthy = False
            err(f"Symlink reconcile failed for {escape(str(link))}: {e.strerror}")
            hint_msg(f"Inspect with: ls -ld {link} ; findmnt --mountpoint {link}")
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return healthy


# ------------------------------------------------------------------------------
#  MOUNT POLICY & BACKGROUND TRIM
# ------------------------------------------------------------------------------
def normalize_fstype(fs: str | None) -> str | None:
    if not fs:
        return None
    fs = fs.strip().lower()
    return FSTYPE_ALIASES.get(fs, fs)


def audit_mount_options(drive: Drive, fstype: str | None, rotational: bool) -> None:
    opts = set(drive.mount_options)
    if is_ntfs_fstype(fstype):
        if "prealloc" in opts:
            warn(f"'{drive.name}': 'prealloc' is unsupported by in-kernel ntfs (use 'preallocated_size='); mount will fail.")
        if "delalloc" in opts:
            warn(f"'{drive.name}': 'delalloc' is unsupported by Linux 7.1+ in-kernel ntfs; mount will fail.")
        if any(o.startswith("nls=") for o in opts):
            warn(f"'{drive.name}': 'nls=' is deprecated on in-kernel ntfs; use 'iocharset='.")
    if rotational and any(o == "discard" or o.startswith("discard=") for o in opts):
        warn(f"'{drive.name}': discard option on a rotational disk is a no-op; remove it.")
    if "discard" in opts and fstype == "ext4":
        hint_msg(f"'{drive.name}': ext4 synchronous 'discard' stalls unlink(); prefer the background fstrim this tool dispatches.")
    if "autodefrag" in opts and not rotational:
        warn(f"'{drive.name}': 'autodefrag' on an SSD multiplies write amplification; remove it.")
    if fstype == "btrfs" and not rotational and not any(o.startswith("discard") for o in opts):
        hint_msg(f"'{drive.name}': btrfs on SSD — add 'discard=async' for native non-blocking TRIM.")
    if "flush" in opts:
        warn(f"'{drive.name}': 'flush' destroys flash endurance; remove it.")


def build_mount_argv(drive: Drive, source: str, fstype: str | None) -> list[str]:
    uid, gid = os.getuid(), os.getgid()
    argv = ["mount", "-i", "--mkdir"]
    if fstype:
        argv += ["-t", fstype]
    options: list[str] = []
    if drive.mount_options:
        has_uid = has_gid = False
        for opt in drive.mount_options:
            if opt.startswith("uid="):
                options.append(f"uid={uid}")
                has_uid = True
            elif opt.startswith("gid="):
                options.append(f"gid={gid}")
                has_gid = True
            else:
                options.append(opt)
        if fstype in NON_POSIX_FSTYPES:
            if not has_uid:
                options.append(f"uid={uid}")
            if not has_gid:
                options.append(f"gid={gid}")
    elif fstype in NON_POSIX_FSTYPES:
        options.append(f"uid={uid},gid={gid},dmask=022,fmask=133")
        log(f"Auto-configured ownership for non-POSIX filesystem {fstype.upper()}.")
    if options:
        argv += ["-o", ",".join(options)]
    argv += ["--source", source, "--target", str(drive.mountpoint)]
    return argv


def stop_trim(drive: Drive) -> None:
    """Cancel a queued TRIM unit before unmount (best-effort; never blocks lock)."""
    unit = unit_name("trim", drive)
    res = sudo(["systemctl", "stop", unit], report=False)
    if res.ok:
        return
    state = sudo(["systemctl", "show", "-p", "LoadState", "--value", unit], report=False)
    if state.ok and state.out.strip() == "not-found":
        return  # --collect already unloaded the finished unit


def dispatch_trim(drive: Drive, dev: Path | None, fstype: str | None, rotational: bool,
                  entry: MountEntry | None = None) -> None:
    if rotational or is_ro_mount(entry) or fstype not in TRIM_FSTYPES or not is_discard_supported(dev):
        return
    active = [o for o in drive.mount_options if o == "discard" or o.startswith("discard=")]
    if entry is not None:
        active += [o for o in (*entry.options.split(","), *entry.super_options.split(","))
                   if o == "discard" or o.startswith("discard=")]
    if active:
        return  # discard / discard=async already handles it at the FS layer
    unit = unit_name("trim", drive)
    res = sudo(["systemd-run", "--quiet", "--collect", "--no-block", f"--unit={unit}",
                "-p", "Nice=19", "-p", "IOSchedulingClass=idle",
                "fstrim", "--quiet-unsupported", str(drive.mountpoint)], report=False)
    if res.ok:
        log(f"Background TRIM dispatched for '{drive.name}' (journalctl -u {unit}).")
    else:
        warn(f"Could not dispatch TRIM for '{drive.name}': {escape(res.errtxt.strip())}")


# ------------------------------------------------------------------------------
#  FTP: user-service lifecycle, runtime credentials, persistent VFS write cache
# ------------------------------------------------------------------------------
def ftp_account(drive: Drive) -> str:
    return f"ftp:{drive.name}"


def ftp_credentials(secret: str) -> dict[str, str]:
    value = json.loads(secret)
    if (not isinstance(value, dict) or set(value) != {"username", "password"}
            or not all(isinstance(v, str) and not any(c in v for c in "\r\n\0")
                       for v in value.values()) or not value["username"]):
        raise ValueError("FTP credentials must contain username and password strings")
    # INI readers trim surrounding whitespace from usernames. Refuse rather than
    # silently logging in as somebody else; passwords are obscured before writing.
    if value["username"] != value["username"].strip():
        raise ValueError("FTP username cannot start or end with whitespace")
    return value


def prompt_ftp_credentials(drive: Drive) -> str:
    while True:
        log(f"FTP credentials for '{drive.name}' (Enter username for anonymous login).")
        if drive.hint:
            hint_msg(escape(drive.hint))
        username = getpass.getpass("FTP username [anonymous]: ") or "anonymous"
        password = getpass.getpass("FTP password [empty allowed]: ")
        secret = json.dumps({"username": username, "password": password})
        try:
            ftp_credentials(secret)
        except ValueError as exc:
            err(str(exc))
            continue
        return secret


def ftp_paths(drive: Drive) -> tuple[Path, Path]:
    runtime = get_runtime_dir()
    return runtime / f"ftp-{drive.name}.conf", runtime / f"ftp-{drive.name}.sock"


def ftp_unit(drive: Drive) -> str:
    return unit_name("ftp", drive)


class FTPService(NamedTuple):
    pid: int
    state: str

    @property
    def running(self) -> bool:
        return self.pid != 0 or self.state not in {"inactive", "failed"}


def ftp_service(drive: Drive) -> FTPService:
    res = run(["systemctl", "--user", "show", ftp_unit(drive),
               "-p", "LoadState", "-p", "ActiveState", "-p", "MainPID"], timeout=5)
    properties = dict(line.split("=", 1) for line in res.out.splitlines() if "=" in line)
    if properties.get("LoadState") == "not-found":
        return FTPService(0, "inactive")
    if (not res.ok or not properties.get("MainPID", "").isdigit()
            or not properties.get("ActiveState")):
        raise ValueError("cannot query FTP user service; runtime files retained, check systemctl --user")
    return FTPService(int(properties["MainPID"]), properties["ActiveState"])


def ftp_remember(drive: Drive, entry: MountEntry) -> None:
    """Record exact kernel mount identity atomically for crash recovery."""
    config, _ = ftp_paths(drive)
    record = config.with_suffix(".json")
    temporary = config.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"mount_id": entry.mount_id, "majmin": entry.majmin}, stream)
    os.replace(temporary, record)


def ftp_matches(drive: Drive, entry: MountEntry | None, *, service: FTPService | None = None,
                stopped: bool = False) -> bool:
    """Endpoint/live command identity, plus kernel identity when mounted."""
    if entry is not None and (entry.fstype != "fuse.rclone" or entry.source != f"{drive.remote}:" or entry.root != "/"
            or f"user_id={os.getuid()}" not in entry.super_options.split(",")
            or "rw" not in entry.options.split(",")):
        return False
    config, _ = ftp_paths(drive)
    try:
        service = service if service is not None else ftp_service(drive)
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(config)
        section = parser[drive.remote]
        if not (section["type"] == "ftp" and section["host"] == drive.host
                and section.getint("port") == drive.port):
            return False
        if not service.running or service.pid == 0:
            if not stopped:
                return False
            if entry is None:
                return service.running  # transitional activating/deactivating unit verified by runtime config
            record = json.loads(config.with_suffix(".json").read_text(encoding="utf-8"))
            return record == {"mount_id": entry.mount_id, "majmin": entry.majmin}
        proc = Path(f"/proc/{service.pid}")
        argv = (proc / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
        return (proc.stat().st_uid == os.getuid() and len(argv) >= 6
                and Path(argv[0]).name == "rclone"
                and argv[1:4] == ["mount", f"{drive.remote}:", str(drive.mountpoint)]
                and argv[4:6] == ["--config", str(config)])
    except (OSError, UnicodeError, KeyError, ValueError, configparser.Error):
        return False


def ftp_stats(drive: Drive) -> dict:
    _, sock = ftp_paths(drive)
    res = run(["rclone", "rc", "--unix-socket", str(sock), "vfs/stats"], timeout=5)
    if not res.ok:
        raise ValueError("VFS status unavailable; mount retained")
    value = json.loads(res.out)
    cache = value.get("diskCache") if isinstance(value, dict) else None
    if (not isinstance(cache, dict) or value.get("fs") != f"{drive.remote}:"
            or not all(type(cache.get(k)) is int and cache[k] >= 0 for k in
                       ("uploadsQueued", "uploadsInProgress", "erroredFiles"))):
        raise ValueError("VFS status incomplete or identity mismatch; mount retained")
    return cache


def ftp_cleanup(drive: Drive) -> None:
    config, sock = ftp_paths(drive)
    for path in (config, sock, config.with_suffix(".json"), config.with_suffix(".tmp")):
        path.unlink(missing_ok=True)


def ftp_detach(drive: Drive, entry: MountEntry) -> None:
    if mount_entry_for(drive.mountpoint) != entry:
        raise ValueError("mount changed during teardown; refusing to unmount it")
    res = run(["fusermount3", "-u", str(drive.mountpoint)], timeout=10, interruptible=False)
    if not res.ok or mount_entry_for(drive.mountpoint) is not None:
        raise ValueError("unmount failed (close open files and retry); service retained")


def ftp_unlock(drive: Drive, secret: str | None, *, save_secret: bool = False,
               validated: set[str] | None = None) -> Outcome:
    try:
        service = ftp_service(drive)
        occupant = mount_entry_for(drive.mountpoint)
        if occupant is not None:
            if ftp_matches(drive, occupant, service=service):
                ftp_remember(drive, occupant)
                success(f"'{drive.name}' is already mounted.")
                return Outcome.OK if run_hooks(drive, "post_unlock", drive.post_unlock) else Outcome.FAILED
            if not ftp_matches(drive, occupant, service=service, stopped=True):
                raise ValueError("foreign or unverified mount; inspect before retrying")
            log(f"'{drive.name}': recovering recorded mount after service exit; cache retained.")
            ftp_detach(drive, occupant)
        if service.running:
            raise ValueError("service still running without the expected mount; lock it first")
        if secret is None:
            return Outcome.NEEDS_PASSPHRASE
        rclone_bin = shutil.which("rclone")
        if rclone_bin is None:
            raise ValueError("rclone binary not found in PATH")
        credentials = ftp_credentials(secret)
        target = drive.mountpoint
        if target.is_symlink():
            raise ValueError("mountpoint is a symlink")
        target.mkdir(parents=True, exist_ok=True)
        if any(target.iterdir()):
            raise ValueError("mountpoint contains local files")
        config, sock = ftp_paths(drive)
        # Even anonymous/empty passwords need a valid rclone-obscured string.
        obscured = run([rclone_bin, "obscure", "-"],
                       stdin=(credentials["password"] + "\n").encode(), timeout=5)
        if not obscured.ok or not obscured.out.strip():
            raise ValueError("rclone password encoding failed")
        parser = configparser.ConfigParser(interpolation=None)
        parser[drive.remote] = {"type": "ftp", "host": drive.host, "port": str(drive.port),
                                "user": credentials["username"], "pass": obscured.out.strip()}
        tmp_cfg = config.with_suffix(".tmp")
        fd = os.open(tmp_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            parser.write(stream)
        os.replace(tmp_cfg, config)
        sock.unlink(missing_ok=True)
        config.with_suffix(".json").unlink(missing_ok=True)
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "rclone"
        res = run(["systemd-run", "--user", "--collect", "--quiet",
                   f"--unit={ftp_unit(drive)}", "--property=TimeoutStopSec=15s",
                   "--property=SendSIGKILL=no", rclone_bin, "mount", f"{drive.remote}:",
                   str(target), "--config", str(config), "--cache-dir", str(cache),
                   # FTP LIST can leave size/mtime unchanged for external edits.
                   # Bypass kernel data caching; retain VFS caching for writes/retries.
                   "--direct-io", "--vfs-cache-mode", "writes", "--vfs-read-chunk-size", "0",
                   # FTP may lack usable modification times for fingerprints.
                   # Retain pending writes, but promptly evict closed, clean data.
                   "--vfs-handle-caching", "0s", "--vfs-cache-max-age", "0s",
                   "--vfs-cache-poll-interval", "1s",
                   # Positive 1ms selects async upload queue and retries rather than sync drops.
                   "--vfs-write-back", "1ms", "--dir-cache-time", "1s", "--poll-interval", "0",
                   "--rc", "--rc-addr", f"unix://{sock}"], timeout=10, interruptible=False)
        if not res.ok:
            raise ValueError(f"user-service start failed; inspect journalctl --user -u {ftp_unit(drive)}")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if _cancel_event.is_set():
                return Outcome.FAILED
            service = ftp_service(drive)
            if not service.running:
                raise ValueError(f"FTP service exited; check endpoint/login and journalctl --user -u {ftp_unit(drive)}")
            entry = mount_entry_for(target)
            if entry is not None and ftp_matches(drive, entry, service=service):
                ftp_remember(drive, entry)
                try:
                    ftp_stats(drive)  # Socket/VFS initialization can lag behind FUSE.
                except ValueError:
                    time.sleep(0.2)
                    continue
                if validated is not None:
                    with print_lock:
                        validated.add(drive.name)
                if save_secret and secret and keyring_set(ftp_account(drive), secret):
                    success(f"Credentials for '{drive.name}' saved to the keyring.")
                success(f"'{drive.name}' mounted at {target}.")
                return Outcome.OK if run_hooks(drive, "post_unlock", drive.post_unlock) else Outcome.FAILED
            time.sleep(0.2)
        raise ValueError("mount startup timed out; inspect service and use lock before retrying")
    except (OSError, ValueError, configparser.Error) as exc:
        err(f"'{drive.name}': {escape(str(exc))}")
        try:
            if not ftp_service(drive).running and mount_entry_for(drive.mountpoint) is None:
                ftp_cleanup(drive)
        except (OSError, ValueError):
            pass  # Unknown service state: retain runtime material until verified stopped.
        return Outcome.FAILED


def ftp_cache_dirty(drive: Drive) -> bool:
    """Inspect retained writes while tolerating concurrent clean-entry eviction."""
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "rclone"
    metadata = cache_home / "vfsMeta" / drive.remote
    try:
        if not stat.S_ISDIR(metadata.stat().st_mode):
            raise ValueError("cache metadata path is not a directory")
    except FileNotFoundError:
        return False

    def onerror(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    for root, _, files in os.walk(metadata, onerror=onerror):
        for name in files:
            try:
                value = json.loads((Path(root) / name).read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue  # Cleaner evicted an uploaded file after os.walk listed it.
            if not isinstance(value, dict) or type(value.get("Dirty")) is not bool:
                raise ValueError("cannot verify retained cache metadata; inspect before retrying")
            if value["Dirty"]:
                return True
    return False


def ftp_lock(drive: Drive) -> Outcome:
    try:
        service = ftp_service(drive)
        entry = mount_entry_for(drive.mountpoint)
        if entry is None and not service.running:
            if ftp_cache_dirty(drive):
                raise ValueError("already unmounted with unsent cache data; unlock to resume uploads")
            ftp_cleanup(drive)
            success(f"'{drive.name}' is already unmounted.")
            return Outcome.OK
        if not ftp_matches(drive, entry, service=service, stopped=True):
            raise ValueError("mount identity mismatch; refusing teardown")
        if entry is not None and not run_hooks(drive, "pre_lock", drive.pre_lock):
            return Outcome.FAILED
        # No mount (or transitional MainPID=0) means no live RC drain; disk cache
        # is still checked and retained after teardown.
        if service.running and service.pid != 0 and entry is not None:
            deadline = time.monotonic() + 30
            while True:
                cache = ftp_stats(drive)
                if not any(cache[k] for k in ("uploadsQueued", "uploadsInProgress", "erroredFiles")):
                    break
                if time.monotonic() >= deadline:
                    raise ValueError("pending/failed uploads; mount and cache retained, retry after upload completes")
                time.sleep(0.5)
        if service.running and service.pid != 0 and entry is not None and ftp_cache_dirty(drive):
            raise ValueError("unsent cache data remains; mount retained, wait for upload or recover before locking")
        if entry is not None:
            # Busy files leave a working mount/service. Never force or lazily detach.
            ftp_detach(drive, entry)
        run(["systemctl", "--user", "stop", ftp_unit(drive)], timeout=20, interruptible=False)
        if ftp_service(drive).running or mount_entry_for(drive.mountpoint) is not None:
            raise ValueError("teardown incomplete; runtime config and cache retained")
        if ftp_cache_dirty(drive):
            raise ValueError("unmounted with unsent cache data; unlock to resume uploads")
        ftp_cleanup(drive)
        success(f"'{drive.name}' unmounted.")
        return Outcome.OK if run_hooks(drive, "post_lock", drive.post_lock) else Outcome.FAILED
    except (OSError, ValueError) as exc:
        err(f"'{drive.name}': {escape(str(exc))}")
        return Outcome.FAILED


# ------------------------------------------------------------------------------
#  STATUS TABLE (UNPRIVILEGED, NO KEYRING ACCESS)
# ------------------------------------------------------------------------------
def show_status(drives: dict[str, Drive]) -> None:
    snapshot = MountSnapshot.read()  # one mount-table read for the whole fleet
    table = Table(show_header=True, header_style="bold white", border_style="bright_black")
    table.add_column("DRIVE", width=16)
    table.add_column("TYPE", width=10)
    table.add_column("FS", width=8)
    table.add_column("CRYPT", width=8)
    table.add_column("STATUS", width=11)
    table.add_column("MOUNTPOINT")
    for name, drive in sorted(drives.items()):
        mp = drive.mountpoint
        if drive.type is DriveType.FTP:
            entry = snapshot.entry_for(mp)
            try:
                svc = ftp_service(drive)
            except ValueError:
                table.add_row(f"[bold yellow]▲[/] {name}", drive.type, "ftp", "—", "[bold yellow]Conflict[/]",
                              f"{mp} (cannot query user systemd)")
                continue
            if entry is not None:
                if ftp_matches(drive, entry, service=svc):
                    table.add_row(f"[bold green]●[/] {name}", drive.type, "ftp", "—", "[bold green]Mounted[/]", str(mp))
                elif ftp_matches(drive, entry, service=svc, stopped=True):
                    table.add_row(f"[bold yellow]▲[/] {name}", drive.type, "ftp", "—", "[bold yellow]Stale[/]",
                                  f"{mp} (service exited; unlock or lock to recover)")
                else:
                    table.add_row(f"[bold yellow]▲[/] {name}", drive.type, "ftp", "—", "[bold yellow]Conflict[/]",
                                  f"{mp} holds {entry.fstype} (expected fuse.rclone)")
            elif svc.running:
                table.add_row(f"[bold yellow]▲[/] {name}", drive.type, "ftp", "—", "[bold yellow]Service[/]",
                              f"{mp} (unit active without mount; run lock)")
            else:
                table.add_row(f"[bold red]○[/] {name}", drive.type, "ftp", "—", "[bold red]Unmounted[/]", str(mp))
            continue

        devs = resolve_drive_devices(drive)
        mounts = snapshot.mounts_for(devs.fs_dev)
        fstype = probe_fstype(devs.fs_dev) or normalize_fstype(drive.fstype) or "?"
        crypt = "—"
        if drive.type is DriveType.PROTECTED:
            if devs.outer_dev is None:
                crypt = "[yellow]ghost[/]" if devs.mapping else "[dim]absent[/]"
            elif devs.mapping is None:
                crypt = "[red]closed[/]"
            elif mapping_is_live(devs.mapping, devs.outer_dev):
                crypt = "[green]open[/]"
            else:
                crypt = "[yellow]stale[/]"
        occupant = snapshot.entry_for(mp)
        if occupant is not None and not snapshot.matches(occupant, devs.fs_dev, fstype if fstype != "?" else None):
            if drive.type is DriveType.SIMPLE and is_dead_local_mount(occupant, normalize_fstype(drive.fstype)):
                table.add_row(f"[bold yellow]▲[/] {name}", drive.type, occupant.fstype, crypt, "[bold yellow]Stale[/]",
                              f"{mp} (disconnected mount; unlock or lock to recover)")
            else:
                table.add_row(f"[bold yellow]▲[/] {name}", drive.type, fstype, crypt, "[bold yellow]Conflict[/]",
                              f"{mp} holds {occupant.fstype} (expected {fstype})")
        elif mp in mounts:
            if drive.type is DriveType.PROTECTED and (
                devs.outer_dev is None or devs.mapping is None or not mapping_is_live(devs.mapping, devs.outer_dev)
            ):
                table.add_row(f"[bold yellow]▲[/] {name}", drive.type, fstype, crypt, "[bold yellow]Stale[/]",
                              f"{mp} (backing device gone; run lock)")
            else:
                table.add_row(f"[bold green]●[/] {name}", drive.type, fstype, crypt, "[bold green]Mounted[/]", str(mp))
        elif mounts:
            table.add_row(f"[bold yellow]▲[/] {name}", drive.type, fstype, crypt, "[bold yellow]Divergent[/]",
                          f"{', '.join(map(str, mounts))} (expected {mp})")
        else:
            table.add_row(f"[bold red]○[/] {name}", drive.type, fstype, crypt, "[bold red]Unmounted[/]", str(mp))
    with print_lock:
        console.print()
        console.print(table)
        console.print()


# ------------------------------------------------------------------------------
#  CORE UNLOCK & LOCK OPERATIONS
# ------------------------------------------------------------------------------
def do_unlock(drive: Drive, secret: str | None, *, interactive: bool,
              all_mountpoints: set[Path], save_secret: bool = False,
              validated: set[str] | None = None) -> Outcome:
    """interactive=True only on the main thread. Workers return NEEDS_PASSPHRASE / NEEDS_INTERACTION."""
    if drive.type is DriveType.FTP:
        outcome = ftp_unlock(drive, secret, save_secret=save_secret, validated=validated)
        if outcome is Outcome.NEEDS_PASSPHRASE and interactive:
            secret = prompt_ftp_credentials(drive)
            outcome = ftp_unlock(drive, secret, save_secret=True, validated=validated)
        return outcome

    log(f"Unlock sequence for '{drive.name}' started.")
    target = drive.mountpoint

    # --- Step 1: device discovery & mount-table reconciliation ------------------------------
    snapshot = MountSnapshot.read()
    devs = resolve_drive_devices(drive)
    mounts = snapshot.mounts_for(devs.fs_dev)
    expected = normalize_fstype(drive.fstype) or normalize_fstype(probe_fstype(devs.fs_dev, privileged=True))
    occupant = snapshot.entry_for(target)
    dead_simple = (
        drive.type is DriveType.SIMPLE
        and occupant is not None
        and is_dead_local_mount(occupant, expected)
    )
    if occupant is not None and not snapshot.matches(occupant, devs.fs_dev, expected) and not dead_simple:
        err(f"'{drive.name}': target {escape(str(target))} holds an unrelated {occupant.fstype} mount; refusing to replace it.")
        return Outcome.FAILED

    if drive.type is DriveType.PROTECTED and devs.outer_dev is None:
        if mounts or devs.mapping is not None:
            err(f"Physical device for '{drive.name}' is absent, but a stale mapping/mount remains.")
            hint_msg(f"Run 'lock {drive.name}' to detach the disconnected mount/mapping.")
        else:
            err(f"Physical device for '{drive.name}' not present (outer UUID {drive.outer_uuid}).")
            hint_msg("Is it plugged in? Check: lsblk -o NAME,FSTYPE,UUID,PARTUUID")
        return Outcome.FAILED

    if dead_simple:
        warn(f"'{drive.name}': detaching disconnected mount at {escape(str(target))} before remounting...")
        ures = unmount_path(target, None, expected, interactive=interactive, allow_dead_source=True)
        if ures is UnmountResult.BUSY:
            return Outcome.NEEDS_INTERACTION
        if ures is not UnmountResult.OK:
            err(f"Cannot proceed with '{drive.name}': disconnected mount at {escape(str(target))} is still busy.")
            return Outcome.FAILED
        snapshot = MountSnapshot.read()
        mounts = snapshot.mounts_for(devs.fs_dev)
        occupant = snapshot.entry_for(target)

    mapping_live = (
        drive.type is not DriveType.PROTECTED
        or (devs.mapping is not None and mapping_is_live(devs.mapping, devs.outer_dev))
    )

    if target in mounts and mapping_live:
        for stale in sorted((m for m in mounts if m != target), key=lambda p: (len(p.parts), str(p)), reverse=True):
            log(f"Removing redundant stale mount at {escape(str(stale))}...")
            ures = unmount_path(stale, devs.fs_dev, expected, interactive=interactive)
            if ures is UnmountResult.BUSY:
                return Outcome.NEEDS_INTERACTION
            if ures is not UnmountResult.OK:
                return Outcome.FAILED
            prune_stale_dir(stale, all_mountpoints)
        if not reconcile_integrations(drive, occupant):
            return Outcome.FAILED
        success(f"'{drive.name}' is already mounted at {escape(str(target))}.")
        return Outcome.OK if run_hooks(drive, "post_unlock", drive.post_unlock) else Outcome.FAILED

    for stale in sorted(mounts, key=lambda p: (len(p.parts), str(p)), reverse=True):
        if mapping_live:
            log(f"'{drive.name}' is mounted at divergent path {escape(str(stale))}; relocating to {escape(str(target))}...")
        else:
            warn(f"'{drive.name}' has a stale mount at {escape(str(stale))} on a disconnected mapping; detaching...")
        ures = unmount_path(stale, devs.fs_dev, expected, interactive=interactive)
        if ures is UnmountResult.BUSY:
            return Outcome.NEEDS_INTERACTION
        if ures is not UnmountResult.OK:
            err(f"Cannot proceed with '{drive.name}': mount {escape(str(stale))} is still busy.")
            return Outcome.FAILED
        prune_stale_dir(stale, all_mountpoints)

    # --- Step 2: crypt container ------------------------------------------------------------
    mapping = devs.mapping
    opened_here = False
    probed_fstype: str | None = None
    if drive.type is DriveType.PROTECTED:
        outer_dev = devs.outer_dev
        assert outer_dev is not None
        if mapping and mapping_is_live(mapping, outer_dev):
            log(f"Crypt container for '{drive.name}' is already open as /dev/mapper/{mapping.name}.")
        else:
            if mapping:
                warn(f"Stale/unresponsive mapping /dev/mapper/{mapping.name}; closing before re-open...")
                if not close_container_with_retry(drive, mapping, allow_deferred=False):
                    return Outcome.FAILED
                mapping = None
            should_save = save_secret
            while True:
                if secret is None:
                    if not interactive:
                        return Outcome.NEEDS_PASSPHRASE
                    secret = prompt_passphrase(drive)
                    should_save = True
                log(f"Opening container for '{drive.name}'...")
                ores = open_container(drive, outer_dev, secret)
                if ores is OpenResult.OPENED:
                    clear_attempts(drive.name)
                    opened_here = True
                    if validated is not None:
                        with print_lock:
                            validated.add(drive.name)
                    break
                if ores is OpenResult.FATAL:
                    return Outcome.FAILED
                record_failed_attempt(drive.name, secret)
                secret = None
                if not interactive:
                    return Outcome.NEEDS_PASSPHRASE
            if should_save and secret is not None and keyring_set(drive.name, secret):
                success(f"Passphrase for '{drive.name}' saved to the keyring.")
            secret = None
            mapping = wait_for_crypt_mapping(drive, outer_dev)
            if mapping is None:
                err(f"Container opened but no mapping found for '{drive.name}' — udev/dm inconsistency.")
                hint_msg(f"Check: lsblk --tree {outer_dev} ; sudo dmsetup ls --target crypt")
                return Outcome.FAILED
            sb = probe_superblock(mapping.dm_node)
            if sb.ambivalent:
                err(f"'{drive.name}': ambivalent filesystem signatures on /dev/mapper/{mapping.name}.")
                hint_msg(f"Inspect with: sudo wipefs /dev/mapper/{mapping.name}")
                if opened_here:
                    close_container(mapping.name, report=False)
                return Outcome.FAILED
            if sb.fstype is None:
                err(f"Container opened but no filesystem detected on /dev/mapper/{mapping.name}.")
                hint_msg(f"Check inner_uuid in drives.toml: sudo blkid -p /dev/mapper/{mapping.name}")
                if opened_here:
                    close_container(mapping.name, report=False)
                return Outcome.FAILED
            if drive.inner_uuid and sb.uuid != drive.inner_uuid:
                err(f"'{drive.name}': decrypted superblock UUID ({sb.uuid or 'none'}) does not match "
                    f"configured inner_uuid ({drive.inner_uuid}); refusing.")
                hint_msg(f"Verify with: sudo blkid -p /dev/mapper/{mapping.name}")
                if opened_here:
                    close_container(mapping.name, report=False)
                return Outcome.FAILED
            probed_fstype = sb.fstype

    # --- Step 3: mount ----------------------------------------------------------------------
    if drive.type is DriveType.PROTECTED:
        assert mapping is not None
        source, source_dev = f"/dev/mapper/{mapping.name}", mapping.dm_node
    else:
        if devs.fs_dev is None:
            err(f"Filesystem UUID {drive.fs_uuid} for '{drive.name}' not present.")
            hint_msg("Check: ls -l /dev/disk/by-uuid/ ; lsblk -f")
            return Outcome.FAILED
        source, source_dev = str(devs.fs_dev), devs.fs_dev

    if target.is_symlink():
        err(f"'{drive.name}': mountpoint {escape(str(target))} is a symlink; refusing to mount.")
        if opened_here and mapping is not None:
            close_container(mapping.name, report=False)
        return Outcome.FAILED
    if target.exists() and not target.is_dir():
        err(f"'{drive.name}': mountpoint {escape(str(target))} exists and is not a directory.")
        if opened_here and mapping is not None:
            close_container(mapping.name, report=False)
        return Outcome.FAILED
    home = Path.home().resolve()
    if target.is_relative_to(home):
        try:
            if not target.exists():
                target.mkdir(parents=True, exist_ok=True)
            else:
                st = target.stat()
                if st.st_uid != os.getuid() or st.st_gid != os.getgid():
                    sudo(["chown", f"{os.getuid()}:{os.getgid()}", str(target)], report=False)
        except OSError as e:
            err(f"'{drive.name}': cannot prepare mountpoint {escape(str(target))}: {e.strerror}")
            if opened_here and mapping is not None:
                close_container(mapping.name, report=False)
            return Outcome.FAILED

    fstype = normalize_fstype(drive.fstype) or probed_fstype or normalize_fstype(probe_fstype(source_dev, privileged=True))
    rotational = is_rotational(source_dev)
    audit_mount_options(drive, fstype, rotational)
    argv = build_mount_argv(drive, source, fstype)
    if mount_entry_for(target) is not None:
        err(f"'{drive.name}': target became occupied before mount; refusing an overmount.")
        if opened_here and mapping is not None:
            close_container(mapping.name, report=False)
        return Outcome.FAILED
    try:
        if target.is_dir() and any(target.iterdir()):
            warn(f"'{drive.name}': mountpoint {escape(str(target))} is non-empty; existing files will be hidden while mounted.")
    except OSError:
        pass
    log(f"Mounting '{drive.name}' ({fstype or 'auto'}, {'HDD' if rotational else 'SSD/NVMe'}) at {escape(str(target))}...")
    res = sudo(argv, report=False)
    if not res.ok:
        err(f"mount failed for '{drive.name}' (rc={res.rc}): {escape(res.errtxt.strip())}")
        if is_ntfs_fstype(fstype):
            try:
                has_ntfs = "ntfs" in Path("/proc/filesystems").read_text().split()
            except OSError:
                has_ntfs = True
            ntfs_note = "" if has_ntfs else " (driver 'ntfs' not in /proc/filesystems — check CONFIG_NTFS_FS)"
            hint_msg(f"Next: sudo dmesg | tail -n 20 ; lsblk -f {source_dev} ; driver used: ntfs{ntfs_note}. "
                     "Dirty/hibernated NTFS needs Windows chkdsk + full shutdown; never use 'force'.")
        else:
            hint_msg(f"Next: sudo dmesg | tail -n 20 ; lsblk -f {source_dev} ; check mount_options for {fstype or 'this fs'}")
        if opened_here and mapping is not None:
            close_container(mapping.name, report=False)
        return Outcome.FAILED
    verify_snap = MountSnapshot.read()
    mounted = verify_snap.entry_for(target)
    if mounted is None or not verify_snap.matches(mounted, source_dev, fstype):
        err(f"'{drive.name}': mount reported success but target verification failed; inspect manually.")
        if opened_here and mapping is not None:
            close_container(mapping.name, report=False)
        return Outcome.FAILED
    success(f"'{drive.name}' mounted at {escape(str(target))}.")
    if not reconcile_integrations(drive, mounted):
        return Outcome.FAILED
    dispatch_trim(drive, source_dev, fstype, rotational, mounted)
    if not run_hooks(drive, "post_unlock", drive.post_unlock):
        return Outcome.FAILED
    return Outcome.OK


def do_lock(drive: Drive, *, interactive: bool, all_mountpoints: set[Path],
            resume_unmount: bool = False) -> Outcome:
    if drive.type is DriveType.FTP:
        return ftp_lock(drive)
    if not resume_unmount:
        log(f"Lock sequence for '{drive.name}' started.")

    # --- Step 1: discover active mounts & check idempotency ---------------------------------
    snapshot = MountSnapshot.read()
    devs = resolve_drive_devices(drive)
    mounts = set(snapshot.mounts_for(devs.fs_dev))
    expected = normalize_fstype(drive.fstype) or normalize_fstype(probe_fstype(devs.fs_dev, privileged=True))
    occupant = snapshot.entry_for(drive.mountpoint)
    dead_simple_occupant = False
    if occupant is not None:
        if snapshot.matches(occupant, devs.fs_dev, expected):
            mounts.add(drive.mountpoint)
        elif drive.type is DriveType.SIMPLE and is_dead_local_mount(occupant, expected):
            warn(f"'{drive.name}': detaching disconnected mount at {escape(str(drive.mountpoint))}.")
            mounts.add(drive.mountpoint)
            dead_simple_occupant = True
        elif not mounts:
            err(f"'{drive.name}': target holds an unrelated {occupant.fstype} mount; refusing to unmount it.")
            return Outcome.FAILED

    if not resume_unmount and not mounts and (drive.type is DriveType.SIMPLE or devs.mapping is None):
        if drive.type is DriveType.SIMPLE:
            success(f"'{drive.name}' is already unmounted.")
        elif devs.outer_dev is None:
            success(f"'{drive.name}' is physically absent and no mapping remains.")
        else:
            success(f"'{drive.name}' is already locked.")
        return Outcome.OK

    if not resume_unmount:
        if mounts and not run_hooks(drive, "pre_lock", drive.pre_lock):
            err(f"Aborting lock of '{drive.name}': pre_lock hook failed; filesystem remains mounted.")
            return Outcome.FAILED
        stop_trim(drive)  # best-effort: a queued TRIM must not run on a later fs at this path

    # --- Step 2: unmount everywhere (deepest path first) ------------------------------------
    if mounts:
        for mp in sorted(mounts, key=lambda p: (len(p.parts), str(p)), reverse=True):
            ures = unmount_path(
                mp, devs.fs_dev, expected,
                interactive=interactive, allow_dead_source=dead_simple_occupant,
            )
            if ures is UnmountResult.BUSY:
                return Outcome.NEEDS_INTERACTION
            if ures is not UnmountResult.OK:
                err(f"Aborting lock of '{drive.name}': {escape(str(mp))} could not be unmounted.")
                return Outcome.FAILED
            prune_stale_dir(mp, all_mountpoints)
        log(f"All mountpoints of '{drive.name}' unmounted.")
    else:
        log(f"'{drive.name}' is not mounted.")

    if drive.type is DriveType.SIMPLE:
        success(f"'{drive.name}' released.")
        return Outcome.OK if run_hooks(drive, "post_lock", drive.post_lock) else Outcome.FAILED

    # --- Step 3: close crypt container ------------------------------------------------------
    devs = resolve_drive_devices(drive)
    mapping = devs.mapping
    if mapping is None:
        if devs.outer_dev is None:
            success(f"'{drive.name}' is physically absent and no mapping remains.")
        else:
            success(f"Container of '{drive.name}' is already locked.")
        return Outcome.OK if run_hooks(drive, "post_lock", drive.post_lock) else Outcome.FAILED
    if devs.outer_dev is None:
        warn(f"Physical device gone but ghost mapping /dev/mapper/{mapping.name} remains; forcing teardown.")
    elif mapping_is_live(mapping, devs.outer_dev):
        sudo(["blockdev", "--flushbufs", str(mapping.dm_node)], timeout=FLUSHBUFS_TIMEOUT, report=False)

    log(f"Closing crypt node {mapping.name}...")
    if close_container_with_retry(drive, mapping, allow_deferred=True):
        success(f"'{drive.name}' locked.")
        return Outcome.OK if run_hooks(drive, "post_lock", drive.post_lock) else Outcome.FAILED
    return Outcome.FAILED


# ------------------------------------------------------------------------------
#  PIPELINES (prompts only on the main thread)
# ------------------------------------------------------------------------------
def _container_needs_secret(drive: Drive, snapshot: MountSnapshot) -> bool:
    if drive.type is DriveType.FTP:
        try:
            service = ftp_service(drive)
        except ValueError:
            return False  # ftp_unlock will report the service error without wasting a prompt
        entry = snapshot.entry_for(drive.mountpoint)
        if entry is not None:
            if ftp_matches(drive, entry, service=service):
                return False  # already mounted
            if not ftp_matches(drive, entry, service=service, stopped=True):
                return False  # foreign/unverified mount conflict
            return True  # recoverable crashed mount
        if service.running:
            return False  # orphaned service; ftp_unlock will report cleanly
        return True
    if drive.type is not DriveType.PROTECTED:
        return False
    devs = resolve_drive_devices(drive)
    if devs.outer_dev is None:
        return False  # do_unlock will report the missing physical device
    occupant = snapshot.entry_for(drive.mountpoint)
    expected = normalize_fstype(drive.fstype)
    if occupant is not None and not snapshot.matches(occupant, devs.fs_dev, expected):
        return False  # foreign mount conflict; do_unlock will refuse before Step 2
    return not (devs.mapping and mapping_is_live(devs.mapping, devs.outer_dev))


def unlock_pipeline(drives: dict[str, Drive], targets: list[str]) -> int:
    all_mps = {d.mountpoint for d in drives.values()}
    secrets: dict[str, str | None] = {}
    prompted: set[str] = set()
    validated: set[str] = set()
    snapshot = MountSnapshot.read()

    # Phase 1 — sequential credential collection (main thread)
    for name in targets:
        drive = drives[name]
        secrets[name] = None
        if not _container_needs_secret(drive, snapshot):
            continue
        if drive.type is DriveType.FTP:
            secret = keyring_get(ftp_account(drive))
            if secret is not None:
                try:
                    ftp_credentials(secret)
                except ValueError:
                    warn(f"'{name}': invalid saved FTP credentials; prompting again.")
                    secret = None
            if secret is None:
                secret = prompt_ftp_credentials(drive)
                prompted.add(name)
            secrets[name] = secret
            continue
        secret = keyring_get(drive.name)
        if secret is None:
            log(f"No keyring entry for '[bold cyan]{escape(drive.name)}[/]'.")
            secret = prompt_passphrase(drive)
            prompted.add(name)
        secrets[name] = secret

    # Re-verify sudo timestamp after interactive Phase 1 (protects against sleep/slow typing).
    if any(drives[n].type is not DriveType.FTP for n in targets):
        Sudo.ensure()

    # Phase 2 — parallel unlock+mount (no prompts or keyring I/O inside workers)
    outcomes: dict[str, Outcome] = {}
    if len(targets) == 1:
        name = targets[0]
        outcomes[name] = do_unlock(
            drives[name], secrets[name],
            interactive=True, all_mountpoints=all_mps,
            save_secret=(name in prompted), validated=validated,
        )
        prompted.discard(name)
    else:
        log(f"Dispatching parallel unlock for {len(targets)} drives...")
        pool = ThreadPoolExecutor(max_workers=min(len(targets), MAX_PARALLEL), thread_name_prefix="unlock")
        interrupted = False
        try:
            futs = {
                pool.submit(
                    do_unlock, drives[n], secrets[n],
                    interactive=False, all_mountpoints=all_mps,
                    save_secret=False, validated=validated,
                ): n
                for n in targets
            }
            for fut in as_completed(futs):
                n = futs[fut]
                try:
                    outcomes[n] = fut.result()
                except Exception as e:  # noqa: BLE001 - worker bug must not take down siblings
                    err(f"Internal error unlocking '{n}': {escape(repr(e))}")
                    outcomes[n] = Outcome.FAILED
        except BaseException:
            interrupted = True
            cancel_active_processes()
            cpu_accel.force_restore()
            raise
        finally:
            pool.shutdown(wait=not interrupted, cancel_futures=interrupted)

        # Phase 3 — finish anything that needs a human, sequentially on the main thread
        for n in targets:
            out = outcomes.get(n)
            if out is Outcome.NEEDS_PASSPHRASE:
                prompted.discard(n)  # Phase 3 prompts and persists the validated secret directly
                log(f"'{n}' needs credentials; continuing on the main thread...")
                outcomes[n] = do_unlock(
                    drives[n], None,
                    interactive=True, all_mountpoints=all_mps,
                    save_secret=False, validated=validated,
                )
            elif out is Outcome.NEEDS_INTERACTION:
                was_prompted = n in prompted
                prompted.discard(n)  # Phase 3 handles persistence on the main thread
                log(f"'{n}' hit a busy mount; continuing interactively on the main thread...")
                outcomes[n] = do_unlock(
                    drives[n], secrets[n],
                    interactive=True, all_mountpoints=all_mps,
                    save_secret=was_prompted, validated=validated,
                )

    # Persist Phase-1 prompted credentials validated in Phase 2 (main thread only, even if post_unlock failed).
    for n in targets:
        if n in prompted and n in validated and secrets.get(n):
            account = ftp_account(drives[n]) if drives[n].type is DriveType.FTP else n
            if keyring_set(account, secrets[n] or ""):
                success(f"Credentials for '{n}' saved to the keyring.")

    secrets.clear()

    failed = [n for n, o in outcomes.items() if o is not Outcome.OK]
    if failed:
        err(f"Unlock incomplete for: {', '.join(failed)}")
        return EXIT_FAIL
    return EXIT_OK


def lock_pipeline(drives: dict[str, Drive], targets: list[str]) -> int:
    all_mps = {d.mountpoint for d in drives.values()}
    outcomes: dict[str, Outcome] = {}
    if len(targets) == 1:
        outcomes[targets[0]] = do_lock(drives[targets[0]], interactive=True, all_mountpoints=all_mps)
    else:
        if any(drives[n].type is not DriveType.FTP for n in targets):
            Sudo.ensure()
        log(f"Dispatching parallel lock for {len(targets)} drives...")
        pool = ThreadPoolExecutor(max_workers=min(len(targets), MAX_PARALLEL), thread_name_prefix="lock")
        interrupted = False
        try:
            futs = {
                pool.submit(do_lock, drives[n], interactive=False, all_mountpoints=all_mps): n
                for n in targets
            }
            for fut in as_completed(futs):
                n = futs[fut]
                try:
                    outcomes[n] = fut.result()
                except Exception as e:  # noqa: BLE001
                    err(f"Internal error locking '{n}': {escape(repr(e))}")
                    outcomes[n] = Outcome.FAILED
        except BaseException:
            interrupted = True
            cancel_active_processes()
            raise
        finally:
            pool.shutdown(wait=not interrupted, cancel_futures=interrupted)

        for n in targets:
            if outcomes.get(n) is Outcome.NEEDS_INTERACTION:
                log(f"'{n}' has busy holders; resolving interactively on the main thread...")
                outcomes[n] = do_lock(
                    drives[n], interactive=True, all_mountpoints=all_mps, resume_unmount=True,
                )
    failed = [n for n, o in outcomes.items() if o is not Outcome.OK]
    if failed:
        err(f"Lock incomplete for: {', '.join(failed)}")
        return EXIT_FAIL
    return EXIT_OK


def set_password(drives: dict[str, Drive], name: str) -> bool:
    drive = drives[name]
    if drive.type is DriveType.FTP:
        secret = prompt_ftp_credentials(drive)
        if keyring_set(ftp_account(drive), secret):
            success(f"FTP username and password stored for '{name}'.")
            return True
        return False
    if drive.type is not DriveType.PROTECTED:
        err(f"'{name}' is a SIMPLE drive and has no passphrase.")
        return False
    console.print(Panel(
        f"Storing keyring passphrase for [bold cyan]{escape(name)}[/] "
        f"(service '{KEYRING_SERVICE}', account '{escape(name)}').",
        title="Keyring Setup", border_style="cyan",
    ))
    pwd = getpass.getpass(f"Passphrase for '{name}': ")
    confirm = getpass.getpass("Confirm: ")
    if not pwd:
        err("Empty passphrase refused.")
        return False
    if pwd != confirm:
        err("Passphrases do not match.")
        return False
    if keyring_set(name, pwd):
        clear_attempts(name)
        success(f"Passphrase stored for '{name}'.")
        return True
    return False


# ------------------------------------------------------------------------------
#  CONFIG: strict schema validation + path normalization
# ------------------------------------------------------------------------------
UUID_PATTERNS: Final = (
    re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),  # ext4/btrfs/xfs/LUKS/GPT PARTUUID
    re.compile(r"^[0-9A-F]{16}$"),                                                    # NTFS (uppercase)
    re.compile(r"^[0-9A-F]{4}-[0-9A-F]{4}$"),                                        # vfat/exFAT (uppercase)
)
ALLOWED_KEYS: Final = frozenset({
    "type", "mountpoint", "outer_uuid", "inner_uuid", "hint",
    "fstype", "mount_options", "symlinks",
    "post_unlock", "pre_lock", "post_lock", "host", "port", "remote",
})
NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ConfigError(ValueError):
    pass


def _normalize_configured_path(raw: str) -> Path:
    """Expand ~/$VARS, collapse '..', and resolve parent symlinks without following a leaf symlink."""
    expanded = os.path.expandvars(raw.strip())
    p = Path(expanded).expanduser()
    if not p.is_absolute():
        raise ConfigError(f"path must be absolute after expansion: '{raw}'")
    norm = Path(os.path.normpath(p))
    if norm == Path("/"):
        return norm
    return norm.parent.resolve() / norm.name


def _validate_uuid(field_name: str, value: object) -> str:
    if not isinstance(value, str) or not any(rx.match(value) for rx in UUID_PATTERNS):
        raise ConfigError(
            f"{field_name}='{value}' is not a valid blkid UUID/PARTUUID "
            "(lowercase 8-4-4-4-12, uppercase 16-hex NTFS, or uppercase XXXX-XXXX FAT). "
            "Case matters: /dev/disk/by-uuid is case-sensitive."
        )
    return value


def parse_drive(name: str, data: object) -> Drive:
    if not NAME_RE.match(name):
        raise ConfigError("drive name must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
    if not isinstance(data, dict):
        raise ConfigError("drive entry must be a table")
    unknown = set(data) - ALLOWED_KEYS
    if unknown:
        raise ConfigError(f"unknown key(s): {', '.join(sorted(unknown))}")
    for key in ("type", "mountpoint"):
        if key not in data:
            raise ConfigError(f"missing required key '{key}'")
    try:
        dtype = DriveType(str(data["type"]).upper())
    except ValueError:
        raise ConfigError(f"type must be PROTECTED, SIMPLE or FTP, got '{data['type']}'") from None
    if dtype is DriveType.FTP:
        forbidden = set(data) & {"outer_uuid", "inner_uuid", "fstype", "mount_options", "symlinks"}
        if forbidden:
            raise ConfigError(f"FTP does not accept: {', '.join(sorted(forbidden))}")
        host = data.get("host")
        if not isinstance(host, str) or not host or any(c.isspace() or c in "/@\\\0" for c in host):
            raise ConfigError("FTP host must be a hostname/IP without URL, path or credentials")
        port = data.get("port", 21)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConfigError("FTP port must be an integer from 1 to 65535")
        remote = data.get("remote", name)
        if not isinstance(remote, str) or not NAME_RE.fullmatch(remote):
            raise ConfigError("FTP remote must use drive-name syntax")
        outer = None
    else:
        if set(data) & {"host", "port", "remote"}:
            raise ConfigError("host, port and remote are only valid for FTP")
        if "outer_uuid" not in data:
            raise ConfigError("missing required key 'outer_uuid'")
        outer = _validate_uuid("outer_uuid", data["outer_uuid"])
    inner = data.get("inner_uuid")
    if dtype is DriveType.PROTECTED:
        if inner is None:
            raise ConfigError("PROTECTED drives require inner_uuid")
        inner = _validate_uuid("inner_uuid", inner)
        if inner == outer:
            raise ConfigError("inner_uuid must differ from outer_uuid")
    elif inner is not None:
        raise ConfigError("inner_uuid is only valid for PROTECTED drives")
    for key in ("hint", "fstype"):
        if key in data and not isinstance(data[key], str):
            raise ConfigError(f"{key} must be a string")
    fstype_raw = data.get("fstype")
    if isinstance(fstype_raw, str) and fstype_raw.strip().lower() == "ntfs3":
        raise ConfigError('fstype "ntfs3" is retired; use "ntfs" (Linux 7.1+ in-kernel driver)')
    fstype = normalize_fstype(fstype_raw) if isinstance(fstype_raw, str) else None
    opts = data.get("mount_options", [])
    if not isinstance(opts, list) or not all(isinstance(o, str) and o and "," not in o and " " not in o for o in opts):
        raise ConfigError("mount_options must be a list of single, non-empty option strings")
    if "force" in opts:
        raise ConfigError("'force' is forbidden (clears the NTFS dirty bit -> data loss under Windows)")
    links = data.get("symlinks", [])
    if not isinstance(links, list) or not all(isinstance(s, str) and s for s in links):
        raise ConfigError("symlinks must be a list of non-empty strings")
    if not isinstance(data["mountpoint"], str) or not data["mountpoint"]:
        raise ConfigError("mountpoint must be a non-empty string")
    mountpoint = _normalize_configured_path(data["mountpoint"])
    if mountpoint == Path("/") or mountpoint == Path.home().resolve():
        raise ConfigError("mountpoint may not be / or $HOME")
    symlinks = tuple(_normalize_configured_path(s) for s in links)
    if mountpoint in symlinks:
        raise ConfigError("a symlink cannot point to itself (symlink == mountpoint)")

    hooks: dict[str, tuple[str, ...]] = {}
    for hook_key in ("post_unlock", "pre_lock", "post_lock"):
        val = data.get(hook_key, [])
        if isinstance(val, str):
            val = [val] if val.strip() else []
        if not isinstance(val, list) or not all(isinstance(c, str) and c.strip() for c in val):
            raise ConfigError(f"{hook_key} must be a string or list of command strings")
        hooks[hook_key] = tuple(c.strip() for c in val)

    return Drive(
        name, dtype, mountpoint, outer, inner, data.get("hint"), fstype, tuple(opts), symlinks,
        post_unlock=hooks["post_unlock"], pre_lock=hooks["pre_lock"], post_lock=hooks["post_lock"],
        host=data.get("host"), port=data.get("port", 21), remote=data.get("remote", name),
    )


def load_config(override: Path | None) -> dict[str, Drive]:
    if override is not None:
        if not override.is_file():
            err(f"Config file '{override}' not found.")
            sys.exit(EXIT_FAIL)
        target = override
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if xdg else Path.home() / ".config"
        candidates = [base / "drive_manager" / "drives.toml", Path(__file__).resolve().parent / "drives.toml"]
        target = next((p for p in candidates if p.is_file()), None)
        if target is None:
            err("drives.toml not found. Searched: " + " , ".join(map(str, candidates)))
            sys.exit(EXIT_FAIL)
    try:
        with open(target, "rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        err(f"TOML parse error in {target}: {e}")
        sys.exit(EXIT_FAIL)
    except OSError as e:
        err(f"Cannot read {target}: {e.strerror}")
        sys.exit(EXIT_FAIL)
    top_unknown = set(raw) - {"drives"}
    if top_unknown:
        err(f"Config error: unknown top-level key(s) {', '.join(sorted(top_unknown))} in {target}")
        sys.exit(EXIT_FAIL)
    entries = raw.get("drives")
    if not isinstance(entries, dict) or not entries:
        err(f"Config error: no [drives.<name>] tables in {target}")
        sys.exit(EXIT_FAIL)
    drives: dict[str, Drive] = {}
    for name, data in entries.items():
        try:
            drives[name] = parse_drive(name, data)
        except ConfigError as e:
            err(f"Config error in [drives.{name}]: {e}")
            sys.exit(EXIT_FAIL)
    # Cross-drive collisions (UUIDs across outer/inner, mountpoint overlaps, symlinks, FTP remotes)
    seen: dict[str, str] = {}
    mountpoints: dict[Path, str] = {}
    remotes: set[str] = set()
    for d in drives.values():
        if d.type is DriveType.FTP:
            if d.remote in remotes:
                err("Config error: FTP remote/cache identity must be unique")
                sys.exit(EXIT_FAIL)
            remotes.add(d.remote)
        for label, key in (("outer_uuid", d.outer_uuid), ("inner_uuid", d.inner_uuid),
                           *((f"symlink {s}", str(s)) for s in d.symlinks)):
            if key is None:
                continue
            namespace = "uuid" if label in {"outer_uuid", "inner_uuid"} else "symlink"
            k = f"{namespace}::{key}"
            if k in seen and seen[k] != d.name:
                err(f"Config error: {label} '{key}' is shared by drives '{seen[k]}' and '{d.name}'")
                sys.exit(EXIT_FAIL)
            seen[k] = d.name
        for other_mp, other_name in mountpoints.items():
            if d.mountpoint.is_relative_to(other_mp) or other_mp.is_relative_to(d.mountpoint):
                err(f"Config error: overlapping mountpoints of '{other_name}' and '{d.name}'")
                sys.exit(EXIT_FAIL)
        mountpoints[d.mountpoint] = d.name
        for s in d.symlinks:
            for other in drives.values():
                if (other.mountpoint == s
                        or other.mountpoint.is_relative_to(s)
                        or s.is_relative_to(other.mountpoint)):
                    err(f"Config error: symlink '{s}' of drive '{d.name}' collides with the mountpoint of '{other.name}'")
                    sys.exit(EXIT_FAIL)
    return drives


# ------------------------------------------------------------------------------
#  MAIN
# ------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="drive_manager.py",
        description="Universal Drive Manager — Platinum Hybrid Edition (parallel LUKS/BitLocker/FTP fleet control)",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("-c", "--config", type=Path, help="Path to drives.toml (overrides XDG lookup)")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {VERSION}")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="Live fleet table (no privileges required)")
    p = sub.add_parser("unlock", help="Decrypt (if needed) and mount drive(s)")
    p.add_argument("targets", nargs="+", metavar="DRIVE")
    p = sub.add_parser("lock", help="Unmount everywhere and close container(s)")
    p.add_argument("targets", nargs="+", metavar="DRIVE")
    p = sub.add_parser("set-password", help="Store local passphrase or FTP username/password in Secret Service")
    p.add_argument("targets", nargs="+", metavar="DRIVE")
    return parser


def main() -> int:
    _cancel_event.clear()
    prevent_root_execution()
    args = build_parser().parse_args()
    drives = load_config(args.config)

    match args.action:
        case "status":
            show_status(drives)
            return EXIT_OK

        case "set-password":
            unknown = [t for t in args.targets if t not in drives]
            if unknown:
                err(f"Unknown drive(s): {', '.join(unknown)}. Configured: {', '.join(sorted(drives))}")
                return EXIT_FAIL
            targets = list(dict.fromkeys(args.targets))
            acquire_lock()
            ok = True
            for i, name in enumerate(targets):
                if i:
                    console.print("\n[dim]" + "-" * 60 + "[/dim]\n")
                if not set_password(drives, name):
                    ok = False
                    err(f"Keyring setup for '{name}' failed.")
            return EXIT_OK if ok else EXIT_FAIL

        case "unlock" | "lock" as action:
            unknown = [t for t in args.targets if t not in drives]
            if unknown:
                err(f"Unknown drive(s): {', '.join(unknown)}. Configured: {', '.join(sorted(drives))}")
                return EXIT_FAIL
            targets = list(dict.fromkeys(args.targets))  # de-duplicate, preserve order
            local = any(drives[n].type is not DriveType.FTP for n in targets)
            if local:
                check_dependencies()
            if any(drives[n].type is DriveType.FTP for n in targets):
                missing = [c for c in ("rclone", "fusermount3", "systemctl", "systemd-run") if shutil.which(c) is None]
                if missing:
                    err(f"Missing FTP commands: {', '.join(missing)}")
                    return EXIT_FAIL
            acquire_lock()
            if local:
                Sudo.prime()
                Sudo.start_keepalive()

            def _on_signal(signum: int, _frame) -> None:
                raise SystemExit(128 + signum)

            signal.signal(signal.SIGTERM, _on_signal)
            signal.signal(signal.SIGHUP, _on_signal)
            try:
                if action == "unlock":
                    return unlock_pipeline(drives, targets)
                return lock_pipeline(drives, targets)
            except BaseException:
                cancel_active_processes()
                raise
            finally:
                cpu_accel.force_restore()
                Sudo.stop()

        case _:
            return EXIT_FAIL


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        cancel_exit()
