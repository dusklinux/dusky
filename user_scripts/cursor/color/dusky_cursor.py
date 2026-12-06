#!/usr/bin/env python3
"""Dusky Cursor - fast Matugen-adaptive cursor theme builder & applier.

Builds alternating A/B XCursor theme slots ('Dusky-A' / 'Dusky-B') by
recoloring Bibata-Modern-Classic bitmaps in premultiplied ARGB32 space using
flat-strip C-level Pillow ops (ImageChops + LUTs) across parallel worker
threads, then activates the newly built slot cleanly with zero size nudging.

Because each color update switches to the alternate slot name, Hyprland,
gsettings, GTK 3/4, Qt, Firefox, and Electron all receive a genuine theme
transition and reload the new bitmaps immediately at the exact configured size.

Exit codes: 0 ok, 1 failure, 2 usage, 130 SIGINT, 143 SIGTERM.

Usage:
    dusky_cursor.py --apply        # matugen post_hook entrypoint (default)
    dusky_cursor.py --rebuild      # force rebuild into alternate slot + apply
    dusky_cursor.py --restore      # revert to source (Bibata) theme
    dusky_cursor.py --pick         # interactive base/border color picker
    dusky_cursor.py --reset-colors # reset color overrides to Matugen
    dusky_cursor.py --status       # print state & drift, change nothing
    dusky_cursor.py --check        # verify installed slot + layers (exit 1 if stale)
    dusky_cursor.py --dry-run      # print plan without changing anything
"""

import argparse
import colorsys
import contextlib
import ctypes
import hashlib
import json
import logging
import logging.handlers
import os
import shutil
import signal
import struct
import sys
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

# Import shared cursor core from parent directory (~/user_scripts/cursor).
_CURSOR_ROOT = Path(__file__).resolve().parents[1]
if str(_CURSOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_CURSOR_ROOT))

import cursor_core as core

try:
    from PIL import Image, ImageChops
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageChops = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FINGERPRINT_VERSION = 6
SPINNER_SHAPES = frozenset({"wait", "left_ptr_watch"})
SAT_THRESHOLD = 0.30
STRIP_WIDTH = 1024
PARALLEL_BATCH_CHUNK_LIMIT = 64
MAX_SHAPE_BYTES = 64 << 20
LOG_MAX_BYTES = 256 << 10
NOTIFY_TAG = "dusky_cursor"

FALLBACK_ACCENT = "#faba72"
FALLBACK_BACKGROUND = "#18120c"

# Precomputed 256-entry lookup tables for fast C-level masking.
_THR_LUT: list[int] = [max(int(i * SAT_THRESHOLD), 1) for i in range(256)]
_INV_BOOL_LUT: list[int] = [255] + [0] * 255
_BOOL_LUT: list[int] = [0] + [255] * 255

_AT_FDCWD = -100
_RENAME_EXCHANGE = 2

type RGB = tuple[int, int, int]
type ChannelLUTs = tuple[list[int], list[int], list[int]]

log = logging.getLogger("dusky_cursor")

# Re-export helpers expected by tui_cursor.py or external callers.
load_theme_size = core.load_conf_theme_size
detect_size = core.detect_size

# ---------------------------------------------------------------------------
# Logging & clean termination signal handling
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


def setup_logging(quiet: bool, verbose: bool, log_file: bool = True) -> None:
    log.setLevel(logging.DEBUG)
    if not log.handlers:
        err = logging.StreamHandler(sys.stderr)
        err.setLevel(logging.ERROR if quiet else logging.DEBUG if verbose else logging.INFO)
        err.setFormatter(
            _TtyFormatter(color=sys.stderr.isatty() and not os.environ.get("NO_COLOR"))
        )
        log.addHandler(err)
        if not log_file:
            return
        try:
            core.WORK_DIR.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                core.HOOK_LOG, maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8"
            )
            fh.setLevel(logging.DEBUG if verbose else logging.INFO)
            fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            log.addHandler(fh)
        except OSError as e:
            log.debug("hook.log unavailable: %s", e)


def _install_signal_handlers() -> None:
    """Convert SIGTERM/SIGHUP into SystemExit so finally blocks clean up."""

    def _handle(signum: int, _frame: object) -> None:
        log.warning("Received signal %d; aborting cleanly", signum)
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _handle)


def _require_pillow() -> None:
    if Image is None or ImageChops is None:
        raise RuntimeError(
            "Pillow is required for cursor building (Arch Linux: pacman -S python-pillow)"
        )


# ---------------------------------------------------------------------------
# Palette resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Palette:
    accent: str
    deep_accent: str
    outline: str
    background: str
    origin: str


def hex_to_rgb(value: str) -> RGB:
    r, g, b = bytes.fromhex(value.lstrip("#"))
    return (r, g, b)


def derive_deep_accent(accent_hex: str) -> str:
    """Derive a deep, very dark version of the accent for the cursor middle fill."""
    r, g, b = hex_to_rgb(accent_hex)
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    target_l = max(0.06, min(0.12, l * 0.22)) if l > 0.15 else max(0.03, l * 0.4)
    target_s = min(1.0, max(s * 1.3, 0.7)) if s > 0.05 else s
    dr, dg, db = colorsys.hls_to_rgb(h, target_l, target_s)
    return f"#{int(round(dr * 255)):02x}{int(round(dg * 255)):02x}{int(round(db * 255)):02x}"


