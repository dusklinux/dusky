#!/usr/bin/env python3
"""
Dusky Scripts Finder

Required:
    Python 3.15+, fzf 0.75+, Bash

Optional:
    bat        Syntax-highlighted source previews
    wl-copy    Wayland clipboard (wl-clipboard)
    nvim       Edit action
    yazi       Reveal action

Theme:
    $XDG_CONFIG_HOME/matugen/generated/dusky_tui.json (falls back to built-in dark palette)

History:
    $XDG_CONFIG_HOME/dusky/settings/scripts_fzf/state.json

Preview layout (orientation, percentage, visibility):
    $XDG_CONFIG_HOME/dusky/settings/scripts_fzf/preview_layout

Browser:
    Enter          Open action menu
    Alt-R          Run and copy path
    Alt-T          Put run command in prompt
    Alt-C          Copy path
    Alt-B          Copy path and put command in prompt
    Alt-E          Edit in Neovim
    Alt-Y          Reveal in Yazi
    Ctrl-P         Toggle preview
    Alt-F          Show the full script (resets on focus change)
    Alt-W          Toggle preview word wrap
    Ctrl-S         Toggle fzf relevance sort vs. usage-first order
    Alt-Arrows     Resize preview by 5% along its current axis
    Alt-H/J/K/L    Move preview left / down / up / right
    Mouse drag     Resize the preview using its border
    Page Up/Down   Scroll preview
    Shift-Up/Down  Scroll preview one line
    Esc / Ctrl-C   Cancel

Descriptions:
    Write the description as the first comment block after the shebang.
    Decorative divider bars and leading linter directives are skipped.
    A blank line, blank comment, or closing divider ends the block.
    An explicit # Description: header takes priority over other header comments.
    Python encoding declarations are skipped; module docstrings also work.
    Source rendering starts with 500 lines; press Alt-F to load the full script.

Actions menu:
    Enter          Perform selected action
    Alt-R/T/C/B/E/Y  Immediate shortcut
    Esc            Return to script browser (preserving query)
    Ctrl-C         Cancel
"""

from __future__ import annotations

lazy import argparse
lazy import ast
lazy import fcntl
lazy import io
lazy from inspect import cleandoc
lazy import json
import os
lazy from pathlib import Path
import re
lazy import shlex
lazy import shutil
import stat
import subprocess
import sys
lazy import tempfile
lazy import time
lazy import tokenize


THEME_KEYS = ("bg", "fg", "accent", "error", "warning", "success", "muted")

DEFAULT_THEME: dict[str, str] = {
    "bg": "#1a1b26",
    "fg": "#c0caf5",
    "accent": "#7aa2f7",
    "error": "#f7768e",
    "warning": "#e0af68",
    "success": "#9ece6a",
    "muted": "#414868",
}

ACTIONS: tuple[tuple[str, str, str], ...] = (
    ("run", "alt-r", "1. 󰜎 Run & copy path (Default)"),
    ("type", "alt-t", "2.  Type in terminal (don't run)"),
    ("copy", "alt-c", "3.  Copy to clipboard"),
    ("copy_type", "alt-b", "4. 󰆧 Copy & type in terminal"),
    ("edit", "alt-e", "5.  Edit in Neovim"),
    ("reveal", "alt-y", "6. 󰉋 Reveal in Yazi"),
)

ACTION_BY_KEY: dict[str, str] = {
    key: action_id for action_id, key, _ in ACTIONS
}

SKIP_DIRS = frozenset({".git", "__pycache__"})
DESCRIPTION_BYTES = 64 * 1024
PREVIEW_LINES = 500

# Same directory-group palette as the Git file browser.
DIR_PALETTE = (111, 176, 215, 114, 221, 116, 211, 147, 180, 152, 182, 186)
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"

CODING_RE = re.compile(r"^#.*?coding[:=]\s*[-\w.]+")
EXPLICIT_DESC_RE = re.compile(r"^#\s*Description:\s*(.*)", re.IGNORECASE)
DECORATIVE_COMMENT_RE = re.compile(r"^#\s*[=\-*#~_─━═┄┅┈┉]{3,}\s*$")
DIRECTIVE_COMMENT_RE = re.compile(
    r"^#\s*(?:shellcheck\b|ruff:|type:|mypy:|pyright:|pylint:|flake8:|fmt:|noqa\b|pragma:|isort:)",
    re.IGNORECASE,
)

BROWSER_FOOTER = (
    " Enter: actions · Alt-R/T/C/B/E/Y: quick · Ctrl-P: preview · "
    "Alt-F: full · Alt-HJKL/Arrows: layout · Alt-W: wrap · Ctrl-S: sort "
)
ACTION_FOOTER = " Enter: run · Esc: back · Ctrl-C: quit "

