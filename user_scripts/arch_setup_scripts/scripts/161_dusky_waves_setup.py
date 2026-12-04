#!/usr/bin/env python3
"""Reuse a matching Dusky Waves ISO binary, or build for this CPU with temporary storage."""

import argparse
import errno
import fcntl
import hashlib
lazy import json
import os
import platform
lazy import shutil
import signal
import subprocess
import sys
lazy import time
lazy import tomllib
from importlib import import_module
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
build_support = import_module("147_rust_compiles_shared_NOT_STANDALONE")

TARGET = "x86_64-unknown-linux-gnu"
APP_NAME = "dusky_waves"
SERVICE_NAME = "dusky_waves.service"
LEGACY_SERVICE_NAME = "dusky_visualizer.service"
SYSTEM_BINARY = Path("/usr/bin/dusky_waves")
SYSTEM_SOURCE_DIGEST = Path("/usr/share/dusky_waves/source.sha256")
SYSTEM_SERVICE_FILE = Path("/usr/share/dusky_waves/dusky_waves.service")
BUILD_RECIPE = "waves-native-v1-frozen-tmpfs"


def env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 3600) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(value, maximum))


FETCH_TIMEOUT_S = env_int("DUSKY_WAVES_FETCH_TIMEOUT", 120, maximum=1800)
BUILD_TIMEOUT_S = env_int("DUSKY_WAVES_BUILD_TIMEOUT", 7200, maximum=7200)


def log(level: str, message: str) -> None:
    print(f"[{level}] {message}", file=sys.stderr if level == "ERR" else sys.stdout, flush=True)


def xdg_config_home() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME", "")
    if raw and Path(raw).is_absolute():
        return Path(raw)
    return Path.home() / ".config"


def resolve_project_dir() -> Path:
    """Resolve ~/user_scripts/dusky/dusky_waves relative to this script or active HOME."""
    repo_candidate = Path(__file__).resolve().parents[2] / "dusky/dusky_waves"
    if (repo_candidate / "Cargo.toml").is_file() or repo_candidate.is_dir():
        return repo_candidate
    return Path.home() / "user_scripts/dusky/dusky_waves"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_digest(project: Path) -> str:
    """Hash Cargo.toml, Cargo.lock, .cargo/config.toml, and src/** (including shader.wgsl).

    Excludes rust_shared/fontdb (unused), tests/, tui_waves.py, and dusky_waves.service
    so non-binary edits do not trigger unnecessary Rust recompilation.
    """
    return build_support.source_digest(
        project,
        recipe=BUILD_RECIPE,
        include_fonts=False,
        extra_files=(),
        extra_dirs=(),
    )


