#!/usr/bin/env python3
"""Reuse a matching Dusky Clock ISO binary, or build for this CPU with temporary storage."""

import argparse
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
SYSTEM_BINARY = Path("/usr/bin/dusky_clock")
SYSTEM_SOURCE_DIGEST = Path("/usr/share/dusky_clock/source.sha256")
BUILD_RECIPE = "clock-native-v1-frozen-tmpfs"


def env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 3600) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(value, maximum))


FETCH_TIMEOUT_S = env_int("DUSKY_CLOCK_FETCH_TIMEOUT", 120, maximum=1800)
BUILD_TIMEOUT_S = env_int("DUSKY_CLOCK_BUILD_TIMEOUT", 7200, maximum=7200)


def log(level: str, message: str) -> None:
    print(f"[{level}] {message}", file=sys.stderr if level == "ERR" else sys.stdout, flush=True)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_digest(project: Path) -> str:
    return build_support.source_digest(project, recipe=BUILD_RECIPE, extra_files=())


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
        return result.returncode == 0 and "dusky_clock" in result.stdout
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


def fetch_dependencies(cargo: str, project: Path, env: dict[str, str]) -> bool:
    """Use cached dependencies when available, otherwise fetch with a deadline."""
    offline_cmd = [cargo, "fetch", "--locked", "--offline", "--target", TARGET]
    rc, _, _, _ = run_bounded(offline_cmd, cwd=project, env=env, timeout=30, capture_output=True)
    if rc == 0:
        return True

    if env.get("CARGO_NET_OFFLINE", "").lower() in {"true", "1"}:
        log("WARN", "Cargo dependencies are not cached and CARGO_NET_OFFLINE is enabled")
        return False

    log("INFO", f"Missing dependencies; fetching from crates.io (timeout: {FETCH_TIMEOUT_S}s)...")
    fetch_env = env.copy()
    fetch_env["CARGO_HTTP_TIMEOUT"] = "30"
    fetch_env["CARGO_NET_RETRY"] = "2"
    fetch_env["CARGO_REGISTRIES_CRATES_IO_PROTOCOL"] = "sparse"
    fetch_env["RUSTUP_AUTO_INSTALL"] = "0"

    fetch_cmd = [cargo, "fetch", "--locked", "--target", TARGET]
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


@build_support.temporary_build("dusky_clock-build-")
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
        log("WARN", "Cargo is not installed; skipping native compilation")
        return False

    temp_dir = workspace.path
    target_dir = temp_dir / "target"
    cargo_home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))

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

    if not fetch_dependencies(cargo, project, env):
        return False

    build_env = env.copy()
    build_env["CARGO_NET_OFFLINE"] = "true"
    build_env["RUSTUP_AUTO_INSTALL"] = "0"

    log("INFO", f"Compiling native release v{version} in {workspace.storage} ({jobs} jobs)")
    before = source_digest(project)
    command = [cargo, "build", "--release", "--frozen", "--target", TARGET, "--jobs", str(jobs)]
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

    built = target_dir / TARGET / "release" / "dusky_clock"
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


def link_system_binary(system_binary: Path, binary: Path) -> bool:
    temporary_binary = binary.with_name(f".{binary.name}.{os.getpid()}.tmp")
    try:
        if binary.is_symlink() and binary.readlink() == system_binary:
            return True
        temporary_binary.symlink_to(system_binary)
        os.replace(temporary_binary, binary)
        return True
    except OSError as error:
        log("WARN", f"Could not link binary {binary}: {error}")
        return False
    finally:
        temporary_binary.unlink(missing_ok=True)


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


def format_desktop_exec_arg(path: Path) -> str:
    raw = str(path)
    needs_quote = any(ch in raw for ch in (' ', '\t', '\n', '"', "'", '\\', ';', '$', '`', '&', '|', '<', '>'))
    if not needs_quote:
        return raw
    escaped = raw.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'


def desktop_entry_path() -> Path:
    xdg_data = os.environ.get("XDG_DATA_HOME", "")
    if xdg_data and Path(xdg_data).is_absolute():
        data_home = Path(xdg_data)
    else:
        data_home = Path.home() / ".local/share"
    return data_home / "applications/dusky_clock.desktop"


