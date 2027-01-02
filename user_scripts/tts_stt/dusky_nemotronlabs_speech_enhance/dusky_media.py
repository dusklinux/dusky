"""Media probing, streaming multi-channel PCM demux/interleave, and ffmpeg remuxing.

Targets GIL-enabled CPython 3.15+. Handles audio and video containers cleanly,
preserving non-zero audio start_time offsets, secondary tracks, subtitles,
chapters, and compatible embedded artwork while refusing in-place overwrites.
"""

import array
import collections
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict

from dusky_hardware import default_state_dir
from dusky_worker import (
    PCM_BYTES_PER_SAMPLE,
    EnhanceOptions,
    WorkerCancelledError,
    WorkerManager,
)

MIN_PYTHON = (3, 15)
if sys.version_info < MIN_PYTHON:
    raise SystemExit("dusky_media requires CPython 3.15+")
_gil = getattr(sys, "_is_gil_enabled", None)
if _gil is None or not _gil():
    raise SystemExit("dusky_media requires GIL-enabled CPython 3.15+")

LOG = logging.getLogger("dusky_enhance.media")

MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 48000
BASE_STFT_RATE = 8000
BASE_N_FFT = 320
PCM_IO_FRAMES = 32_768  # 32,768 multi-channel frames per streaming block
NEED_BYTESWAP = sys.byteorder != "little"

AUDIO_EXTENSIONS = frozenset({
    ".wav",
    ".flac",
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".oga",
    ".wma",
    ".aiff",
    ".aif",
    ".mka",
    ".caf",
    ".wv",
    ".ac3",
    ".dts",
    ".amr",
})

VIDEO_EXTENSIONS = frozenset({
    ".mp4",
    ".mkv",
    ".mov",
    ".m4v",
    ".webm",
    ".avi",
    ".ts",
    ".mts",
    ".m2ts",
    ".flv",
    ".ogv",
    ".wmv",
})

VIDEO_REMUX_EXTENSIONS = frozenset({
    ".mp4",
    ".mkv",
    ".mov",
    ".m4v",
    ".webm",
    ".ts",
    ".mts",
    ".m2ts",
    ".avi",
})

MEDIA_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS
ARTWORK_SUPPORTED_EXTENSIONS = frozenset({".flac", ".mp3", ".m4a", ".mp4", ".mkv"})

AUDIO_CODEC_ARGS: frozendict[str, tuple[str, ...]] = frozendict({
    ".flac": ("-c:a", "flac", "-compression_level", "5"),
    ".wav": ("-c:a", "pcm_s16le"),
    ".opus": ("-c:a", "libopus", "-b:a", "128k"),
    ".ogg": ("-c:a", "libvorbis", "-q:a", "6"),
    ".oga": ("-c:a", "libvorbis", "-q:a", "6"),
    ".mp3": ("-c:a", "libmp3lame", "-q:a", "2"),
    ".m4a": ("-c:a", "aac", "-b:a", "192k"),
    ".aac": ("-c:a", "aac", "-b:a", "192k"),
    ".mka": ("-c:a", "flac", "-compression_level", "5"),
    ".aiff": ("-c:a", "pcm_s16be"),
    ".aif": ("-c:a", "pcm_s16be"),
})

VIDEO_AUDIO_CODEC_ARGS: frozendict[str, tuple[str, ...]] = frozendict({
    ".mkv": ("-c:a:0", "flac", "-compression_level", "5"),
    ".mp4": ("-c:a:0", "aac", "-b:a:0", "192k"),
    ".mov": ("-c:a:0", "aac", "-b:a:0", "192k"),
    ".m4v": ("-c:a:0", "aac", "-b:a:0", "192k"),
    ".webm": ("-c:a:0", "libopus", "-b:a:0", "160k"),
    ".ts": ("-c:a:0", "aac", "-b:a:0", "192k"),
    ".mts": ("-c:a:0", "aac", "-b:a:0", "192k"),
    ".m2ts": ("-c:a:0", "aac", "-b:a:0", "192k"),
    ".avi": ("-c:a:0", "pcm_s16le"),
})

FASTSTART_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v"})
SAFE_EXT_RE = re.compile(r"[^A-Za-z0-9]+")

type JsonObject = dict[str, Any]
type ProgressCallback = Callable[[float], None]


class MediaError(RuntimeError):
    """Raised when media probing, planning, decoding, or encoding fails."""