# fzf runs this in its Bash transform process without spawning Python.
# Session state is private to one invocation; synchronous transforms keep order.
PREVIEW_LAYOUT_TRANSFORM = r"""
if [[ $layout_action == select || $layout_action == full ]] && ((${FZF_MATCH_COUNT:-0} == 0 )); then
    exit 0
fi
layout_io_error=0
if IFS=' ' read -r edge percent visibility < "$DUSKY_SCRIPTS_LAYOUT"; then
    case $edge in
        left|right) pane=${FZF_PREVIEW_COLUMNS:-0}; span=${FZF_COLUMNS:-0}; chrome=4 ;;
        up|down)    pane=${FZF_PREVIEW_LINES:-0}; span=${FZF_LINES:-0}; chrome=2 ;;
        *)          pane=0; span=0; chrome=0 ;;
    esac
    if (( pane > 0 && span > 0 )); then
        # Rounded preview borders occupy four columns or two rows. FZF_COLUMNS
        # and FZF_LINES already exclude the outer frame. Allow one rounding cell;
        # a larger difference means mouse dragging or terminal size changed it.
        actual=$((pane + chrome))
        expected=$((span * percent / 100))
        if (( actual < expected || actual > expected + 1 )); then
            percent=$(((actual * 100 + span / 2) / span))
        fi
    fi
    current_percent=$percent
    if [[ $layout_action == move ]]; then
        edge=$layout_direction
        visibility=visible
    elif [[ $layout_action == resize ]]; then
        (( pane > 0 )) || exit 0
        case "$edge:$layout_direction" in
            right:left|left:right|up:down|down:up) delta=5 ;;
            right:right|left:left|up:up|down:down) delta=-5 ;;
            *) exit 0 ;;
        esac
        percent=$((percent + delta))
    fi
    (( percent < 10 )) && percent=10
    (( percent > 90 )) && percent=90
    [[ $layout_action == resize && $percent == "$current_percent" ]] && exit 0
    case $layout_action in
        toggle) [[ $visibility == hidden ]] && visibility=visible || visibility=hidden ;;
        full)   visibility=visible ;;
    esac
    printf '%s %s %s\n' "$edge" "$percent" "$visibility" > "$DUSKY_SCRIPTS_LAYOUT" || layout_io_error=1
else
    layout_io_error=1
fi
case $layout_action in
    select)
        printf 'print(%s)+accept' "$layout_key"
        ;;
    abort)
        printf 'abort'
        ;;
    toggle)
        (( layout_io_error )) && { printf 'bell'; exit 0; }
        printf 'toggle-preview'
        ;;
    full)
        printf '%s' "$DUSKY_SCRIPTS_EXPAND"
        ;;
    move|resize)
        (( layout_io_error )) && { printf 'bell'; exit 0; }
        printf 'show-preview+change-preview-window(%s,%s%%,nohidden)' "$edge" "$percent"
        ;;
esac
"""


class FinderError(Exception):
    """An error suitable for display without a traceback."""


class AppPaths:
    """Runtime-resolved configuration and state paths."""

    __slots__ = (
        "home",
        "default_root",
        "theme_file",
        "state_dir",
        "state_file",
        "lock_file",
        "layout_file",
    )

    def __init__(self) -> None:
        self.home = Path.home()
        xdg = os.environ.get("XDG_CONFIG_HOME", "")
        config_home = Path(xdg) if xdg and os.path.isabs(xdg) else self.home / ".config"
        self.default_root = self.home / "user_scripts"
        self.theme_file = config_home / "matugen/generated/dusky_tui.json"
        self.state_dir = config_home / "dusky/settings/scripts_fzf"
        self.state_file = self.state_dir / "state.json"
        self.lock_file = self.state_dir / "state.lock"
        self.layout_file = self.state_dir / "preview_layout"


def warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def require(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise FinderError(f"Required command not found: {name}")
    return executable


def visible(text: str) -> str:
    """Escape control characters for display without altering real paths."""
    return "".join(
        character if character.isprintable() else ascii(character)[1:-1]
        for character in text
    )


def ansi(color: str) -> str:
    red = int(color[1:3], 16)
    green = int(color[3:5], 16)
    blue = int(color[5:7], 16)
    return f"\033[38;2;{red};{green};{blue}m"


def load_theme(theme_file: Path) -> dict[str, str]:
    try:
        data = json.loads(theme_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(DEFAULT_THEME)
    except (OSError, UnicodeError, ValueError) as exc:
        warn(f"Cannot load theme {theme_file}: {exc}; using built-in palette")
        return dict(DEFAULT_THEME)

    if not isinstance(data, dict):
        warn(f"{theme_file}: expected a JSON object; using built-in palette")
        return dict(DEFAULT_THEME)

    theme: dict[str, str] = {}
    for key in THEME_KEYS:
        value = data.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            warn(
                f"{theme_file}: {key!r} must contain a #RRGGBB color; "
                "using built-in palette"
            )
            return dict(DEFAULT_THEME)
        theme[key] = value

    return theme


def fzf_colors(theme: dict[str, str]) -> str:
    entries = (
        "dark",
        f"bg:{theme['bg']}",
        f"bg+:{theme['muted']}",
        f"fg:{theme['fg']}",
        f"fg+:{theme['fg']}",
        f"hl:{theme['warning']}:bold:underline",
        f"hl+:{theme['warning']}:bold:underline",
        f"query:{theme['fg']}",
        f"ghost:{theme['fg']}:dim",
        f"header:{theme['accent']}",
        f"footer:{theme['fg']}:dim",
        f"info:{theme['warning']}",
        f"prompt:{theme['accent']}",
        f"pointer:{theme['success']}",
        f"marker:{theme['success']}",
        f"spinner:{theme['warning']}",
        f"border:{theme['muted']}",
        f"label:{theme['accent']}",
        f"gutter:{theme['bg']}",
        f"separator:{theme['muted']}",
        f"scrollbar:{theme['muted']}",
        f"input-bg:{theme['bg']}",
        f"input-border:{theme['muted']}",
        f"list-bg:{theme['bg']}",
        f"list-border:{theme['muted']}",
        f"header-bg:{theme['bg']}",
        f"header-border:{theme['muted']}",
        f"footer-bg:{theme['bg']}",
        f"footer-border:{theme['muted']}",
        f"footer-label:{theme['accent']}",
        f"preview-bg:{theme['bg']}",
        f"preview-fg:{theme['fg']}",
        f"preview-border:{theme['muted']}",
        f"preview-label:{theme['accent']}",
        f"preview-scrollbar:{theme['muted']}",
    )
    return ",".join(entries)


def read_history(state_file: Path) -> dict[str, tuple[int, int]]:
    if not state_file.exists():
        return {}

    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise FinderError(f"Cannot read history {state_file}: {exc}") from exc

    if not isinstance(data, dict):
        raise FinderError(f"{state_file}: expected a JSON object")

    history: dict[str, tuple[int, int]] = {}
    for path, raw in data.items():
        if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
            raise FinderError(f"{state_file}: invalid history path")

        if type(raw) is int and raw >= 0:
            history[path] = (raw, 0)
            continue

        if isinstance(raw, dict):
            count = raw.get("count")
            last_used = raw.get("last_used", 0)
            if (
                type(count) is int
                and count >= 0
                and type(last_used) is int
                and last_used >= 0
            ):
                history[path] = (count, last_used)
                continue

        raise FinderError(f"{state_file}: invalid history entry")

    return history


def record_use(path: str, root: Path, paths: AppPaths) -> None:
    """Merge a frequency/recency increment under a lock, then replace atomically."""
    temporary: str | None = None

    try:
        paths.state_dir.mkdir(parents=True, exist_ok=True)
        root_str = os.path.normpath(os.fspath(root))
        root_prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep

        with paths.lock_file.open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)

            # Reread after locking to preserve concurrent updates from other terminals.
            history = read_history(paths.state_file)
            pruned = {
                old_path: entry
                for old_path, entry in history.items()
                if not old_path.startswith(root_prefix) or os.path.isfile(old_path)
            }
            prev_count, _ = pruned.get(path, (0, 0))
            pruned[path] = (prev_count + 1, int(time.time()))

            payload = {
                stored_path: {"count": count, "last_used": last_used}
                for stored_path, (count, last_used) in pruned.items()
            }

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=paths.state_dir,
                prefix=".state-",
                delete=False,
            ) as output:
                temporary = output.name
                json.dump(payload, output, ensure_ascii=True, sort_keys=True)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())

            os.replace(temporary, paths.state_file)
            temporary = None

    except (FinderError, OSError, ValueError) as exc:
        warn(f"Could not update usage history: {exc}")

    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def read_preview_layout(path: Path) -> tuple[str, int, str]:
    edge, percentage, visibility = path.read_text(encoding="ascii").split()
    percent = int(percentage)
    if (
        edge not in {"left", "right", "up", "down"}
        or not 10 <= percent <= 90
        or visibility not in {"visible", "hidden"}
    ):
        raise ValueError("expected: left/right/up/down, 10–90, visible/hidden")
    return edge, percent, visibility


