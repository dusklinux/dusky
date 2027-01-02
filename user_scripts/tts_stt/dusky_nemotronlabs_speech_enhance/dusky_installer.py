#!/usr/bin/env python3
"""Staged Arch Linux installer for Dusky NemotronLabs RE-USE speech enhancement.

Bootstrap section stays Python 3.14 syntax-compatible so invoking this script
via /usr/bin/python3 (3.14) cleanly discovers and re-execs into a GIL-enabled
Python 3.15+ interpreter before running installation.
"""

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
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

MIN_PYTHON = (3, 15)
MIN_KERNEL = (7, 3)
MIN_SYSTEMD = 262
MIN_BASH = (5, 3, 20)
SCHEMA_VERSION = 1


def _is_valid_py315(interpreter: str) -> bool:
    try:
        res = subprocess.run(
            [
                interpreter,
                "-c",
                "import sys; assert sys.version_info >= (3, 15) and sys._is_gil_enabled()",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
        )
        return res.returncode == 0
    except OSError:
        return False


def _discover_python_315() -> str | None:
    candidates: list[str] = []
    for name in ("python3.15", "python3"):
        found = shutil.which(name)
        if found and found not in candidates:
            candidates.append(found)
    for explicit in ("/usr/local/bin/python3.15", "/usr/local/bin/python3", "/usr/bin/python3.15"):
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK) and explicit not in candidates:
            candidates.append(explicit)

    uv_bin = shutil.which("uv")
    if uv_bin:
        try:
            env = dict(os.environ, UV_PYTHON_DOWNLOADS="never")
            env.pop("VIRTUAL_ENV", None)
            res = subprocess.run(
                [uv_bin, "python", "find", "--no-project", "--managed-python", "3.15"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=10.0,
                check=False,
            )
            found_uv = res.stdout.strip().splitlines()[0].strip() if res.returncode == 0 and res.stdout.strip() else ""
            if found_uv and found_uv not in candidates:
                candidates.append(found_uv)
        except OSError:
            pass

    for cand in candidates:
        if _is_valid_py315(cand):
            return cand
    return None


def _ensure_python_315() -> None:
    gil_fn = getattr(sys, "_is_gil_enabled", None)
    if sys.version_info >= MIN_PYTHON and gil_fn is not None and gil_fn():
        return
    if os.environ.get("_DUSKY_ENHANCE_REEXEC") == "1":
        raise SystemExit("GIL-enabled Python 3.15+ is required (re-exec failed)")
    py315 = _discover_python_315()
    if py315 is None:
        raise SystemExit(
            "GIL-enabled Python 3.15+ is required; install python3.15 or run `uv python install 3.15`"
        )
    os.environ["_DUSKY_ENHANCE_REEXEC"] = "1"
    os.execv(py315, [py315, *sys.argv])


_ensure_python_315()

from dusky_hardware import (  # noqa: E402
    detect_gpus,
    has_vulkan_gpu,
    normalize_gpu_device_pref,
    recommend_backend,
    resolve_worker_target,
)

SPEECH_VERSION = "0.21.0"
SPEECH_VULKAN_ZIP = f"speech-{SPEECH_VERSION}-linux-x64-vulkan.zip"
SPEECH_VULKAN_URL = (
    f"https://github.com/nyosegawa/speech.cpp/releases/download/v{SPEECH_VERSION}/{SPEECH_VULKAN_ZIP}"
)
SPEECH_VULKAN_SHA256 = "94289d4b6b22e65381cf79b0a40b6e8344a24c3d66d727f507494dff692eda63"

SPEECH_CPU_ZIP = f"speech-{SPEECH_VERSION}-linux-x64-cpu.zip"
SPEECH_CPU_URL = (
    f"https://github.com/nyosegawa/speech.cpp/releases/download/v{SPEECH_VERSION}/{SPEECH_CPU_ZIP}"
)
SPEECH_CPU_SHA256 = "a73615c7219e5926743d4eea4336ddf067781f3aa94a6595168451b4c0f8c691"

REUSE_MODEL_NAME = "NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf"
REUSE_MODEL_URL = (
    "https://huggingface.co/sakasegawa/NVIDIA-NemotronLabs-RE-USE-GGUF/"
    "resolve/main/NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf"
)
REUSE_MODEL_SHA256 = "827faf209c6988b9cfd07b08ee7f212a7b2eeb7870a25380df671d55338b3879"

REUSE_LAUGHTER_MODEL_NAME = "NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf"
REUSE_LAUGHTER_MODEL_URL = (
    "https://huggingface.co/sakasegawa/NVIDIA-NemotronLabs-RE-USE-laughter-GGUF/"
    "resolve/main/NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf"
)
REUSE_LAUGHTER_MODEL_SHA256 = "15715fbb45e1ba3ae45da52c3018f60ef32f4fd48ff278cb14b402f9e12a32bf"

APP_DIR = Path(
    os.environ.get("DUSKY_ENHANCE_APP_DIR", Path.home() / "contained_apps/uv/dusky_enhance")
).expanduser()
BIN_DIR = Path.home() / ".local/bin"
DEFAULT_STATE_DIR = (
    Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser() / "dusky_enhance"
)
CACHE_DIR = (
    Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")).expanduser() / "dusky_enhance"
)
DATA_DIR = (
    Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")).expanduser() / "dusky_enhance"
)
DEFAULT_MODELS_DIR = DATA_DIR / "models"
SOURCE_DIR = Path(__file__).resolve().parent

REQUIRED_SOURCES = (
    "dusky_hardware.py",
    "dusky_worker.py",
    "dusky_media.py",
    "dusky_main.py",
    "dusky_trigger.py",
    "tui_enhance.py",
    "dusky_verify.sh",
    "README.md",
)

EXECUTABLE_SOURCES = frozenset({
    "dusky_main.py",
    "dusky_trigger.py",
    "tui_enhance.py",
    "dusky_verify.sh",
})

BASE_PACKAGES = (
    "ffmpeg",
    "pipewire",
    "wl-clipboard",
    "libnotify",
    "mpv",
    "uv",
    "curl",
    "unzip",
    "vulkan-icd-loader",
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
    child_env["PYTHON_COLORS"] = "0"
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
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if VERBOSE else stream,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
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
                                print(f"\r  Working... {int(elapsed)}s", end="", flush=True)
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
        res = subprocess.CompletedProcess(cmd, code, stdout="", stderr="")
    else:
        res = subprocess.run(
            cmd,
            env=child_env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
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
        if not detail and LOG_FILE and LOG_FILE.is_file():
            with LOG_FILE.open("rb") as stream:
                stream.seek(max(0, LOG_FILE.stat().st_size - 4000))
                detail = stream.read().decode("utf-8", errors="replace")
        raise InstallError(f"Command failed ({res.returncode}): {Path(cmd[0]).name}\n{detail[-4000:]}")
    return res


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_copy_verified(src: Path, dest: Path, expected_sha256: str) -> Path:
    actual = sha256_file(src)
    if actual != expected_sha256:
        raise InstallError(
            f"SHA-256 mismatch for {src}: expected {expected_sha256}, got {actual}"
        )
    dest.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    if dest.exists() and os.path.samefile(src, dest):
        return dest.resolve()
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.part")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest.resolve()


def download_verified(url: str, dest: Path, expected_sha256: str, label: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    if dest.is_file():
        if sha256_file(dest) == expected_sha256:
            log_ok(f"Verified cached {label}: {dest}")
            return dest.resolve()
        if OFFLINE:
            raise InstallError(f"Offline mode: cached {label} failed SHA-256 at {dest}")
        log_warn(f"Cached {label} SHA-256 mismatch at {dest}; re-downloading")

    if OFFLINE:
        raise InstallError(
            f"Offline mode: {label} not cached at {dest}; run online once or supply local override flag"
        )

    log_step(f"Downloading {label}")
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
        actual = sha256_file(tmp)
        if actual != expected_sha256:
            raise InstallError(
                f"SHA-256 mismatch for {label}: expected {expected_sha256}, got {actual}"
            )
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    log_ok(f"Verified {label} SHA-256: {expected_sha256}")
    return dest.resolve()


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

    kmatch = re.match(r"(\d+)\.(\d+)", platform.release())
    if not kmatch or tuple(map(int, kmatch.groups())) < MIN_KERNEL:
        raise InstallError("Linux 7.3+ required")

    if sys.version_info < MIN_PYTHON or not sys._is_gil_enabled():
        raise InstallError("GIL-enabled Python 3.15+ required")

    if not os.environ.get("XDG_RUNTIME_DIR") or not os.environ.get("WAYLAND_DISPLAY"):
        raise InstallError("Run inside a Wayland/Hyprland user session")

    sd_line = run(["systemctl", "--version"]).stdout.splitlines()[0]
    sd_match = re.search(r"\b(\d+)\b", sd_line)
    if not sd_match or int(sd_match.group(1)) < MIN_SYSTEMD:
        raise InstallError(f"systemd {MIN_SYSTEMD}+ required")

    bash_line = run(["bash", "--version"]).stdout.splitlines()[0]
    bmatch = re.search(r"version\s+(\d+)\.(\d+)\.(\d+)", bash_line)
    if not bmatch or tuple(map(int, bmatch.groups())) < MIN_BASH:
        raise InstallError("Bash 5.3.20+ required")

    log_ok(
        f"Linux {platform.release()}, Python {sys.version.split()[0]}, "
        f"systemd {sd_match.group(1)}, Bash {'.'.join(bmatch.groups())}"
    )


def install_pacman_packages(skip: bool) -> None:
    missing = [
        pkg
        for pkg in BASE_PACKAGES
        if subprocess.run(["pacman", "-Qq", pkg], capture_output=True).returncode != 0
    ]
    if missing and (OFFLINE or skip):
        raise InstallError("Preinstall system dependencies: " + " ".join(missing))
    if missing:
        log_step("Installing missing Arch packages: " + " ".join(missing))
        subprocess.run(["sudo", "pacman", "-S", "--needed", "--noconfirm", *missing], check=True)


def install_python_environment(stage: Path) -> Path:
    env = {"UV_PYTHON_DOWNLOADS": "never", "PYTHONNOUSERSITE": "1"}
    run(["uv", "venv", "--relocatable", "--python", sys.executable, str(stage / ".venv")], env=env)
    return stage / ".venv/bin/python"


def choose_backend(args: argparse.Namespace, previous: JsonObject, gpus: list[dict[str, Any]]) -> str:
    recommended, detail = recommend_backend(gpus)
    message = (
        f"Recommendation: RE-USE Vulkan GPU + CPU fallback ({detail})"
        if recommended == "gpu"
        else f"Recommendation: RE-USE CPU ({detail})"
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
        "1) Auto: prefer discrete Vulkan GPU (scoped ICD, D3 sleep when idle) with CPU fallback\n"
        "2) GPU: require Vulkan GPU (honors pinned device; errors on VRAM OOM)\n"
        "3) CPU: isolated CPU binary only (never touches Vulkan or dGPU)"
    )
    default_key = next(key for key, value in choices.items() if value == default)
    while True:
        answer = input(f"Backend [{default_key}]: ").strip() or default_key
        if answer in choices:
            return choices[answer]


def prepare_archive(
    explicit: str | None,
    cache_name: str,
    url: str,
    expected_sha256: str,
    label: str,
) -> Path:
    dest = CACHE_DIR / cache_name
    if explicit:
        given = Path(explicit).expanduser().resolve()
        if not given.is_file():
            raise InstallError(f"{label} not found: {given}")
        return atomic_copy_verified(given, dest, expected_sha256)
    return download_verified(url, dest, expected_sha256, label)


def prepare_models(
    args: argparse.Namespace,
    models_dir: Path,
    model_variant: str,
) -> tuple[Path, Path | None]:
    models_dir.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    base_dest = models_dir / REUSE_MODEL_NAME
    if args.model_path:
        given = Path(args.model_path).expanduser().resolve()
        if not given.is_file():
            raise InstallError(f"RE-USE model not found: {given}")
        base_path = atomic_copy_verified(given, base_dest, REUSE_MODEL_SHA256)
    else:
        base_path = download_verified(REUSE_MODEL_URL, base_dest, REUSE_MODEL_SHA256, REUSE_MODEL_NAME)

    laughter_dest = models_dir / REUSE_LAUGHTER_MODEL_NAME
    want_laughter = (not args.skip_laughter) or model_variant == "re-use-laughter" or bool(args.laughter_model_path)
    laughter_path: Path | None = None
    if want_laughter:
        if args.laughter_model_path:
            given_l = Path(args.laughter_model_path).expanduser().resolve()
            if not given_l.is_file():
                raise InstallError(f"RE-USE laughter model not found: {given_l}")
            laughter_path = atomic_copy_verified(given_l, laughter_dest, REUSE_LAUGHTER_MODEL_SHA256)
        else:
            laughter_path = download_verified(
                REUSE_LAUGHTER_MODEL_URL,
                laughter_dest,
                REUSE_LAUGHTER_MODEL_SHA256,
                REUSE_LAUGHTER_MODEL_NAME,
            )
    elif laughter_dest.is_file() and sha256_file(laughter_dest) == REUSE_LAUGHTER_MODEL_SHA256:
        laughter_path = laughter_dest.resolve()
        log_ok(f"Retained existing verified laughter model: {laughter_path}")

    return base_path, laughter_path


def _safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or name.startswith("/") or "\\" in name:
                raise InstallError(f"Unsafe zip entry path in {archive_path.name}: {name!r}")
            parts = Path(name).parts
            if any(p in ("..", "") for p in parts):
                raise InstallError(f"Path traversal in {archive_path.name}: {name!r}")
            target = (dest_root / name).resolve()
            if target != dest_root and dest_root not in target.parents:
                raise InstallError(f"Zip entry escapes extraction root: {name!r}")

            mode = (info.external_attr >> 16) & 0o177777
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(mode):
                link_target = zf.read(info).decode("utf-8", errors="strict")
                if Path(link_target).is_absolute():
                    raise InstallError(f"Absolute symlink in {archive_path.name}: {link_target!r}")
                resolved_link = (target.parent / link_target).resolve()
                if resolved_link != dest_root and dest_root not in resolved_link.parents:
                    raise InstallError(f"Symlink escapes extraction root in {archive_path.name}: {link_target!r}")
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(link_target, target)
                continue

            with zf.open(info, "r") as src_stream, target.open("wb") as dst_stream:
                shutil.copyfileobj(src_stream, dst_stream, length=1 << 20)
            perm = stat.S_IMODE(mode)
            if perm:
                target.chmod(perm)


def _copy_tree_preserving_symlinks(src_dir: Path, dst_dir: Path) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(src_dir.iterdir(), key=lambda p: p.name):
        target = dst_dir / item.name
        if target.exists() or target.is_symlink():
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
        if item.is_symlink():
            os.symlink(os.readlink(item), target)
        elif item.is_dir():
            _copy_tree_preserving_symlinks(item, target)
        elif item.is_file():
            shutil.copy2(item, target)


def install_speech_binary(archive_path: Path, dst_dir: Path, label: str) -> Path:
    with tempfile.TemporaryDirectory(prefix="speech_extract_", dir=CACHE_DIR) as tmp:
        extract_root = Path(tmp)
        _safe_extract_zip(archive_path, extract_root)

        candidates = [
            p
            for p in extract_root.rglob("speech")
            if p.is_file() and not p.is_symlink()
        ]
        if not candidates:
            raise InstallError(f"No `speech` binary found inside {archive_path.name}")
        candidates.sort(key=lambda p: (len(p.parts), str(p)))
        speech_src = candidates[0]
        bundle_root = speech_src.parent

        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        _copy_tree_preserving_symlinks(bundle_root, dst_dir)
        sibling_lib = bundle_root.parent / "lib"
        if bundle_root.name == "bin" and sibling_lib.is_dir() and not (dst_dir / "lib").exists():
            _copy_tree_preserving_symlinks(sibling_lib, dst_dir / "lib")

        installed_bin = dst_dir / "speech"
        if not installed_bin.is_file():
            raise InstallError(f"Extracted {label} binary missing at {installed_bin}")
        installed_bin.chmod(0o755)
        log_ok(f"Installed {label} runtime: {installed_bin}")
        return installed_bin


def run_staged_self_test(
    stage: Path,
    stage_py: Path,
    cfg_path: Path,
    backend: str,
    *,
    model_variant: str,
    gpu_device: str | None = None,
) -> JsonObject:
    cmd = [
        str(stage_py),
        "-B",
        "-s",
        "-S",
        "-X",
        "utf8",
        str(stage / "dusky_main.py"),
        "--config",
        str(cfg_path),
        "--self-test",
        backend,
        "--model-variant",
        model_variant,
    ]
    if backend == "gpu" and gpu_device:
        cmd.extend(["--gpu-device", gpu_device])
    result = run(
        cmd,
        cwd=stage,
        env={"DUSKY_ENHANCE_APP_DIR": str(stage)},
        timeout=300.0,
    )
    try:
        report = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise InstallError(f"Self-test ({backend}) returned invalid JSON") from exc
    if not isinstance(report, dict) or report.get("ok") is not True:
        raise InstallError(f"Self-test ({backend}) failed: {report}")
    reported_backend = str(report.get("backend", "")).casefold()
    if backend == "gpu" and not reported_backend.startswith("vulkan"):
        raise InstallError(f"GPU self-test did not bind Vulkan: {report}")
    if backend == "cpu" and not reported_backend.startswith("cpu"):
        raise InstallError(f"CPU self-test did not bind CPU: {report}")
    if int(report.get("output_samples", 0)) <= 0:
        raise InstallError(f"Self-test ({backend}) returned zero samples: {report}")
    return report


def stop_running_daemon() -> None:
    python = APP_DIR / ".venv/bin/python"
    trigger = APP_DIR / "dusky_trigger.py"
    if python.is_file() and trigger.is_file():
        run(
            [str(python), "-B", "-s", "-S", "-X", "utf8", str(trigger), "--kill"],
            env={"DUSKY_ENHANCE_APP_DIR": str(APP_DIR)},
            timeout=30.0,
            check=False,
        )


def deploy_stage(stage: Path) -> Path | None:
    log_step("Deploying application")
    stop_running_daemon()
    backup: Path | None = None
    try:
        if APP_DIR.exists():
            backup = APP_DIR.parent / f"dusky_enhance_backup_{time.time_ns()}"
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
    log_step("Installing entry points in ~/.local/bin")
    BIN_DIR.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    quoted_app = shlex.quote(str(APP_DIR))

    scripts = {
        "dusky_enhance": (
            "#!/usr/bin/env bash\n"
            f"app_dir=${{DUSKY_ENHANCE_APP_DIR:-{quoted_app}}}\n"
            'export DUSKY_ENHANCE_APP_DIR="$app_dir"\n'
            'exec "$app_dir/.venv/bin/python" -B -s -S -X utf8 "$app_dir/dusky_trigger.py" "$@"\n'
        ),
        "dusky_enhance_verify": (
            "#!/usr/bin/env bash\n"
            f"app_dir=${{DUSKY_ENHANCE_APP_DIR:-{quoted_app}}}\n"
            'export DUSKY_ENHANCE_APP_DIR="$app_dir"\n'
            'exec bash "$app_dir/dusky_verify.sh" "$@"\n'
        ),
        "dusky_enhance_tui": (
            "#!/usr/bin/env bash\n"
            f"app_dir=${{DUSKY_ENHANCE_APP_DIR:-{quoted_app}}}\n"
            'export DUSKY_ENHANCE_APP_DIR="$app_dir"\n'
            'py_bin=""\n'
            'for cand in "$(command -v python3.15 2>/dev/null || true)" '
            '/usr/local/bin/python3.15 /usr/local/bin/python3 '
            '"$(command -v python3 2>/dev/null || true)"; do\n'
            '    if [[ -n "$cand" && -x "$cand" ]] && '
            '"$cand" -c "import sys; assert sys.version_info >= (3, 15) and sys._is_gil_enabled()" '
            '>/dev/null 2>&1; then\n'
            '        py_bin="$cand"\n'
            '        break\n'
            '    fi\n'
            'done\n'
            'py_bin="${py_bin:-python3}"\n'
            'exec "$py_bin" "$app_dir/tui_enhance.py" "$@"\n'
        ),
    }

    for name, body in scripts.items():
        target = BIN_DIR / name
        target.write_text(body, encoding="utf-8")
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
    stop_running_daemon()
    for name in ("dusky_enhance", "dusky_enhance_verify", "dusky_enhance_tui"):
        (BIN_DIR / name).unlink(missing_ok=True)
    if APP_DIR.exists():
        shutil.rmtree(APP_DIR)
    print("Removed application; models, offline caches, and state/outputs retained")
    return 0


def parse_arguments(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Universal speech enhancement over NVIDIA NemotronLabs RE-USE (speech.cpp F32 GGUF)"
    )
    ap.add_argument("--backend", choices=("auto", "gpu", "cpu"))
    ap.add_argument("--gpu-device", help="Optional Vulkan PCI bus ID, dgpu/igpu, vendor, name, or ordinal")
    ap.add_argument("--model", dest="model_variant", choices=("re-use", "re-use-laughter"))
    ap.add_argument("--skip-laughter", action="store_true", help="Skip downloading re-use-laughter variant")
    ap.add_argument("--speech-vulkan-zip", help="Local pre-downloaded speech-0.21.0-linux-x64-vulkan.zip")
    ap.add_argument("--speech-cpu-zip", help="Local pre-downloaded speech-0.21.0-linux-x64-cpu.zip")
    ap.add_argument("--model-path", help="Local verified NVIDIA-NemotronLabs-RE-USE-10M-F32.gguf")
    ap.add_argument("--laughter-model-path", help="Local verified NVIDIA-NemotronLabs-RE-USE-10M-laughter-F32.gguf")
    ap.add_argument("--idle-timeout", type=int, help="Warm grace period in seconds before VRAM eviction (default 30)")
    ap.add_argument("--state-dir", help="Override state directory (default ~/.local/state/dusky_enhance)")
    ap.add_argument("--offline", action="store_true", help="Use preinstalled packages and cached artifacts only")
    ap.add_argument("--skip-pacman", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--yes", "-y", action="store_true", help="Unattended install with recommended defaults")
    ap.add_argument("--uninstall", action="store_true")
    return ap.parse_args(argv)


def main(argv: list[str]) -> int:
    global VERBOSE, OFFLINE, LOG_FILE
    args = parse_arguments(argv)
    VERBOSE, OFFLINE = args.verbose, args.offline
    if args.uninstall:
        return uninstall()

    LOG_FILE = DEFAULT_STATE_DIR / "install.log"
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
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

    model_variant = args.model_variant or str(previous.get("model_variant") or "re-use")
    if model_variant not in ("re-use", "re-use-laughter"):
        model_variant = "re-use"

    install_pacman_packages(args.skip_pacman)
    CACHE_DIR.mkdir(parents=True, exist_ok=True, parent_mode=0o755)

    models_dir = Path(str(previous.get("models_dir") or DEFAULT_MODELS_DIR)).expanduser().resolve()
    base_model, laughter_model = prepare_models(args, models_dir, model_variant)

    vulkan_zip = prepare_archive(
        args.speech_vulkan_zip,
        SPEECH_VULKAN_ZIP,
        SPEECH_VULKAN_URL,
        SPEECH_VULKAN_SHA256,
        SPEECH_VULKAN_ZIP,
    )
    cpu_zip = prepare_archive(
        args.speech_cpu_zip,
        SPEECH_CPU_ZIP,
        SPEECH_CPU_URL,
        SPEECH_CPU_SHA256,
        SPEECH_CPU_ZIP,
    )

    APP_DIR.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    stage = Path(tempfile.mkdtemp(prefix=".dusky_enhance_stage_", dir=APP_DIR.parent))
    backup: Path | None = None
    deployed = False
    entry_paths = (
        BIN_DIR / "dusky_enhance",
        BIN_DIR / "dusky_enhance_verify",
        BIN_DIR / "dusky_enhance_tui",
    )
    entries = {
        p: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) if p.exists() else None
        for p in entry_paths
    }

    try:
        log_step("Staging source files and relocatable Python 3.15 uv environment")
        for name in REQUIRED_SOURCES:
            dst = stage / name
            shutil.copy2(SOURCE_DIR / name, dst)
            if name in EXECUTABLE_SOURCES:
                dst.chmod(0o755)

        stage_py = install_python_environment(stage)

        log_step(f"Extracting speech.cpp v{SPEECH_VERSION} Vulkan and CPU runtimes")
        install_speech_binary(vulkan_zip, stage / "native/vulkan", "speech.cpp Vulkan")
        install_speech_binary(cpu_zip, stage / "native/cpu", "speech.cpp CPU")

        idle_timeout = (
            args.idle_timeout
            if args.idle_timeout is not None
            else int(previous.get("idle_timeout_seconds", 30))
        )
        if not (0 <= idle_timeout <= 600):
            raise InstallError("--idle-timeout must be between 0 and 600")

        gpu_device = normalize_gpu_device_pref(
            args.gpu_device if args.gpu_device is not None else previous.get("gpu_device")
        )
        state_dir = Path(
            args.state_dir or previous.get("state_dir") or DEFAULT_STATE_DIR
        ).expanduser().resolve()

        config: JsonObject = {
            "schema_version": SCHEMA_VERSION,
            "backend": backend,
            "gpu_device": gpu_device or "auto",
            "model_variant": model_variant,
            "models_dir": str(models_dir),
            "chunk_size_in_seconds": float(previous.get("chunk_size_in_seconds", 5.0)),
            "hop_length_portion": float(previous.get("hop_length_portion", 0.5)),
            "bwe_hz": int(previous.get("bwe_hz", 0)),
            "channel_mode": str(previous.get("channel_mode", "preserve")),
            "output_format": str(previous.get("output_format", "flac")),
            "output_suffix": str(previous.get("output_suffix", "_enhanced")),
            "overwrite": bool(previous.get("overwrite", False)),
            "threads": int(previous.get("threads", 0)),
            "warmup": bool(previous.get("warmup", False)),
            "idle_timeout_seconds": idle_timeout,
            "job_timeout_seconds": int(previous.get("job_timeout_seconds", 180)),
            "state_dir": str(state_dir),
            "notifications": bool(previous.get("notifications", True)),
            "capture_target": str(previous.get("capture_target", "")),
            "auto_play": bool(previous.get("auto_play", False)),
        }
        cfg_path = stage / "config.json"
        cfg_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

        log_step("Checking daemon GPU-library isolation")
        run(
            [
                str(stage_py),
                "-B",
                "-s",
                "-S",
                "-X",
                "utf8",
                str(stage / "dusky_main.py"),
                "--config",
                str(cfg_path),
                "--check-cpu-isolation",
            ],
            cwd=stage,
            env={"DUSKY_ENHANCE_APP_DIR": str(stage)},
            timeout=30.0,
        )

        log_step("Running RE-USE CPU worker self-test")
        cpu_report = run_staged_self_test(
            stage,
            stage_py,
            cfg_path,
            "cpu",
            model_variant=model_variant,
        )
        self_test: JsonObject = {"cpu": cpu_report}

        gpu_verified = False
        eff_backend, target_gpu, _icds, _reason = resolve_worker_target(config, gpus=gpus)
        if eff_backend == "gpu":
            log_step("Running RE-USE Vulkan GPU worker self-test")
            try:
                self_test["gpu"] = run_staged_self_test(
                    stage,
                    stage_py,
                    cfg_path,
                    "gpu",
                    model_variant=model_variant,
                    gpu_device=target_gpu["pci_id"] if target_gpu else gpu_device,
                )
                gpu_verified = True
            except (InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
                if backend == "gpu":
                    raise
                log_warn(
                    f"Vulkan GPU self-test failed; CPU fallback remains usable: {str(exc).splitlines()[0]}"
                )

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "project": "dusky_nemotronlabs_speech_enhance",
            "speech_version": SPEECH_VERSION,
            "speech_vulkan_sha256": SPEECH_VULKAN_SHA256,
            "speech_cpu_sha256": SPEECH_CPU_SHA256,
            "models": {
                "re-use": {"path": str(base_model), "sha256": REUSE_MODEL_SHA256},
                **(
                    {"re-use-laughter": {"path": str(laughter_model), "sha256": REUSE_LAUGHTER_MODEL_SHA256}}
                    if laughter_model is not None
                    else {}
                ),
            },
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
            [str(BIN_DIR / "dusky_enhance"), "--status", "--json"],
            env={"DUSKY_ENHANCE_APP_DIR": str(APP_DIR)},
            timeout=30.0,
        )
        if backup:
            shutil.rmtree(backup)

        gpu_note = (
            f" · Vulkan GPU verified ({self_test['gpu'].get('device', 'GPU')})"
            if gpu_verified
            else ""
        )
        models_note = "re-use + re-use-laughter" if laughter_model is not None else "re-use"
        print(
            f"Ready · NVIDIA NemotronLabs RE-USE F32 ({models_note}) · "
            f"backend {backend}{gpu_note} · warm grace {idle_timeout}s\n"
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