def install_desktop_entry(launcher: Path) -> bool:
    """Atomically install an ISO-portable .desktop entry resolved from the active user's home."""
    target = desktop_entry_path()
    exec_bin = format_desktop_exec_arg(launcher)
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Dusky Clock\n"
        "GenericName=Clocks\n"
        "Comment=Native Wayland clocks app with world clocks, alarms, stopwatch, timers, and Matugen theming\n"
        f"Exec={exec_bin}\n"
        f"TryExec={launcher}\n"
        "Icon=org.gnome.clocks\n"
        "Terminal=false\n"
        "Categories=Utility;Clock;\n"
        "Keywords=Clock;World;Alarm;Stopwatch;Timer;Timezone;\n"
        "StartupNotify=true\n"
        "StartupWMClass=dusky_clock\n"
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.read_text(encoding="utf-8") == content:
            return True
    except OSError:
        pass

    temporary_desktop = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temporary_desktop.write_text(content, encoding="utf-8")
        temporary_desktop.chmod(0o644)
        os.replace(temporary_desktop, target)
        return True
    except OSError as error:
        log("WARN", f"Could not install desktop entry {target}: {error}")
        return False
    finally:
        temporary_desktop.unlink(missing_ok=True)


def restart_active_user_service() -> None:
    """Restart dusky_clock.service only if it is already active so updated binaries take effect."""
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return
    try:
        active = subprocess.run(
            [systemctl, "--user", "is-active", "--quiet", "dusky_clock.service"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if active.returncode != 0:
            return
        restarted = subprocess.run(
            [systemctl, "--user", "try-restart", "dusky_clock.service"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if restarted.returncode == 0:
            log("OK", "Restarted active dusky_clock.service with updated binary")
        else:
            stderr = restarted.stderr.strip()
            log("WARN", f"Could not restart dusky_clock.service: {stderr or restarted.returncode}")
    except (OSError, subprocess.TimeoutExpired):
        pass


def setup(project: Path, install_dir: Path, force: bool) -> int:
    binary = install_dir / "dusky_clock"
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
        selected = link_system_binary(SYSTEM_BINARY, binary)
        if selected:
            manifest_path.unlink(missing_ok=True)
            log("OK", "Using matching generic ISO package; no compilation needed")

    if not selected and version:
        try:
            selected = build_native(project, binary, manifest_path, version)
        except OSError as error:
            log("WARN", f"Native build failed: {error}")
        if selected:
            log("OK", f"Installed native Dusky Clock (v{version})")

    if not selected and old_manifest:
        log("WARN", "Keeping the previous working native binary; rerun setup to update")
        selected = True

    if not selected and binary_runs(SYSTEM_BINARY):
        log("WARN", "Using the generic ISO package; rerun setup for CPU-specific compilation")
        selected = link_system_binary(SYSTEM_BINARY, binary)
        if selected:
            manifest_path.unlink(missing_ok=True)

    if not selected:
        log("ERR", "No native or packaged Dusky Clock binary is available")
        return 1

    launcher = Path.home() / ".local/bin/dusky_clock"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not link_system_binary(binary, launcher):
        return 1

    install_desktop_entry(launcher)
    restart_active_user_service()

    (project / "bin/dusky_clock").unlink(missing_ok=True)
    try:
        (project / "bin").rmdir()
    except (FileNotFoundError, OSError):
        pass

    log("OK", f"Dusky Clock ready at {launcher}")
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
        log("ERR", "The Dusky ISO supports x86-64 only")
        return 1

    home = Path.home()
    project = home / "user_scripts/dusky/dusky_clock"
    install_dir = home / ".local/share/dusky/dusky_clock"
    install_dir.mkdir(parents=True, exist_ok=True)
    with (install_dir / ".build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return setup(project, install_dir, args.force_rebuild)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as error:
        log("ERR", f"Dusky Clock setup failed: {error}")
        sys.exit(1)