def save_preview_layout(session_layout: Path, paths: AppPaths) -> None:
    temporary: str | None = None
    try:
        edge, percent, visibility = read_preview_layout(session_layout)
        paths.state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="ascii",
            dir=paths.state_dir,
            prefix=".preview-layout-",
            delete=False,
        ) as output:
            temporary = output.name
            output.write(f"{edge} {percent} {visibility}\n")
        # Concurrent pickers keep private session files; last closed picker wins.
        os.replace(temporary, paths.layout_file)
        temporary = None
    except (OSError, ValueError) as exc:
        warn(f"Could not save preview layout: {exc}")
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def discover(root: Path) -> list[str]:
    if not root.is_dir():
        raise FinderError(f"Scripts directory does not exist: {root}")

    root_str = os.fspath(root)
    stack = [root_str]
    files: list[str] = []

    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        # Hidden directories are traversed except SKIP_DIRS.
                        # Directory symlinks are never followed, preventing cycles.
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name not in SKIP_DIRS:
                                stack.append(entry.path)
                            continue

                        if (
                            entry.name.endswith((".sh", ".py"))
                            and entry.is_file(follow_symlinks=True)
                        ):
                            files.append(entry.path)
                    except OSError as exc:
                        warn(f"Skipping {entry.path}: {exc}")
        except OSError as exc:
            if current == root_str:
                raise FinderError(f"Cannot scan {root}: {exc}") from exc
            warn(f"Cannot scan {current}: {exc}")

    if not files:
        raise FinderError(f"No .sh or .py files found in {root}")

    return files


def home_path(path: str, home: Path) -> str:
    """Return an unquoted home-relative path for display."""
    relative = os.path.relpath(path, home)
    if relative == ".":
        return "~"
    if relative != ".." and not relative.startswith("../"):
        return "~/" + relative
    return path


def quoted_path(path: str, home: Path) -> str:
    """Return a shell-quoted path suitable for the Zsh prompt."""
    relative = os.path.relpath(path, home)
    if relative == ".":
        return "~"
    if relative != ".." and not relative.startswith("../"):
        # Keep ~/ unquoted so Zsh expands it cleanly.
        return "~/" + shlex.quote(relative)
    return shlex.quote(path)


def run_fzf(
    payload: bytes,
    options: list[str],
    theme: dict[str, str],
    *,
    fzf_bin: str,
    extra_environment: dict[str, str] | None = None,
) -> list[bytes] | None:
    environment = os.environ.copy()
    environment["FZF_DEFAULT_OPTS"] = ""
    environment["FZF_DEFAULT_OPTS_FILE"] = ""
    environment["BASH_ENV"] = ""

    if extra_environment:
        environment.update(extra_environment)

    command = [
        fzf_bin,
        "--read0",
        "--print0",
        "--ansi",
        "--no-multi",
        "--cycle",
        "--layout=reverse",
        "--delimiter=\t",
        "--nth=1",
        "--accept-nth={n}",
        "--tabstop=1",
        "--prompt=❯ ",
        "--pointer=❯ ",
        *options,
        # Applied after --style presets so theme overrides (including gutter) win.
        "--color=" + fzf_colors(theme),
    ]

    result = subprocess.run(
        command,
        input=payload,
        stdout=subprocess.PIPE,
        env=environment,
        check=False,
    )

    if result.returncode in (1, 130, -2):
        return None
    if result.returncode != 0:
        raise FinderError(f"fzf exited with status {result.returncode}")

    if not result.stdout.endswith(b"\0"):
        raise FinderError("fzf returned an invalid selection")

    return result.stdout[:-1].split(b"\0")


def build_script_rows(
    files: list[str],
    relative_paths: dict[str, str],
    history: dict[str, tuple[int, int]],
    theme: dict[str, str],
) -> bytes:
    accent = ansi(theme["accent"])
    warning = ansi(theme["warning"])

    groups = sorted({
        os.sep.join(relative.split(os.sep)[:-1][:2])
        for relative in relative_paths.values()
    })
    directory_colors = {
        group: f"\033[38;5;{DIR_PALETTE[index % len(DIR_PALETTE)]}m"
        for index, group in enumerate(groups)
    }

    rows: list[str] = []
    for path in files:
        relative = relative_paths[path]
        directory, filename = os.path.split(relative)
        parts = directory.split(os.sep) if directory else []
        group = os.sep.join(parts[:2])
        prefix = visible(group) + "/" if group else ""
        if len(parts) > 2:
            prefix += DIM + visible(os.sep.join(parts[2:])) + "/"

        label = (
            f"{directory_colors[group]}{prefix}{RESET}"
            f"{BOLD}{accent}{visible(filename)}{RESET}"
        )

        count, _ = history.get(path, (0, 0))
        if count:
            # Place badge in field 2 (outside --nth=1) so it never pollutes search.
            label += f"\t {warning}★ {count}{RESET}"

        rows.append(label)

    return ("\0".join(rows) + "\0").encode("utf-8")


