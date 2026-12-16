"""Command line interface for Dusky Keylogger.

Subcommands:
    daemon      Run the always-on logging daemon (used by systemd)
    stats       Print keystroke statistics for today / week / month / all (detailed terminal table)
    dashboard   Open the live Rich dashboard (matugen, tabs: Overview/Keys/Chars/Transcript/Recent, period 1-4)
    status      Show daemon + database status
    devices     List discovered keyboards (diagnostics)
    events      Print recent key events
    text        Print everything typed as readable text (ephemeral /tmp + markdown, also visible in TUI Transcript tab)
    seed        Generate demo data for testing (clearly labeled)
"""

import argparse
import os
import sys
from typing import Any
lazy import asyncio
lazy import grp
lazy import json
lazy import random
lazy import re
lazy import sqlite3
lazy import subprocess
lazy import tempfile
lazy from datetime import datetime, timedelta
lazy from pathlib import Path

lazy from rich import box, get_console
lazy from rich.console import Console
lazy from rich.table import Table
lazy from rich.text import Text

from . import __version__
lazy from . import keycodes as kc
lazy from .daemon import (
    Daemon,
    default_data_dir,
    get_transcript_dir,
    get_transcript_format,
    load_config,
    resolve_path,
)
lazy from .dashboard_tui import main as dashboard_main
lazy from .listener import KeyListener, KeyPress
lazy from .maintenance import ensure_input_group
lazy from .stats import daily_series, period_range, summarize
lazy from .storage import SCHEMA_VERSION, EventRow, KeyStore, row_from_press


def _safe_cell(value: str) -> str:
    """Escape control characters before a value reaches the terminal."""
    return "".join(
        ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in str(value)
    )


def _get_store(args: argparse.Namespace, *, create: bool = True) -> KeyStore:
    data_dir = getattr(args, "data_dir", None)
    # Resolve via env/default; allow explicit override for testing.
    base = resolve_path(data_dir) if data_dir else default_data_dir()
    if create:
        base.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
    db_path = base / "keys.db"
    store = KeyStore(db_path)
    if not store.path.exists():
        if create:
            store.init_db()
        return store
    # Ensure existing DB has correct restrictive permissions (defense in depth).
    try:
        os.chmod(store.path, 0o600)
    except OSError:
        pass
    # Validate application_id/schema read-only first. This refuses to treat an
    # unrelated SQLite file as a keylogger store and avoids WAL writes.
    version = store.validate_existing()
    if version < SCHEMA_VERSION and create:
        store.init_db()
    return store


def cmd_daemon(args: argparse.Namespace) -> int:
    if os.geteuid() != 0 and grp.getgrnam("input").gr_gid not in {os.getgid(), *os.getgroups()}:
        ensure_input_group()
        get_console().print("Log out/in, then run the foreground daemon again.")
        return 1

    async def _run() -> int:
        daemon = Daemon(data_dir=args.data_dir)
        await daemon.run()
        return 0

    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:
        return 0