class MediaInfo(TypedDict, closed=True):
    path: str
    audio_stream_index: int
    audio_stream_count: int
    sample_rate: int
    channels: int
    channel_layout: str
    codec_name: str
    duration: float
    audio_start_time: float
    has_video: bool
    has_attached_pic: bool
    attached_pic_indices: list[int]
    has_subtitles: bool


class PlannedItem(TypedDict, closed=True):
    input_path: str
    output_path: str
    skip_reason: str | None
    error: str | None


class ItemResult(TypedDict, closed=True):
    ok: bool
    status: str
    input_path: str
    output_path: str
    error: str | None
    channels_in: int
    channels_out: int
    sample_rate_in: int
    sample_rate_out: int
    duration_seconds: float
    latency_ms: float
    backend: str
    device: str
    model_variant: str
    is_video: bool


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHON_COLORS"] = "0"
    env["AV_LOG_FORCE_NOCOLOR"] = "1"
    return env


def _canonical_path(path: Path) -> str:
    return os.path.realpath(path, strict=os.path.ALLOW_MISSING)


def make_even(value: float | int) -> int:
    rounded = int(round(value))
    return rounded if (rounded % 2) == 0 else rounded + 1


def clamp_sample_rate(native_sr: int) -> int:
    if native_sr < MIN_SAMPLE_RATE:
        return MIN_SAMPLE_RATE
    if native_sr > MAX_SAMPLE_RATE:
        return MAX_SAMPLE_RATE
    return native_sr