def select_script(
    payload: bytes,
    files: list[str],
    files_list: Path,
    layout_path: Path,
    theme: dict[str, str],
    *,
    fzf_bin: str,
    bat_bin: str,
    initial_query: str,
) -> tuple[str, str | None, str] | None:
    edge, percent, visibility = read_preview_layout(layout_path)
    preview_window = f"{edge},{percent}%,border-rounded,wrap-word"
    if visibility == "hidden":
        preview_window += ",hidden"

    preview_base = '"$DUSKY_SCRIPTS_PYTHON" "$DUSKY_SCRIPTS_HELPER" '
    preview = preview_base + '--preview "$DUSKY_SCRIPTS_FILES" {n}'
    full_preview = preview_base + '--preview-full "$DUSKY_SCRIPTS_FILES" {n}'

    preview_environment = {
        "DUSKY_SCRIPTS_PYTHON": sys.executable,
        "DUSKY_SCRIPTS_HELPER": os.path.abspath(__file__),
        "DUSKY_SCRIPTS_FILES": os.fspath(files_list),
        "DUSKY_SCRIPTS_LAYOUT": os.fspath(layout_path),
        "DUSKY_SCRIPTS_FG": ansi(theme["fg"]),
        "DUSKY_SCRIPTS_ACCENT": ansi(theme["accent"]),
        "DUSKY_SCRIPTS_BAT": bat_bin,
        "DUSKY_SCRIPTS_EXPAND": "show-preview+preview:" + full_preview,
    }

    layout_bindings = [
        f"--bind={key}:transform:layout_action={action} "
        f"layout_direction={direction}\n{PREVIEW_LAYOUT_TRANSFORM}"
        for key, action, direction in (
            ("alt-h", "move", "left"),
            ("alt-j", "move", "down"),
            ("alt-k", "move", "up"),
            ("alt-l", "move", "right"),
            ("alt-left", "resize", "left"),
            ("alt-right", "resize", "right"),
            ("alt-up", "resize", "up"),
            ("alt-down", "resize", "down"),
        )
    ]

    layout_bindings.extend(
        f"--bind={key}:transform:layout_action={action}\n{PREVIEW_LAYOUT_TRANSFORM}"
        for key, action in (
            ("ctrl-p", "toggle"),
            ("alt-f", "full"),
            ("esc,ctrl-c,ctrl-g,ctrl-q", "abort"),
        )
    )

    layout_bindings.append(
        f"--bind=enter:transform:layout_action=select layout_key=\n"
        f"{PREVIEW_LAYOUT_TRANSFORM}"
    )

    for _, shortcut_key, _ in ACTIONS:
        layout_bindings.append(
            f"--bind={shortcut_key}:transform:layout_action=select "
            f"layout_key={shortcut_key}\n{PREVIEW_LAYOUT_TRANSFORM}"
        )

    options = [
        "--with-shell=bash -c",
        "--print-query",
        "--style=full",
        "--height=100%",
        "--border=rounded",
        "--border-label= 󰟆 dusky scripts ",
        "--border-label-pos=center",
        "--list-border=none",
        "--marker=",
        "--ghost=Search user scripts…",
        "--filepath-word",
        "--no-hscroll",
        "--ellipsis=…",
        "--scheme=history",
        "--footer=" + BROWSER_FOOTER,
        "--footer-border=line",
        "--preview=" + preview,
        "--preview-window=" + preview_window,
        "--preview-label= Description + source · Alt-F: full ",
        "--bind=ctrl-s:toggle-sort",
        "--bind=alt-w:toggle-preview-wrap-word",
        "--bind=pgup:preview-page-up",
        "--bind=pgdn:preview-page-down",
        "--bind=shift-up:preview-up",
        "--bind=shift-down:preview-down",
        *layout_bindings,
    ]

    if initial_query:
        options.append("--query=" + initial_query)

    records = run_fzf(
        payload,
        options,
        theme,
        fzf_bin=fzf_bin,
        extra_environment=preview_environment,
    )
    if records is None:
        return None

    if len(records) != 3:
        raise FinderError("fzf returned an invalid selection")

    query = records[0].decode("utf-8", errors="surrogateescape")
    key = records[1].decode("ascii", errors="strict")
    identifier = records[2]

    if not identifier.isdigit():
        raise FinderError("fzf returned an invalid selection ID")

    index = int(identifier)
    if not 0 <= index < len(files):
        raise FinderError("Selected script ID is out of range")

    quick_action: str | None = None
    if key:
        quick_action = ACTION_BY_KEY.get(key)
        if quick_action is None:
            raise FinderError(f"fzf returned an unknown shortcut: {key}")

    return files[index], quick_action, query