def _render_stats(store: KeyStore, period: str, top: int) -> None:
    stats = summarize(store, period, limit_keys=top)
    if period == "all":
        # The all-period bounds are query sentinels; show real history.
        try:
            first, last = store.first_last_ts()
        except (OSError, sqlite3.Error):
            first, last = None, None
        if first is None or last is None:
            range_label = "no recorded events"
        else:
            range_label = (
                f"{datetime.fromtimestamp(first / 1000).strftime('%Y-%m-%d %H:%M')}"
                f" -> {datetime.fromtimestamp(last / 1000).strftime('%Y-%m-%d %H:%M')}"
            )
    else:
        range_label = (
            f"{stats.start.strftime('%Y-%m-%d %H:%M')}"
            f" -> {stats.end.strftime('%Y-%m-%d %H:%M')}"
        )
    get_console().print(
        f"[bold cyan]Dusky Keylogger[/] -- {period} stats ({range_label})"
    )

    table = Table(box=box.SIMPLE_HEAVY)
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")

    rows = [
        ("Total keystrokes", f"{stats.total_keys:,}"),
        ("Printable characters", f"{stats.printable:,}"),
        ("Backspace", f"{stats.backspace:,}"),
        ("Delete", f"{stats.delete:,}"),
        ("Enter", f"{stats.enter:,}"),
        ("Tab", f"{stats.tab:,}"),
        ("Escape", f"{stats.escape:,}"),
        ("Modifiers", f"{stats.modifiers:,}"),
        ("Navigation keys", f"{stats.navigation:,}"),
        ("Function keys", f"{stats.function:,}"),
        ("Other keys", f"{stats.other:,}"),
        ("Active minutes", f"{stats.active_minutes:,}"),
        ("Keys / minute", f"{stats.keys_per_minute:.1f}"),
        ("Words / minute (est.)", f"{stats.words_per_minute:.1f}"),
        ("Backspace ratio", f"{stats.backspace_ratio * 100:.1f}%"),
    ]
    for label, value in rows:
        table.add_row(label, value)
    get_console().print(table)

    if stats.top_keys:
        keys_table = Table(title="Most used keys", box=box.SIMPLE)
        keys_table.add_column("Key", style="bold")
        keys_table.add_column("Count", justify="right")
        for name, count in stats.top_keys:
            keys_table.add_row(Text(_safe_cell(name)), f"{count:,}")
        get_console().print(keys_table)

    if stats.top_chars:
        chars_table = Table(title="Most typed characters", box=box.SIMPLE)
        chars_table.add_column("Char", style="bold")
        chars_table.add_column("Count", justify="right")
        for char, count in stats.top_chars:
            display = char if char != " " else "(space)"
            chars_table.add_row(Text(_safe_cell(display)), f"{count:,}")
        get_console().print(chars_table)

    day_table = Table(title="Daily totals (last 14 days)", box=box.SIMPLE)
    day_table.add_column("Date", style="bold")
    day_table.add_column("Keys", justify="right")
    for day, count in daily_series(store, 14):
        day_table.add_row(day, f"{count:,}")
    get_console().print(day_table)