def binary_runs(binary: Path) -> bool:
    try:
        with binary.open("rb") as stream:
            header = stream.read(20)
        # ELF64, little endian, EM_X86_64.
        if header[:7] != b"\x7fELF\x02\x01\x01" or header[18:20] != b"\x3e\x00":
            return False
        result = subprocess.run(
            [str(binary), "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result.returncode == 0 and APP_NAME in result.stdout
    except (OSError, subprocess.TimeoutExpired):
        return False


def get_project_version(project: Path) -> str:
    cargo_toml = project / "Cargo.toml"
    with cargo_toml.open("rb") as stream:
        return tomllib.load(stream)["package"]["version"]


def binary_version(binary: Path) -> str | None:
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            for token in result.stdout.strip().split():
                if any(c.isdigit() for c in token):
                    return token.lstrip("vV")
        return None
    except (OSError, subprocess.TimeoutExpired):
        return None


def cpu_signature() -> str:
    """Invalidate a local native build if a home directory moves to another CPU."""
    text = Path("/proc/cpuinfo").read_text(encoding="utf-8")
    first_cpu = text.split("\n\n", 1)[0]
    fields = ("vendor_id", "cpu family", "model", "stepping", "flags")
    identity = "\n".join(
        line for line in first_cpu.splitlines()
        if line.partition(":")[0].strip() in fields
    )
    return hashlib.sha256(identity.encode()).hexdigest()


def process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_process_group(process: subprocess.Popen, *, grace_seconds: float = 3.0) -> None:
    """Terminate the entire session/process group, not merely its leader."""
    pgid = process.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        try:
            process.wait(timeout=0)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline and process_group_exists(pgid):
        process.poll()
        time.sleep(0.05)

    if process_group_exists(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    try:
        process.wait(timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        pass


def run_bounded(
    command: list[str],
    *,
    timeout: int,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture_output: bool = False,
) -> tuple[int, str, str, bool]:
    """Bound fetch/build time and clean up the complete compiler process group."""
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture_output else None,
            stderr=subprocess.PIPE if capture_output else None,
            text=True,
            errors="replace",
            start_new_session=True,
            pass_fds=build_support.build_lock_fds(),
        )
    except OSError as error:
        return 127, "", str(error), False
    try:
        if capture_output:
            stdout, stderr = process.communicate(timeout=timeout)
        else:
            process.wait(timeout=timeout)
            stdout = stderr = ""
        if process.returncode:
            terminate_process_group(process)
        return process.returncode, stdout, stderr, False
    except subprocess.TimeoutExpired:
        terminate_process_group(process)
        return -signal.SIGKILL, "", f"Timed out after {timeout}s", True
    except BaseException:
        terminate_process_group(process)
        raise


def fetch_dependencies(cargo: str, project: Path, env: dict[str, str], *, locked: bool) -> bool:
    """Use cached dependencies when available, otherwise fetch with a deadline."""
    lock_flags = ["--locked"] if locked else []
    offline_cmd = [cargo, "fetch", *lock_flags, "--offline", "--target", TARGET]
    rc, _, _, _ = run_bounded(offline_cmd, cwd=project, env=env, timeout=30, capture_output=True)
    if rc == 0:
        return True

    if env.get("CARGO_NET_OFFLINE", "").lower() in {"true", "1"}:
        log("WARN", "Cargo dependencies are not cached in CARGO_HOME and CARGO_NET_OFFLINE is enabled")
        return False

    log("INFO", f"Missing dependencies; fetching from crates.io (timeout: {FETCH_TIMEOUT_S}s)...")
    fetch_env = env.copy()
    fetch_env["CARGO_HTTP_TIMEOUT"] = "30"
    fetch_env["CARGO_NET_RETRY"] = "2"
    fetch_env["CARGO_REGISTRIES_CRATES_IO_PROTOCOL"] = "sparse"
    fetch_env["RUSTUP_AUTO_INSTALL"] = "0"

    fetch_cmd = [cargo, "fetch", *lock_flags, "--target", TARGET]
    rc, _, stderr, timed_out = run_bounded(
        fetch_cmd,
        cwd=project,
        env=fetch_env,
        timeout=FETCH_TIMEOUT_S,
        capture_output=True,
    )
    if timed_out:
        log("WARN", f"Cargo dependency fetch exceeded {FETCH_TIMEOUT_S}s")
        return False
    if rc != 0:
        log("WARN", f"Cargo dependency fetch failed (exit {rc}):\n{stderr[-1000:].strip()}")
        return False
    return True


@build_support.temporary_build("dusky_waves-build-")
def build_native(
    project: Path,
    binary: Path,
    manifest_path: Path,
    version: str,
    *,
    workspace: build_support.Workspace,
) -> bool:
    cargo = shutil.which("cargo")
    if not cargo:
        log("WARN", "Cargo is not installed (install 'rust'); skipping native compilation")
        return False

    temp_dir = workspace.path
    target_dir = temp_dir / "target"
    cargo_home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    has_lockfile = (project / "Cargo.lock").is_file()

    env = os.environ.copy()
    env["CARGO_TARGET_DIR"] = str(target_dir)
    env["CARGO_HOME"] = str(cargo_home)
    env["CARGO_BUILD_BUILD_DIR"] = str(target_dir)
    env["TMPDIR"] = str(temp_dir)
    env["CARGO_HTTP_TIMEOUT"] = "15"
    env["CARGO_NET_RETRY"] = "1"
    env["CARGO_REGISTRIES_CRATES_IO_PROTOCOL"] = "sparse"
    env["RUSTUP_AUTO_INSTALL"] = "0"
    env["RUSTFLAGS"] = "-C target-cpu=native"
    env.pop("CARGO_ENCODED_RUSTFLAGS", None)
    env["CFLAGS"] = "-march=native -mtune=native -O2"
    env["CXXFLAGS"] = env["CFLAGS"]
    env["CPPFLAGS"] = ""
    jobs = workspace.jobs

    if not fetch_dependencies(cargo, project, env, locked=has_lockfile):
        return False

    build_env = env.copy()
    build_env["CARGO_NET_OFFLINE"] = "true"
    build_env["RUSTUP_AUTO_INSTALL"] = "0"

    log("INFO", f"Compiling native release v{version} in {workspace.storage} ({jobs} jobs)")
    before = source_digest(project)
    lock_flag = "--frozen" if has_lockfile else "--offline"
    command = [cargo, "build", "--release", lock_flag, "--target", TARGET, "--jobs", str(jobs)]
    returncode, _, stderr, timed_out = run_bounded(
        command,
        cwd=project,
        env=build_env,
        timeout=BUILD_TIMEOUT_S,
        capture_output=True,
    )
    if timed_out:
        log("WARN", f"Cargo build exceeded {BUILD_TIMEOUT_S}s and was terminated")
        return False
    if returncode != 0:
        workspace.retry_on_disk(returncode, stderr)
        log("WARN", f"Cargo build failed:\n{stderr[-12000:]}")
        return False

    built = target_dir / TARGET / "release" / APP_NAME
    if not binary_runs(built):
        log("WARN", "Built binary failed its executable smoke test")
        return False

    if source_digest(project) != before:
        log("WARN", "Sources changed during compilation; rerun setup")
        return False

    temporary_binary = binary.with_name(f".{binary.name}.{os.getpid()}.tmp")
    temporary_manifest = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(built, temporary_binary)
        temporary_binary.chmod(0o755)
        manifest = {
            "version": version,
            "target": TARGET,
            "target_cpu": "native",
            "cpu_signature": cpu_signature(),
            "source_sha256": before,
            "binary_sha256": sha256(temporary_binary),
        }
        temporary_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary_binary, binary)
        os.replace(temporary_manifest, manifest_path)
    except OSError as error:
        log("WARN", f"Could not install built binary: {error}")
        return False
    finally:
        temporary_binary.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)
    return True


def link_binary(source: Path, target: Path) -> bool:
    temporary_link = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        if target.is_symlink() and target.readlink() == source:
            return True
        temporary_link.symlink_to(source)
        os.replace(temporary_link, target)
        return True
    except OSError as error:
        log("WARN", f"Could not link binary {target}: {error}")
        return False
    finally:
        temporary_link.unlink(missing_ok=True)


def native_manifest(binary: Path, manifest_path: Path) -> dict | None:
    """Check CPU identity before executing a potentially incompatible binary."""
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            isinstance(manifest, dict)
            and manifest.get("target") == TARGET
            and manifest.get("target_cpu") == "native"
            and manifest.get("cpu_signature") == cpu_signature()
            and manifest.get("binary_sha256") == sha256(binary)
            and binary_runs(binary)
        ):
            return manifest
    except (OSError, ValueError):
        pass
    return None