def min_padded_samples(sample_rate: int) -> int:
    n_fft_scaled = make_even(BASE_N_FFT * sample_rate // BASE_STFT_RATE)
    return max(n_fft_scaled, 64)


def probe_media(path: Path) -> MediaInfo:
    """Inspect media streams via ffprobe, distinguishing real video from attached_pic art."""
    if not path.is_file():
        raise MediaError(f"Input file not found: {path}")
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_subprocess_env(),
        timeout=60.0,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise MediaError(f"ffprobe failed for {path.name}: {detail or f'exit {proc.returncode}'}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise MediaError(f"ffprobe returned invalid JSON for {path.name}: {exc}") from exc

    streams = data.get("streams")
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    if not isinstance(streams, list):
        raise MediaError(f"ffprobe returned no streams for {path.name}")

    audio_streams: list[dict[str, Any]] = []
    has_video = False
    attached_pics: list[int] = []
    has_subtitles = False

    for stream in streams:
        if not isinstance(stream, dict):
            continue
        ctype = str(stream.get("codec_type") or "").casefold()
        disp = stream.get("disposition") if isinstance(stream.get("disposition"), dict) else {}
        if ctype == "audio":
            audio_streams.append(stream)
        elif ctype == "video":
            if int(disp.get("attached_pic") or 0) == 1:
                idx = stream.get("index")
                if isinstance(idx, int):
                    attached_pics.append(idx)
            else:
                has_video = True
        elif ctype == "subtitle":
            has_subtitles = True

    if not audio_streams:
        raise MediaError(f"No audio stream found in {path.name}")

    primary = audio_streams[0]
    try:
        sample_rate = int(primary.get("sample_rate") or 0)
    except (TypeError, ValueError):
        sample_rate = 0
    try:
        channels = int(primary.get("channels") or 0)
    except (TypeError, ValueError):
        channels = 0
    if sample_rate <= 0 or channels <= 0:
        raise MediaError(
            f"Unsupported audio stream metadata in {path.name} "
            f"(sample_rate={sample_rate}, channels={channels})"
        )

    duration = 0.0
    for raw_dur in (primary.get("duration"), fmt.get("duration")):
        if raw_dur is not None:
            try:
                val = float(raw_dur)
                if math.isfinite(val) and val > 0:
                    duration = val
                    break
            except (TypeError, ValueError):
                pass

    audio_start_time = 0.0
    raw_start = primary.get("start_time")
    if raw_start is not None:
        try:
            val = float(raw_start)
            if math.isfinite(val):
                audio_start_time = val
        except (TypeError, ValueError):
            pass

    return {
        "path": str(path),
        "audio_stream_index": int(primary.get("index") or 0),
        "audio_stream_count": len(audio_streams),
        "sample_rate": sample_rate,
        "channels": channels,
        "channel_layout": str(primary.get("channel_layout") or ""),
        "codec_name": str(primary.get("codec_name") or ""),
        "duration": duration,
        "audio_start_time": audio_start_time,
        "has_video": has_video,
        "has_attached_pic": bool(attached_pics),
        "attached_pic_indices": attached_pics,
        "has_subtitles": has_subtitles,
    }


def discover_batch_inputs(
    inputs: list[Path],
    *,
    recursive: bool = False,
    output_suffix: str = "_enhanced",
) -> list[tuple[Path, Path | None, str | None]]:
    """Expand files and directories into (file_path, base_dir_or_none, error_or_none)."""
    expanded: list[tuple[Path, Path | None, str | None]] = []
    seen_real: set[str] = set()

    for raw in inputs:
        path = raw.expanduser()
        if not path.exists():
            expanded.append((path, None, f"Input not found: {path}"))
            continue
        if path.is_file():
            canon = _canonical_path(path)
            if canon not in seen_real:
                seen_real.add(canon)
                expanded.append((path.resolve(), None, None))
            continue
        if path.is_dir():
            root = path.resolve()
            if recursive:
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                    for fname in sorted(filenames):
                        if fname.startswith("."):
                            continue
                        candidate = Path(dirpath) / fname
                        if candidate.suffix.casefold() not in MEDIA_EXTENSIONS:
                            continue
                        if output_suffix and candidate.stem.endswith(output_suffix):
                            continue
                        canon = _canonical_path(candidate)
                        if canon not in seen_real:
                            seen_real.add(canon)
                            expanded.append((candidate, root, None))
            else:
                for candidate in sorted(root.iterdir(), key=lambda p: p.name):
                    if candidate.name.startswith(".") or not candidate.is_file():
                        continue
                    if candidate.suffix.casefold() not in MEDIA_EXTENSIONS:
                        continue
                    if output_suffix and candidate.stem.endswith(output_suffix):
                        continue
                    canon = _canonical_path(candidate)
                    if canon not in seen_real:
                        seen_real.add(canon)
                        expanded.append((candidate, root, None))
            continue
        expanded.append((path, None, f"Unsupported input path: {path}"))

    return expanded


def _target_extension(in_path: Path, output_format: str) -> str:
    src_ext = in_path.suffix.casefold()
    if src_ext in VIDEO_EXTENSIONS:
        return src_ext if src_ext in VIDEO_REMUX_EXTENSIONS else ".mkv"
    if output_format == "wav":
        return ".wav"
    if output_format == "match":
        return src_ext if src_ext in AUDIO_CODEC_ARGS else ".flac"
    return ".flac"


def _sanitized_ext_tag(ext: str) -> str:
    cleaned = SAFE_EXT_RE.sub("", ext.lstrip(".").casefold())
    return cleaned or "src"


def plan_batch(
    inputs: list[str | Path],
    output: str | Path | None,
    config: JsonObject,
    overrides: JsonObject | None = None,
) -> list[PlannedItem]:
    """Build collision-safe output plan for single-file, multi-file, or directory runs."""
    if not inputs:
        raise MediaError("At least one input file or directory is required")

    eff = dict(config)
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                eff[key] = value

    output_format = str(eff.get("output_format", "flac") or "flac").strip().casefold()
    if output_format not in ("flac", "wav", "match"):
        raise MediaError("output_format must be flac, wav, or match")
    output_suffix = str(eff.get("output_suffix", "_enhanced") or "_enhanced")
    if not output_suffix or "/" in output_suffix or "\x00" in output_suffix:
        raise MediaError("output_suffix must be non-empty and contain no '/'")
    overwrite = bool(eff.get("overwrite", False))
    recursive = bool(eff.get("recursive", False))

    input_paths = [Path(p).expanduser() for p in inputs]
    has_dir_input = any(p.is_dir() for p in input_paths)
    expanded = discover_batch_inputs(
        input_paths,
        recursive=recursive,
        output_suffix=output_suffix,
    )
    if not expanded:
        raise MediaError("No eligible media files found in input path(s)")

    out_raw = str(output) if output is not None else ""
    out_path = Path(out_raw).expanduser() if out_raw else None
    is_multi = len(expanded) > 1 or has_dir_input
    out_is_dir = False
    single_explicit_file = False

    if out_path is not None:
        if is_multi:
            if out_path.exists() and not out_path.is_dir():
                raise MediaError(
                    f"Output path must be a directory for multiple/directory inputs: {out_path}"
                )
            out_is_dir = True
        elif out_raw.endswith(os.sep) or out_path.is_dir():
            out_is_dir = True
        else:
            single_explicit_file = True

    prelim: list[tuple[Path, Path | None, Path, str | None]] = []
    for in_file, base_dir, err in expanded:
        if err is not None:
            prelim.append((in_file, base_dir, in_file, err))
            continue
        if single_explicit_file and out_path is not None:
            target = Path(_canonical_path(out_path))
        else:
            out_ext = _target_extension(in_file, output_format)
            name = f"{in_file.stem}{output_suffix}{out_ext}"
            if out_is_dir and out_path is not None:
                if base_dir is not None:
                    rel_parent = in_file.parent.relative_to(base_dir)
                    target = Path(_canonical_path(out_path / rel_parent / name))
                else:
                    target = Path(_canonical_path(out_path / name))
            else:
                target = Path(_canonical_path(in_file.with_name(name)))
        prelim.append((in_file, base_dir, target, None))

    # Disambiguate identical-stem collisions (e.g. clip.wav + clip.mp3 -> clip_wav_enhanced.flac).
    if not single_explicit_file:
        groups: dict[str, list[int]] = {}
        for idx, (_in_file, _base, target, err) in enumerate(prelim):
            if err is not None:
                continue
            groups.setdefault(_canonical_path(target), []).append(idx)

        claimed = set(groups.keys())
        for _key, indices in groups.items():
            if len(indices) < 2:
                continue
            for idx in indices:
                in_file, base_dir, old_target, err = prelim[idx]
                ext_tag = _sanitized_ext_tag(in_file.suffix)
                out_ext = old_target.suffix
                cand = old_target.with_name(f"{in_file.stem}_{ext_tag}{output_suffix}{out_ext}")
                suffix_n = 2
                while _canonical_path(cand) in claimed:
                    cand = old_target.with_name(
                        f"{in_file.stem}_{ext_tag}_{suffix_n}{output_suffix}{out_ext}"
                    )
                    suffix_n += 1
                claimed.add(_canonical_path(cand))
                prelim[idx] = (in_file, base_dir, cand, err)

    planned: list[PlannedItem] = []
    for in_file, _base_dir, target, err in prelim:
        if err is not None:
            planned.append({
                "input_path": str(in_file),
                "output_path": str(target),
                "skip_reason": None,
                "error": err,
            })
            continue
        if _canonical_path(in_file) == _canonical_path(target):
            msg = f"Refusing in-place overwrite: {target}"
            if single_explicit_file:
                raise MediaError(msg)
            planned.append({
                "input_path": str(in_file),
                "output_path": str(target),
                "skip_reason": None,
                "error": msg,
            })
            continue
        if target.exists() and not overwrite:
            if single_explicit_file:
                raise MediaError(
                    f"Output file already exists (use --overwrite to replace): {target}"
                )
            planned.append({
                "input_path": str(in_file),
                "output_path": str(target),
                "skip_reason": "already exists",
                "error": None,
            })
            continue
        planned.append({
            "input_path": str(in_file),
            "output_path": str(target),
            "skip_reason": None,
            "error": None,
        })

    return planned


def decode_to_channel_spools(
    in_path: Path,
    work_sr: int,
    out_channels: int,
    spool_dir: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[list[Path], int]:
    """Decode primary audio stream once via ffmpeg and demux into per-channel mono s16le spools."""
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(in_path),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        str(out_channels),
        "-ar",
        str(work_sr),
        "-f",
        "s16le",
        "-c:a",
        "pcm_s16le",
        "pipe:1",
    ]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_subprocess_env(),
        close_fds=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    err_tail: collections.deque[bytes] = collections.deque(maxlen=8)

    def _drain_err() -> None:
        try:
            while block := proc.stderr.read(4096):
                err_tail.append(block)
        except OSError:
            pass

    err_thread = threading.Thread(target=_drain_err, daemon=True, name="ffmpeg_dec_err")
    err_thread.start()

    ch_paths = [spool_dir / f"in_ch_{c}.pcm" for c in range(out_channels)]
    frame_bytes = PCM_BYTES_PER_SAMPLE * out_channels
    read_size = frame_bytes * PCM_IO_FRAMES
    total_frames = 0
    cancelled = False
    handles = [p.open("wb") for p in ch_paths]
    carry = bytearray()

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            chunk = proc.stdout.read(read_size)
            if not chunk:
                break
            if carry:
                carry.extend(chunk)
                usable = (len(carry) // frame_bytes) * frame_bytes
                if usable == 0:
                    continue
                if usable == len(carry):
                    block = carry.take_bytes()
                else:
                    block = bytes(carry[:usable])
                    del carry[:usable]
            else:
                usable = (len(chunk) // frame_bytes) * frame_bytes
                if usable == 0:
                    carry.extend(chunk)
                    continue
                if usable == len(chunk):
                    block = chunk
                else:
                    block = chunk[:usable]
                    carry.extend(chunk[usable:])

            n_frames = len(block) // frame_bytes
            total_frames += n_frames
            if out_channels == 1:
                handles[0].write(block)
            else:
                samples = array.array("h")
                samples.frombytes(block)
                if NEED_BYTESWAP:
                    samples.byteswap()
                for c in range(out_channels):
                    ch_arr = array.array("h", samples[c::out_channels])
                    if NEED_BYTESWAP:
                        ch_arr.byteswap()
                    handles[c].write(ch_arr.tobytes())
    finally:
        for h in handles:
            try:
                h.close()
            except OSError:
                pass
        if cancelled and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            rc = proc.wait(timeout=30.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            rc = proc.wait(timeout=10.0)
        try:
            proc.stdout.close()
        except OSError:
            pass
        err_thread.join(timeout=5.0)
        try:
            proc.stderr.close()
        except OSError:
            pass

    if cancelled:
        raise WorkerCancelledError("Enhancement cancelled during decode")
    if rc != 0:
        detail = b"".join(err_tail)[-1000:].decode("utf-8", errors="replace").strip()
        raise MediaError(f"ffmpeg decode failed ({rc}) for {in_path.name}: {detail}")
    if total_frames <= 0:
        raise MediaError(f"Audio stream in {in_path.name} produced zero samples")
    return ch_paths, total_frames


def _pad_spool_to_samples(path: Path, target_samples: int) -> None:
    cur_bytes = path.stat().st_size
    target_bytes = target_samples * PCM_BYTES_PER_SAMPLE
    missing = target_bytes - cur_bytes
    if missing > 0:
        with path.open("ab") as handle:
            handle.write(b"\x00" * missing)


def _align_spool_samples(path: Path, target_samples: int) -> None:
    target_bytes = target_samples * PCM_BYTES_PER_SAMPLE
    cur_bytes = path.stat().st_size
    if cur_bytes == target_bytes:
        return
    if cur_bytes > target_bytes:
        with path.open("r+b") as handle:
            handle.truncate(target_bytes)
    else:
        with path.open("ab") as handle:
            handle.write(b"\x00" * (target_bytes - cur_bytes))


def interleave_and_encode(
    in_path: Path,
    media: MediaInfo,
    out_path: Path,
    ch_paths: list[Path],
    out_sr: int,
    out_channels: int,
    *,
    cancel_event: threading.Event | None = None,
) -> int:
    """Re-interleave enhanced channel spools and encode/remux atomically into out_path."""
    ref_samples = ch_paths[0].stat().st_size // PCM_BYTES_PER_SAMPLE
    if ref_samples <= 0:
        raise MediaError(f"Enhanced audio for {in_path.name} is empty")
    for ch in ch_paths[1:]:
        _align_spool_samples(ch, ref_samples)

    out_path.parent.mkdir(parents=True, exist_ok=True, parent_mode=0o755)
    out_ext = out_path.suffix.casefold() or ".flac"
    tmp_out = out_path.with_name(
        f".{out_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp{out_ext}"
    )

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(in_path),
    ]
    if media["has_video"] and abs(media["audio_start_time"]) > 0.005:
        cmd.extend(["-itsoffset", f"{media['audio_start_time']:.6f}"])

    cmd.extend([
        "-f",
        "s16le",
        "-ar",
        str(out_sr),
        "-ac",
        str(out_channels),
        "-i",
        "pipe:0",
    ])

    if media["has_video"]:
        cmd.extend(["-map", "0:v", "-map", "1:a:0"])
        for extra_a in range(1, media["audio_stream_count"]):
            cmd.extend(["-map", f"0:a:{extra_a}"])
        cmd.extend([
            "-map",
            "0:s?",
            "-map_metadata",
            "0",
            "-map_chapters",
            "0",
            "-c:v",
            "copy",
            "-c:s",
            "copy",
        ])
        codec_args = VIDEO_AUDIO_CODEC_ARGS.get(out_ext, ("-c:a:0", "flac", "-compression_level", "5"))
        cmd.extend(codec_args)
        for extra_a in range(1, media["audio_stream_count"]):
            cmd.extend([f"-c:a:{extra_a}", "copy"])
        if out_ext in FASTSTART_EXTENSIONS:
            cmd.extend(["-movflags", "+faststart"])
    else:
        cmd.extend(["-map", "1:a:0", "-map_metadata", "0"])
        if media["has_attached_pic"] and out_ext in ARTWORK_SUPPORTED_EXTENSIONS:
            for pic_idx in media["attached_pic_indices"]:
                cmd.extend(["-map", f"0:{pic_idx}"])
            cmd.extend(["-c:v", "copy"])
            if out_ext == ".mp3":
                cmd.extend(["-id3v2_version", "3"])
        else:
            cmd.append("-vn")
        codec_args = AUDIO_CODEC_ARGS.get(out_ext, ("-c:a", "flac", "-compression_level", "5"))
        cmd.extend(codec_args)

    cmd.append(str(tmp_out))

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=_subprocess_env(),
        close_fds=True,
    )
    assert proc.stdin is not None and proc.stderr is not None
    err_tail: collections.deque[bytes] = collections.deque(maxlen=8)

    def _drain_err() -> None:
        try:
            while block := proc.stderr.read(4096):
                err_tail.append(block)
        except OSError:
            pass

    err_thread = threading.Thread(target=_drain_err, daemon=True, name="ffmpeg_enc_err")
    err_thread.start()

    handles = [p.open("rb") for p in ch_paths]
    cancelled = False
    broken_pipe = False
    chunk_bytes = PCM_IO_FRAMES * PCM_BYTES_PER_SAMPLE

    try:
        if out_channels == 1:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                block = handles[0].read(chunk_bytes)
                if not block:
                    break
                try:
                    proc.stdin.write(block)
                except BrokenPipeError:
                    broken_pipe = True
                    break
        else:
            remaining = ref_samples
            while remaining > 0:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                take = min(PCM_IO_FRAMES, remaining)
                n_bytes = take * PCM_BYTES_PER_SAMPLE
                interleaved = array.array("h", [0]) * (take * out_channels)
                for c in range(out_channels):
                    raw = handles[c].read(n_bytes)
                    if len(raw) != n_bytes:
                        raise MediaError(f"Channel {c} spool ended prematurely during interleave")
                    ch_arr = array.array("h")
                    ch_arr.frombytes(raw)
                    if NEED_BYTESWAP:
                        ch_arr.byteswap()
                    interleaved[c::out_channels] = ch_arr
                if NEED_BYTESWAP:
                    interleaved.byteswap()
                try:
                    proc.stdin.write(interleaved.tobytes())
                except BrokenPipeError:
                    broken_pipe = True
                    break
                remaining -= take

        try:
            proc.stdin.close()
        except OSError:
            pass

        if cancelled and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

        try:
            rc = proc.wait(timeout=120.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            rc = proc.wait(timeout=10.0)

        err_thread.join(timeout=5.0)
        if cancelled:
            raise WorkerCancelledError("Enhancement cancelled during encode")
        if rc != 0 or broken_pipe:
            detail = b"".join(err_tail)[-1000:].decode("utf-8", errors="replace").strip()
            raise MediaError(f"ffmpeg encode failed ({rc}) for {out_path.name}: {detail}")

        os.replace(tmp_out, out_path)
        return ref_samples
    finally:
        for h in handles:
            try:
                h.close()
            except OSError:
                pass
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.stderr.close()
        except OSError:
            pass
        tmp_out.unlink(missing_ok=True)


def enhance_media_item(
    item: PlannedItem,
    worker: WorkerManager,
    config: JsonObject,
    overrides: JsonObject | None = None,
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCallback | None = None,
) -> ItemResult:
    """Enhance a single PlannedItem end-to-end (probe -> decode -> worker -> encode)."""
    in_path = Path(item["input_path"])
    out_path = Path(item["output_path"])

    if item["error"] is not None:
        return {
            "ok": False,
            "status": "failed",
            "input_path": str(in_path),
            "output_path": str(out_path),
            "error": item["error"],
            "channels_in": 0,
            "channels_out": 0,
            "sample_rate_in": 0,
            "sample_rate_out": 0,
            "duration_seconds": 0.0,
            "latency_ms": 0.0,
            "backend": "",
            "device": "",
            "model_variant": str((overrides or {}).get("model_variant") or config.get("model_variant") or "re-use"),
            "is_video": False,
        }

    if item["skip_reason"] is not None:
        return {
            "ok": True,
            "status": "skipped",
            "input_path": str(in_path),
            "output_path": str(out_path),
            "error": item["skip_reason"],
            "channels_in": 0,
            "channels_out": 0,
            "sample_rate_in": 0,
            "sample_rate_out": 0,
            "duration_seconds": 0.0,
            "latency_ms": 0.0,
            "backend": "",
            "device": "",
            "model_variant": str((overrides or {}).get("model_variant") or config.get("model_variant") or "re-use"),
            "is_video": False,
        }

    eff = dict(config)
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                eff[key] = value

    channel_mode = str(eff.get("channel_mode", "preserve") or "preserve").strip().casefold()
    bwe_hz = int(eff.get("bwe_hz", 0) or 0)
    chunk_s = float(eff.get("chunk_size_in_seconds", 5.0))
    hop_p = float(eff.get("hop_length_portion", 0.5))
    model_variant = str(eff.get("model_variant", "re-use") or "re-use").strip()
    raw_state_dir = str(eff.get("state_dir") or "").strip()
    state_dir = Path(raw_state_dir).expanduser() if raw_state_dir else default_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True, parent_mode=0o755)

    media = probe_media(in_path)
    native_sr = media["sample_rate"]
    work_sr = clamp_sample_rate(native_sr)
    if bwe_hz > 0:
        bwe_wire: int | None = None if work_sr == bwe_hz else bwe_hz
        out_sr = bwe_hz
    else:
        bwe_wire = None
        out_sr = work_sr

    out_channels = 1 if channel_mode == "mono" else media["channels"]
    min_samples = min_padded_samples(work_sr)

    with tempfile.TemporaryDirectory(prefix="spool_", dir=state_dir) as tmpdir:
        spool_dir = Path(tmpdir)
        ch_in_paths, orig_samples = decode_to_channel_spools(
            in_path,
            work_sr,
            out_channels,
            spool_dir,
            cancel_event=cancel_event,
        )

        padded = orig_samples < min_samples
        if padded:
            for ch_path in ch_in_paths:
                _pad_spool_to_samples(ch_path, min_samples)

        opts: EnhanceOptions = {
            "sample_rate": work_sr,
            "chunk_size_in_seconds": chunk_s,
            "hop_length_portion": hop_p,
            "bwe": bwe_wire,
        }

        ch_out_paths: list[Path] = []
        total_latency_ms = 0.0
        last_backend = ""
        last_device = ""

        for ch_idx, ch_in in enumerate(ch_in_paths):
            ch_out = spool_dir / f"out_ch_{ch_idx}.pcm"

            def _ch_progress(frac: float, idx: int = ch_idx) -> None:
                if progress_cb is not None:
                    progress_cb((idx + frac) / out_channels)

            stats = worker.enhance_pcm_file(
                ch_in,
                ch_out,
                opts,
                model_variant=model_variant,
                cancel_event=cancel_event,
                progress_cb=_ch_progress,
            )
            total_latency_ms += stats["latency_ms"]
            last_backend = stats["backend"]
            last_device = stats["device"]
            ch_out_paths.append(ch_out)

        if padded:
            target_out_samples = max(1, round(orig_samples * out_sr / work_sr))
            for ch_out in ch_out_paths:
                _align_spool_samples(ch_out, target_out_samples)

        out_samples = interleave_and_encode(
            in_path,
            media,
            out_path,
            ch_out_paths,
            out_sr,
            out_channels,
            cancel_event=cancel_event,
        )

    return {
        "ok": True,
        "status": "enhanced",
        "input_path": str(in_path),
        "output_path": str(out_path),
        "error": None,
        "channels_in": media["channels"],
        "channels_out": out_channels,
        "sample_rate_in": native_sr,
        "sample_rate_out": out_sr,
        "duration_seconds": round(out_samples / out_sr, 3),
        "latency_ms": round(total_latency_ms, 1),
        "backend": last_backend,
        "device": last_device,
        "model_variant": model_variant,
        "is_video": media["has_video"],
    }