def cmd_stats(args: argparse.Namespace) -> int:
    store = _get_store(args)
    if args.json:
        stats = summarize(store, args.period, limit_keys=args.top)
        print(
            json.dumps(
                {
                    "period": stats.period,
                    "total_keys": stats.total_keys,
                    "printable": stats.printable,
                    "backspace": stats.backspace,
                    "delete": stats.delete,
                    "enter": stats.enter,
                    "tab": stats.tab,
                    "escape": stats.escape,
                    "modifiers": stats.modifiers,
                    "navigation": stats.navigation,
                    "function": stats.function,
                    "other": stats.other,
                    "active_minutes": stats.active_minutes,
                    "keys_per_minute": round(stats.keys_per_minute, 2),
                    "words_per_minute": round(stats.words_per_minute, 2),
                    "backspace_ratio": round(stats.backspace_ratio, 4),
                    "top_keys": stats.top_keys,
                    "top_chars": stats.top_chars,
                },
                indent=2,
            )
        )
        return 0
    _render_stats(store, args.period, args.top)
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    store = _get_store(args)
    dashboard_main(store.path)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    # Status must be diagnostic only: do not create a database or migrate
    # anything just to answer "what is here?".
    store = _get_store(args, create=False)
    db_path = store.path
    exists = db_path.exists()
    try:
        total = store.total() if exists else 0
    except (OSError, sqlite3.Error):
        total = 0
    try:
        first, last = store.first_last_ts() if exists else (None, None)
    except (OSError, sqlite3.Error):
        first, last = None, None

    cfg = load_config()
    tdir = get_transcript_dir(cfg)
    tformat = get_transcript_format(cfg)

    get_console().print("[bold cyan]Dusky Keylogger -- status[/]")
    status = Table(box=box.SIMPLE_HEAVY)
    status.add_column("Item", style="bold")
    status.add_column("Value")
    status.add_row("Version", __version__)
    db_cell = Text(_safe_cell(str(db_path)))
    if not exists:
        db_cell.append("  (not created yet)", style="dim")
    status.add_row("Database (persistent)", db_cell)
    status.add_row("Total events (persistent)", f"{total:,}")
    status.add_row(
        "Persistent collection",
        Text("enabled")
        if cfg["persistent_enabled"]
        else Text("disabled", style="yellow"),
    )
    status.add_row(
        "Transcript generation",
        Text("enabled")
        if cfg["ephemeral_enabled"]
        else Text("disabled", style="yellow"),
    )
    tdir_cell = Text(_safe_cell(str(tdir)))
    tdir_cell.append(
        "  (often cleared on reboot; change via config/env)", style="dim"
    )
    status.add_row("Transcript dir (ephemeral)", tdir_cell)
    status.add_row("Transcript format", Text(_safe_cell(tformat)))
    if first is not None and last is not None:
        status.add_row(
            "First event",
            datetime.fromtimestamp(first / 1000).strftime("%Y-%m-%d %H:%M:%S"),
        )
        status.add_row(
            "Last event",
            datetime.fromtimestamp(last / 1000).strftime("%Y-%m-%d %H:%M:%S"),
        )
    get_console().print(status)

    try:
        active_proc = subprocess.run(
            ["systemctl", "is-active", "dusky_keylogger"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        enabled_proc = subprocess.run(
            ["systemctl", "is-enabled", "dusky_keylogger"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        active = active_proc.stdout.strip() or active_proc.stderr.strip() or "unknown"
        enabled = enabled_proc.stdout.strip() or enabled_proc.stderr.strip() or "unknown"
        get_console().print(f"Service: [bold]{active}[/] (enabled: {enabled})")
    except OSError:
        get_console().print("[yellow]Service: systemctl unavailable[/]")
    return 0


def cmd_devices(_args: argparse.Namespace) -> int:
    listener = KeyListener()
    devices = listener._find_keyboards()
    if not devices:
        get_console().print("[yellow]No keyboards found.[/]")
        return 1
    table = Table(title="Discovered keyboards", box=box.SIMPLE_HEAVY)
    table.add_column("Device", style="bold")
    table.add_column("Path")
    try:
        for device in devices:
            table.add_row(Text(_safe_cell(device.name)), Text(_safe_cell(device.path)))
    finally:
        for device in devices:
            try:
                device.close()
            except OSError:
                pass
    get_console().print(table)
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    store = _get_store(args)
    rows = store.recent(args.limit)
    if not rows:
        get_console().print("[yellow]No events recorded yet.[/]")
        return 0
    table = Table(title=f"Recent {len(rows)} events", box=box.SIMPLE_HEAVY)
    for col in ("Time", "Key", "Char", "Kind", "Device"):
        table.add_column(col)
    for row in rows:
        dt = datetime.fromtimestamp(row.ts_ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
        table.add_row(
            dt,
            Text(_safe_cell(row.key_name)),
            Text(_safe_cell(row.char or "")),
            Text(_safe_cell(row.kind)),
            Text(_safe_cell(row.device)),
        )
    get_console().print(table)
    return 0


def _resolve_transcript_path(
    args: argparse.Namespace, period: str, fmt: str, config: dict | None = None
) -> Path:
    """Resolve transcript output path respecting CLI > env > config > /tmp.

    Never hardcodes a username; uses $HOME expansion and Path.home().
    Auto-creates the parent if needed (caller). Returns absolute Path.
    """
    # Explicit --out always wins
    if getattr(args, "out", None):
        p = Path(args.out).expanduser()
        if not p.is_absolute():
            p = Path.cwd() / p
        return p
    # --transcript-dir explicit CLI override (if present)
    cli_tdir = getattr(args, "transcript_dir", None)
    if cli_tdir:
        base = resolve_path(cli_tdir)
    else:
        # config + env (load_config already folds env)
        cfg = config if config is not None else load_config()
        base = get_transcript_dir(cfg)
    # Normalize extension by format
    ext = ".md" if fmt == "markdown" else ".txt"
    day = datetime.now().strftime("%Y-%m-%d")
    # Sanitize period (already validated)
    filename = f"dusky-typed-{period}-{day}-{os.getuid()}{ext}"
    return base / filename


def _iter_transcript_parts(
    store: KeyStore,
    start: datetime,
    end: datetime,
    *,
    conn: Any = None,
):
    """Yield the rendered transcript incrementally, one event at a time."""
    if hasattr(store, "iter_transcript"):
        for _ts_ms, kind, char in store.iter_transcript(start, end, conn=conn):
            if kind == kc.KIND_PRINTABLE and char:
                yield char
            elif kind == kc.KIND_BACKSPACE:
                yield "\u232b"  # ⌫
            elif kind == kc.KIND_DELETE:
                yield "⌦"
            elif kind == kc.KIND_ENTER:
                yield "\n"
            elif kind == kc.KIND_TAB:
                yield "\t"
        return
    for row in store.iter_between(start, end):
        if row.kind == kc.KIND_PRINTABLE and row.char:
            yield row.char
        elif row.kind == kc.KIND_BACKSPACE:
            yield "\u232b"  # ⌫
        elif row.kind == kc.KIND_DELETE:
            yield "⌦"
        elif row.kind == kc.KIND_ENTER:
            yield "\n"
        elif row.kind == kc.KIND_TAB:
            yield "\t"


def _scan_transcript(
    store: KeyStore,
    start: datetime,
    end: datetime,
    *,
    conn: Any = None,
) -> tuple[int, int]:
    """Return (character count, longest backtick run) without buffering."""
    chars = 0
    longest = 0
    run = 0
    for part in _iter_transcript_parts(store, start, end, conn=conn):
        chars += len(part)
        if "`" in part:
            for ch in part:
                if ch == "`":
                    run += 1
                    longest = max(longest, run)
                else:
                    run = 0
        else:
            run = 0
    return chars, longest


def _copy_transcript(
    store: KeyStore,
    start: datetime,
    end: datetime,
    fh: Any,
    *,
    conn: Any = None,
) -> int:
    """Stream transcript parts into an open text file, returning char count."""
    chars = 0
    for part in _iter_transcript_parts(store, start, end, conn=conn):
        fh.write(part)
        chars += len(part)
    return chars


def _markdown_header_and_fence(
    char_count: int,
    period: str,
    start: datetime,
    end: datetime,
    db_path: Path | None = None,
    longest_backtick_run: int = 0,
) -> tuple[str, str]:
    """Return (metadata header + opening fence, closing fence)."""
    db_note = str(db_path) if db_path else "the configured data_dir/keys.db"
    fence = "`" * max(3, longest_backtick_run + 1)
    header = (
        f"# Dusky Keylogger — Transcript\n\n"
        f"- **Period:** `{period}`  \n"
        f"- **Range:** `{start.strftime('%Y-%m-%d %H:%M')}` → `{end.strftime('%Y-%m-%d %H:%M')}`  \n"
        f"- **Generated:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`  \n"
        f"- **Characters:** `{char_count:,}`  \n"
        f"- **Note:** Backspace rendered as `⌫`, Delete as `⌦`, Enter as newline, Tab as tab.  \n"
        f"  Default exports live in `/tmp`; custom directories may persist.  \n"
        f"  Source events and characters stay in `{db_note}` until you delete them.\n\n"
        f"---\n\n"
        f"{fence}text\n"
    )
    return header, fence


def _format_markdown(
    text: str, period: str, start: datetime, end: datetime, db_path: Path | None = None
) -> str:
    """Wrap an in-memory transcript in markdown (kept for small callers/tests)."""
    longest = max((len(m.group()) for m in re.finditer(r"`+", text)), default=0)
    header, fence = _markdown_header_and_fence(
        len(text), period, start, end, db_path, longest_backtick_run=longest
    )
    return header + text + "\n" + fence + "\n"


def cmd_text(args: argparse.Namespace) -> int:
    """Stitch everything typed in a period into readable text / markdown.

    Read-only: derives the transcript from the event store and writes it
    to a configured directory (default /tmp). The source event rows and
    recorded characters remain in the persistent database until deleted.

    The output directory is configurable via:
      1. --out / --transcript-dir CLI flags (highest priority)
      2. env DUSKY_TRANSCRIPT_DIR
      3. config.json "transcript_dir"
      4. default "/tmp"
    Similarly format via --format / env DUSKY_TRANSCRIPT_FORMAT / config.
    The directory is auto-created on first use (fresh install).
    """
    cfg = load_config()
    if not cfg["ephemeral_enabled"] and not getattr(args, "out", None):
        get_console().print("Transcript generation is disabled; use --out to export explicitly.")
        return 0
    store = _get_store(args)
    try:
        start, end = period_range(args.period)
    except ValueError as exc:
        get_console().print(f"[red]Invalid period: {exc}[/]")
        return 2

    # Resolve format: CLI > env > config
    cli_fmt = getattr(args, "format", None)
    if cli_fmt:
        fmt = "markdown" if str(cli_fmt).lower() in {"markdown", "md"} else "text"
    else:
        fmt = get_transcript_format(cfg)

    # The "all" sentinel (1970 → 9999) is a query bound, not a user-facing
    # range. Show the real first/last event times when they exist.
    report_start, report_end = start, end
    if args.period == "all":
        try:
            first, last = store.first_last_ts()
        except (OSError, sqlite3.Error):
            first, last = None, None
        if first is not None and last is not None:
            report_start = datetime.fromtimestamp(first / 1000)
            report_end = datetime.fromtimestamp(last / 1000)

    out_path = _resolve_transcript_path(args, args.period, fmt, cfg)
    tmp_path: Path | None = None
    try:
        # Auto-create transcript dir for fresh installs; don't chmod the system
        # tmp root itself, only the file (and leaf dir if we created it).
        out_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700, parent_mode=0o700)
        # Stream into a 0600 temp file in the same directory, then atomically
        # replace the destination. This never follows a pre-planted symlink and
        # leaves the old export intact if the store fails mid-write.
        fd, tmp_name = tempfile.mkstemp(
            dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            if fmt == "markdown":
                # Pin a single WAL read snapshot so the backtick/char scan and
                # body stream see the exact same rows even under active typing.
                with store.read_snapshot() as snap_conn:
                    chars, longest = _scan_transcript(
                        store, start, end, conn=snap_conn
                    )
                    header, fence = _markdown_header_and_fence(
                        chars,
                        args.period,
                        report_start,
                        report_end,
                        db_path=store.path,
                        longest_backtick_run=longest,
                    )
                    fh.write(header)
                    written = _copy_transcript(store, start, end, fh, conn=snap_conn)
                    fh.write("\n" + fence + "\n")
            else:
                written = _copy_transcript(store, start, end, fh)
        os.replace(tmp_path, out_path)
        tmp_path = None
    except OSError as exc:
        get_console().print(f"[red]Could not write transcript to {out_path}: {exc}[/]")
        return 1
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
    Console(stderr=True).print(
        f"Typed transcript ({args.period}, {fmt}) — {written:,} chars → {out_path}",
        markup=False,
    )
    # Echo the exact bytes written so `dusky text ... | ...` remains useful.
    try:
        with out_path.open("r", encoding="utf-8") as fh:
            while chunk := fh.read(64 * 1024):
                sys.stdout.write(chunk)
        sys.stdout.flush()
    except BrokenPipeError:
        # Downstream closed the pipe (e.g. `| head`); not an error.
        pass
    return 0


def _synthetic_press(keycode: int, ts_us: int) -> KeyPress:
    return KeyPress(
        keycode=keycode,
        key_name=kc.key_name(keycode),
        char=kc.char_for(keycode, False, False),
        kind=kc.classify_key(keycode),
        device="Test Keyboard",
        ts_us=ts_us,
    )


def cmd_seed(args: argparse.Namespace) -> int:
    if args.days < 1 or args.days > 365:
        get_console().print("[red]--days must be between 1 and 365[/]")
        return 2
    store = _get_store(args)
    store.init_db()
    now = datetime.now()
    random.seed(args.seed)
    keys_pool = [
        (kc.KEY_A, 8),
        (kc.KEY_B, 2),
        (kc.KEY_LEFTSHIFT, 6),
        (kc.KEY_BACKSPACE, 3),
        (kc.KEY_SPACE, 7),
        (kc.KEY_ENTER, 2),
        (kc.KEY_LEFTCTRL, 4),
        (kc.KEY_TAB, 1),
        (kc.KEY_COMMA, 2),
        (kc.KEY_DELETE, 1),
        (kc.KEY_HOME, 1),
        (kc.KEY_ESC, 1),
        (kc.KEY_CAPSLOCK, 1),
        (kc.KEY_LEFTMETA, 2),
        (kc.KEY_F11, 1),
        (kc.KEY_KP5, 1),
    ]
    weights = [w for _, w in keys_pool]
    codes = [c for c, _ in keys_pool]
    rows: list[EventRow] = []
    for day_offset in range(args.days):
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=day_offset
        )
        # Never seed events in the future: today is capped at "now", older
        # days keep a realistic 16-hour waking window.
        if day_offset == 0:
            max_offset_us = max(0, int((now - day_start).total_seconds() * 1_000_000))
        else:
            max_offset_us = 16 * 3600 * 1_000_000
        events_today = random.randint(200, 1200)
        for _ in range(events_today):
            ts = day_start + timedelta(microseconds=random.randint(0, max_offset_us))
            keycode = random.choices(codes, weights=weights)[0]
            ts_us = int(ts.timestamp() * 1_000_000)
            press = _synthetic_press(keycode, ts_us)
            rows.append(row_from_press(press))
    # Insert in chunks to avoid huge single transaction for large --days.
    inserted = 0
    CHUNK = 2000
    for i in range(0, len(rows), CHUNK):
        inserted += store.insert_many(rows[i : i + CHUNK])
    get_console().print(
        f"[green]Seeded {inserted:,} demo events across {args.days} day(s).[/]\n"
        f"[dim]These are synthetic test records. Remove them with: "
        f"rm {store.path}[/]"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dusky",
        description="Dusky Keylogger -- always-on keystroke statistics daemon",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="Run the logging daemon (foreground)")
    p_daemon.add_argument("--data-dir", default=None, help="Override data directory")
    p_daemon.set_defaults(func=cmd_daemon)

    p_stats = sub.add_parser("stats", help="Print statistics")
    p_stats.add_argument(
        "--period", choices=["today", "week", "month", "all"], default="today"
    )
    p_stats.add_argument("--top", type=int, default=12, help="Top N keys/chars")
    p_stats.add_argument("--json", action="store_true", help="Machine-readable output")
    p_stats.add_argument("--data-dir", default=None)
    p_stats.set_defaults(func=cmd_stats)

    p_dash = sub.add_parser(
        "dashboard", help="Open the live Rich dashboard (matugen, tabs, detailed stats + transcript)"
    )
    p_dash.add_argument("--data-dir", default=None)
    p_dash.set_defaults(func=cmd_dashboard)

    p_status = sub.add_parser("status", help="Show daemon and database status")
    p_status.add_argument("--data-dir", default=None)
    p_status.set_defaults(func=cmd_status)

    p_dev = sub.add_parser("devices", help="List discovered keyboard devices")
    p_dev.set_defaults(func=cmd_devices)

    p_events = sub.add_parser("events", help="Print recent key events")
    p_events.add_argument("--limit", type=int, default=25)
    p_events.add_argument("--data-dir", default=None)
    p_events.set_defaults(func=cmd_events)

    p_text = sub.add_parser(
        "text",
        help="Print everything typed as readable text (ephemeral /tmp, persistent stats stay in DB)",
    )
    p_text.add_argument(
        "--period", choices=["today", "week", "month", "all"], default="today"
    )
    p_text.add_argument(
        "--out",
        default=None,
        help="Output path (default $DUSKY_TRANSCRIPT_DIR or config transcript_dir or /tmp/dusky-typed-<period>-<date>-<uid>.[txt|md])",
    )
    p_text.add_argument(
        "--transcript-dir",
        default=None,
        help="Override ephemeral directory (default from config/env, fallback /tmp)",
    )
    p_text.add_argument(
        "--format",
        choices=["text", "markdown", "md"],
        default=None,
        help="Output format; text = raw, markdown = header + code fence (default from config)",
    )
    p_text.add_argument("--data-dir", default=None)
    p_text.set_defaults(func=cmd_text)
    # Alias: export = text
    p_export = sub.add_parser("export", help="Alias for 'text' (supports --format markdown)")
    p_export.add_argument(
        "--period", choices=["today", "week", "month", "all"], default="today"
    )
    p_export.add_argument("--out", default=None, help="Output path")
    p_export.add_argument("--transcript-dir", default=None, help="Override ephemeral directory")
    p_export.add_argument(
        "--format", choices=["text", "markdown", "md"], default=None, help="Output format"
    )
    p_export.add_argument("--data-dir", default=None)
    p_export.set_defaults(func=cmd_text)

    p_seed = sub.add_parser("seed", help="Generate demo data (testing only)")
    p_seed.add_argument("--days", type=int, default=14)
    p_seed.add_argument("--seed", type=int, default=42)
    p_seed.add_argument("--data-dir", default=None)
    p_seed.set_defaults(func=cmd_seed)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