def load_palette() -> Palette:
    """Resolve palette: dusky_cursor.env > dusky_tui.json (if env absent) > defaults,
    then apply explicit hex overrides from cursor.conf."""
    env: dict[str, str] = {}
    origin = ""

    try:
        text = core.MATUGEN_ENV.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    else:
        env = core.parse_env_text(text)
        if not text.rstrip("\r\n").endswith("# dusky-cursor-complete") or not all(
            core.valid_hex(env.get(k))
            for k in ("DUSKY_CURSOR_ACCENT", "DUSKY_CURSOR_BACKGROUND")
        ):
            raise ValueError(
                f"Incomplete or invalid Matugen palette in {core.MATUGEN_ENV}; "
                "retaining installed cursors"
            )
        origin = f"matugen env ({core.MATUGEN_ENV})"

    conf = core.read_env_file(core.CURSOR_CONF)
    custom_accent = core.valid_hex(conf.get("ACCENT")) or core.valid_hex(
        conf.get("DUSKY_CURSOR_ACCENT")
    )
    custom_base = (
        core.valid_hex(conf.get("BASE"))
        or core.valid_hex(conf.get("DEEP_ACCENT"))
        or core.valid_hex(conf.get("DUSKY_CURSOR_DEEP_ACCENT"))
    )
    custom_border = (
        core.valid_hex(conf.get("BORDER"))
        or core.valid_hex(conf.get("OUTLINE"))
        or core.valid_hex(conf.get("DUSKY_CURSOR_OUTLINE"))
    )
    custom_watch_bg = (
        core.valid_hex(conf.get("WATCH_BG"))
        or core.valid_hex(conf.get("BACKGROUND"))
        or core.valid_hex(conf.get("DUSKY_CURSOR_BACKGROUND"))
    )
    has_custom = bool(custom_accent or custom_base or custom_border or custom_watch_bg)

    accent = custom_accent or core.valid_hex(env.get("DUSKY_CURSOR_ACCENT"))
    background = custom_watch_bg or core.valid_hex(env.get("DUSKY_CURSOR_BACKGROUND"))

    if accent is None:
        try:
            data = json.loads(core.MATUGEN_TUI_JSON.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            if hx := core.valid_hex(data.get("accent")):
                accent = hx
                origin = f"dusky_tui.json ({core.MATUGEN_TUI_JSON})"
            if background is None:
                background = core.valid_hex(data.get("background")) or core.valid_hex(
                    data.get("surface")
                )

    accent = accent or FALLBACK_ACCENT
    background = background or FALLBACK_BACKGROUND
    deep_accent = (
        custom_base
        or core.valid_hex(env.get("DUSKY_CURSOR_DEEP_ACCENT"))
        or core.valid_hex(env.get("DUSKY_CURSOR_ACCENT_DARK"))
        or core.valid_hex(os.environ.get("DUSKY_CURSOR_DEEP_ACCENT"))
        or derive_deep_accent(accent)
    )
    outline = (
        custom_border
        or core.valid_hex(env.get("DUSKY_CURSOR_OUTLINE"))
        or core.valid_hex(os.environ.get("DUSKY_CURSOR_OUTLINE"))
        or accent
    )

    if custom_accent and not env:
        base_origin = "cursor.conf"
    else:
        base_origin = origin or "fallback defaults"
    pal_origin = base_origin + (
        " + cursor.conf overrides" if has_custom and base_origin != "cursor.conf" else ""
    )
    pal = Palette(accent, deep_accent, outline, background, pal_origin)
    log.debug("palette %s", pal)
    return pal


def apply_palette_overrides(pal: Palette, args: argparse.Namespace) -> Palette:
    """Apply CLI --base/--border/--accent/--watch-bg overrides."""
    accent_override = getattr(args, "accent", None)
    accent = accent_override or pal.accent
    fill = getattr(args, "base", None) or (
        derive_deep_accent(accent) if accent_override else pal.deep_accent
    )
    border = getattr(args, "border", None) or (accent if accent_override else pal.outline)
    bg = getattr(args, "watch_bg", None) or pal.background
    if (accent, fill, border, bg) == (pal.accent, pal.deep_accent, pal.outline, pal.background):
        return pal
    return Palette(accent, fill, border, bg, "cli override")


# ---------------------------------------------------------------------------
# Source scanning & fast metadata digest
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    link: str | None
    size: int
    mtime_ns: int


def scan_cursors(cursors: Path) -> list[Entry]:
    """Enumerate regular cursor files and local sibling aliases."""
    entries: list[Entry] = []
    with os.scandir(cursors) as it:
        for de in it:
            name = de.name
            if name.startswith("."):
                continue
            if de.is_symlink():
                target = os.readlink(de.path)
                if not target or "/" in target or target in {".", ".."}:
                    raise ValueError(f"{name}: invalid symlink target {target!r}")
                entries.append(Entry(name, target, 0, 0))
            elif de.is_file(follow_symlinks=False):
                st = de.stat(follow_symlinks=False)
                if not core.XCUR_FILE_HEADER <= st.st_size <= MAX_SHAPE_BYTES:
                    raise ValueError(f"{name}: implausible size {st.st_size}")
                entries.append(Entry(name, None, st.st_size, st.st_mtime_ns))

    if not entries:
        raise ValueError(f"{cursors}: no cursor entries found")
    entries.sort(key=lambda e: e.name)
    names = {e.name for e in entries}
    kept: list[Entry] = []
    for e in entries:
        if e.link is not None and e.link not in names:
            log.warning("%s: dangling alias -> %s (skipped)", e.name, e.link)
            continue
        kept.append(e)
    return kept


def source_meta_digest(entries: list[Entry]) -> str:
    """Sub-millisecond metadata fingerprint over source entries."""
    h = hashlib.blake2b(digest_size=16)
    for e in entries:
        h.update(e.name.encode("utf-8") + b"\0")
        if e.link is not None:
            h.update(b"L" + e.link.encode("utf-8") + b"\0")
        else:
            h.update(struct.pack("<cQQ", b"F", e.size, e.mtime_ns))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# XCursor parsing & flat-strip C-level Pillow recoloring
# ---------------------------------------------------------------------------


def iter_image_chunks(raw: bytes | bytearray, name: str) -> Iterator[tuple[int, int]]:
    """Yield (pixel_offset, pixel_count) for each XCursor image chunk."""
    if len(raw) < core.XCUR_FILE_HEADER:
        raise ValueError(f"{name}: too short for XCursor")
    magic, hlen, _version, ntoc = struct.unpack_from("<4I", raw, 0)
    if magic != core.XCUR_MAGIC:
        raise ValueError(f"{name}: bad XCursor magic")
    if hlen < core.XCUR_FILE_HEADER or ntoc > core.XCUR_MAX_TOC or hlen + ntoc * 12 > len(raw):
        raise ValueError(f"{name}: corrupt file header (hlen={hlen} ntoc={ntoc})")
    for i in range(ntoc):
        typ, _subtype, pos = struct.unpack_from("<3I", raw, hlen + i * 12)
        if typ != core.XCUR_IMAGE_TYPE:
            continue
        if pos + core.XCUR_IMAGE_HEADER > len(raw):
            raise ValueError(f"{name}: TOC entry {i} beyond EOF")
        chsize, ctyp, _csub, _cver, w, h, xhot, yhot, _delay = struct.unpack_from("<9I", raw, pos)
        if ctyp != typ or chsize < core.XCUR_IMAGE_HEADER:
            raise ValueError(f"{name}: chunk {i} header mismatch")
        if not (0 < w <= core.XCUR_MAX_DIM and 0 < h <= core.XCUR_MAX_DIM) or xhot > w or yhot > h:
            raise ValueError(f"{name}: chunk {i} bad geometry {w}x{h}+{xhot}+{yhot}")
        n = w * h
        off = pos + core.XCUR_IMAGE_HEADER
        if off + n * 4 > len(raw):
            raise ValueError(f"{name}: chunk {i} pixel data truncated")
        yield off, n


def make_channel_luts(rgb: RGB) -> ChannelLUTs:
    """Precompute 256-entry integer scaling LUTs for one RGB color."""
    r, g, b = rgb
    return (
        [(r * x + 127) // 255 for x in range(256)],
        [(g * x + 127) // 255 for x in range(256)],
        [(b * x + 127) // 255 for x in range(256)],
    )


def recolor_strip(
    pixel_bytes: bytes | bytearray,
    total_pixels: int,
    fill_luts: ChannelLUTs,
    outline_luts: ChannelLUTs,
) -> bytes:
    """Recolor a flat strip of premultiplied BGRA pixels in C-level Pillow ops.

    All math stays in premultiplied uint8 space so 0 <= C' <= A holds by
    construction; saturated (watch hands) and transparent pixels are preserved
    byte-exact.
    """
    if total_pixels == 0:
        return b""

    w = STRIP_WIDTH if total_pixels >= STRIP_WIDTH else total_pixels
    h = (total_pixels + w - 1) // w
    pad_bytes = (w * h - total_pixels) * 4
    buf = bytes(pixel_bytes) + (b"\x00" * pad_bytes if pad_bytes else b"")

    im = Image.frombytes("RGBA", (w, h), buf, "raw", "BGRA")
    R, G, B, A = im.split()

    mx = ImageChops.lighter(ImageChops.lighter(R, G), B)
    mn = ImageChops.darker(ImageChops.darker(R, G), B)
    spread = ImageChops.subtract(mx, mn)
    thr = mx.point(_THR_LUT)
    is_gray = ImageChops.subtract(spread, thr).point(_INV_BOOL_LUT)
    mask = ImageChops.darker(is_gray, A.point(_BOOL_LUT))

    if mask.getbbox() is None:
        return bytes(pixel_bytes)

    lum = ImageChops.darker(im.convert("L"), A)
    dw = ImageChops.subtract(A, lum)

    oR = ImageChops.darker(
        ImageChops.add(dw.point(fill_luts[0]), lum.point(outline_luts[0])), A
    )
    oG = ImageChops.darker(
        ImageChops.add(dw.point(fill_luts[1]), lum.point(outline_luts[1])), A
    )
    oB = ImageChops.darker(
        ImageChops.add(dw.point(fill_luts[2]), lum.point(outline_luts[2])), A
    )

    recolored = Image.merge("RGBA", (oR, oG, oB, A))
    res = Image.composite(recolored, im, mask)
    out = res.tobytes("raw", "BGRA")
    return out[: total_pixels * 4] if pad_bytes else out


def _recolor_batch(
    raw: bytearray,
    chunks: list[tuple[int, int]],
    fill_luts: ChannelLUTs,
    outline_luts: ChannelLUTs,
) -> tuple[list[tuple[int, int]], bytes]:
    total_pixels = sum(n for _, n in chunks)
    packed = bytearray(total_pixels * 4)
    pos = 0
    for off, n in chunks:
        blen = n * 4
        packed[pos : pos + blen] = raw[off : off + blen]
        pos += blen
    out = recolor_strip(packed, total_pixels, fill_luts, outline_luts)
    return chunks, out


def _recolor_whole_file(
    src: Path,
    dst: Path,
    fill_luts: ChannelLUTs,
    outline_luts: ChannelLUTs,
) -> None:
    raw = bytearray(src.read_bytes())
    chunks = list(iter_image_chunks(raw, src.name))
    if chunks:
        _, out = _recolor_batch(raw, chunks, fill_luts, outline_luts)
        pos = 0
        for off, n in chunks:
            blen = n * 4
            raw[off : off + blen] = out[pos : pos + blen]
            pos += blen
    dst.write_bytes(raw)


# ---------------------------------------------------------------------------
# Atomic A/B slot building, fingerprinting, and cleanup
# ---------------------------------------------------------------------------


def exchange_paths(a: Path, b: Path) -> None:
    """renameat2(2) RENAME_EXCHANGE: atomically swap two directory entries."""
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.renameat2
    fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    if fn(_AT_FDCWD, os.fsencode(a), _AT_FDCWD, os.fsencode(b), _RENAME_EXCHANGE) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(a), None, str(b))


def install_stage(stage: Path, dest: Path) -> None:
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        dest.unlink()
    try:
        exchange_paths(stage, dest)
    except FileNotFoundError:
        os.rename(stage, dest)
        return
    shutil.rmtree(stage, ignore_errors=True)


def read_fingerprint(slot: str) -> dict[str, object]:
    try:
        data = json.loads((core.slot_root(slot) / core.FINGERPRINT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def want_fingerprint(pal: Palette, source_name: str, src_digest: str) -> dict[str, object]:
    return {
        "version": FINGERPRINT_VERSION,
        "accent": pal.accent,
        "deep_accent": pal.deep_accent,
        "outline": pal.outline,
        "watch_bg": pal.background,
        "source": source_name,
        "source_digest": src_digest,
    }


def fingerprint_matches(stored: dict[str, object], want: dict[str, object]) -> bool:
    return all(stored.get(k) == v for k, v in want.items())


def verify_slot(slot: str | None, entries: list[Entry], want: dict[str, object]) -> tuple[bool, str]:
    """Fast verification of an installed A/B slot against desired build inputs."""
    if slot is None:
        return False, "not built (no active slot)"
    root = core.slot_root(slot)
    stored = read_fingerprint(slot)
    if not stored:
        return False, f"{slot}: no fingerprint"
    if not fingerprint_matches(stored, want):
        diff = [k for k, v in want.items() if stored.get(k) != v]
        return False, f"stale: {', '.join(diff)} changed"
    if not (root / "index.theme").is_file() or not (root / "cursors" / "left_ptr").exists():
        return False, f"{slot}: missing index.theme or cursors/left_ptr"
    try:
        installed = scan_cursors(root / "cursors")
    except (OSError, ValueError) as e:
        return False, f"{slot}: cursors dir unreadable ({e})"
    if [(e.name, e.link) for e in installed] != [(e.name, e.link) for e in entries]:
        return False, f"{slot}: entry set differs from source"
    return True, f"{slot}: {len(installed)} entries verified"


def theme_meta(slot_name: str, pal: Palette, source_name: str) -> tuple[str, str]:
    index = (
        "[Icon Theme]\n"
        f"Name={slot_name}\n"
        f"Comment=Dusky Cursors ({slot_name}) - outline {pal.outline}, fill {pal.deep_accent} "
        f"(recolored {source_name})\n"
        f"Inherits={core.THEME_INHERITS}\n"
    )
    cursor = f"[Icon Theme]\nName={slot_name}\nInherits={slot_name}\n"
    return index, cursor


def cleanup_stale_staging() -> None:
    """Remove orphaned .Dusky*.build-* staging directories (call under lock)."""
    if not core.ICONS_DIR.is_dir():
        return
    with contextlib.suppress(OSError):
        for item in core.ICONS_DIR.iterdir():
            if item.is_dir() and item.name.startswith(f".{core.LOGICAL_THEME}") and ".build-" in item.name:
                log.debug("Removing orphaned staging dir %s", item)
                shutil.rmtree(item, ignore_errors=True)


def cleanup_legacy_artifacts() -> None:
    """Remove retired single-slot Dusky dir and legacy size cache after A/B switch."""
    legacy_dir = core.ICONS_DIR / core.LOGICAL_THEME
    if legacy_dir.is_dir() and not legacy_dir.is_symlink():
        log.info("Removing legacy single-slot theme dir %s", legacy_dir)
        shutil.rmtree(legacy_dir, ignore_errors=True)
    if core.LEGACY_SIZE_STATE.is_file():
        with contextlib.suppress(OSError):
            core.LEGACY_SIZE_STATE.unlink()
            log.debug("Removed retired size cache %s", core.LEGACY_SIZE_STATE)


def build_slot(
    target_slot: str,
    src_cursors: Path,
    entries: list[Entry],
    pal: Palette,
    source_name: str,
    src_digest: str,
) -> tuple[int, int]:
    """Recolor every shape in parallel flat strips and atomically swap into target_slot."""
    _require_pillow()
    core.ICONS_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_stale_staging()

    stage = Path(tempfile.mkdtemp(prefix=f".{target_slot}.build-", dir=core.ICONS_DIR))
    try:
        stage.chmod(0o755)
        cursors_dst = stage / "cursors"
        cursors_dst.mkdir(0o755)

        deep_luts = make_channel_luts(hex_to_rgb(pal.deep_accent))
        watch_luts = make_channel_luts(hex_to_rgb(pal.background))
        outline_luts = make_channel_luts(hex_to_rgb(pal.outline))

        files = [e for e in entries if e.link is None]
        links = [e for e in entries if e.link is not None]

        workers = max(1, min(12, os.process_cpu_count() or 1))
        large_files: list[tuple[Entry, bytearray, list[tuple[int, int]], ChannelLUTs]] = []
        small_files: list[tuple[Entry, ChannelLUTs]] = []

        for e in files:
            fill_luts = watch_luts if e.name in SPINNER_SHAPES else deep_luts
            if e.name in SPINNER_SHAPES or e.size >= (1 << 20):
                raw = bytearray((src_cursors / e.name).read_bytes())
                chunks = list(iter_image_chunks(raw, e.name))
                if len(chunks) > PARALLEL_BATCH_CHUNK_LIMIT:
                    large_files.append((e, raw, chunks, fill_luts))
                    continue
            small_files.append((e, fill_luts))

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="recolor") as ex:
            small_futures = [
                ex.submit(
                    _recolor_whole_file,
                    src_cursors / e.name,
                    cursors_dst / e.name,
                    fill_luts,
                    outline_luts,
                )
                for e, fill_luts in small_files
            ]

            large_jobs: list[tuple[Entry, bytearray, list[object]]] = []
            for e, raw, chunks, fill_luts in large_files:
                n_batches = min(workers, max(2, len(chunks) // 64))
                # Partition chunks by balanced pixel count across n_batches.
                total_px = sum(n for _, n in chunks)
                target_px = max(1, total_px // n_batches)
                batches: list[list[tuple[int, int]]] = []
                cur_batch: list[tuple[int, int]] = []
                cur_px = 0
                for ch in chunks:
                    cur_batch.append(ch)
                    cur_px += ch[1]
                    if cur_px >= target_px and len(batches) + 1 < n_batches:
                        batches.append(cur_batch)
                        cur_batch = []
                        cur_px = 0
                if cur_batch:
                    batches.append(cur_batch)

                futs = [
                    ex.submit(_recolor_batch, raw, batch, fill_luts, outline_luts)
                    for batch in batches
                ]
                large_jobs.append((e, raw, futs))

            for fut in small_futures:
                fut.result()

            for e, raw, futs in large_jobs:
                for fut in futs:
                    batch_chunks, out = fut.result()  # type: ignore[union-attr]
                    pos = 0
                    for off, n in batch_chunks:
                        blen = n * 4
                        raw[off : off + blen] = out[pos : pos + blen]
                        pos += blen
                (cursors_dst / e.name).write_bytes(raw)

        for e in links:
            (cursors_dst / e.name).symlink_to(e.link)  # type: ignore[arg-type]

        index, cursor = theme_meta(target_slot, pal, source_name)
        (stage / "index.theme").write_text(index, encoding="utf-8")
        (stage / "cursor.theme").write_text(cursor, encoding="utf-8")

        fp = want_fingerprint(pal, source_name, src_digest)
        fp["slot"] = target_slot
        fp["built_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        (stage / core.FINGERPRINT_NAME).write_text(
            json.dumps(fp, indent=2) + "\n", encoding="utf-8"
        )

        dfd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

        install_stage(stage, core.slot_root(target_slot))
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    return len(files), len(links)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _locate_source(source_name: str) -> Path | None:
    src = core.find_source_cursors(source_name)
    if src is None:
        log.error(
            "Source theme %r not found in %s. Install it via "
            "375_cursor_theme_bibata_classic_modern.sh, or pass --source.",
            source_name,
            [str(d) for d in core.icon_search_dirs()],
        )
    return src


def do_apply(args: argparse.Namespace, source_name: str) -> int:
    conf_theme, _ = core.load_conf_theme_size()
    raw_theme = getattr(args, "theme", None) or conf_theme or core.LOGICAL_THEME
    theme = core.logical_theme_name(raw_theme)
    size = args.size or core.detect_size(prefer_conf=True)

    # Stock (non-Dusky) theme path.
    if theme != core.LOGICAL_THEME:
        log.info("Cursor: applying stock theme %r @ %dpx (no build)", theme, size)
        if not core.theme_is_valid_installed(theme):
            log.error("Theme %r not found in %s", theme, [str(d) for d in core.icon_search_dirs()])
            core.notify("Dusky Cursor", f"Theme {theme!r} not found", "critical", NOTIFY_TAG)
            return 1
        if args.dry_run:
            print(f"would apply stock theme {theme} @ {size}px (no build)")
            return 0
        cur_theme, cur_size = core.current_gsettings()
        if cur_theme == theme and cur_size == size and not args.force:
            ok_persist = core.reconcile_persistent_layers(theme, size)
            if not ok_persist:
                core.notify(
                    "Dusky Cursor",
                    f"{theme} persistent layer sync failed (see {core.HOOK_LOG})",
                    "critical",
                    NOTIFY_TAG,
                )
                return 1
            log.info("Stock theme already active; persistent layers verified.")
            print(f"Cursor already current ({theme} @ {size}px)")
            return 0
        if not core.apply_all(theme, size, persist=True):
            core.notify(
                "Dusky Cursor",
                f"{theme} partially applied (see {core.HOOK_LOG})",
                "critical",
                NOTIFY_TAG,
            )
            return 1
        print(f"Applied {theme} cursor @ {size}px")
        return 0

    # Dusky adaptive A/B theme path.
    pal = apply_palette_overrides(load_palette(), args)
    log.info(
        "Dusky Cursor: outline=%s base=%s watch_bg=%s accent=%s size=%dpx (%s)",
        pal.outline,
        pal.deep_accent,
        pal.background,
        pal.accent,
        size,
        pal.origin,
    )

    src_cursors = _locate_source(source_name)
    if src_cursors is None:
        core.notify("Dusky Cursor", f"source theme {source_name} missing", "critical", NOTIFY_TAG)
        return 1

    try:
        entries = scan_cursors(src_cursors)
        src_digest = source_meta_digest(entries)
    except (OSError, ValueError) as e:
        log.error("Source theme unusable: %s", e)
        core.notify("Dusky Cursor", f"source theme broken: {e}", "critical", NOTIFY_TAG)
        return 1

    want = want_fingerprint(pal, source_name, src_digest)
    active_slot = core.detect_active_slot()
    ok, reason = verify_slot(active_slot, entries, want)
    stale = args.rebuild or not ok
    target_slot = core.alternate_slot(active_slot) if stale else (active_slot or core.SLOTS[0])

    needs_build = stale
    if stale and not args.rebuild:
        alt_ok, _ = verify_slot(target_slot, entries, want)
        if alt_ok:
            needs_build = False
            log.info(
                "Alternate slot %s already matches target palette; switching without rebuild.",
                target_slot,
            )
        else:
            log.info("Rebuild needed (%s) -> building %s", reason, target_slot)

    if args.dry_run:
        if needs_build:
            action_word = f"build {target_slot}"
        elif target_slot != active_slot:
            action_word = f"switch to cached {target_slot}"
        else:
            action_word = f"keep {target_slot}"
        print(
            f"would {action_word} "
            f"(accent={pal.accent}, deep_accent={pal.deep_accent}, "
            f"outline={pal.outline}, watch_bg={pal.background}) and apply @ {size}px"
        )
        return 0

    rebuilt = False
    if needs_build:
        t0 = time.monotonic()
        try:
            n_files, n_links = build_slot(
                target_slot, src_cursors, entries, pal, source_name, src_digest
            )
        except (OSError, ValueError, RuntimeError) as e:
            log.error("Build failed: %s", e)
            core.notify("Dusky Cursor", f"build failed: {e}", "critical", NOTIFY_TAG)
            return 1
        rebuilt = True
        log.info(
            "Built %s: %d shapes + %d aliases in %.3fs",
            target_slot,
            n_files,
            n_links,
            time.monotonic() - t0,
        )
    elif target_slot == active_slot:
        log.info("Slot %s up to date; skipping rebuild.", target_slot)

    cur_theme, cur_size = core.current_gsettings()
    live_matches = cur_theme == target_slot and cur_size == size

    if not rebuilt and live_matches and not args.force:
        drifted = core.check_persistent_layers(target_slot, size)
        if drifted:
            log.info("Reconciling drifted layers: %s", ", ".join(drifted))
            if not core.reconcile_persistent_layers(target_slot, size):
                core.notify(
                    "Dusky Cursor",
                    f"layer reconcile failed (see {core.HOOK_LOG})",
                    "critical",
                    NOTIFY_TAG,
                )
                return 1
        cleanup_legacy_artifacts()
        log.info("Cursor already applied (%s @ %dpx); nothing to do.", target_slot, size)
        print(f"Cursor already current ({core.LOGICAL_THEME} [{target_slot}] @ {size}px)")
        return 0

    if not core.apply_all(target_slot, size, persist=True):
        core.notify(
            "Dusky Cursor",
            f"{target_slot} partially applied (see {core.HOOK_LOG})",
            "critical",
            NOTIFY_TAG,
        )
        return 1

    cleanup_legacy_artifacts()
    print(f"Applied {core.LOGICAL_THEME} [{target_slot}] cursor @ {size}px")
    return 0


def do_restore(args: argparse.Namespace, source_name: str) -> int:
    size = args.size or core.detect_size(prefer_conf=True)
    if not core.theme_is_valid_installed(source_name):
        log.error("Source theme %r missing", source_name)
        core.notify("Dusky Cursor", f"source theme {source_name} missing", "critical", NOTIFY_TAG)
        return 1
    if args.dry_run:
        print(f"would restore {source_name} @ {size}px (Dusky slots left in place)")
        return 0

    log.info("Restoring cursor -> %r @ %dpx", source_name, size)
    if not core.apply_all(source_name, size, persist=True):
        core.notify("Dusky Cursor", f"failed to restore {source_name}", "critical", NOTIFY_TAG)
        return 1
    core.set_conf_values({"THEME": source_name, "SIZE": str(size)})
    core.notify("Dusky Cursor", f"Restored {source_name} ({size}px)", "low", NOTIFY_TAG)
    print(f"Restored {source_name} cursor @ {size}px")
    return 0


PICK_PRESETS: tuple[tuple[str, str], ...] = (
    ("matugen accent", ""),
    ("white", "#ffffff"),
    ("black", "#000000"),
    ("red", "#ff5555"),
    ("orange", "#faba72"),
    ("yellow", "#f8e369"),
    ("green", "#5ff08a"),
    ("cyan", "#5fd8f0"),
    ("blue", "#5f8ff0"),
    ("purple", "#b48cf2"),
    ("pink", "#f06cb0"),
)


def _swatch(hex_color: str) -> str:
    hx = core.valid_hex(hex_color)
    if not hx:
        return "(auto)"
    r, g, b = hex_to_rgb(hx)
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return hx
    return f"\033[48;2;{r};{g};{b}m  \033[0m {hx}"


def pick_one(label: str, current: str, accent: str) -> str:
    """Prompt for one color: preset number, custom #rrggbb, or empty to keep."""
    print(f"\n{label} (current: {_swatch(current)})")
    for i, (name, hx) in enumerate(PICK_PRESETS, 1):
        shown = accent if name == "matugen accent" else hx
        print(f"  {i:2d}. {name:<16} {_swatch(shown)}")
    while True:
        try:
            raw = input(f"Pick 1-{len(PICK_PRESETS)} or type #rrggbb [keep {current}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(130)
        if not raw:
            return current
        if raw.isdigit() and 1 <= int(raw) <= len(PICK_PRESETS):
            name, hx = PICK_PRESETS[int(raw) - 1]
            return accent if name == "matugen accent" else hx
        if hx := core.valid_hex(raw):
            return hx
        print("  Not a preset number or #rrggbb, try again.")


def do_pick(args: argparse.Namespace, source_name: str) -> int:
    if not sys.stdin.isatty():
        log.error("--pick needs an interactive terminal")
        return 2
    pal = load_palette()
    print(f"Interactive Cursor Recolor (Source: {source_name})")
    print("Base is the dark middle fill, border is the light edge.")
    base = pick_one("Base fill", pal.deep_accent, pal.accent)
    border = pick_one("Border outline", pal.outline, pal.accent)
    print(f"\nBase: {_swatch(base)}  Border: {_swatch(border)}")
    if not args.dry_run:
        core.set_conf_values({"THEME": core.LOGICAL_THEME, "BASE": base, "BORDER": border})
    args.base = base
    args.border = border
    args.theme = core.LOGICAL_THEME
    args.rebuild = True
    return do_apply(args, source_name)


def do_reset_colors(args: argparse.Namespace, source_name: str) -> int:
    """Reset color overrides in cursor.conf to follow Matugen and rebuild."""
    drop_aliases = frozenset(
        {
            "DEEP_ACCENT",
            "OUTLINE",
            "BACKGROUND",
            "DUSKY_CURSOR_ACCENT",
            "DUSKY_CURSOR_DEEP_ACCENT",
            "DUSKY_CURSOR_OUTLINE",
            "DUSKY_CURSOR_BACKGROUND",
        }
    )
    if args.dry_run:
        print(f"would reset color overrides in {core.CURSOR_CONF} to 'matugen' and rebuild")
        return 0
    if not core.set_conf_values(
        {
            "THEME": core.LOGICAL_THEME,
            "BORDER": "matugen",
            "BASE": "matugen",
            "ACCENT": "matugen",
            "WATCH_BG": "matugen",
        },
        drop_keys=drop_aliases,
    ):
        return 1
    log.info("Reset color overrides in %s to matugen", core.CURSOR_CONF)
    args.base = args.border = args.accent = args.watch_bg = None
    args.theme = core.LOGICAL_THEME
    args.rebuild = True
    core.notify("Dusky Cursor", "Reset colors to Matugen defaults", "low", NOTIFY_TAG)
    return do_apply(args, source_name)


def do_check(source_name: str) -> int:
    conf_theme, _ = core.load_conf_theme_size()
    theme = conf_theme or core.LOGICAL_THEME
    want_size = core.detect_size(prefer_conf=True)
    cur_theme, cur_size = core.current_gsettings()

    if theme != core.LOGICAL_THEME:
        drifted = core.check_persistent_layers(theme, want_size)
        ok = cur_theme == theme and cur_size == want_size and not drifted
        detail = f"drifted={','.join(drifted)}" if drifted else "all layers synced"
        print(
            f"CHECK {'OK' if ok else 'FAIL'}: stock theme {theme} @ {want_size}px "
            f"(live: theme={cur_theme} size={cur_size}, {detail})"
        )
        return 0 if ok else 1

    src_cursors = _locate_source(source_name)
    if src_cursors is None:
        print(f"CHECK FAIL: source {source_name} missing")
        return 1

    try:
        entries = scan_cursors(src_cursors)
        want = want_fingerprint(load_palette(), source_name, source_meta_digest(entries))
    except (OSError, ValueError) as e:
        print(f"CHECK FAIL: {e}")
        return 1

    active_slot = core.detect_active_slot()
    slot_ok, msg = verify_slot(active_slot, entries, want)
    drifted = core.check_persistent_layers(active_slot, want_size) if active_slot else ["no slot"]
    live_ok = active_slot is not None and cur_theme == active_slot and cur_size == want_size
    ok = slot_ok and live_ok and not drifted

    parts = [msg]
    if not live_ok:
        parts.append(f"live mismatch (gsettings={cur_theme}@{cur_size}, want={active_slot}@{want_size})")
    if drifted:
        parts.append(f"drifted layers: {', '.join(drifted)}")
    print(f"CHECK {'OK' if ok else 'FAIL'}: {'; '.join(parts)}")
    return 0 if ok else 1


def do_status(source_name: str) -> int:
    try:
        pal = load_palette()
        pal_err = None
    except ValueError as e:
        pal = None
        pal_err = str(e)

    conf_theme, conf_size = core.load_conf_theme_size()
    cur_theme, cur_size = core.current_gsettings()
    active_slot = core.detect_active_slot()
    want_size = core.detect_size(prefer_conf=True)
    logical = conf_theme or core.LOGICAL_THEME
    runtime_theme = active_slot if logical == core.LOGICAL_THEME else logical

    print(f"theme:      {logical} (active slot: {active_slot or 'none'}, source: {source_name})")
    print(f"override:   theme={conf_theme or 'Dusky (default)'} size={conf_size or 'auto'} ({core.CURSOR_CONF})")
    if pal is not None:
        print(
            f"palette:    accent={pal.accent} (outline) deep_accent={pal.deep_accent} (fill) "
            f"background={pal.background} ({pal.origin})"
        )
    else:
        print(f"palette:    ERROR ({pal_err})")
    print(f"gsettings:  theme={cur_theme} size={cur_size}")
    print(f"detected:   size={want_size}px  hyprland={'yes' if core.in_hyprland() else 'no'}")

    src_cursors = core.find_source_cursors(source_name)
    if src_cursors is None:
        print(f"source:     MISSING ({source_name} not installed)")
    else:
        print(f"source:     {src_cursors}")
        if pal is not None:
            try:
                entries = scan_cursors(src_cursors)
                ok, msg = verify_slot(
                    active_slot,
                    entries,
                    want_fingerprint(pal, source_name, source_meta_digest(entries)),
                )
                slot_path = core.slot_root(active_slot) if active_slot else core.ICONS_DIR
                print(f"active dir: {slot_path} ({'OK' if ok else 'NEEDS BUILD'}: {msg})")
            except (OSError, ValueError) as e:
                print(f"active dir: source unusable ({e})")

    if runtime_theme:
        drifted = core.check_persistent_layers(runtime_theme, want_size)
        print(f"layers:     {'OK (all synced)' if not drifted else 'DRIFTED: ' + ', '.join(drifted)}")

    fp = read_fingerprint(active_slot) if active_slot else {}
    print(
        f"built:      {fp.get('built_at', 'never')} slot={fp.get('slot', '-')} "
        f"accent={fp.get('accent', '-')} deep_accent={fp.get('deep_accent', '-')} "
        f"outline={fp.get('outline', '-')} watch_bg={fp.get('watch_bg', '-')}"
    )
    print(f"log:        {core.HOOK_LOG}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _size_arg(value: str) -> int:
    if (size := core.as_size(value)) is None:
        raise argparse.ArgumentTypeError(
            f"size must be 1..{core.MAX_CURSOR_SIZE}, got {value!r}"
        )
    return size


def _hex_arg(value: str) -> str:
    if (hx := core.valid_hex(value)) is None:
        raise argparse.ArgumentTypeError(f"color must be #rrggbb, got {value!r}")
    return hx


def _theme_arg(value: str) -> str:
    if not core.THEME_NAME_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"invalid theme name {value!r}")
    return value


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Build + apply the Dusky (Matugen adaptive A/B) cursor theme.",
        epilog="With no action flag, --apply is assumed (matugen post_hook entrypoint).",
    )
    g = p.add_mutually_exclusive_group()
    for name, help_ in (
        ("apply", "rebuild into alternate slot if stale, then apply"),
        ("restore", "revert every layer to the source theme"),
        ("pick", "interactive base/border color picker, then apply"),
        ("reset-colors", "reset color overrides to follow matugen, then rebuild"),
        ("status", "print current state and layer drift, change nothing"),
        ("check", "verify installed slot and all layers (exit 1 if stale/drifted)"),
    ):
        g.add_argument(f"--{name}", dest="action", action="store_const", const=name, help=help_)
    p.set_defaults(action="apply")
    p.add_argument("--rebuild", action="store_true", help="force rebuild into alternate slot")
    p.add_argument("--dry-run", action="store_true", help="print plan without changing anything")
    p.add_argument("--force", action="store_true", help="re-apply even when already current")
    p.add_argument("--size", type=_size_arg, default=None, help="cursor size (default: auto-detect)")
    p.add_argument(
        "--theme",
        type=_theme_arg,
        default=None,
        help="stock theme to apply as-is, no build (default: Dusky)",
    )
    p.add_argument(
        "--base",
        "--fill",
        dest="base",
        type=_hex_arg,
        default=None,
        help="cursor base fill color, #rrggbb (default: deep matugen accent)",
    )
    p.add_argument(
        "--border",
        "--outline",
        dest="border",
        type=_hex_arg,
        default=None,
        help="cursor border color, #rrggbb (default: matugen accent)",
    )
    p.add_argument(
        "--accent",
        type=_hex_arg,
        default=None,
        help="override the matugen accent (border defaults to this)",
    )
    p.add_argument(
        "--watch-bg",
        type=_hex_arg,
        default=None,
        help="spinner background color, #rrggbb (default: matugen background)",
    )
    p.add_argument(
        "--source",
        type=_theme_arg,
        default=None,
        help=f"source theme name (default: $DUSKY_CURSOR_SOURCE or {core.DEFAULT_SOURCE_THEME})",
    )
    p.add_argument("--quiet", "-q", action="store_true", help="errors only on stderr")
    p.add_argument("--verbose", "-v", action="store_true", help="debug output")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    read_only = args.dry_run or args.action in ("status", "check")
    setup_logging(args.quiet, args.verbose, log_file=not read_only)
    if not read_only:
        _install_signal_handlers()

    source_name = (
        args.source
        or os.environ.get("DUSKY_CURSOR_SOURCE", "").strip()
        or core.DEFAULT_SOURCE_THEME
    )
    if not core.THEME_NAME_RE.fullmatch(source_name):
        log.error("Invalid source theme name %r", source_name)
        return 2

    try:
        match args.action:
            case "status":
                return do_status(source_name)
            case "check":
                return do_check(source_name)
            case "restore":
                ctx = contextlib.nullcontext() if args.dry_run else core.exclusive_lock()
                with ctx:
                    return do_restore(args, source_name)
            case "pick":
                ctx = contextlib.nullcontext() if args.dry_run else core.exclusive_lock()
                with ctx:
                    return do_pick(args, source_name)
            case "reset-colors":
                ctx = contextlib.nullcontext() if args.dry_run else core.exclusive_lock()
                with ctx:
                    return do_reset_colors(args, source_name)
            case _:
                ctx = contextlib.nullcontext() if args.dry_run else core.exclusive_lock()
                with ctx:
                    return do_apply(args, source_name)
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