def packaged_source_matches(project: Path, *, expected_digest: str | None = None) -> bool:
    try:
        digest = expected_digest if expected_digest is not None else source_digest(project)
        return SYSTEM_SOURCE_DIGEST.read_text(encoding="utf-8").strip() == digest
    except (OSError, ValueError):
        return False


def write_text_atomic(target: Path, content: str, mode: int = 0o644) -> bool:
    """Atomically write `content` if `target` is missing or differs. Returns True if written."""
    try:
        if target.is_file() and not target.is_symlink():
            if target.read_text(encoding="utf-8") == content:
                return False
    except OSError:
        pass

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.chmod(mode)
        os.replace(tmp, target)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def run_systemctl_user(systemctl: str, args: list[str], *, timeout: int = 10) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            [systemctl, "--user", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def is_legacy_visualizer_unit(unit_path: Path) -> bool:
    """Return True only when `unit_path` clearly belongs to the legacy way_layers/visualizer."""
    try:
        if unit_path.is_symlink():
            target_str = str(unit_path.readlink())
            if "way_layers/visualizer" in target_str:
                return True
        if unit_path.is_file():
            content = unit_path.read_text(encoding="utf-8", errors="replace")
            return "way_layers/visualizer" in content or "visualizer_daemon.py" in content
    except OSError:
        return False
    return False


def sync_user_services(project: Path, *, binary_updated: bool) -> None:
    """Sync canonical dusky_waves.service, clean up legacy unit, and try-restart if active.

    Never enables or starts dusky_waves.service; 130_systemd_dbus_service_manager.py
    owns the ISO-time disabled default.
    """
    if os.geteuid() == 0:
        log("WARN", "Running as root; skipping user systemd unit sync and legacy service cleanup")
        return

    user_systemd_dir = xdg_config_home() / "systemd/user"
    systemctl = shutil.which("systemctl")
    need_daemon_reload = False

    # 1. Sync canonical dusky_waves.service from project (fallback ISO package).
    unit_src = project / SERVICE_NAME
    if not unit_src.is_file():
        unit_src = SYSTEM_SERVICE_FILE
    if unit_src.is_file():
        target_unit = user_systemd_dir / SERVICE_NAME
        try:
            content = unit_src.read_text(encoding="utf-8")
            if write_text_atomic(target_unit, content, mode=0o644):
                log("OK", f"Synced canonical user unit to {target_unit}")
                need_daemon_reload = True
        except OSError as error:
            log("WARN", f"Could not deploy {target_unit}: {error}")
    else:
        log("WARN", f"Canonical unit {SERVICE_NAME} not found; skipping unit deployment")

    if not systemctl:
        return

    # Probe user systemd reachability before mutating unit state or removing legacy units.
    probe = run_systemctl_user(systemctl, ["show-environment"], timeout=5)
    if probe is None or probe.returncode != 0:
        return

    # 2. Clean up legacy dusky_visualizer.service only if it points to way_layers/visualizer.
    legacy_unit = user_systemd_dir / LEGACY_SERVICE_NAME
    if (legacy_unit.exists() or legacy_unit.is_symlink()) and is_legacy_visualizer_unit(legacy_unit):
        log("INFO", f"Found legacy unit {legacy_unit}; disabling and removing")
        stop_res = run_systemctl_user(systemctl, ["stop", LEGACY_SERVICE_NAME])
        disable_res = run_systemctl_user(systemctl, ["disable", "--no-reload", LEGACY_SERVICE_NAME])
        if stop_res and stop_res.returncode == 0 and disable_res and disable_res.returncode == 0:
            log("OK", f"Stopped and disabled {LEGACY_SERVICE_NAME}")
            try:
                legacy_unit.unlink(missing_ok=True)
                log("OK", f"Removed legacy unit {legacy_unit} (legacy config preserved)")
                need_daemon_reload = True
            except OSError as error:
                log("WARN", f"Could not remove legacy unit {legacy_unit}: {error}")
        else:
            log("WARN", f"Could not cleanly stop/disable {LEGACY_SERVICE_NAME}; preserving {legacy_unit}")

    if need_daemon_reload:
        reload_res = run_systemctl_user(systemctl, ["daemon-reload"])
        if reload_res and reload_res.returncode == 0:
            log("OK", "Reloaded systemd --user daemon")
        else:
            stderr = reload_res.stderr.strip() if reload_res else "timeout"
            log("WARN", f"systemctl --user daemon-reload failed: {stderr}")

    if binary_updated or need_daemon_reload:
        active = run_systemctl_user(systemctl, ["is-active", "--quiet", SERVICE_NAME], timeout=5)
        if active and active.returncode == 0:
            restarted = run_systemctl_user(systemctl, ["try-restart", SERVICE_NAME])
            if restarted and restarted.returncode == 0:
                log("OK", f"Restarted active {SERVICE_NAME} with updated binary")
            else:
                stderr = restarted.stderr.strip() if restarted else "timeout"
                log("WARN", f"Could not restart {SERVICE_NAME}: {stderr}")


def run_post_install_checks(launcher: Path, *, binary_updated: bool) -> bool:
    """Verify --version and --help under timeout, then run --setup safely for non-root users."""
    try:
        ver_res = subprocess.run(
            [str(launcher), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        log("ERR", f"Installed binary --version smoke test failed: {error}")
        return False

    if ver_res.returncode != 0 or APP_NAME not in ver_res.stdout:
        log("ERR", f"Installed binary --version returned unexpected output (exit {ver_res.returncode})")
        return False

    try:
        help_res = subprocess.run(
            [str(launcher), "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        log("ERR", f"Installed binary --help smoke test failed: {error}")
        return False

    if help_res.returncode != 0 or APP_NAME not in help_res.stdout:
        log("ERR", f"Installed binary --help returned unexpected output (exit {help_res.returncode})")
        return False

    log("OK", f"Smoke test passed ({ver_res.stdout.strip()})")

    if os.geteuid() == 0:
        log("WARN", "Running as root; skipping 'dusky_waves --setup' (run as your normal user)")
        return True

    config_path = xdg_config_home() / "dusky/waves/config.json"
    if binary_updated or not config_path.is_file():
        try:
            setup_res = subprocess.run(
                [str(launcher), "--setup"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if setup_res.returncode == 0:
                for line in setup_res.stdout.strip().splitlines():
                    print(line, flush=True)
            else:
                detail = (setup_res.stderr or setup_res.stdout).strip()
                log(
                    "WARN",
                    f"'dusky_waves --setup' did not modify config ({detail}); "
                    "fix JSON manually or run 'dusky_waves --reset'",
                )
        except (OSError, subprocess.TimeoutExpired) as error:
            log("WARN", f"Could not run 'dusky_waves --setup': {error}")
    else:
        try:
            cfg_res = subprocess.run(
                [str(launcher), "--config"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if cfg_res.returncode != 0:
                log("WARN", f"'dusky_waves --config' exited {cfg_res.returncode}")
        except (OSError, subprocess.TimeoutExpired) as error:
            log("WARN", f"Could not run 'dusky_waves --config': {error}")

    return True


def setup(project: Path, install_dir: Path, force: bool) -> int:
    binary = install_dir / APP_NAME
    manifest_path = install_dir / "binary_manifest.json"
    version = get_project_version(project) if (project / "Cargo.toml").is_file() else None
    digest: str | None = None
    if version:
        try:
            digest = source_digest(project)
        except (OSError, ValueError):
            digest = None

    old_manifest = native_manifest(binary, manifest_path)
    current = bool(
        version
        and digest
        and old_manifest
        and old_manifest.get("version") == version
        and old_manifest.get("source_sha256") == digest
        and binary_version(binary) == version
    )
    selected = current and not force
    binary_updated = False

    if selected:
        log("OK", f"Using verified native build for this CPU (v{version})")
    elif not force and binary_runs(SYSTEM_BINARY) and (
        version is None
        or (
            digest is not None
            and binary_version(SYSTEM_BINARY) == version
            and packaged_source_matches(project, expected_digest=digest)
        )
    ):
        already_linked = binary.is_symlink() and binary.readlink() == SYSTEM_BINARY
        selected = link_binary(SYSTEM_BINARY, binary)
        if selected:
            manifest_path.unlink(missing_ok=True)
            binary_updated = not already_linked
            log("OK", "Using matching generic ISO package; no compilation needed")

    if not selected and version:
        try:
            selected = build_native(project, binary, manifest_path, version)
        except OSError as error:
            if error.errno == errno.ENOSPC:
                log("WARN", f"Native build ran out of storage space: {error}")
            elif error.errno == errno.EACCES:
                log("WARN", f"Permission denied during native build: {error}")
            else:
                log("WARN", f"Native build failed: {error}")
        if selected:
            binary_updated = True
            log("OK", f"Installed native Dusky Waves (v{version})")

    if not selected and old_manifest:
        log("WARN", "Keeping the previous working native binary; rerun setup to update")
        selected = True

    if not selected and binary_runs(SYSTEM_BINARY):
        log("WARN", "Using the generic ISO package; rerun setup for CPU-specific compilation")
        already_linked = binary.is_symlink() and binary.readlink() == SYSTEM_BINARY
        selected = link_binary(SYSTEM_BINARY, binary)
        if selected:
            manifest_path.unlink(missing_ok=True)
            binary_updated = not already_linked

    if not selected:
        log(
            "ERR",
            "No native or packaged Dusky Waves binary is available. "
            "Ensure 'rust' (cargo) and cached crates or /usr/bin/dusky_waves are present.",
        )
        return 1

    launcher = Path.home() / ".local/bin" / APP_NAME
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not link_binary(binary, launcher):
        return 1

    if not run_post_install_checks(launcher, binary_updated=binary_updated):
        return 1

    sync_user_services(project, binary_updated=binary_updated)

    tui_schema = project / "tui_waves.py"
    if not tui_schema.is_file():
        log("WARN", f"TUI schema not found at {tui_schema}")

    if shutil.which("cava") is None:
        log("WARN", "Runtime dependency 'cava' not found in PATH; install with: sudo pacman -S cava")

    log("OK", f"Dusky Waves ready at {launcher}")
    log("INFO", "Next steps: 'dusky_waves toggle' to start/toggle, or 'systemctl --user enable --now dusky_waves.service'")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--force-rebuild",
        action="store_true",
        help="Rebuild even when source and CPU fingerprints match",
    )
    args = parser.parse_args(argv)
    if platform.machine() != "x86_64":
        log("ERR", "Dusky Waves supports x86-64 only")
        return 1

    project = resolve_project_dir()
    install_dir = Path.home() / ".local/share/dusky" / APP_NAME
    install_dir.mkdir(parents=True, exist_ok=True)
    with (install_dir / ".build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return setup(project, install_dir, args.force_rebuild)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))
    try:
        sys.exit(main())
    except PermissionError as error:
        log("ERR", f"Dusky Waves setup permission error: {error}")
        sys.exit(1)
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as error:
        log("ERR", f"Dusky Waves setup failed: {error}")
        sys.exit(1)
