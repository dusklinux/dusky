#!/usr/bin/env python3
"""Staged Arch Linux installer for Dusky Granite STT (native Vulkan/CPU + Rust UI)."""

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from dusky_hardware import (
    detect_gpus,
    has_vulkan_gpu,
    normalize_gpu_device_pref,
    recommend_backend,
    resolve_worker_target,
)

MIN_PYTHON = (3, 15)
MIN_KERNEL = (7, 3)
SCHEMA_VERSION = 4

GRANITE_MODEL_NAME = "granite-speech-5.0-470m-turboctc-Q4_K_M.gguf"
GRANITE_MODEL_URL = (
    "https://huggingface.co/vladers/granite-speech-5.0-470m-turboctc-GGUF/"
    "resolve/main/granite-speech-5.0-470m-turboctc-Q4_K_M.gguf"
)
GRANITE_MODEL_SHA256 = "959646de88d43100a82459da1c0c9d3a2b1a7536b54338b9c4fc9535bdb30970"

TRANSCRIBE_VERSION = "0.5.2"
TRANSCRIBE_TARBALL_NAME = f"transcribe_cpp_v{TRANSCRIBE_VERSION}.tar.gz"
TRANSCRIBE_URL = (
    f"https://github.com/handy-computer/transcribe.cpp/archive/refs/tags/v{TRANSCRIBE_VERSION}.tar.gz"
)

APP_DIR = Path(
    os.environ.get("DUSKY_APP_DIR", Path.home() / "contained_apps/uv/dusky_stt")
).expanduser()
BIN_DIR = Path.home() / ".local/bin"
DEFAULT_STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "dusky_stt"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "dusky_stt"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "dusky_stt"
SOURCE_DIR = Path(__file__).resolve().parent

REQUIRED_SOURCES = (
    "dusky_main.py",
    "dusky_hardware.py",
    "dusky_trigger.py",
    "tui_granite.py",
    "dusky_verify.sh",
    "README.md",
    "worker/CMakeLists.txt",
    "worker/main.cpp",
    "indicator/Cargo.toml",
    "indicator/Cargo.lock",
    "indicator/src/main.rs",
)

BASE_PACKAGES = (
    "pipewire",
    "pipewire-audio",
    "pipewire-alsa",
    "pipewire-pulse",
    "wireplumber",
    "ffmpeg",
    "wl-clipboard",
    "libnotify",
    "uv",
    "gtk4",
    "gtk4-layer-shell",
    "rust",
    "pkgconf",
    "cmake",
    "ninja",
    "vulkan-headers",
    "spirv-headers",
    "shaderc",
    "vulkan-icd-loader",
    "curl",
)

type JsonObject = dict[str, Any]

RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
if not sys.stdout.isatty():
    RESET = BOLD = GREEN = YELLOW = ""

VERBOSE = False
OFFLINE = False
LOG_FILE: Path | None = None


class InstallError(RuntimeError):
    pass


def log_step(msg: str) -> None:
    print(f"{BOLD}==> {msg}{RESET}", flush=True)


def log_ok(msg: str) -> None:
    if LOG_FILE:
        with LOG_FILE.open("a", encoding="utf-8") as stream:
            stream.write(msg + "\n")
    if VERBOSE:
        print(f"{GREEN}  ok {RESET}{msg}", flush=True)


def log_warn(msg: str) -> None:
    if LOG_FILE:
        with LOG_FILE.open("a", encoding="utf-8") as stream:
            stream.write("WARNING: " + msg + "\n")
    print(f"{YELLOW}  ** {RESET}{msg}", flush=True)


def report_error(exc: BaseException) -> None:
    message = str(exc)
    if LOG_FILE:
        with LOG_FILE.open("a", encoding="utf-8") as stream:
            stream.write("ERROR: " + message + "\n")
    summary = message if VERBOSE else (message.splitlines()[0] if message else type(exc).__name__)
    print(f"Installation failed: {summary}", file=sys.stderr)
    if LOG_FILE:
        print(f"Log: {LOG_FILE}", file=sys.stderr)