def extract_description(header: str, is_python: bool) -> str:
    """Extract a header description without executing or parsing the whole script."""
    description: list[str] = []
    first_comments: list[str] = []
    first_block_ended = False

    for number, line in enumerate(header.splitlines()):
        stripped = line.strip()
        if not stripped or stripped == "#":
            if description:
                break
            if first_comments:
                first_block_ended = True
            continue
        if not stripped.startswith("#"):
            break
        if number == 0 and stripped.startswith("#!"):
            continue
        if number < 2 and is_python and CODING_RE.match(stripped):
            continue
        if DECORATIVE_COMMENT_RE.match(stripped):
            if description:
                break
            if first_comments:
                first_block_ended = True
            continue
        if (
            not description
            and not first_comments
            and DIRECTIVE_COMMENT_RE.match(stripped)
        ):
            continue

        comment = stripped[1:].removeprefix(" ")
        if description:
            description.append(comment)
        else:
            match = EXPLICIT_DESC_RE.fullmatch(stripped)
            if match:
                # An empty marker can introduce a multiline description.
                description.append(match[1])
        if not first_block_ended:
            first_comments.append(comment)

    if description:
        cleaned = cleandoc("\n".join(description)).strip()
        if cleaned:
            return cleaned
    if first_comments:
        cleaned = cleandoc("\n".join(first_comments)).strip()
        if cleaned:
            return cleaned

    if is_python:
        try:
            for token in tokenize.generate_tokens(io.StringIO(header).readline):
                if token.type in {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE}:
                    continue
                if token.type == tokenize.STRING:
                    value = ast.literal_eval(token.string)
                    if isinstance(value, str):
                        return cleandoc(value).strip()
                break
        except (SyntaxError, ValueError, tokenize.TokenError):
            pass

    return ""


def preview_file(
    files_list: str,
    identifier: str,
    *,
    full_source: bool = False,
) -> int:
    try:
        with open(files_list, "rb") as list_handle:
            entries = list_handle.read().split(b"\0")

        index = int(identifier)
        if not 0 <= index < len(entries):
            raise ValueError("preview ID is out of range")

        path = os.fsdecode(entries[index])
        foreground = os.environ.get("DUSKY_SCRIPTS_FG", "")
        accent = os.environ.get("DUSKY_SCRIPTS_ACCENT", "")
        bat = os.environ.get("DUSKY_SCRIPTS_BAT", "")

        with open(path, "rb") as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise OSError("selected path is no longer a regular file")

            head = source.read(DESCRIPTION_BYTES)
            total_lines = head.count(b"\n")
            last = head[-1:]
            if len(head) == DESCRIPTION_BYTES:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    total_lines += chunk.count(b"\n")
                    last = chunk[-1:]
            total_lines += bool(last and last != b"\n")

        header_text = head.decode("utf-8-sig", errors="replace")
        description = extract_description(header_text, path.endswith(".py"))

        print(f"{BOLD}{accent}Description{RESET}")
        if description:
            for line in description.splitlines():
                print(f"{accent}{visible(line.expandtabs(4))}{RESET}")
        else:
            print(f"{foreground}No description provided.{RESET}")

        unit = "line" if total_lines == 1 else "lines"
        source_label = f"Source · {total_lines:,} {unit}"
        limited = not full_source and total_lines > PREVIEW_LINES
        if limited:
            source_label += f" · first {PREVIEW_LINES} shown"
        print(f"\n{BOLD}{accent}{source_label}{RESET}\n", flush=True)

        more_hint = (
            f"\n{accent}More source available. Press Alt-F for full script.{RESET}"
        )

        if bat:
            command = [
                bat,
                "--paging=never",
                "--color=always",
                "--style=numbers",
                "--wrap=never",
                "--tabs=4",
            ]
            if not full_source:
                command.append(f"--line-range=1:{PREVIEW_LINES}")
            command.extend(["--", path])

            result = subprocess.run(command, check=False)
            if result.returncode == 0:
                if limited:
                    print(more_hint)
                return 0
            if result.returncode < 0:
                return 128 - result.returncode

        # Plain-text fallback matches the same line limit and tab width.
        print(foreground, end="")
        try:
            with open(path, encoding="utf-8", errors="replace") as source_text:
                for number, line in enumerate(source_text, 1):
                    if not full_source and number > PREVIEW_LINES:
                        break
                    text = line.rstrip("\n").expandtabs(4)
                    print(f"{number:4}  {visible(text)}")
        finally:
            print(RESET, end="")

        if limited:
            print(more_hint)
        return 0

    except BrokenPipeError:
        return 0
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        print(f"Preview unavailable: {exc}", file=sys.stderr)
        return 1


def run_command(path: str, home: Path) -> tuple[list[str], str]:
    portable = quoted_path(path, home)

    if os.access(path, os.X_OK):
        return [path], portable

    if path.endswith(".py"):
        interpreter = "python"
    elif path.endswith(".sh"):
        interpreter = "bash"
    else:
        raise FinderError(f"No interpreter rule for {path}")

    executable = require(interpreter)
    return [executable, path], f"{interpreter} {portable}"


def copy_text(text: str) -> None:
    wl_copy = require("wl-copy")

    # wl-copy forks a background clipboard daemon. Capture stderr in a temp
    # file rather than a pipe so the forked daemon cannot keep stdout/stderr open.
    with tempfile.TemporaryFile() as errors:
        try:
            result = subprocess.run(
                [wl_copy, "--type", "text/plain"],
                input=os.fsencode(text),
                stdout=subprocess.DEVNULL,
                stderr=errors,
                timeout=10,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise FinderError("Clipboard copying failed: wl-copy timed out") from exc
        except OSError as exc:
            raise FinderError(f"Clipboard copying failed: wl-copy: {exc}") from exc

        if result.returncode == 0:
            return

        errors.seek(0)
        detail = errors.read(4096).decode("utf-8", errors="replace").strip()
        raise FinderError(
            "Clipboard copying failed: wl-copy: "
            + (detail or f"exit status {result.returncode}")
        )


def queue_command(buffer_file: Path, command: str) -> None:
    buffer_file.write_bytes(os.fsencode(command) + b"\0")


def normalized_status(code: int) -> int:
    return 128 - code if code < 0 else code


def launch(command: list[str], path: str, root: Path, paths: AppPaths) -> int:
    # Preserve the caller's working directory, terminal streams, and default SIGINT
    # disposition in the child while preventing Ctrl-C from aborting the wrapper.
    process = subprocess.Popen(command)
    record_use(path, root, paths)

    while True:
        try:
            return normalized_status(process.wait())
        except KeyboardInterrupt:
            continue


def select_action(
    path: str,
    theme: dict[str, str],
    *,
    fzf_bin: str,
    home: Path,
) -> str | None:
    max_width = max(len(label) for _, _, label in ACTIONS)
    rows = [
        f"{label}\t{' ' * (max_width - len(label) + 1)}{DIM}{key.title()}{RESET}"
        for _, key, label in ACTIONS
    ]
    payload = ("\0".join(rows) + "\0").encode("utf-8")

    expect_keys = ("esc", *(key for _, key, _ in ACTIONS))

    records = run_fzf(
        payload,
        [
            "--style=minimal",
            "--height=~40%",
            "--border=rounded",
            "--border-label= 󰢱 Action ",
            "--border-label-pos=center",
            "--header= Target: " + visible(home_path(path, home)),
            "--header-border=horizontal",
            "--footer=" + ACTION_FOOTER,
            "--footer-border=line",
            "--ghost=Search actions…",
            "--info=hidden",
            "--scheme=default",
            "--tiebreak=begin,length,index",
            "--bind=enter:accept-non-empty",
            "--expect=" + ",".join(expect_keys),
        ],
        theme,
        fzf_bin=fzf_bin,
    )
    if records is None:
        return None

    if not records:
        raise FinderError("fzf returned an invalid selection")

    key = records[0].decode("ascii", errors="strict")
    if key == "esc":
        return "back"
    if key:
        action = ACTION_BY_KEY.get(key)
        if action is None:
            raise FinderError(f"fzf returned an unknown shortcut: {key}")
        return action

    if len(records) != 2 or not records[1].isdigit():
        raise FinderError("fzf returned an invalid selection")

    index = int(records[1])
    if not 0 <= index < len(ACTIONS):
        raise FinderError("Selected action ID is out of range")

    return ACTIONS[index][0]


def perform_action(
    path: str,
    action: str,
    buffer_file: Path,
    root: Path,
    paths: AppPaths,
) -> int:
    if not os.path.isfile(path):
        raise FinderError(f"The selected file no longer exists: {path}")

    if action in {"run", "type", "copy_type"}:
        command, command_text = run_command(path, paths.home)

    if action == "run":
        # Copy before launch so the path is ready while running; clipboard
        # failure must not block execution.
        try:
            copy_text(quoted_path(path, paths.home))
        except FinderError as exc:
            warn(f"{exc}\nRunning without clipboard confirmation.")

        print(f"\nRunning: {visible(command_text)}\n", flush=True)
        return launch(command, path, root, paths)

    if action == "type":
        queue_command(buffer_file, command_text)
        record_use(path, root, paths)
        return 0

    if action == "copy":
        text = quoted_path(path, paths.home)
        copy_text(text)
        record_use(path, root, paths)
        print(f"Copied: {visible(text)}")
        return 0

    if action == "copy_type":
        # Queue first so a clipboard failure cannot discard the prompt command.
        queue_command(buffer_file, command_text)
        record_use(path, root, paths)

        try:
            copy_text(quoted_path(path, paths.home))
        except FinderError as exc:
            warn(f"{exc}\nThe run command is still queued for the prompt.")
            return 1

        print("Copied the path and queued the run command.")
        return 0

    if action == "edit":
        return launch([require("nvim"), "--", path], path, root, paths)

    if action == "reveal":
        return launch([require("yazi"), path], path, root, paths)

    raise FinderError(f"Unknown action: {action}")


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] in {"--preview", "--preview-full"}:
        return preview_file(
            sys.argv[2],
            sys.argv[3],
            full_source=sys.argv[1] == "--preview-full",
        )

    paths = AppPaths()

    parser = argparse.ArgumentParser(
        description="Find, preview, run, edit, and copy your scripts."
    )
    parser.add_argument(
        "--root",
        default=os.fspath(paths.default_root),
        help="directory to search; default: ~/user_scripts",
    )
    parser.add_argument(
        "--buffer-file",
        required=True,
        help="private command-transfer file supplied by the Zsh wrapper",
    )
    parser.add_argument(
        "--query",
        default="",
        help="initial search query",
    )
    arguments = parser.parse_args()

    fzf_bin = require("fzf")
    require("bash")
    bat_bin = shutil.which("bat") or ""

    try:
        with open("/dev/tty", "r+b", buffering=0):
            pass
    except OSError as exc:
        raise FinderError("The scripts finder requires a controlling terminal") from exc

    root = Path(os.path.abspath(os.path.expanduser(arguments.root)))
    buffer_file = Path(arguments.buffer_file)

    theme = load_theme(paths.theme_file)
    files = discover(root)

    try:
        history = read_history(paths.state_file)
    except FinderError as exc:
        warn(f"{exc}\nUsing alphabetical ordering for this invocation.")
        history = {}

    relative_paths = {path: os.path.relpath(path, root) for path in files}
    files.sort(
        key=lambda path: (
            -history.get(path, (0, 0))[0],
            -history.get(path, (0, 0))[1],
            relative_paths[path].casefold(),
            path,
        )
    )
    payload = build_script_rows(files, relative_paths, history, theme)

    selected_path: str | None = None
    selected_action: str | None = None

    with tempfile.TemporaryDirectory(prefix="dusky-scripts-") as temporary:
        temp_dir = Path(temporary)
        files_list = temp_dir / "files.nul"
        files_list.write_bytes(b"\0".join(os.fsencode(path) for path in files))

        try:
            edge, percent, visibility = read_preview_layout(paths.layout_file)
        except FileNotFoundError:
            edge, percent, visibility = "right", 50, "visible"
        except (OSError, ValueError) as exc:
            warn(f"Cannot read preview layout {paths.layout_file}: {exc}; using defaults")
            edge, percent, visibility = "right", 50, "visible"

        layout_path = temp_dir / "layout"
        layout_path.write_text(f"{edge} {percent} {visibility}\n", encoding="ascii")

        query = arguments.query
        try:
            while True:
                selection = select_script(
                    payload,
                    files,
                    files_list,
                    layout_path,
                    theme,
                    fzf_bin=fzf_bin,
                    bat_bin=bat_bin,
                    initial_query=query,
                )
                if selection is None:
                    return 0

                path, quick_action, query = selection
                if quick_action is not None:
                    selected_path = path
                    selected_action = quick_action
                    break

                action = select_action(
                    path,
                    theme,
                    fzf_bin=fzf_bin,
                    home=paths.home,
                )
                if action is None:
                    return 0
                if action == "back":
                    continue

                selected_path = path
                selected_action = action
                break
        finally:
            save_preview_layout(layout_path, paths)

    assert selected_path is not None and selected_action is not None
    return perform_action(selected_path, selected_action, buffer_file, root, paths)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (FinderError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