def run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 3600.0,
    check: bool = True,
    quiet: bool = True,
) -> subprocess.CompletedProcess[str]:
    child_env = dict(os.environ)
    child_env.update(env or {})
    if OFFLINE:
        child_env["UV_OFFLINE"] = "1"
    if LOG_FILE:
        with LOG_FILE.open("a", encoding="utf-8") as stream:
            stream.write("$ " + shlex.join(cmd) + "\n")
    if not quiet and LOG_FILE:
        with LOG_FILE.open("a", encoding="utf-8") as stream:
            with subprocess.Popen(
                cmd,
                env=child_env,
                cwd=cwd,
                stdout=subprocess.PIPE if VERBOSE else stream,
                stderr=subprocess.STDOUT,
                text=True,
            ) as proc:
                reader: threading.Thread | None = None
                if VERBOSE:
                    def show_output() -> None:
                        assert proc.stdout is not None
                        for line in proc.stdout:
                            stream.write(line)
                            stream.flush()
                            print(line, end="", flush=True)

                    reader = threading.Thread(target=show_output, daemon=True)
                    reader.start()
                try:
                    started = time.monotonic()
                    while True:
                        try:
                            code = proc.wait(timeout=min(20.0, timeout))
                            break
                        except subprocess.TimeoutExpired:
                            elapsed = time.monotonic() - started
                            if elapsed >= timeout:
                                proc.kill()
                                proc.wait()
                                raise InstallError(f"Command timed out after {timeout:g}s: {cmd[0]}")
                            if sys.stdout.isatty():
                                print(f"\r  Working… {int(elapsed)}s", end="", flush=True)
                    if sys.stdout.isatty() and time.monotonic() - started >= 20:
                        print("\r" + " " * 32 + "\r", end="", flush=True)
                except BaseException:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    raise
                finally:
                    if reader is not None:
                        reader.join(timeout=5)
        res = subprocess.CompletedProcess(cmd, code)
    else:
        res = subprocess.run(
            cmd,
            env=child_env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        output = (res.stdout or "") + (res.stderr or "")
        if LOG_FILE:
            with LOG_FILE.open("a", encoding="utf-8") as stream:
                stream.write(output)
        if VERBOSE and output:
            print(output, end="", flush=True)
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        if not detail and LOG_FILE:
            with LOG_FILE.open("rb") as stream:
                stream.seek(max(0, LOG_FILE.stat().st_size - 4000))
                detail = stream.read().decode(errors="replace")
        raise InstallError(f"Command failed ({res.returncode}): {Path(cmd[0]).name}\n{detail[-4000:]}")
    return res


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def download_file(url: str, dest: Path, expected_sha256: str | None = None) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.part")
    try:
        run(
            [
                "curl",
                "-fsSL",
                "--retry",
                "3",
                "--retry-delay",
                "2",
                "-o",
                str(tmp),
                url,
            ],
            quiet=False,
            timeout=3600.0,
        )
        if expected_sha256 is not None:
            actual = sha256_file(tmp)
            if actual != expected_sha256:
                raise InstallError(
                    f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}"
                )
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def assert_runtime() -> None:
    missing = [name for name in REQUIRED_SOURCES if not (SOURCE_DIR / name).is_file()]
    if missing:
        raise InstallError("Incomplete source tree: " + ", ".join(missing))
    if os.geteuid() == 0:
        raise InstallError("Run as your desktop user, not root")
    release = dict(
        line.split("=", 1)
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    if release.get("ID", "").strip('"') != "arch" and "arch" not in release.get("ID_LIKE", ""):
        raise InstallError("Arch Linux required")
    match = re.match(r"(\d+)\.(\d+)", platform.release())
    if not match or tuple(map(int, match.groups())) < MIN_KERNEL:
        raise InstallError("Linux 7.3+ required")
    if sys.version_info < MIN_PYTHON or not sys._is_gil_enabled():
        raise InstallError("GIL-enabled Python 3.15+ required")
    if not os.environ.get("XDG_RUNTIME_DIR") or not os.environ.get("WAYLAND_DISPLAY"):
        raise InstallError("Run inside the Hyprland Wayland user session")
    version = run(["systemctl", "--version"]).stdout.splitlines()[0].split()[1]
    if int(version) < 262:
        raise InstallError("systemd 262+ required")
    log_ok(f"Linux {platform.release()}, Python {sys.version.split()[0]}, systemd {version}")


def install_pacman_packages(skip: bool) -> None:
    missing = [
        pkg for pkg in BASE_PACKAGES if subprocess.run(["pacman", "-Qq", pkg], capture_output=True).returncode
    ]
    if missing and (OFFLINE or skip):
        raise InstallError("Preinstall system dependencies: " + " ".join(missing))
    if missing:
        subprocess.run(["sudo", "pacman", "-S", "--needed", "--noconfirm", *missing], check=True)


def install_python_environment(stage: Path) -> Path:
    env = {"UV_PYTHON_DOWNLOADS": "never", "PYTHONNOUSERSITE": "1"}
    run(["uv", "venv", "--relocatable", "--python", sys.executable, str(stage / ".venv")], env=env)
    return stage / ".venv/bin/python"


def choose_backend(args: argparse.Namespace, previous: JsonObject, gpus: list[dict[str, Any]]) -> str:
    recommended, detail = recommend_backend(gpus)
    message = (
        f"Recommendation: Granite Vulkan GPU + CPU fallback ({detail})"
        if recommended == "gpu"
        else f"Recommendation: Granite CPU ({detail})"
    )
    log_ok(message)
    if not VERBOSE:
        print(message, flush=True)
    if args.backend:
        return args.backend
    default = previous.get("backend", "auto")
    if default not in ("auto", "gpu", "cpu"):
        default = "auto"
    if args.yes or not sys.stdin.isatty():
        return default
    choices = {"1": "auto", "2": "gpu", "3": "cpu"}
    print(
        "1) Auto: use Vulkan GPU when available, otherwise CPU\n"
        "2) GPU: require Vulkan GPU at install (CPU fallback on runtime error)\n"
        "3) CPU: pure CPU execution (never touches Vulkan or dGPU)"
    )
    default_key = next(key for key, value in choices.items() if value == default)
    while True:
        answer = input(f"Backend [{default_key}]: ").strip() or default_key
        if answer in choices:
            return choices[answer]


def prepare_granite_model(explicit: str | None, previous: JsonObject) -> Path:
    candidates: list[Path] = []
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise InstallError(f"Granite model not found: {path}")
        actual = sha256_file(path)
        if actual != GRANITE_MODEL_SHA256:
            raise InstallError(
                f"Granite model SHA-256 mismatch at {path}: expected {GRANITE_MODEL_SHA256}, got {actual}"
            )
        return path

    if previous.get("model_path"):
        candidates.append(Path(previous["model_path"]).expanduser())
    default_path = DATA_DIR / "models" / GRANITE_MODEL_NAME
    candidates.append(default_path)

    for candidate in candidates:
        if candidate.is_file():
            actual = sha256_file(candidate)
            if actual == GRANITE_MODEL_SHA256:
                log_ok(f"Verified cached Granite model: {candidate}")
                return candidate.resolve()
            log_warn(f"Cached model checksum mismatch at {candidate}; re-fetching")

    if OFFLINE:
        raise InstallError(
            f"Granite model not cached at {default_path}; run online setup once or pass --model-path"
        )
    log_step(f"Downloading {GRANITE_MODEL_NAME}")
    download_file(GRANITE_MODEL_URL, default_path, expected_sha256=GRANITE_MODEL_SHA256)
    log_ok(f"Verified Granite model SHA-256: {GRANITE_MODEL_SHA256}")
    return default_path.resolve()


def _is_valid_transcribe_tree(tree: Path) -> bool:
    header = tree / "include/transcribe.h"
    if not header.is_file():
        return False
    text = header.read_text(encoding="utf-8", errors="replace")
    major = re.search(r"define\s+TRANSCRIBE_VERSION_MAJOR\s+(\d+)", text)
    minor = re.search(r"define\s+TRANSCRIBE_VERSION_MINOR\s+(\d+)", text)
    patch = re.search(r"define\s+TRANSCRIBE_VERSION_PATCH\s+(\d+)", text)
    if not (major and minor and patch):
        return False
    version = f"{major.group(1)}.{minor.group(1)}.{patch.group(1)}"
    return version == TRANSCRIBE_VERSION


def prepare_transcribe_source(explicit: str | None) -> Path:
    if explicit:
        given = Path(explicit).expanduser().resolve()
        if given.is_dir():
            if not _is_valid_transcribe_tree(given):
                raise InstallError(f"Expected transcribe.cpp v{TRANSCRIBE_VERSION} at {given}")
            return given
        if not given.is_file():
            raise InstallError(f"transcribe.cpp source not found: {given}")
        tarball = given
    else:
        src_dir = CACHE_DIR / f"transcribe_src_{TRANSCRIBE_VERSION}"
        if _is_valid_transcribe_tree(src_dir):
            log_ok(f"Using cached transcribe.cpp v{TRANSCRIBE_VERSION}: {src_dir}")
            return src_dir
        tarball = CACHE_DIR / TRANSCRIBE_TARBALL_NAME
        if not tarball.is_file():
            if OFFLINE:
                raise InstallError(
                    f"transcribe.cpp tarball not cached at {tarball}; run online setup or pass --transcribe-src"
                )
            log_step(f"Downloading transcribe.cpp v{TRANSCRIBE_VERSION}")
            download_file(TRANSCRIBE_URL, tarball)

    src_dir = CACHE_DIR / f"transcribe_src_{TRANSCRIBE_VERSION}"
    tmp_extract = Path(tempfile.mkdtemp(prefix="transcribe_extract_", dir=CACHE_DIR))
    try:
        with tarfile.open(tarball, "r:gz") as archive:
            archive.extractall(tmp_extract, filter="data")
        roots = [p for p in tmp_extract.iterdir() if p.is_dir()]
        extracted = roots[0] if len(roots) == 1 else tmp_extract
        if not _is_valid_transcribe_tree(extracted):
            raise InstallError(f"Archive {tarball} does not contain transcribe.cpp v{TRANSCRIBE_VERSION}")
        if src_dir.exists():
            shutil.rmtree(src_dir)
        shutil.move(str(extracted), str(src_dir))
    finally:
        if tmp_extract.exists():
            shutil.rmtree(tmp_extract)
    log_ok(f"Prepared transcribe.cpp v{TRANSCRIBE_VERSION}: {src_dir}")
    return src_dir


def copy_shared_libs(src_lib_dir: Path, dst_lib_dir: Path) -> None:
    dst_lib_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(src_lib_dir.iterdir()):
        if not (".so" in item.name or item.name == "transcribe-link.json"):
            continue
        target = dst_lib_dir / item.name
        if target.exists() or target.is_symlink():
            target.unlink()
        if item.is_symlink():
            os.symlink(os.readlink(item), target)
        elif item.is_file():
            shutil.copy2(item, target)


def _clear_stale_cmake_build(build_dir: Path, expected_source: Path) -> None:
    cache = build_dir / "CMakeCache.txt"
    if not cache.is_file():
        return
    expected = str(expected_source.resolve())
    for line in cache.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("CMAKE_HOME_DIRECTORY:INTERNAL="):
            if line.split("=", 1)[1].strip() != expected:
                shutil.rmtree(build_dir)
            return


def build_native_worker(stage: Path, transcribe_src: Path) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    build_dir = CACHE_DIR / f"transcribe_build_{TRANSCRIBE_VERSION}"
    prefix_dir = CACHE_DIR / f"transcribe_prefix_{TRANSCRIBE_VERSION}"
    worker_build = CACHE_DIR / "worker_build"
    jobs = str(max(1, os.process_cpu_count() or 1))

    _clear_stale_cmake_build(build_dir, transcribe_src)
    if worker_build.exists():
        shutil.rmtree(worker_build)

    log_step(f"Building transcribe.cpp v{TRANSCRIBE_VERSION} (Vulkan + dynamic CPU variants)")
    run(
        [
            "cmake",
            "-S",
            str(transcribe_src),
            "-B",
            str(build_dir),
            "-G",
            "Ninja",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_INSTALL_PREFIX={prefix_dir}",
            "-DCMAKE_INSTALL_LIBDIR=lib",
            "-DTRANSCRIBE_BUILD_SHARED=ON",
            "-DTRANSCRIBE_GGML_BACKEND_DL=ON",
            "-DTRANSCRIBE_VULKAN=ON",
            "-DTRANSCRIBE_CUDA=OFF",
            "-DTRANSCRIBE_HIP=OFF",
            "-DTRANSCRIBE_METAL=OFF",
            "-DTRANSCRIBE_USE_OPENMP=OFF",
            "-DTRANSCRIBE_USE_SYSTEM_BLAS=OFF",
            "-DTRANSCRIBE_BUILD_TESTS=OFF",
            "-DTRANSCRIBE_BUILD_EXAMPLES=OFF",
            "-DTRANSCRIBE_BUILD_TOOLS=OFF",
            "-DTRANSCRIBE_INSTALL=ON",
            "-DGGML_CPU_ALL_VARIANTS=ON",
        ],
        quiet=False,
    )
    run(["cmake", "--build", str(build_dir), "--parallel", jobs], quiet=False)
    if prefix_dir.exists():
        shutil.rmtree(prefix_dir)
    run(["cmake", "--install", str(build_dir)], quiet=False)

    log_step("Building native dusky_worker")
    run(
        [
            "cmake",
            "-S",
            str(stage / "worker"),
            "-B",
            str(worker_build),
            "-G",
            "Ninja",
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_PREFIX_PATH={prefix_dir}",
        ],
        quiet=False,
    )
    run(["cmake", "--build", str(worker_build), "--parallel", jobs], quiet=False)

    shutil.copy2(worker_build / "dusky_worker", stage / "dusky_worker")
    (stage / "dusky_worker").chmod(0o755)
    copy_shared_libs(prefix_dir / "lib", stage / "native/lib")


def verify_worker(
    stage: Path,
    config_path: Path,
    backend: str,
    *,
    gpu_device: str | None = None,
    vk_driver_files: str | None = None,
) -> JsonObject:
    cmd = [
        str(stage / "dusky_worker"),
        "--config",
        str(config_path),
        "--backend",
        backend,
        "--self-test",
    ]
    if backend == "gpu" and gpu_device:
        cmd.extend(["--gpu-device", gpu_device])
    env: dict[str, str] | None = None
    if backend == "gpu" and vk_driver_files:
        env = dict(os.environ)
        env.pop("VK_ICD_FILENAMES", None)
        env["VK_DRIVER_FILES"] = vk_driver_files
    result = run(
        cmd,
        cwd=stage,
        env=env,
        timeout=300.0,
    )
    try:
        report = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise InstallError("Worker returned no valid self-test report") from exc
    if not isinstance(report, dict) or report.get("ok") is not True:
        raise InstallError(f"Worker self-test failed ({backend}): {report}")
    reported_backend = str(report.get("backend", "")).casefold()
    if backend == "gpu" and not reported_backend.startswith("vulkan"):
        raise InstallError(f"GPU self-test did not bind Vulkan: {report}")
    if backend == "cpu" and not reported_backend.startswith("cpu"):
        raise InstallError(f"CPU self-test did not bind CPU: {report}")
    return report


def build_indicator(stage: Path) -> None:
    target = CACHE_DIR / "rust_target"
    command = [
        "cargo",
        "build",
        "--release",
        "--locked",
        "--manifest-path",
        str(stage / "indicator/Cargo.toml"),
        "--target-dir",
        str(target),
    ]
    if OFFLINE:
        command.append("--offline")
    run(command, quiet=False)
    shutil.copy2(target / "release/dusky_rec_indicator", stage / "dusky_rec_indicator")
    (stage / "dusky_rec_indicator").chmod(0o755)


def stop_recording_process() -> None:
    python = APP_DIR / ".venv/bin/python"
    trigger = APP_DIR / "dusky_trigger.py"
    if python.is_file() and trigger.is_file():
        run(
            [str(python), str(trigger), "--kill"],
            env={"DUSKY_APP_DIR": str(APP_DIR)},
            timeout=30.0,
            check=False,
        )


def deploy_stage(stage: Path) -> Path | None:
    log_step("Deploying application")
    stop_recording_process()
    backup: Path | None = None
    try:
        if APP_DIR.exists():
            backup = APP_DIR.parent / f"dusky_stt_backup_{time.time_ns()}"
            APP_DIR.rename(backup)
        stage.rename(APP_DIR)
    except BaseException as exc:
        if backup and backup.exists() and not APP_DIR.exists():
            backup.rename(APP_DIR)
        if not isinstance(exc, Exception):
            raise
        raise InstallError(f"Atomic rename failed: {exc}") from exc
    log_ok("Deployed.")
    return backup


def install_entrypoints() -> None:
    log_step("Installing on-demand entry points")
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    for name, command in (
        ("dusky_trigger", 'exec "$app_dir/.venv/bin/python" -B -s -S -X utf8 "$app_dir/dusky_trigger.py" "$@"'),
        ("dusky_verify", 'exec bash "$app_dir/dusky_verify.sh" "$@"'),
    ):
        target = BIN_DIR / name
        target.write_text(
            "#!/usr/bin/env bash\n"
            f"app_dir=${{DUSKY_APP_DIR:-{shlex.quote(str(APP_DIR))}}}\n"
            'export DUSKY_APP_DIR="$app_dir"\n'
            f"{command}\n",
            encoding="utf-8",
        )
        target.chmod(0o755)


def rollback(backup: Path | None, entries: dict[Path, tuple[bytes, int] | None]) -> None:
    if APP_DIR.exists():
        shutil.rmtree(APP_DIR)
    if backup is not None and backup.exists():
        backup.rename(APP_DIR)
    for path, saved in entries.items():
        if saved is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(saved[0])
            path.chmod(saved[1])


def uninstall() -> int:
    stop_recording_process()
    for path in (BIN_DIR / "dusky_trigger", BIN_DIR / "dusky_verify"):
        path.unlink(missing_ok=True)
    if APP_DIR.exists():
        shutil.rmtree(APP_DIR)
    print("Removed application; models, caches, and transcripts retained")
    return 0


def parse_arguments(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="English clipboard dictation over Granite Speech 5.0 470M TurboCTC (Q4_K_M)"
    )
    ap.add_argument("--backend", choices=("auto", "gpu", "cpu"))
    ap.add_argument("--gpu-device", help="Optional Vulkan PCI bus ID, UUID, name, or ordinal index")
    ap.add_argument("--model-path", help="Existing verified granite-speech-5.0-470m-turboctc-Q4_K_M.gguf")
    ap.add_argument("--transcribe-src", help="Existing transcribe.cpp v0.5.2 directory or .tar.gz archive")
    ap.add_argument("--input-device", help="PipeWire source node name or serial; auto follows default mic")
    ap.add_argument("--idle-timeout", type=int, help="Warm grace period in seconds before VRAM eviction (default 30)")
    ap.add_argument("--state-dir")
    ap.add_argument("--offline", action="store_true", help="Use preinstalled packages and cached artifacts only")
    ap.add_argument("--skip-pacman", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--yes", "-y", action="store_true", help="Accept default backend recommendation without prompt")
    ap.add_argument("--uninstall", action="store_true")
    return ap.parse_args(argv)


def main(argv: list[str]) -> int:
    global VERBOSE, OFFLINE, LOG_FILE
    args = parse_arguments(argv)
    VERBOSE, OFFLINE = args.verbose, args.offline
    if args.uninstall:
        return uninstall()

    LOG_FILE = DEFAULT_STATE_DIR / "install.log"
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.write_text("", encoding="utf-8")

    assert_runtime()
    previous: JsonObject = {}
    prev_cfg = APP_DIR / "config.json"
    if prev_cfg.is_file():
        try:
            loaded = json.loads(prev_cfg.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("schema_version") == SCHEMA_VERSION:
                previous = loaded
        except (OSError, ValueError):
            previous = {}

    gpus = detect_gpus()
    backend = choose_backend(args, previous, gpus)
    if backend == "gpu" and not has_vulkan_gpu(gpus):
        raise InstallError("No Vulkan-capable GPU detected; choose --backend auto or --backend cpu")

    install_pacman_packages(args.skip_pacman)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    model_path = prepare_granite_model(args.model_path, previous)
    transcribe_src = prepare_transcribe_source(args.transcribe_src)

    APP_DIR.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".dusky_stage_", dir=APP_DIR.parent))
    backup: Path | None = None
    deployed = False
    entries = {
        p: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) if p.exists() else None
        for p in (BIN_DIR / "dusky_trigger", BIN_DIR / "dusky_verify")
    }

    try:
        log_step("Staging source files and Python 3.15 uv environment")
        for name in ("dusky_main.py", "dusky_hardware.py", "dusky_trigger.py", "tui_granite.py", "dusky_verify.sh", "README.md"):
            shutil.copy2(SOURCE_DIR / name, stage / name)
        (stage / "tui_granite.py").chmod(0o755)
        shutil.copytree(SOURCE_DIR / "worker", stage / "worker", ignore=shutil.ignore_patterns("build"))
        shutil.copytree(SOURCE_DIR / "indicator", stage / "indicator", ignore=shutil.ignore_patterns("target"))

        install_python_environment(stage)
        build_native_worker(stage, transcribe_src)

        idle_timeout = (
            args.idle_timeout
            if args.idle_timeout is not None
            else int(previous.get("idle_timeout_seconds", 30))
        )
        if idle_timeout < 0:
            raise InstallError("--idle-timeout must be non-negative")

        gpu_device = normalize_gpu_device_pref(
            args.gpu_device
            if args.gpu_device is not None
            else previous.get("gpu_device")
        )
        raw_capture = (
            previous.get("capture_target")
            if args.input_device is None
            else ("" if args.input_device == "auto" else args.input_device)
        )
        capture_target = str(raw_capture or "").strip()

        config: JsonObject = {
            "schema_version": SCHEMA_VERSION,
            "backend": backend,
            "model_path": str(model_path),
            "gpu_device": gpu_device or "auto",
            "capture_target": capture_target,
            "state_dir": str(
                Path(args.state_dir or previous.get("state_dir", DEFAULT_STATE_DIR)).expanduser().resolve()
            ),
            "notifications": previous.get("notifications", True),
            "idle_timeout_seconds": idle_timeout,
            "finalize_timeout_seconds": int(previous.get("finalize_timeout_seconds", 120)),
            "max_chunk_seconds": int(previous.get("max_chunk_seconds", 30)),
        }
        cfg_path = stage / "config.json"
        cfg_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

        log_step("Running Granite CPU self-test")
        cpu_report = verify_worker(stage, cfg_path, "cpu")
        self_test: JsonObject = {"cpu": cpu_report}

        gpu_verified = False
        eff_backend, target_gpu, vk_files, _ = resolve_worker_target(config, gpus=gpus)
        if eff_backend == "gpu":
            log_step("Running Granite Vulkan GPU self-test")
            try:
                self_test["gpu"] = verify_worker(
                    stage,
                    cfg_path,
                    "gpu",
                    gpu_device=target_gpu["pci_id"] if target_gpu else gpu_device,
                    vk_driver_files=vk_files,
                )
                gpu_verified = True
            except (InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
                if backend == "gpu":
                    raise
                log_warn(f"Vulkan GPU self-test failed; CPU fallback remains usable: {str(exc).splitlines()[0]}")

        log_step("Building native Rust recording indicator")
        build_indicator(stage)

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "project": "dusky_granite",
            "model": GRANITE_MODEL_NAME,
            "model_sha256": GRANITE_MODEL_SHA256,
            "transcribe_version": TRANSCRIBE_VERSION,
            "python": sys.version,
            "kernel": platform.release(),
            "self_test": self_test,
            "installed": int(time.time()),
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        backup = deploy_stage(stage)
        deployed = True
        install_entrypoints()
        run(
            [str(BIN_DIR / "dusky_trigger"), "--status", "--json"],
            env={"DUSKY_APP_DIR": str(APP_DIR)},
            timeout=30.0,
        )
        if backup:
            shutil.rmtree(backup)

        gpu_note = f" · Vulkan GPU verified ({self_test['gpu'].get('device', 'GPU')})" if gpu_verified else ""
        print(
            f"Ready · Granite Speech 5.0 470M TurboCTC Q4_K_M · backend {backend}{gpu_note} · "
            f"warm grace {idle_timeout}s\n"
            f"Config: {APP_DIR / 'config.json'}\n"
            f"Log: {LOG_FILE}"
        )
        return 0
    except BaseException:
        if deployed:
            rollback(backup, entries)
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("Installation interrupted; previous application retained", file=sys.stderr)
        sys.exit(130)
    except (InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
        report_error(exc)
        sys.exit(1)
