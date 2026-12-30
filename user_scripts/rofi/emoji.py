#!/usr/bin/env python3
# ------------------------------------------------------------------------------
# ARCH LINUX / HYPRLAND ROFI EMOJI PICKER (Wayland / Python 3.15)
# Single-file picker with Unicode 18.0 emojis + CLDR/custom keywords.
# Borrowed ideas (MIT) from fdw/rofimoji:
#   - Clean base emoji list + on-demand skin-tone sub-picker
#   - Frecency ordering + recents quick-pick strip (Alt+1..0)
#   - Multi-select (Shift+Enter) without empty checkboxes
#   - Wayland action shortcuts (copy, wtype, clipboard+paste restore, unicode)
#   - Optional --grid / --hidden-descriptions mode
# ------------------------------------------------------------------------------

lazy import argparse
import json
import os
lazy import shlex
import signal
import subprocess
import sys
lazy import time
from enum import StrEnum
from pathlib import Path

ROFI_FONT = "JetBrainsMono Nerd Font, Noto Color Emoji 11"
DEFAULT_PROMPT = "🫠 Emoji"
MAX_RECENTS_CAP = 10
MAX_RESTORE_BYTES = 10 * 1024 * 1024
PASTE_RESTORE_DELAY_S = 0.2


class Action(StrEnum):
    COPY = "copy"
    TYPE = "type"
    CLIPBOARD = "clipboard"
    UNICODE = "unicode"
    COPY_UNICODE = "copy-unicode"
    STDOUT = "print"
    MENU = "menu"


FITZPATRICK: frozendict[str, str] = frozendict({
    "": "neutral",
    "🏻": "light skin",
    "🏼": "medium-light skin",
    "🏽": "moderate skin",
    "🏾": "dark brown skin",
    "🏿": "black skin",
})

SKIN_TONE_FLAGS: frozendict[str, str] = frozendict({
    "neutral": "",
    "light": "🏻",
    "medium-light": "🏼",
    "moderate": "🏽",
    "dark": "🏾",
    "black": "🏿",
})

# Action shortcuts bound to rofi kb-custom-11..15 (exit codes 20..24)
# kb-custom-1..10 (exit codes 10..19) are reserved for Alt+1..0 recents.
ACTION_KEYBINDS: frozendict[Action, str] = frozendict({
    Action.COPY: "Alt+c",
    Action.TYPE: "Alt+t",
    Action.CLIPBOARD: "Alt+p",
    Action.UNICODE: "Alt+u",
    Action.COPY_UNICODE: "Alt+i",
})
ACTION_LIST: tuple[Action, ...] = tuple(ACTION_KEYBINDS.keys())

GRID_THEME_STR = (
    "listview { columns: 9; lines: 7; flow: horizontal; fixed-height: true; fixed-columns: true; } "
    "element { orientation: vertical; padding: 10px 6px; } "
    "element-text { horizontal-align: 0.5; vertical-align: 0.5; font: \"JetBrainsMono Nerd Font, Noto Color Emoji 22\"; }"
)

SKIN_TONE_CHARS: frozenset[str] = frozenset('☝⛹✊✋✌✍🎅🏂🏃🏄🏇🏊🏋🏌👂👃👆👇👈👉👊👋👌👍👎👏👐👦👧👨👩👫👬👭👮👰👱👲👳👴👵👶👷👸👼💁💂💃💅💆💇💏💑💪🕴🕵🕺🖐🖕🖖🙅🙆🙇🙋🙌🙍🙎🙏🚣🚴🚵🚶🛀🛌🤌🤏🤘🤙🤚🤛🤜🤝🤞🤟🤦🤰🤱🤲🤳🤴🤵🤶🤷🤸🤹🤽🤾🥷🦵🦶🦸🦹🦻🧍🧎🧏🧑🧒🧓🧔🧕🧖🧗🧘🧙🧚🧛🧜🧝🫃🫄🫅🫰🫱🫲🫳🫴🫵🫶🫷🫸')
SKIN_TONE_BASES: frozenset[str] = frozenset({
    '☝', '⛹', '⛹\u200d♀', '⛹\u200d♂', '✊', '✋', '✌', '✍', '🎅', '🏂', '🏃', '🏃\u200d♀',
    '🏃\u200d♀\u200d➡', '🏃\u200d♂', '🏃\u200d♂\u200d➡', '🏃\u200d➡', '🏄', '🏄\u200d♀', '🏄\u200d♂', '🏇', '🏊', '🏊\u200d♀', '🏊\u200d♂', '🏋',
    '🏋\u200d♀', '🏋\u200d♂', '🏌', '🏌\u200d♀', '🏌\u200d♂', '👂', '👃', '👆', '👇', '👈', '👉', '👊',
    '👋', '👌', '👍', '👎', '👏', '👐', '👦', '👧', '👨', '👨\u200d⚕', '👨\u200d⚖', '👨\u200d✈',
    '👨\u200d❤\u200d👨', '👨\u200d❤\u200d💋\u200d👨', '👨\u200d🌾', '👨\u200d🍳', '👨\u200d🍼', '👨\u200d🎓', '👨\u200d🎤', '👨\u200d🎨', '👨\u200d🏫', '👨\u200d🏭', '👨\u200d💻', '👨\u200d💼',
    '👨\u200d🔧', '👨\u200d🔬', '👨\u200d🚀', '👨\u200d🚒', '👨\u200d🦯', '👨\u200d🦯\u200d➡', '👨\u200d🦰', '👨\u200d🦱', '👨\u200d🦲', '👨\u200d🦳', '👨\u200d🦼', '👨\u200d🦼\u200d➡',
    '👨\u200d🦽', '👨\u200d🦽\u200d➡', '👩', '👩\u200d⚕', '👩\u200d⚖', '👩\u200d✈', '👩\u200d❤\u200d👨', '👩\u200d❤\u200d👩', '👩\u200d❤\u200d💋\u200d👨', '👩\u200d❤\u200d💋\u200d👩', '👩\u200d🌾', '👩\u200d🍳',
    '👩\u200d🍼', '👩\u200d🎓', '👩\u200d🎤', '👩\u200d🎨', '👩\u200d🏫', '👩\u200d🏭', '👩\u200d💻', '👩\u200d💼', '👩\u200d🔧', '👩\u200d🔬', '👩\u200d🚀', '👩\u200d🚒',
    '👩\u200d🦯', '👩\u200d🦯\u200d➡', '👩\u200d🦰', '👩\u200d🦱', '👩\u200d🦲', '👩\u200d🦳', '👩\u200d🦼', '👩\u200d🦼\u200d➡', '👩\u200d🦽', '👩\u200d🦽\u200d➡', '👫', '👬',
    '👭', '👮', '👮\u200d♀', '👮\u200d♂', '👰', '👰\u200d♀', '👰\u200d♂', '👱', '👱\u200d♀', '👱\u200d♂', '👲', '👳',
    '👳\u200d♀', '👳\u200d♂', '👴', '👵', '👶', '👷', '👷\u200d♀', '👷\u200d♂', '👸', '👼', '💁', '💁\u200d♀',
    '💁\u200d♂', '💂', '💂\u200d♀', '💂\u200d♂', '💃', '💅', '💆', '💆\u200d♀', '💆\u200d♂', '💇', '💇\u200d♀', '💇\u200d♂',
    '💏', '💑', '💪', '🕴', '🕵', '🕵\u200d♀', '🕵\u200d♂', '🕺', '🖐', '🖕', '🖖', '🙅',
    '🙅\u200d♀', '🙅\u200d♂', '🙆', '🙆\u200d♀', '🙆\u200d♂', '🙇', '🙇\u200d♀', '🙇\u200d♂', '🙋', '🙋\u200d♀', '🙋\u200d♂', '🙌',
    '🙍', '🙍\u200d♀', '🙍\u200d♂', '🙎', '🙎\u200d♀', '🙎\u200d♂', '🙏', '🚣', '🚣\u200d♀', '🚣\u200d♂', '🚴', '🚴\u200d♀',
    '🚴\u200d♂', '🚵', '🚵\u200d♀', '🚵\u200d♂', '🚶', '🚶\u200d♀', '🚶\u200d♀\u200d➡', '🚶\u200d♂', '🚶\u200d♂\u200d➡', '🚶\u200d➡', '🛀', '🛌',
    '🤌', '🤏', '🤘', '🤙', '🤚', '🤛', '🤜', '🤝', '🤞', '🤟', '🤦', '🤦\u200d♀',
    '🤦\u200d♂', '🤰', '🤱', '🤲', '🤳', '🤴', '🤵', '🤵\u200d♀', '🤵\u200d♂', '🤶', '🤷', '🤷\u200d♀',
    '🤷\u200d♂', '🤸', '🤸\u200d♀', '🤸\u200d♂', '🤹', '🤹\u200d♀', '🤹\u200d♂', '🤽', '🤽\u200d♀', '🤽\u200d♂', '🤾', '🤾\u200d♀',
    '🤾\u200d♂', '🥷', '🦵', '🦶', '🦸', '🦸\u200d♀', '🦸\u200d♂', '🦹', '🦹\u200d♀', '🦹\u200d♂', '🦻', '🧍',
    '🧍\u200d♀', '🧍\u200d♂', '🧎', '🧎\u200d♀', '🧎\u200d♀\u200d➡', '🧎\u200d♂', '🧎\u200d♂\u200d➡', '🧎\u200d➡', '🧏', '🧏\u200d♀', '🧏\u200d♂', '🧑',
    '🧑\u200d⚕', '🧑\u200d⚖', '🧑\u200d✈', '🧑\u200d🌾', '🧑\u200d🍳', '🧑\u200d🍼', '🧑\u200d🎄', '🧑\u200d🎓', '🧑\u200d🎤', '🧑\u200d🎨', '🧑\u200d🏫', '🧑\u200d🏭',
    '🧑\u200d💻', '🧑\u200d💼', '🧑\u200d🔧', '🧑\u200d🔬', '🧑\u200d🚀', '🧑\u200d🚒', '🧑\u200d🤝\u200d🧑', '🧑\u200d🦯', '🧑\u200d🦯\u200d➡', '🧑\u200d🦰', '🧑\u200d🦱', '🧑\u200d🦲',
    '🧑\u200d🦳', '🧑\u200d🦼', '🧑\u200d🦼\u200d➡', '🧑\u200d🦽', '🧑\u200d🦽\u200d➡', '🧑\u200d🩰', '🧒', '🧓', '🧔', '🧔\u200d♀', '🧔\u200d♂', '🧕',
    '🧖', '🧖\u200d♀', '🧖\u200d♂', '🧗', '🧗\u200d♀', '🧗\u200d♂', '🧘', '🧘\u200d♀', '🧘\u200d♂', '🧙', '🧙\u200d♀', '🧙\u200d♂',
    '🧚', '🧚\u200d♀', '🧚\u200d♂', '🧛', '🧛\u200d♀', '🧛\u200d♂', '🧜', '🧜\u200d♀', '🧜\u200d♂', '🧝', '🧝\u200d♀', '🧝\u200d♂',
    '🫃', '🫄', '🫅', '🫰', '🫱', '🫲', '🫳', '🫴', '🫵', '🫶', '🫷', '🫸'
})


def _state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "dusky" / "emoji.json"


def _pid_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(base) / "dusky-emoji.pid"


def _toggle_existing() -> bool:
    """Close an already-running emoji picker instance (never unrelated rofi menus)."""
    pid_file = _pid_path()
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (FileNotFoundError, ValueError, OSError):
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        pid_file.unlink(missing_ok=True)
        return False
    if b"rofi" not in cmdline.split(b"\x00", 1)[0]:
        pid_file.unlink(missing_ok=True)
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pid_file.unlink(missing_ok=True)
        return False
    pid_file.unlink(missing_ok=True)
    return True


def _run_rofi(args: list[str], input_text: str) -> tuple[int, str]:
    """Run rofi with PID tracking so re-invocation cleanly toggles this picker."""
    pid_file = _pid_path()
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
    except OSError:
        pass
    try:
        stdout, _ = proc.communicate(input=input_text)
        return proc.returncode, stdout
    finally:
        try:
            if pid_file.read_text(encoding="utf-8").strip() == str(proc.pid):
                pid_file.unlink(missing_ok=True)
        except OSError:
            pass


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _has_cmd(name: str) -> bool:
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if directory:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return True
    return False


def _notify(summary: str, body: str, urgency: str = "normal", timeout_ms: int = 1000) -> None:
    if not _has_cmd("notify-send"):
        return
    subprocess.run(
        ["notify-send", "-u", urgency, "-t", str(timeout_ms), "--", summary, body],
        check=False,
    )


def _load_state(path: Path) -> tuple[list[str], dict[str, int]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return [], {}
    if not isinstance(raw, dict):
        return [], {}
    recent_raw = raw.get("recent", [])
    counts_raw = raw.get("counts", {})
    recent = [x for x in recent_raw if isinstance(x, str) and x] if isinstance(recent_raw, list) else []
    counts = (
        {k: int(v) for k, v in counts_raw.items() if isinstance(k, str) and isinstance(v, (int, float)) and v > 0}
        if isinstance(counts_raw, dict)
        else {}
    )
    return recent, counts


def _save_state(path: Path, recent: list[str], counts: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    payload = json.dumps({"recent": recent, "counts": counts}, ensure_ascii=False)
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def _record_usage(
    state_path: Path,
    selected_chars: list[str],
    combined: str,
    max_recent: int,
    recent: list[str],
    counts: dict[str, int],
) -> None:
    for ch in selected_chars:
        key = _base_key(_strip_skin_tones(ch))
        if key:
            counts[key] = counts.get(key, 0) + 1
    if max_recent > 0 and combined:
        new_recent = [combined, *(x for x in recent if x != combined)][:max_recent]
    else:
        new_recent = recent
    try:
        _save_state(state_path, new_recent, counts)
    except OSError:
        pass


def _load_entries() -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for line in EMOJI_DATA.splitlines():
        if not line:
            continue
        ch, name, kw = line.split("\t", 2)
        entries.append((ch, name, kw))
    return entries


def _base_key(emoji: str) -> str:
    return emoji.replace("\ufe0f", "")


def _strip_skin_tones(text: str) -> str:
    return "".join(c for c in text if c not in FITZPATRICK)


def _sort_entries(
    entries: list[tuple[str, str, str]],
    recent: list[str],
    counts: dict[str, int],
    use_frecency: bool,
) -> list[tuple[str, str, str]]:
    if not use_frecency or not counts:
        return entries
    recent_rank: dict[str, int] = {}
    for i, ch in enumerate(recent):
        recent_rank.setdefault(_base_key(ch), i)
        recent_rank.setdefault(_base_key(_strip_skin_tones(ch)), i)
    default_rank = len(recent) + 1
    indexed = [
        (-counts.get(_base_key(ch), 0), recent_rank.get(_base_key(ch), default_rank), idx, entry)
        for idx, entry in enumerate(entries)
        for ch in (entry[0],)
    ]
    indexed.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in indexed]


def _format_entries(entries: list[tuple[str, str, str]], show_description: bool) -> str:
    if show_description:
        lines = [
            f"{_esc(ch)} {_esc(name)} <small>({_esc(kw)})</small>"
            if kw
            else f"{_esc(ch)} {_esc(name)}"
            for ch, name, kw in entries
        ]
    else:
        lines = [
            f"{_esc(ch)}\0meta\x1f{_esc(name)} {_esc(kw)}"
            if kw
            else f"{_esc(ch)}\0meta\x1f{_esc(name)}"
            for ch, name, kw in entries
        ]
    return "\n".join(lines)


def _format_mesg(recent: list[str], show_description: bool) -> str:
    hint = (
        "<span size='x-small'>Enter: copy  •  Shift+Enter: multi  •  "
        "Alt+t: type  •  Alt+p: paste  •  Alt+u/i: codepoint</span>"
    )
    if not recent:
        return hint
    # LTR mark (U+200E) prevents bidi emojis from reordering "N: emoji" pairings.
    strip = "  │  ".join(f"\u200e{(i + 1) % 10}: {_esc(ch)}" for i, ch in enumerate(recent))
    if not show_description:
        return f"{strip}\n<span size='x-small'>Alt+1..0: recent  •  Enter: copy  •  Alt+t: type  •  Alt+p: paste</span>"
    return f"{strip}\n{hint}"


def _kb_args() -> list[str]:
    # Explicitly override kb-custom-1..10 so config.rasi bindings (Alt+u/y/t)
    # do not hijack Alt+1..0 recent quick-picks.
    recent_kbs = [
        *([f"-kb-custom-{i}", f"Alt+{i % 10}"] for i in range(1, 11))
    ]
    action_kbs = [
        *([f"-kb-custom-{11 + idx}", kb] for idx, kb in enumerate(ACTION_KEYBINDS.values()))
    ]
    return [arg for pair in (*recent_kbs, *action_kbs) for arg in pair]


def _apply_skin_tone(emoji: str, modifier: str) -> str:
    if not modifier:
        return emoji
    has_zwj = "\u200d" in emoji
    out: list[str] = []
    i = 0
    n = len(emoji)
    while i < n:
        ch = emoji[i]
        out.append(ch)
        # In people holding hands (🧑‍🤝‍🧑), only the people take skin tone, not 🤝.
        if ch in SKIN_TONE_CHARS and not (ch == "🤝" and has_zwj):
            # Replace an immediately following VS16 (U+FE0F) with the modifier
            # so sequences like ✌️ become valid U+270C U+1F3FD (not U+270C U+1F3FD U+FE0F).
            if i + 1 < n and emoji[i + 1] == "\ufe0f":
                i += 1
            out.append(modifier)
        i += 1
    return "".join(out)


def _select_skin_tone(
    emoji: str,
    skin_tone_pref: str,
    show_description: bool,
    grid: bool,
    extra_rofi_args: list[str],
) -> str | None:
    if _base_key(emoji) not in SKIN_TONE_BASES:
        return emoji
    if skin_tone_pref != "ask":
        return _apply_skin_tone(emoji, SKIN_TONE_FLAGS[skin_tone_pref])

    modifiers = list(FITZPATRICK.items())
    if show_description:
        lines = [f"{_esc(_apply_skin_tone(emoji, mod))} {label}" for mod, label in modifiers]
    else:
        lines = [
            f"{_esc(_apply_skin_tone(emoji, mod))}\0meta\x1f{label}"
            for mod, label in modifiers
        ]
    args = [
        "rofi",
        "-dmenu",
        "-markup-rows",
        "-i",
        "-no-custom",
        "-no-show-icons",
        "-font",
        ROFI_FONT,
        "-format",
        "i",
        "-p",
        f"{emoji} Tone",
        *extra_rofi_args,
    ]
    if grid:
        args.extend(["-theme-str", GRID_THEME_STR])
    rc, stdout = _run_rofi(args, "\n".join(lines))
    if rc != 0:
        return None
    idx_str = stdout.strip()
    if not idx_str:
        return None
    idx = int(idx_str)
    if 0 <= idx < len(modifiers):
        return _apply_skin_tone(emoji, modifiers[idx][0])
    return None


def _select_action_menu(extra_rofi_args: list[str]) -> list[Action]:
    choices = [a for a in Action if a is not Action.MENU]
    args = [
        "rofi",
        "-dmenu",
        "-multi-select",
        "-no-custom",
        "-no-show-icons",
        "-ballot-unselected-str",
        "",
        "-i",
        "-format",
        "i",
        "-font",
        ROFI_FONT,
        "-p",
        "Action",
        *extra_rofi_args,
    ]
    rc, stdout = _run_rofi(args, "\n".join(str(a) for a in choices))
    if rc != 0:
        return []
    return [choices[int(line)] for line in stdout.splitlines() if line.strip()]


def _wl_copy(data: str | bytes, primary: bool = False, mime: str | None = None) -> None:
    cmd = ["wl-copy"]
    if primary:
        cmd.append("--primary")
    if mime:
        cmd.extend(["--type", mime])
    cmd.append("--")
    if isinstance(data, str):
        subprocess.run(cmd, input=data.encode("utf-8"), check=False)
    else:
        subprocess.run(cmd, input=data, check=False)


def _wl_clear(primary: bool = False) -> None:
    cmd = ["wl-copy", "--clear"]
    if primary:
        cmd.append("--primary")
    subprocess.run(cmd, check=False)


def _wl_snapshot(primary: bool = False) -> tuple[str | None, bytes | None]:
    """Snapshot clipboard/primary preserving exact MIME type (text or binary)."""
    if not _has_cmd("wl-paste"):
        return None, None
    list_cmd = ["wl-paste", "--list-types"]
    if primary:
        list_cmd.append("--primary")
    res = subprocess.run(list_cmd, capture_output=True, check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return None, None
    types = [t.decode("utf-8", errors="ignore").strip() for t in res.stdout.splitlines() if t.strip()]
    # Prefer UTF-8 text if offered; otherwise keep the first concrete MIME type.
    preferred = (
        "text/plain;charset=utf-8",
        "text/plain",
        "UTF8_STRING",
        "STRING",
    )
    mime = next((t for t in preferred if t in types), None)
    if mime is None:
        mime = next((t for t in types if t.startswith("text/")), None)
    if mime is None:
        mime = next((t for t in types if "/" in t and not t.startswith("x-kde-")), None)
    if mime is None:
        return None, None
    paste_cmd = ["wl-paste", "--no-newline", "--type", mime]
    if primary:
        paste_cmd.append("--primary")
    data = subprocess.run(paste_cmd, capture_output=True, check=False)
    if data.returncode != 0 or len(data.stdout) > MAX_RESTORE_BYTES:
        return None, None
    return mime, data.stdout


def _wl_restore(snapshot: tuple[str | None, bytes | None], primary: bool = False) -> None:
    mime, data = snapshot
    if data is not None and mime is not None:
        _wl_copy(data, primary=primary, mime=mime)
    else:
        _wl_clear(primary=primary)


def _codepoints_str(text: str) -> str:
    return "-".join(f"{ord(c):x}" for c in text)


def _execute_actions(text: str, actions: list[Action], notify: bool) -> int:
    has_wtype = _has_cmd("wtype")
    has_wl_copy = _has_cmd("wl-copy")

    for action in actions:
        match action:
            case Action.COPY:
                if not has_wl_copy:
                    _notify("Error", "wl-copy is missing.", urgency="critical", timeout_ms=3000)
                    return 1
                _wl_copy(text)
                if notify:
                    _notify("Copied", f"{text} copied to clipboard")
            case Action.TYPE:
                if not has_wtype:
                    _notify("Error", "wtype is missing.", urgency="critical", timeout_ms=3000)
                    return 1
                subprocess.run(["wtype", "--", text], check=False)
            case Action.CLIPBOARD:
                if not (has_wl_copy and has_wtype):
                    _notify("Error", "wl-copy or wtype is missing.", urgency="critical", timeout_ms=3000)
                    return 1
                old_clip = _wl_snapshot(primary=False)
                old_prim = _wl_snapshot(primary=True)
                _wl_copy(text, primary=False)
                _wl_copy(text, primary=True)
                subprocess.run(["wtype", "-M", "shift", "-P", "Insert", "-p", "Insert", "-m", "shift"], check=False)
                # Give the target Wayland client time to read the selection before restoring.
                time.sleep(PASTE_RESTORE_DELAY_S)
                _wl_restore(old_clip, primary=False)
                _wl_restore(old_prim, primary=True)
            case Action.UNICODE:
                if not has_wtype:
                    _notify("Error", "wtype is missing.", urgency="critical", timeout_ms=3000)
                    return 1
                subprocess.run(["wtype", "--", _codepoints_str(text)], check=False)
            case Action.COPY_UNICODE:
                if not has_wl_copy:
                    _notify("Error", "wl-copy is missing.", urgency="critical", timeout_ms=3000)
                    return 1
                cp = _codepoints_str(text)
                _wl_copy(cp)
                if notify:
                    _notify("Copied", f"{cp} copied to clipboard")
            case Action.STDOUT:
                print(text)
    return 0


def _parse_args() -> tuple[list[Action], str, int, bool, bool, bool, bool, str, list[str]]:
    # Fast zero-arg path avoids importing argparse and shlex on every keybind launch.
    if len(sys.argv) == 1:
        return [Action.COPY], "ask", MAX_RECENTS_CAP, True, True, False, True, DEFAULT_PROMPT, []

    parser = argparse.ArgumentParser(
        prog="emoji.py",
        description="Rofi emoji picker for Wayland / Hyprland.",
    )
    parser.add_argument(
        "-a",
        "--action",
        dest="actions",
        type=Action,
        choices=list(Action),
        nargs="+",
        default=[Action.COPY],
        help="Action(s) to perform on selection (default: copy).",
    )
    parser.add_argument(
        "-s",
        "--skin-tone",
        dest="skin_tone",
        choices=tuple(("ask", *SKIN_TONE_FLAGS.keys())),
        default="ask",
        help="Skin tone handling for supported emojis (default: ask).",
    )
    parser.add_argument(
        "--max-recent",
        type=int,
        default=MAX_RECENTS_CAP,
        help="Number of recent emojis in quick-pick strip (0-10, default: 10).",
    )
    parser.add_argument(
        "--no-frecency",
        dest="frecency",
        action="store_false",
        default=True,
        help="Keep default Unicode category order instead of frecency sorting.",
    )
    parser.add_argument(
        "--hidden-descriptions",
        dest="show_description",
        action="store_false",
        default=True,
        help="Show only emojis (descriptions remain searchable via rofi meta).",
    )
    parser.add_argument(
        "--grid",
        action="store_true",
        default=False,
        help="Use a compact 9x7 icon grid layout (implies --hidden-descriptions).",
    )
    parser.add_argument(
        "--no-notify",
        dest="notify",
        action="store_false",
        default=True,
        help="Suppress copy notifications.",
    )
    parser.add_argument(
        "-p",
        "--prompt",
        default=DEFAULT_PROMPT,
        help=f"Rofi prompt string (default: {DEFAULT_PROMPT}).",
    )
    parser.add_argument(
        "--rofi-args",
        default="",
        help="Extra arguments passed through to rofi.",
    )
    ns = parser.parse_args()
    max_recent = max(0, min(ns.max_recent, MAX_RECENTS_CAP))
    show_description = False if ns.grid else ns.show_description
    extra_rofi_args = shlex.split(ns.rofi_args) if ns.rofi_args else []
    return (
        ns.actions,
        ns.skin_tone,
        max_recent,
        ns.frecency,
        show_description,
        ns.grid,
        ns.notify,
        ns.prompt,
        extra_rofi_args,
    )


def main() -> int:
    if _toggle_existing():
        return 0

    if not _has_cmd("rofi"):
        _notify("Error", "rofi is missing.", urgency="critical", timeout_ms=3000)
        return 1

    (
        actions,
        skin_tone_pref,
        max_recent,
        use_frecency,
        show_description,
        grid,
        notify,
        prompt,
        extra_rofi_args,
    ) = _parse_args()

    state_file = _state_path()
    recent, counts = _load_state(state_file)
    shown_recent = recent[:max_recent] if max_recent > 0 else []

    entries = _sort_entries(_load_entries(), recent, counts, use_frecency)
    entry_keys = {_base_key(entry[0]) for entry in entries}
    rofi_input = _format_entries(entries, show_description)

    rofi_args = [
        "rofi",
        "-dmenu",
        "-markup-rows",
        "-i",
        "-multi-select",
        "-no-custom",
        "-no-show-icons",
        "-ballot-unselected-str",
        "",
        "-format",
        "i",
        "-font",
        ROFI_FONT,
        "-p",
        prompt,
        "-mesg",
        _format_mesg(shown_recent, show_description),
        *_kb_args(),
        *extra_rofi_args,
    ]
    if grid:
        rofi_args.extend(["-theme-str", GRID_THEME_STR])

    rc, stdout = _run_rofi(rofi_args, rofi_input)

    if 10 <= rc <= 19:
        idx = rc - 10
        if idx >= len(shown_recent):
            return 0
        combined = shown_recent[idx]
        selected_chars = [combined] if _base_key(_strip_skin_tones(combined)) in entry_keys else []
    elif rc == 0 or 20 <= rc < 20 + len(ACTION_LIST):
        if rc >= 20:
            actions = [ACTION_LIST[rc - 20]]
        raw_indices = [int(line) for line in stdout.splitlines() if line.strip()]
        if not raw_indices:
            return 0
        chosen_raw = [entries[i][0] for i in raw_indices if 0 <= i < len(entries)]
        if not chosen_raw:
            return 0
        resolved: list[str] = []
        for ch in chosen_raw:
            toned = _select_skin_tone(ch, skin_tone_pref, show_description, grid, extra_rofi_args)
            if toned is None:
                return 0
            resolved.append(toned)
        selected_chars = chosen_raw
        combined = "".join(resolved)
    else:
        return 0

    if Action.MENU in actions:
        actions = _select_action_menu(extra_rofi_args)
        if not actions:
            return 0

    _record_usage(state_file, selected_chars, combined, max_recent, recent, counts)
    return _execute_actions(combined, actions, notify)


# Embedded Unicode 18.0 dataset (char\tname\tkeywords).
# Sources: unicode.org emoji charts 18.0 & CLDR via fdw/rofimoji (MIT),
# merged with extra keywords from the previous dusky emoji.sh.
EMOJI_DATA = """\
😀	grinning face	face, grin
😃	grinning face with big eyes	face, mouth, open, smile
😄	grinning face with smiling eyes	eye, face, mouth, open, smile
😁	beaming face with smiling eyes	eye, face, grin, smile
😆	grinning squinting face	face, laugh, mouth, satisfied, smile
😅	grinning face with sweat	cold, face, open, smile, sweat
🤣	rolling on the floor laughing	face, floor, laugh, rolling, rofl, rotfl
😂	face with tears of joy	face, joy, laugh, tear
🙂	slightly smiling face	face, smile
🙃	upside-down face	face, upside-down, upside down
🫠	melting face	disappear, dissolve, liquid, melt
🫫	cracking face	
😉	winking face	face, wink
😊	smiling face with smiling eyes	blush, eye, face, smile
😇	smiling face with halo	angel, face, fantasy, halo, innocent
🥰	smiling face with hearts	adore, crush, hearts, in love
😍	smiling face with heart-eyes	eye, face, love, smile, smiling face with heart eyes
🤩	star-struck	eyes, face, grinning, star
😘	face blowing a kiss	face, kiss
😗	kissing face	face, kiss
☺️	smiling face	face, outlined, relaxed, smile
😚	kissing face with closed eyes	closed, eye, face, kiss
😙	kissing face with smiling eyes	eye, face, kiss, smile
🥲	smiling face with tear	grateful, proud, relieved, smiling, tear, touched
😋	face savoring food	delicious, face, savouring, smile, yum, face savouring food, savoring
😛	face with tongue	face, tongue
😜	winking face with tongue	eye, face, joke, tongue, wink
🤪	zany face	eye, goofy, large, small
😝	squinting face with tongue	eye, face, horrible, taste, tongue
🤑	money-mouth face	face, money, mouth
🤗	smiling face with open hands	face, hug, hugging, open hands, smiling face
🤭	face with hand over mouth	whoops, embarrassed, oops
🫢	face with open eyes and hand over mouth	amazement, awe, disbelief, embarrass, scared, surprise
🫣	face with peeking eye	captivated, peep, stare
🤫	shushing face	quiet, shush, shooshing face
🤔	thinking face	face, thinking
🫡	saluting face	OK, salute, sunny, troops, yes
🤐	zipper-mouth face	face, mouth, zipper, zip, zip-mouth face
🤨	face with raised eyebrow	distrust, skeptic, sceptic
😐	neutral face	deadpan, face, meh, neutral
😑	expressionless face	expressionless, face, inexpressive, meh, unexpressive
😶	face without mouth	face, mouth, quiet, silent
🫥	dotted line face	depressed, disappear, hide, introvert, invisible, dotted-line face
😶‍🌫️	face in clouds	in clouds, absentminded, face in the fog, head in clouds, absent-minded
😏	smirking face	face, smirk
😒	unamused face	face, unamused, unhappy
🙄	face with rolling eyes	eyeroll, eyes, face, rolling
😬	grimacing face	face, grimace
😮‍💨	face exhaling	exhale, gasp, groan, relief, whisper, whistle
🤥	lying face	face, lie, pinocchio
🫨	shaking face	earthquake, face, shaking, shock, vibrate
🙂‍↔️	head shaking horizontally	shaking horizontally, no, shake
🙂‍↕️	head shaking vertically	shaking vertically, nod, yes
😌	relieved face	face, relieved
😔	pensive face	dejected, face, pensive
😪	sleepy face	face, sleep, good night
🤤	drooling face	drooling, face
😴	sleeping face	face, sleep, zzz, good night
🫩	face with bags under eyes	
😷	face with medical mask	cold, doctor, face, mask, sick, ill, medicine, poorly
🤒	face with thermometer	face, ill, sick, thermometer
🤕	face with head-bandage	bandage, face, hurt, injury, face with head bandage
🤢	nauseated face	face, nauseated, vomit
🤮	face vomiting	sick, vomit, puke
🤧	sneezing face	face, gesundheit, sneeze, bless you
🥵	hot face	feverish, heat stroke, hot, red-faced, sweating, flushed
🥶	cold face	blue-faced, cold, freezing, frostbite, icicles
🥴	woozy face	dizzy, intoxicated, tipsy, uneven eyes, wavy mouth
😵	face with crossed-out eyes	dizzy, face, crossed-out eyes, dead, knocked out
😵‍💫	face with spiral eyes	dizzy, hypnotized, spiral, trouble, whoa, hypnotised
🤯	exploding head	mind blown, shocked
🤠	cowboy hat face	cowboy, cowgirl, face, hat, face with cowboy hat
🥳	partying face	celebration, hat, horn, party
🥸	disguised face	disguise, face, glasses, incognito, nose
😎	smiling face with sunglasses	bright, cool, face, sun, sunglasses
🤓	nerd face	face, geek, nerd
🧐	face with monocle	stuffy, face, monocle
😕	confused face	confused, face, meh
🫤	face with diagonal mouth	disappointed, meh, skeptical, unsure, sceptical
😟	worried face	face, worried
🙁	slightly frowning face	face, frown
☹️	frowning face	face, frown
😮	face with open mouth	face, mouth, open, sympathy
😯	hushed face	face, hushed, stunned, surprised
😲	astonished face	astonished, face, shocked, totally
😳	flushed face	dazed, face, flushed
🫪	distorted face	
🥺	pleading face	begging, mercy, puppy eyes
🥹	face holding back tears	angry, cry, proud, resist, sad
😦	frowning face with open mouth	face, frown, mouth, open
😧	anguished face	anguished, face
😨	fearful face	face, fear, fearful, scared
😰	anxious face with sweat	blue, cold, face, rushed, sweat
😥	sad but relieved face	disappointed, face, relieved, whew
😢	crying face	cry, face, sad, tear
😭	loudly crying face	cry, face, sad, sob, tear
😱	face screaming in fear	face, fear, munch, scared, scream
😖	confounded face	confounded, face
😣	persevering face	face, persevere
😞	disappointed face	disappointed, face
😓	downcast face with sweat	cold, face, sweat
😩	weary face	face, tired, weary
😫	tired face	face, tired
🥱	yawning face	bored, tired, yawn
😤	face with steam from nose	face, triumph, won, angry, frustration
😡	enraged face	angry, face, mad, pouting, rage, red, enraged
😠	angry face	angry, face, mad, anger
🤬	face with symbols on mouth	swearing
😈	smiling face with horns	face, fairy tale, fantasy, horns, smile, demon, devil, imp
👿	angry face with horns	demon, devil, face, fantasy, imp
💀	skull	death, face, fairy tale, monster
☠️	skull and crossbones	crossbones, death, face, monster, skull
💩	pile of poo	dung, face, monster, poo, poop
🤡	clown face	clown, face
👹	ogre	creature, face, fairy tale, fantasy, monster
👺	goblin	creature, face, fairy tale, fantasy, monster
👻	ghost	creature, face, fairy tale, fantasy, monster
👽	alien	creature, extraterrestrial, face, fantasy, ufo, ET
👾	alien monster	alien, creature, extraterrestrial, face, monster, ufo, ET
🤖	robot	face, monster
😺	grinning cat	cat, face, grinning, mouth, open, smile
😸	grinning cat with smiling eyes	cat, eye, face, grin, smile
😹	cat with tears of joy	cat, face, joy, tear
😻	smiling cat with heart-eyes	cat, eye, face, heart, love, smile, smiling cat face with heart eyes
😼	cat with wry smile	cat, face, ironic, smile, wry
😽	kissing cat	cat, eye, face, kiss
🙀	weary cat	cat, face, oh, surprised, weary
😿	crying cat	cat, cry, face, sad, tear
😾	pouting cat	cat, face, pouting
🙈	see-no-evil monkey	evil, face, forbidden, monkey, see
🙉	hear-no-evil monkey	evil, face, forbidden, hear, monkey
🙊	speak-no-evil monkey	evil, face, forbidden, monkey, speak
💌	love letter	heart, letter, love, mail
💘	heart with arrow	arrow, cupid
💝	heart with ribbon	ribbon, valentine
💖	sparkling heart	excited, sparkle
💗	growing heart	excited, growing, nervous, pulse
💓	beating heart	beating, heartbeat, pulsating
💞	revolving hearts	revolving
💕	two hearts	love
💟	heart decoration	heart
❣️	heart exclamation	exclamation, mark, punctuation, heart
💔	broken heart	break, broken
❤️‍🔥	heart on fire	heart, burn, love, lust, sacred heart
❤️‍🩹	mending heart	heart, healthier, improving, mending, recovering, recuperating, well
❤️	red heart	heart
🩷	pink heart	cute, heart, like, love, pink
🧡	orange heart	orange
💛	yellow heart	yellow
💚	green heart	green
💙	blue heart	blue
🩵	light blue heart	cyan, heart, light blue, teal
💜	purple heart	purple
🤎	brown heart	brown, heart
🖤	black heart	black, evil, wicked
🩶	grey heart	gray, heart, silver, slate, grey
🤍	white heart	heart, white
💋	kiss mark	kiss, lips
💯	hundred points	100, full, hundred, score, hundred percent, one hundred
💢	anger symbol	angry, comic, mad
🫯	fight cloud	
💥	collision	boom, comic
💫	dizzy	comic, star
💦	sweat droplets	comic, splashing, sweat
💨	dashing away	comic, dash, running
🕳️	hole	emotion
💬	speech balloon	balloon, bubble, comic, dialog, speech, dialogue
👁️‍🗨️	eye in speech bubble	emotion, balloon, bubble, eye, speech, witness
🗨️	left speech bubble	dialog, speech, emotion, balloon, bubble, dialogue
🗯️	right anger bubble	angry, balloon, bubble, mad, emotion
💭	thought balloon	balloon, bubble, comic, thought
💤	ZZZ	comic, sleep, good night
👋	waving hand	hand, wave, waving
🤚	raised back of hand	backhand, raised
🖐️	hand with fingers splayed	finger, hand, splayed, with fingers splayed
✋	raised hand	hand, high 5, high five
🖖	vulcan salute	finger, hand, spock, vulcan
🫱	rightwards hand	hand, right, rightward, rightwards
🫲	leftwards hand	hand, left, leftward, leftwards
🫳	palm down hand	dismiss, drop, shoo, palm-down hand
🫴	palm up hand	beckon, catch, come, offer, palm-up hand
🫷	leftwards pushing hand	high five, leftward, push, refuse, stop, wait, leftward-pushing hand
🫸	rightwards pushing hand	high five, push, refuse, rightward, stop, wait, rightward-pushing hand
👌	OK hand	hand, OK, perfect
🤌	pinched fingers	fingers, hand gesture, interrogation, pinched, sarcastic
🤏	pinching hand	small amount
✌️	victory hand	hand, v, victory
🤞	crossed fingers	cross, finger, hand, luck, good luck
🫰	hand with index finger and thumb crossed	expensive, heart, love, money, snap
🤟	love-you gesture	hand, ILY, love you gesture
🤘	sign of the horns	finger, hand, horns, rock-on, rock on
🤙	call me hand	call, hand, hang loose, Shaka, call-me hand
👈	backhand index pointing left	backhand, finger, hand, index, point
👉	backhand index pointing right	backhand, finger, hand, index, point
👆	backhand index pointing up	backhand, finger, hand, point, up
🖕	middle finger	finger, hand
👇	backhand index pointing down	backhand, down, finger, hand, point
☝️	index pointing up	finger, hand, index, point, up, pointing up
🫵	index pointing at the viewer	point, you
👍	thumbs up	+1, hand, thumb, up
👎	thumbs down	-1, down, hand, thumb
🫹	leftwards thumb sign	
🫺	rightwards thumb sign	
✊	raised fist	clenched, fist, hand, punch
👊	oncoming fist	clenched, fist, hand, punch
🤛	left-facing fist	fist, leftwards, leftward
🤜	right-facing fist	fist, rightwards, rightward
👏	clapping hands	clap, hand
🙌	raising hands	celebration, gesture, hand, hooray, raised, woo hoo, yay
🫶	heart hands	love
👐	open hands	hand, open
🤲	palms up together	prayer
🤝	handshake	agreement, hand, meeting, shake
🙏	folded hands	ask, hand, please, pray, thanks, high 5, high five
✍️	writing hand	hand, write
💅	nail polish	care, cosmetics, manicure, nail, polish
🤳	selfie	camera, phone
💪	flexed biceps	biceps, comic, flex, muscle, flexed bicep
🦾	mechanical arm	accessibility, prosthetic
🦿	mechanical leg	accessibility, prosthetic
🦵	leg	kick, limb
🦶	foot	kick, stomp
👂	ear	body
🦻	ear with hearing aid	accessibility, hard of hearing, hearing impaired
👃	nose	body
🧠	brain	intelligent
🫀	anatomical heart	anatomical, cardiology, heart, organ, pulse
🫁	lungs	breath, exhalation, inhalation, organ, respiration
🦷	tooth	dentist
🦴	bone	skeleton
👀	eyes	eye, face
👁️	eye	body, brown eyes
👅	tongue	body
👄	mouth	lips
🫦	biting lip	anxious, fear, flirting, nervous, uncomfortable, worried
👶	baby	young
🧒	child	gender-neutral, unspecified gender, young
👦	boy	young, young person
👧	girl	Virgo, young, zodiac, young person
🧑	person	adult, gender-neutral, unspecified gender
👱	person: blond hair	blond, blond-haired person, hair
👨	man	adult
🧔	person: beard	beard, man, man: beard, person
🧔‍♂️	man: beard	beard, man
🧔‍♀️	woman: beard	beard, woman
👨‍🦰	man: red hair	adult, man, red hair
👨‍🦱	man: curly hair	adult, curly hair, man
👨‍🦳	man: white hair	adult, man, white hair
👨‍🦲	man: bald	adult, bald, man
👩	woman	adult
👩‍🦰	woman: red hair	adult, red hair, woman
🧑‍🦰	person: red hair	adult, gender-neutral, person, red hair, unspecified gender
👩‍🦱	woman: curly hair	adult, curly hair, woman
🧑‍🦱	person: curly hair	adult, curly hair, gender-neutral, person, unspecified gender
👩‍🦳	woman: white hair	adult, white hair, woman
🧑‍🦳	person: white hair	adult, gender-neutral, person, unspecified gender, white hair
👩‍🦲	woman: bald	adult, bald, woman
🧑‍🦲	person: bald	adult, bald, gender-neutral, person, unspecified gender
👱‍♀️	woman: blond hair	blond hair, blond-haired woman, blonde, hair, woman
👱‍♂️	man: blond hair	blond hair, blond, blond-haired man, hair, man
🧓	older person	adult, gender-neutral, old, unspecified gender
👴	old man	adult, man, old
👵	old woman	adult, old, woman
🙍	person frowning	frown, gesture
🙍‍♂️	man frowning	frowning, gesture, man
🙍‍♀️	woman frowning	frowning, gesture, woman
🙎	person pouting	gesture, pouting, facial expression
🙎‍♂️	man pouting	pouting, gesture, man
🙎‍♀️	woman pouting	pouting, gesture, woman
🙅	person gesturing NO	forbidden, gesture, hand, prohibited
🙅‍♂️	man gesturing NO	gesturing NO, forbidden, gesture, hand, man, prohibited
🙅‍♀️	woman gesturing NO	gesturing NO, forbidden, gesture, hand, prohibited, woman
🙆	person gesturing OK	gesture, hand, OK
🙆‍♂️	man gesturing OK	gesturing OK, gesture, hand, man, OK
🙆‍♀️	woman gesturing OK	gesturing OK, gesture, hand, OK, woman
💁	person tipping hand	hand, help, information, sassy, tipping
💁‍♂️	man tipping hand	tipping hand, man, sassy
💁‍♀️	woman tipping hand	tipping hand, sassy, woman
🙋	person raising hand	gesture, hand, happy, raised
🙋‍♂️	man raising hand	raising hand, gesture, man
🙋‍♀️	woman raising hand	raising hand, gesture, woman
🧏	deaf person	accessibility, deaf, ear, hear, hard of hearing, hearing impaired
🧏‍♂️	deaf man	man, deaf
🧏‍♀️	deaf woman	woman, deaf
🙇	person bowing	apology, bow, gesture, sorry
🙇‍♂️	man bowing	bowing, apology, favor, gesture, man, sorry, favour
🙇‍♀️	woman bowing	bowing, apology, favor, gesture, sorry, woman, favour
🤦	person facepalming	disbelief, exasperation, face, palm
🤦‍♂️	man facepalming	facepalming, disbelief, exasperation, facepalm, man
🤦‍♀️	woman facepalming	facepalming, disbelief, exasperation, facepalm, woman
🤷	person shrugging	doubt, ignorance, indifference, shrug
🤷‍♂️	man shrugging	shrugging, doubt, ignorance, indifference, man, shrug
🤷‍♀️	woman shrugging	shrugging, doubt, ignorance, indifference, shrug, woman
🧑‍⚕️	health worker	worker, doctor, healthcare, nurse, therapist, health care
👨‍⚕️	man health worker	health worker, doctor, healthcare, man, nurse, therapist, health care
👩‍⚕️	woman health worker	health worker, doctor, healthcare, nurse, therapist, woman, health care
🧑‍🎓	student	graduate
👨‍🎓	man student	graduate, man, student
👩‍🎓	woman student	graduate, student, woman
🧑‍🏫	teacher	instructor, professor, lecturer
👨‍🏫	man teacher	instructor, man, professor, teacher, lecturer
👩‍🏫	woman teacher	instructor, professor, teacher, woman, lecturer
🧑‍⚖️	judge	justice, law, scales
👨‍⚖️	man judge	judge, justice, law, man, scales
👩‍⚖️	woman judge	judge, justice, law, scales, woman
🧑‍🌾	farmer	gardener, rancher
👨‍🌾	man farmer	farmer, gardener, man, rancher
👩‍🌾	woman farmer	farmer, gardener, rancher, woman
🧑‍🍳	cook	chef
👨‍🍳	man cook	chef, cook, man
👩‍🍳	woman cook	chef, cook, woman
🧑‍🔧	mechanic	electrician, plumber, tradesperson, tradie
👨‍🔧	man mechanic	electrician, man, mechanic, plumber, tradesperson
👩‍🔧	woman mechanic	electrician, mechanic, plumber, tradesperson, woman
🧑‍🏭	factory worker	assembly, factory, industrial, worker
👨‍🏭	man factory worker	assembly, factory, industrial, man, worker
👩‍🏭	woman factory worker	assembly, factory, industrial, woman, worker
🧑‍💼	office worker	architect, business, manager, white-collar
👨‍💼	man office worker	architect, business, man, manager, white-collar, business man, office worker, white collar
👩‍💼	woman office worker	architect, business, manager, white-collar, woman, business woman, office worker, white collar
🧑‍🔬	scientist	biologist, chemist, engineer, physicist
👨‍🔬	man scientist	biologist, chemist, engineer, man, physicist, scientist
👩‍🔬	woman scientist	biologist, chemist, engineer, physicist, scientist, woman
🧑‍💻	technologist	coder, developer, inventor, software
👨‍💻	man technologist	coder, developer, inventor, man, software, technologist
👩‍💻	woman technologist	coder, developer, inventor, software, technologist, woman
🧑‍🎤	singer	actor, entertainer, rock, star
👨‍🎤	man singer	actor, entertainer, man, rock, singer, star
👩‍🎤	woman singer	actor, entertainer, rock, singer, star, woman
🧑‍🎨	artist	palette
👨‍🎨	man artist	artist, man, palette, painter
👩‍🎨	woman artist	artist, palette, woman, painter
🧑‍✈️	pilot	plane
👨‍✈️	man pilot	pilot, man, plane
👩‍✈️	woman pilot	pilot, plane, woman
🧑‍🚀	astronaut	rocket
👨‍🚀	man astronaut	astronaut, man, rocket
👩‍🚀	woman astronaut	astronaut, rocket, woman
🧑‍🚒	firefighter	firetruck, fire, fire engine, fire truck, engine, truck
👨‍🚒	man firefighter	firefighter, firetruck, man, fire, fire truck, fireman
👩‍🚒	woman firefighter	firefighter, firetruck, woman, fire, fire truck, engine, firewoman, truck
👮	police officer	cop, officer, police
👮‍♂️	man police officer	police officer, cop, man, officer, police
👮‍♀️	woman police officer	police officer, cop, officer, police, woman
🕵️	detective	sleuth, spy, investigator, private eye
🕵️‍♂️	man detective	detective, man, sleuth, spy, investigator
🕵️‍♀️	woman detective	detective, sleuth, spy, woman, investigator
💂	guard	
💂‍♂️	man guard	guard, man
💂‍♀️	woman guard	guard, woman
🥷	ninja	fighter, hidden, stealth
👷	construction worker	construction, hat, worker
👷‍♂️	man construction worker	construction worker, construction, man, worker
👷‍♀️	woman construction worker	construction worker, construction, woman, worker
🫅	person with crown	monarch, noble, regal, royalty, king, queen
🤴	prince	fairy tale, fantasy
👸	princess	fairy tale, fantasy
👳	person wearing turban	turban
👳‍♂️	man wearing turban	wearing turban, man, turban
👳‍♀️	woman wearing turban	wearing turban, turban, woman
👲	person with skullcap	cap, gua pi mao, hat, person, skullcap
🧕	woman with headscarf	headscarf, hijab, mantilla, tichel
🤵	person in tuxedo	groom, person, tuxedo, person in tux
🤵‍♂️	man in tuxedo	in tuxedo, man, tuxedo, man in tux, tux
🤵‍♀️	woman in tuxedo	in tuxedo, tuxedo, woman, woman in tux
👰	person with veil	bride, person, veil, wedding
👰‍♂️	man with veil	with veil, man, veil
👰‍♀️	woman with veil	with veil, veil, woman, bride
🤰	pregnant woman	pregnant, woman
🫃	pregnant man	belly, bloated, full, pregnant
🫄	pregnant person	belly, bloated, full, pregnant
🤱	breast-feeding	baby, breast, nursing
👩‍🍼	woman feeding baby	baby, feeding, nursing, woman
👨‍🍼	man feeding baby	baby, feeding, man, nursing
🧑‍🍼	person feeding baby	baby, feeding, nursing, person
👼	baby angel	angel, baby, face, fairy tale, fantasy
🎅	Santa Claus	celebration, Christmas, claus, father, santa, Father Christmas
🤶	Mrs. Claus	celebration, Christmas, claus, mother, Mrs., Mrs Claus, Mrs Santa Claus, Mrs
🧑‍🎄	Mx Claus	Claus, christmas, Mx. Claus
🦸	superhero	good, hero, heroine, superpower
🦸‍♂️	man superhero	superhero, good, hero, man, superpower
🦸‍♀️	woman superhero	good, hero, heroine, superpower, woman
🦹	supervillain	criminal, evil, superpower, villain
🦹‍♂️	man supervillain	supervillain, criminal, evil, man, superpower, villain
🦹‍♀️	woman supervillain	supervillain, criminal, evil, superpower, villain, woman
🧙	mage	sorcerer, sorceress, witch, wizard
🧙‍♂️	man mage	mage, sorcerer, wizard
🧙‍♀️	woman mage	sorceress, witch
🧚	fairy	Oberon, Puck, Titania
🧚‍♂️	man fairy	fairy, Oberon, Puck
🧚‍♀️	woman fairy	Titania
🧛	vampire	Dracula, undead
🧛‍♂️	man vampire	vampire, Dracula, undead
🧛‍♀️	woman vampire	undead
🧜	merperson	mermaid, merman, merwoman
🧜‍♂️	merman	Triton
🧜‍♀️	mermaid	merwoman
🧝	elf	magical
🧝‍♂️	man elf	elf, magical
🧝‍♀️	woman elf	magical
🧞	genie	djinn
🧞‍♂️	man genie	genie, djinn
🧞‍♀️	woman genie	genie, djinn
🧟	zombie	undead, walking dead
🧟‍♂️	man zombie	zombie, undead, walking dead
🧟‍♀️	woman zombie	zombie, undead, walking dead
🧌	troll	fairy tale, fantasy, monster
🫈	hairy creature	
💆	person getting massage	face, massage, salon
💆‍♂️	man getting massage	getting massage, face, man, massage
💆‍♀️	woman getting massage	getting massage, face, massage, woman
💇	person getting haircut	barber, beauty, haircut, parlor, parlour, salon
💇‍♂️	man getting haircut	getting haircut, haircut, man, hairdresser
💇‍♀️	woman getting haircut	getting haircut, haircut, woman, hairdresser
🚶	person walking	hike, walk, walking
🚶‍♂️	man walking	walking, hike, man, walk
🚶‍♀️	woman walking	walking, hike, walk, woman
🚶‍➡️	person walking: facing right	walking facing right, hike, person walking, person walking facing right, walk, walking
🚶‍♀️‍➡️	woman walking: facing right	walking facing right, hike, walk, woman, woman walking, woman walking facing right
🚶‍♂️‍➡️	man walking: facing right	walking facing right, hike, man, man walking, man walking facing right, walk
🧍	person standing	stand, standing
🧍‍♂️	man standing	standing, man
🧍‍♀️	woman standing	standing, woman
🧎	person kneeling	kneel, kneeling
🧎‍♂️	man kneeling	kneeling, man
🧎‍♀️	woman kneeling	kneeling, woman
🧎‍➡️	person kneeling: facing right	kneeling facing right, kneel, kneeling, person kneeling, person kneeling facing right
🧎‍♀️‍➡️	woman kneeling: facing right	kneeling facing right, kneeling, woman, woman kneeling facing right
🧎‍♂️‍➡️	man kneeling: facing right	kneeling facing right, kneeling, man, man kneeling facing right
🧑‍🦯	person with white cane	accessibility, blind, person with guide cane, person with long mobility cane
🧑‍🦯‍➡️	person with white cane: facing right	with white cane facing right, accessibility, blind, person with white cane, person with white cane facing right, person with guide cane, person with guide cane facing right, person with long mobility cane, person with long mobility cane facing right
👨‍🦯	man with white cane	accessibility, blind, man, man with guide cane
👨‍🦯‍➡️	man with white cane: facing right	with white cane facing right, accessibility, blind, man, man with white cane, man with white cane facing right, man with guide cane, man with guide cane facing right
👩‍🦯	woman with white cane	accessibility, blind, woman, woman with guide cane
👩‍🦯‍➡️	woman with white cane: facing right	with white cane facing right, accessibility, blind, woman, woman with white cane, woman with white cane facing right, woman with guide cane, woman with guide cane facing right
🧑‍🦼	person in motorized wheelchair	accessibility, wheelchair, person in powered wheelchair, electric wheelchair, person in motorised wheelchair
🧑‍🦼‍➡️	person in motorized wheelchair: facing right	in motorized wheelchair facing right, accessibility, person in motorized wheelchair, person in motorized wheelchair facing right, wheelchair, person in powered wheelchair, person in powered wheelchair facing right, electric wheelchair, person in motorised wheelchair, person in motorised wheelchair facing right
👨‍🦼	man in motorized wheelchair	accessibility, man, wheelchair, man in powered wheelchair, electric wheelchair, man in motorised wheelchair
👨‍🦼‍➡️	man in motorized wheelchair: facing right	in motorized wheelchair facing right, accessibility, man, man in motorized wheelchair, man in motorized wheelchair facing right, wheelchair, man in powered wheelchair, man in powered wheelchair facing right, electric wheelchair, man in motorised wheelchair, man in motorised wheelchair facing right
👩‍🦼	woman in motorized wheelchair	accessibility, wheelchair, woman, woman in powered wheelchair, electric wheelchair, woman in motorised wheelchair
👩‍🦼‍➡️	woman in motorized wheelchair: facing right	in motorized wheelchair facing right, accessibility, wheelchair, woman, woman in motorized wheelchair, woman in motorized wheelchair facing right, woman in powered wheelchair, woman in powered wheelchair facing right, electric wheelchair, woman in motorised wheelchair, woman in motorised wheelchair facing right
🧑‍🦽	person in manual wheelchair	accessibility, wheelchair
🧑‍🦽‍➡️	person in manual wheelchair: facing right	in manual wheelchair facing right, accessibility, person in manual wheelchair, person in manual wheelchair facing right, wheelchair
👨‍🦽	man in manual wheelchair	accessibility, man, wheelchair
👨‍🦽‍➡️	man in manual wheelchair: facing right	in manual wheelchair facing right, accessibility, man, man in manual wheelchair, man in manual wheelchair facing right, wheelchair
👩‍🦽	woman in manual wheelchair	accessibility, wheelchair, woman
👩‍🦽‍➡️	woman in manual wheelchair: facing right	in manual wheelchair facing right, accessibility, wheelchair, woman, woman in manual wheelchair, woman in manual wheelchair facing right
🏃	person running	marathon, running
🏃‍♂️	man running	running, man, marathon, racing
🏃‍♀️	woman running	running, marathon, racing, woman
🏃‍➡️	person running: facing right	running facing right, marathon, person running, person running facing right, running
🏃‍♀️‍➡️	woman running: facing right	running facing right, marathon, racing, running, woman, woman running facing right
🏃‍♂️‍➡️	man running: facing right	running facing right, man, man running facing right, marathon, racing, running
🧑‍🩰	ballet dancer	
💃	woman dancing	dancing, woman, dance
🕺	man dancing	dance, man, dancing
🕴️	person in suit levitating	business, person, suit, in suit levitating
👯	people with bunny ears	bunny ear, dancer, partying
👯‍♂️	men with bunny ears	with bunny ears, bunny ear, dancer, men, partying
👯‍♀️	women with bunny ears	with bunny ears, bunny ear, dancer, partying, women
🧖	person in steamy room	sauna, steam room
🧖‍♂️	man in steamy room	in steamy room, sauna, steam room, man in steam room
🧖‍♀️	woman in steamy room	in steamy room, sauna, steam room, woman in steam room
🧗	person climbing	climber
🧗‍♂️	man climbing	climbing, climber
🧗‍♀️	woman climbing	climbing, climber
🤺	person fencing	fencer, fencing, sword
🏇	horse racing	horse, jockey, racehorse, racing
⛷️	skier	ski, snow
🏂	snowboarder	ski, snow, snowboard, ki
🏌️	person golfing	ball, golf, golfing, golfer
🏌️‍♂️	man golfing	golfing, golf, man, golfer
🏌️‍♀️	woman golfing	golfing, golf, woman, golfer
🏄	person surfing	surfing, surfer
🏄‍♂️	man surfing	surfing, man, surfer
🏄‍♀️	woman surfing	surfing, woman, surfer
🚣	person rowing boat	boat, rowboat, person
🚣‍♂️	man rowing boat	rowing boat, boat, man, rowboat
🚣‍♀️	woman rowing boat	rowing boat, boat, rowboat, woman
🏊	person swimming	swim, swimmer
🏊‍♂️	man swimming	swimming, man, swim, swimmer
🏊‍♀️	woman swimming	swimming, swim, woman, swimmer
⛹️	person bouncing ball	ball, bouncing ball
⛹️‍♂️	man bouncing ball	bouncing ball, ball, man
⛹️‍♀️	woman bouncing ball	bouncing ball, ball, woman
🏋️	person lifting weights	lifter, weight, lifting weights, weightlifter
🏋️‍♂️	man lifting weights	lifting weights, man, weight lifter
🏋️‍♀️	woman lifting weights	lifting weights, weight lifter, woman
🚴	person biking	bicycle, biking, cyclist, person riding a bike
🚴‍♂️	man biking	biking, bicycle, cyclist, man, cycling, man riding a bike
🚴‍♀️	woman biking	biking, bicycle, cyclist, woman, cycling, woman riding a bike
🚵	person mountain biking	bicycle, bicyclist, bike, cyclist, mountain
🚵‍♂️	man mountain biking	mountain biking, bicycle, bike, cyclist, man, mountain
🚵‍♀️	woman mountain biking	mountain biking, bicycle, bike, biking, cyclist, mountain, woman
🤸	person cartwheeling	cartwheel, gymnastics
🤸‍♂️	man cartwheeling	cartwheeling, cartwheel, gymnastics, man
🤸‍♀️	woman cartwheeling	cartwheeling, cartwheel, gymnastics, woman
🤼	people wrestling	wrestle, wrestler
🤼‍♂️	men wrestling	wrestling, men, wrestle
🤼‍♀️	women wrestling	wrestling, women, wrestle
🤽	person playing water polo	polo, water
🤽‍♂️	man playing water polo	playing water polo, man, water polo
🤽‍♀️	woman playing water polo	playing water polo, water polo, woman
🤾	person playing handball	ball, handball
🤾‍♂️	man playing handball	playing handball, handball, man
🤾‍♀️	woman playing handball	playing handball, handball, woman
🤹	person juggling	balance, juggle, multitask, skill, multi-task
🤹‍♂️	man juggling	juggling, man, multitask, multi-task
🤹‍♀️	woman juggling	juggling, multitask, woman, multi-task
🧘	person in lotus position	meditation, yoga
🧘‍♂️	man in lotus position	meditation, yoga
🧘‍♀️	woman in lotus position	in lotus position, meditation, yoga
🛀	person taking bath	bath, bathtub, tub
🛌	person in bed	hotel, sleep, good night, sleeping
🧑‍🤝‍🧑	people holding hands	couple, hand, hold, holding hands, person
👭	women holding hands	couple, hand, holding hands, women, two women holding hands
👫	woman and man holding hands	couple, hand, hold, holding hands, man, woman, man and woman holding hands
👬	men holding hands	couple, Gemini, holding hands, man, men, twins, zodiac
💏	kiss	couple
👩‍❤️‍💋‍👨	kiss: woman, man	woman, man, couple, kiss, man, woman
👨‍❤️‍💋‍👨	kiss: man, man	man, man, couple, kiss, man
👩‍❤️‍💋‍👩	kiss: woman, woman	woman, woman, couple, kiss, woman
💑	couple with heart	couple, love
👩‍❤️‍👨	couple with heart: woman, man	with heart: woman, man, couple, couple with heart, love, man, woman
👨‍❤️‍👨	couple with heart: man, man	with heart: man, man, couple, couple with heart, love, man
👩‍❤️‍👩	couple with heart: woman, woman	with heart: woman, woman, couple, couple with heart, love, woman
👨‍👩‍👦	family: man, woman, boy	boy, family, man, woman
👨‍👩‍👧	family: man, woman, girl	family, girl, man, woman
👨‍👩‍👧‍👦	family: man, woman, girl, boy	boy, family, girl, man, woman
👨‍👩‍👦‍👦	family: man, woman, boy, boy	boy, family, man, woman
👨‍👩‍👧‍👧	family: man, woman, girl, girl	family, girl, man, woman
👨‍👨‍👦	family: man, man, boy	boy, family, man
👨‍👨‍👧	family: man, man, girl	family, girl, man
👨‍👨‍👧‍👦	family: man, man, girl, boy	boy, family, girl, man
👨‍👨‍👦‍👦	family: man, man, boy, boy	boy, family, man
👨‍👨‍👧‍👧	family: man, man, girl, girl	family, girl, man
👩‍👩‍👦	family: woman, woman, boy	boy, family, woman
👩‍👩‍👧	family: woman, woman, girl	family, girl, woman
👩‍👩‍👧‍👦	family: woman, woman, girl, boy	boy, family, girl, woman
👩‍👩‍👦‍👦	family: woman, woman, boy, boy	boy, family, woman
👩‍👩‍👧‍👧	family: woman, woman, girl, girl	family, girl, woman
👨‍👦	family: man, boy	boy, family, man
👨‍👦‍👦	family: man, boy, boy	boy, family, man
👨‍👧	family: man, girl	family, girl, man
👨‍👧‍👦	family: man, girl, boy	boy, family, girl, man
👨‍👧‍👧	family: man, girl, girl	family, girl, man
👩‍👦	family: woman, boy	boy, family, woman
👩‍👦‍👦	family: woman, boy, boy	boy, family, woman
👩‍👧	family: woman, girl	family, girl, woman
👩‍👧‍👦	family: woman, girl, boy	boy, family, girl, woman
👩‍👧‍👧	family: woman, girl, girl	family, girl, woman
🗣️	speaking head	face, head, silhouette, speak, speaking
👤	bust in silhouette	bust, silhouette
👥	busts in silhouette	bust, silhouette
🫂	people hugging	goodbye, hello, hug, thanks
👪	family	
🧑‍🧑‍🧒	family: adult, adult, child	
🧑‍🧑‍🧒‍🧒	family: adult, adult, child, child	
🧑‍🧒	family: adult, child	
🧑‍🧒‍🧒	family: adult, child, child	
👣	footprints	clothing, footprint, print
🫆	fingerprint	
🐵	monkey face	face, monkey
🐒	monkey	
🦍	gorilla	
🦧	orangutan	ape
🐶	dog face	dog, face, pet
🐕	dog	pet
🦮	guide dog	accessibility, blind, guide
🐕‍🦺	service dog	accessibility, assistance, dog, service
🐩	poodle	dog
🐺	wolf	face
🦊	fox	face
🦝	raccoon	curious, sly
🐱	cat face	cat, face, pet
🐈	cat	pet
🐈‍⬛	black cat	black, cat, unlucky
🦁	lion	face, Leo, zodiac
🐯	tiger face	face, tiger
🐅	tiger	
🐆	leopard	
🐴	horse face	face, horse
🫎	moose	animal, antlers, elk, mammal
🫏	donkey	animal, ass, burro, mammal, mule, stubborn
🐎	horse	equestrian, racehorse, racing
🦄	unicorn	face
🦓	zebra	stripe
🦌	deer	stag
🦬	bison	buffalo, herd, wisent
🐮	cow face	cow, face
🐂	ox	bull, Taurus, zodiac
🐃	water buffalo	buffalo, water
🐄	cow	
🐷	pig face	face, pig
🐖	pig	sow
🐗	boar	pig
🐽	pig nose	face, nose, pig
🐏	ram	Aries, male, sheep, zodiac
🐑	ewe	female, sheep
🐐	goat	Capricorn, zodiac
🐪	camel	dromedary, hump
🐫	two-hump camel	bactrian, camel, hump
🦙	llama	alpaca, guanaco, vicuña, wool
🦒	giraffe	spots
🐘	elephant	
🦣	mammoth	extinction, large, tusk, woolly, extinct
🦏	rhinoceros	rhino
🦛	hippopotamus	hippo
🐭	mouse face	face, mouse, pet
🐁	mouse	pet, rodent
🐀	rat	pet, rodent
🐹	hamster	face, pet
🐰	rabbit face	bunny, face, pet, rabbit
🐇	rabbit	bunny, pet
🐿️	chipmunk	squirrel
🦫	beaver	dam
🦔	hedgehog	spiny
🦇	bat	vampire
🐻	bear	face
🐻‍❄️	polar bear	bear, arctic, white
🐨	koala	bear, face, marsupial
🐼	panda	face
🦥	sloth	lazy, slow
🦦	otter	fishing, playful
🦨	skunk	stink
🦘	kangaroo	Australia, joey, jump, marsupial
🦡	badger	honey badger, pester
🐾	paw prints	feet, paw, print
🦃	turkey	bird, poultry
🐔	chicken	bird, poultry
🐓	rooster	bird
🐣	hatching chick	baby, bird, chick, hatching
🐤	baby chick	baby, bird, chick
🐥	front-facing baby chick	baby, bird, chick
🐦	bird	
🐧	penguin	bird
🕊️	dove	bird, fly, peace
🦅	eagle	bird, bird of prey
🦆	duck	bird
🦢	swan	bird, cygnet, ugly duckling
🦉	owl	bird, wise, bird of prey
🦤	dodo	extinction, large, Mauritius
🪶	feather	bird, flight, light, plumage
🦩	flamingo	flamboyant, tropical
🦚	peacock	bird, ostentatious, peahen, proud
🦜	parrot	bird, pirate, talk
🪽	wing	angelic, aviation, bird, flying, mythology
🐦‍⬛	black bird	bird, black, crow, raven, rook
🪿	goose	bird, fowl, honk, silly
🐦‍🔥	phoenix	fantasy, firebird, rebirth, reincarnation
🐸	frog	face
🐊	crocodile	
🐢	turtle	terrapin, tortoise
🦎	lizard	reptile
🐍	snake	bearer, Ophiuchus, serpent, zodiac
🐲	dragon face	dragon, face, fairy tale
🐉	dragon	fairy tale
🦕	sauropod	brachiosaurus, brontosaurus, diplodocus
🦖	T-Rex	Tyrannosaurus Rex
🐳	spouting whale	face, spouting, whale
🐋	whale	
🐬	dolphin	flipper, porpoise
🫍	orca	
🦭	seal	sea Lion
🐟	fish	Pisces, zodiac
🐠	tropical fish	fish, tropical, reef fish
🐡	blowfish	fish
🦈	shark	fish
🐙	octopus	
🐚	spiral shell	shell, spiral
🪸	coral	ocean, reef
🪼	jellyfish	burn, invertebrate, jelly, marine, ouch, stinger
🦀	crab	Cancer, zodiac, crustacean, seafood, shellfish
🦞	lobster	bisque, claws, seafood, shellfish
🦐	shrimp	food, shellfish, small, prawn, seafood
🦑	squid	food, molusc, decapod, seafood
🦪	oyster	diving, pearl
🐌	snail	mollusc
🦋	butterfly	insect, pretty, moth
🫌	monarch butterfly	
🐛	bug	insect, caterpillar, worm
🐜	ant	insect
🐝	honeybee	bee, insect
🪲	beetle	bug, insect
🐞	lady beetle	beetle, insect, ladybird, ladybug
🦗	cricket	grasshopper
🪳	cockroach	insect, pest, roach
🕷️	spider	insect, arachnid
🕸️	spider web	spider, web
🦂	scorpion	scorpio, zodiac
🦟	mosquito	disease, fever, malaria, pest, virus, dengue, insect, mozzie
🪰	fly	disease, maggot, pest, rotting
🪱	worm	annelid, earthworm, parasite
🦠	microbe	amoeba, bacteria, virus
💐	bouquet	flower
🌸	cherry blossom	blossom, cherry, flower
💮	white flower	flower
🪷	lotus	Buddhism, flower, Hinduism, purity
🏵️	rosette	plant
🌹	rose	flower
🥀	wilted flower	flower, wilted
🌺	hibiscus	flower
🌻	sunflower	flower, sun
🌼	blossom	flower
🌷	tulip	flower
🪻	hyacinth	bluebonnet, flower, lavender, lupine, snapdragon
🌱	seedling	young
🪴	potted plant	boring, grow, house, nurturing, plant, useless, pot plant
🌲	evergreen tree	tree
🌳	deciduous tree	deciduous, shedding, tree
🌴	palm tree	palm, tree
🌵	cactus	plant
🌾	sheaf of rice	ear, grain, rice, sheaf
🌿	herb	leaf
☘️	shamrock	plant
🍀	four leaf clover	4, clover, four, four-leaf clover, leaf
🍁	maple leaf	falling, leaf, maple
🍂	fallen leaf	falling, leaf
🍃	leaf fluttering in wind	blow, flutter, leaf, wind
🪹	empty nest	nesting
🪺	nest with eggs	nesting
🍄	mushroom	toadstool
🪾	leafless tree	
🍇	grapes	fruit, grape
🍈	melon	fruit
🍉	watermelon	fruit
🍊	tangerine	fruit, orange, mandarin
🍋	lemon	citrus, fruit
🍋‍🟩	lime	citrus, fruit, tropical
🍌	banana	fruit
🍍	pineapple	fruit
🥭	mango	fruit, tropical
🍎	red apple	apple, fruit, red
🍏	green apple	apple, fruit, green
🍐	pear	fruit
🍑	peach	fruit
🍒	cherries	berries, cherry, fruit, red
🍓	strawberry	berry, fruit
🫐	blueberries	berry, bilberry, blue, blueberry
🥝	kiwi fruit	food, fruit, kiwi
🍅	tomato	fruit, vegetable
🫒	olive	food
🥥	coconut	palm, piña colada
🥑	avocado	food, fruit
🍆	eggplant	aubergine, vegetable
🥔	potato	food, vegetable
🥕	carrot	food, vegetable
🌽	ear of corn	corn, ear, maize, maze, corn on the cob, sweetcorn
🌶️	hot pepper	hot, pepper, chilli
🫑	bell pepper	capsicum, pepper, vegetable, sweet pepper
🥒	cucumber	food, pickle, vegetable
🫝	pickle	
🥬	leafy green	bok choy, cabbage, kale, lettuce, pak choi
🥦	broccoli	wild cabbage
🧄	garlic	flavoring, flavouring
🧅	onion	flavoring, flavouring
🥜	peanuts	food, nut, peanut, vegetable, nuts
🫘	beans	food, kidney, legume, kidney bean, kidney beans
🌰	chestnut	plant, nut
🫚	ginger root	beer, root, spice, ginger, root ginger
🫛	pea pod	beans, edamame, legume, pea, pod, vegetable
🍄‍🟫	brown mushroom	food, fungus, nature, vegetable
🫜	root vegetable	
🍞	bread	loaf
🥐	croissant	bread, breakfast, food, french, roll, crescent
🥖	baguette bread	baguette, bread, food, french, French stick
🫓	flatbread	arepa, lavash, naan, pita
🥨	pretzel	twisted
🥯	bagel	bakery, breakfast, schmear
🥞	pancakes	breakfast, crêpe, food, hotcake, pancake, crepe
🧇	waffle	breakfast, indecisive, iron, unclear, vague, waffle with butter
🧀	cheese wedge	cheese
🍖	meat on bone	bone, meat
🍗	poultry leg	bone, chicken, drumstick, leg, poultry
🥩	cut of meat	chop, lambchop, porkchop, steak, lamb chop, pork chop
🥓	bacon	breakfast, food, meat
🍔	hamburger	burger, beefburger
🍟	french fries	french, fries, chips
🍕	pizza	cheese, slice
🌭	hot dog	frankfurter, hotdog, sausage, frank
🥪	sandwich	bread
🌮	taco	mexican
🌯	burrito	mexican, wrap
🫔	tamale	mexican, wrapped
🥙	stuffed flatbread	falafel, flatbread, food, gyro, kebab, stuffed, pita roll
🧆	falafel	chickpea, meatball, chick pea
🥚	egg	breakfast, food
🍳	cooking	breakfast, egg, frying, pan
🥘	shallow pan of food	casserole, food, paella, pan, shallow
🍲	pot of food	pot, stew
🫕	fondue	cheese, chocolate, melted, pot, Swiss
🥣	bowl with spoon	breakfast, cereal, congee
🥗	green salad	food, green, salad, garden
🍿	popcorn	
🧈	butter	dairy
🧂	salt	condiment, shaker
🥫	canned food	can
🍱	bento box	bento, box
🍘	rice cracker	cracker, rice
🍙	rice ball	ball, Japanese, rice
🍚	cooked rice	cooked, rice
🍛	curry rice	curry, rice
🍜	steaming bowl	bowl, noodle, ramen, steaming
🍝	spaghetti	pasta
🍠	roasted sweet potato	potato, roasted, sweet
🍢	oden	kebab, seafood, skewer, stick
🍣	sushi	
🍤	fried shrimp	fried, prawn, shrimp, tempura, battered
🍥	fish cake with swirl	cake, fish, pastry, swirl, narutomaki
🥮	moon cake	autumn, festival, yuèbǐng
🍡	dango	dessert, Japanese, skewer, stick, sweet
🥟	dumpling	empanada, gyōza, jiaozi, pierogi, potsticker, pastie, samosa
🥠	fortune cookie	prophecy
🥡	takeout box	oyster pail, takeaway box, takeaway container, takeout
🍦	soft ice cream	cream, dessert, ice, icecream, soft, sweet, ice cream, soft serve, soft-serve ice cream
🍧	shaved ice	dessert, ice, shaved, sweet, granita
🍨	ice cream	cream, dessert, ice, sweet
🍩	doughnut	breakfast, dessert, donut, sweet
🍪	cookie	dessert, sweet, biscuit
🎂	birthday cake	birthday, cake, celebration, dessert, pastry, sweet
🍰	shortcake	cake, dessert, pastry, slice, sweet
🧁	cupcake	bakery, sweet
🥧	pie	filling, pastry
🍫	chocolate bar	bar, chocolate, dessert, sweet
🍬	candy	dessert, sweet, sweets
🍭	lollipop	candy, dessert, sweet
🍮	custard	dessert, pudding, sweet, baked custard
🍯	honey pot	honey, honeypot, pot, sweet
🍼	baby bottle	baby, bottle, drink, milk
🥛	glass of milk	drink, glass, milk
☕	hot beverage	beverage, coffee, drink, hot, steaming, tea
🫖	teapot	drink, pot, tea
🍵	teacup without handle	beverage, cup, drink, tea, teacup
🍶	sake	bar, beverage, bottle, cup, drink, saké
🍾	bottle with popping cork	bar, bottle, cork, drink, popping, bubbly
🍷	wine glass	bar, beverage, drink, glass, wine
🍸	cocktail glass	bar, cocktail, drink, glass
🍹	tropical drink	bar, drink, tropical
🍺	beer mug	bar, beer, drink, mug
🍻	clinking beer mugs	bar, beer, clink, drink, mug, cheers
🥂	clinking glasses	celebrate, clink, drink, glass, cheers
🥃	tumbler glass	glass, liquor, shot, tumbler, whisky, whiskey
🫗	pouring liquid	drink, empty, glass, spill
🥤	cup with straw	juice, soda
🧋	bubble tea	bubble, milk, pearl, tea, boba
🧃	beverage box	beverage, box, juice, straw, sweet, drink carton, juice box, popper
🧉	mate	drink, maté
🧊	ice	cold, ice cube, iceberg
🥢	chopsticks	hashi, pair of chopsticks
🍽️	fork and knife with plate	cooking, fork, knife, plate, dishware
🍴	fork and knife	cooking, cutlery, fork, knife, knife and fork
🥄	spoon	tableware
🔪	kitchen knife	cooking, hocho, knife, tool, weapon
🫙	jar	condiment, container, empty, sauce, store
🏺	amphora	Aquarius, cooking, drink, jug, zodiac, jar
🎃	jack-o-lantern	celebration, halloween, jack, lantern, jack-o’-lantern
🎄	Christmas tree	celebration, Christmas, tree
🎆	fireworks	celebration
🎇	sparkler	celebration, fireworks, sparkle
🧨	firecracker	dynamite, explosive, fireworks
✨	sparkles	*, sparkle, star
🎈	balloon	celebration
🎉	party popper	celebration, party, popper, tada, ta-da
🎊	confetti ball	ball, celebration, confetti
🎋	tanabata tree	banner, celebration, Japanese, tree
🎍	pine decoration	bamboo, celebration, Japanese, pine, decoration
🎎	Japanese dolls	celebration, doll, festival, Japanese
🎏	carp streamer	carp, celebration, streamer, carp wind sock, Japanese wind socks, koinobori
🎐	wind chime	bell, celebration, chime, wind
🎑	moon viewing ceremony	celebration, ceremony, moon, moon-viewing ceremony
🧧	red envelope	gift, good luck, hóngbāo, lai see, money
🎀	ribbon	celebration
🎁	wrapped gift	box, celebration, gift, present, wrapped
🎗️	reminder ribbon	celebration, reminder, ribbon, Activities
🎟️	admission tickets	admission, ticket, Activities, entry
🎫	ticket	admission
🎖️	military medal	celebration, medal, military, Activities
🏆	trophy	prize, celebration
🏅	sports medal	medal, celebration, sports
🥇	1st place medal	first, gold, medal
🥈	2nd place medal	medal, second, silver
🥉	3rd place medal	bronze, medal, third
⚽	soccer ball	ball, football, soccer
⚾	baseball	ball
🥎	softball	ball, glove, underarm
🏀	basketball	ball, hoop
🏐	volleyball	ball, game
🏈	american football	american, ball, football
🏉	rugby football	ball, football, rugby, australian football, rugby ball, rugby league, rugby union
🎾	tennis	ball, racquet
🥏	flying disc	ultimate, frisbee
🎳	bowling	ball, game, tenpin bowling
🏏	cricket game	ball, bat, game, cricket, cricket match
🏑	field hockey	ball, field, game, hockey, stick
🏒	ice hockey	game, hockey, ice, puck, stick
🥍	lacrosse	ball, goal, stick
🏓	ping pong	ball, bat, game, paddle, table tennis, ping-pong
🏸	badminton	birdie, game, racquet, shuttlecock
🥊	boxing glove	boxing, glove
🥋	martial arts uniform	judo, karate, martial arts, taekwondo, uniform, MMA
🥅	goal net	goal, net, goal cage
⛳	flag in hole	golf, hole, flag
⛸️	ice skate	ice, skate, Activities, ice skating
🎣	fishing pole	fish, pole, fishing, rod, fishing rod
🤿	diving mask	diving, scuba, snorkeling, snorkelling
🎽	running shirt	athletics, running, sash, shirt
🎿	skis	ski, snow, skiing
🛷	sled	sledge, sleigh
🥌	curling stone	game, rock, curling, stone, curling rock
🎯	bullseye	dart, direct hit, game, hit, target, bull’s-eye
🪀	yo-yo	fluctuate, toy
🪁	kite	fly, soar
🔫	water pistol	gun, handgun, pistol, revolver, tool, weapon, water, toy
🎱	pool 8 ball	8, ball, billiard, eight, game, magic 8 ball
🔮	crystal ball	ball, crystal, fairy tale, fantasy, fortune, tool
🪄	magic wand	magic, witch, wizard
🎮	video game	controller, game
🕹️	joystick	game, video game, Activities
🎰	slot machine	game, slot, pokie, pokies
🎲	game die	dice, die, game
🧩	puzzle piece	clue, interlocking, jigsaw, piece, puzzle
🧸	teddy bear	plaything, plush, stuffed, toy
🪅	piñata	celebration, party
🪩	mirror ball	dance, disco, glitter, party
🪆	nesting dolls	doll, nesting, russia, babushka, matryoshka, Russian dolls
♠️	spade suit	card, game, Activities
♥️	heart suit	card, game, Activities
♦️	diamond suit	card, game, Activities, diamonds
♣️	club suit	card, game, Activities, clubs
♟️	chess pawn	chess, dupe, expendable, Activities
🃏	joker	card, game, wildcard
🀄	mahjong red dragon	game, mahjong, red
🎴	flower playing cards	card, flower, game, Japanese, playing
🎭	performing arts	art, mask, performing, theater, theatre
🖼️	framed picture	art, frame, museum, painting, picture, Activities
🎨	artist palette	art, museum, painting, palette
🧵	thread	needle, sewing, spool, string
🪡	sewing needle	embroidery, needle, sewing, stitches, sutures, tailoring, needle and thread
🧶	yarn	ball, crochet, knit
🪢	knot	rope, tangled, tie, twine, twist
🌍	globe showing Europe-Africa	Africa, earth, Europe, globe, world
🌎	globe showing Americas	Americas, earth, globe, world
🌏	globe showing Asia-Australia	Asia, Australia, earth, globe, world
🌐	globe with meridians	earth, globe, meridians, world
🗺️	world map	map, world
🗾	map of Japan	Japan, map
🧭	compass	magnetic, navigation, orienteering
🏔️	snow-capped mountain	cold, mountain, snow
⛰️	mountain	
🛘	landslide	
🌋	volcano	eruption, mountain
🗻	mount fuji	fuji, mountain
🏕️	camping	
🏖️	beach with umbrella	beach, umbrella
🏜️	desert	
🏝️	desert island	desert, island
🏞️	national park	park
🏟️	stadium	arena
🏛️	classical building	classical, column
🏗️	building construction	construction
🧱	brick	bricks, clay, mortar, wall
🪨	rock	boulder, heavy, solid, stone
🪵	wood	log, lumber, timber
🛖	hut	house, roundhouse, yurt
🏘️	houses	
🏚️	derelict house	derelict, house
🏠	house	home
🏡	house with garden	garden, home, house
🏢	office building	building
🏣	Japanese post office	Japanese, post
🏤	post office	European, post
🏥	hospital	doctor, medicine
🏦	bank	building
🏨	hotel	building
🏩	love hotel	hotel, love
🏪	convenience store	convenience, store, dépanneur
🏫	school	building
🏬	department store	department, store
🏭	factory	building
🏯	Japanese castle	castle, Japanese
🏰	castle	European
💒	wedding	chapel, romance
🗼	Tokyo tower	Tokyo, tower
🗽	Statue of Liberty	liberty, statue
⛪	church	Christian, cross, religion
🕌	mosque	islam, Muslim, religion
🛕	hindu temple	hindu, temple
🕍	synagogue	Jew, Jewish, religion, temple, shul
⛩️	shinto shrine	religion, shinto, shrine
🕋	kaaba	islam, Muslim, religion
⛲	fountain	
⛺	tent	camping
🌁	foggy	fog
🌃	night with stars	night, star, starry night
🏙️	cityscape	city, skyline
🌄	sunrise over mountains	morning, mountain, sun, sunrise
🌅	sunrise	morning, sun
🌆	cityscape at dusk	city, dusk, evening, landscape, sunset, skyline at dusk
🌇	sunset	dusk, sun
🌉	bridge at night	bridge, night
♨️	hot springs	hot, hotsprings, springs, steaming
🎠	carousel horse	carousel, horse, merry-go-round
🛝	playground slide	amusement park, play, theme park
🎡	ferris wheel	amusement park, ferris, wheel, theme park
🎢	roller coaster	amusement park, coaster, roller, theme park
💈	barber pole	barber, haircut, pole
🎪	circus tent	circus, tent, big top
🚂	locomotive	engine, railway, steam, train
🚃	railway car	car, electric, railway, train, tram, trolleybus, railway carriage, train carriage, trolley bus
🚄	high-speed train	railway, shinkansen, speed, train
🚅	bullet train	bullet, railway, shinkansen, speed, train
🚆	train	railway
🚇	metro	subway, tube, underground
🚈	light rail	railway
🚉	station	railway, train
🚊	tram	trolleybus, light rail, oncoming, oncoming light rail, car, streetcar, tramcar, trolley, trolley bus
🚝	monorail	vehicle
🚞	mountain railway	car, mountain, railway
🚋	tram car	car, tram, trolleybus, trolley bus, streetcar, tramcar, trolley
🚌	bus	vehicle
🚍	oncoming bus	bus, oncoming
🚎	trolleybus	bus, tram, trolley, streetcar
🚐	minibus	bus
🚑	ambulance	vehicle
🚒	fire engine	engine, fire, truck
🚓	police car	car, patrol, police
🚔	oncoming police car	car, oncoming, police
🚕	taxi	vehicle
🚖	oncoming taxi	oncoming, taxi
🚗	automobile	car
🚘	oncoming automobile	automobile, car, oncoming
🚙	sport utility vehicle	recreational, sport utility, 4x4, off-road vehicle, 4WD, four-wheel drive, SUV
🛻	pickup truck	pick-up, pickup, truck, ute
🚚	delivery truck	delivery, truck
🚛	articulated lorry	lorry, semi, truck, articulated truck
🚜	tractor	vehicle
🏎️	racing car	car, racing
🏍️	motorcycle	racing
🛵	motor scooter	motor, scooter
🦽	manual wheelchair	accessibility
🦼	motorized wheelchair	accessibility, powered wheelchair, mobility scooter
🛺	auto rickshaw	tuk tuk, tuk-tuk, tuktuk
🚲	bicycle	bike
🛴	kick scooter	kick, scooter
🛹	skateboard	board
🛼	roller skate	roller, skate, rollerskate
🚏	bus stop	bus, busstop, stop
🛣️	motorway	highway, road, freeway
🛤️	railway track	railway, train
🛢️	oil drum	drum, oil
⛽	fuel pump	diesel, fuel, fuelpump, gas, pump, station, petrol pump
🛞	wheel	circle, tire, turn, tyre
🚨	police car light	beacon, car, light, police, revolving
🚥	horizontal traffic light	light, signal, traffic, horizontal traffic lights, lights
🚦	vertical traffic light	light, signal, traffic, lights, vertical traffic lights
🛑	stop sign	octagonal, sign, stop
🚧	construction	barrier
🛙	lighthouse	
⚓	anchor	ship, tool
🛟	ring buoy	float, life preserver, life saver, rescue, safety, lifebuoy, buoy
⛵	sailboat	boat, resort, sea, yacht
🛶	canoe	boat
🚤	speedboat	boat
🛳️	passenger ship	passenger, ship
⛴️	ferry	boat, passenger
🛥️	motor boat	boat, motorboat
🚢	ship	boat, passenger
✈️	airplane	aeroplane, flight
🛩️	small airplane	aeroplane, airplane, small plane
🛫	airplane departure	aeroplane, airplane, check-in, departure, departures, take-off, flight departure, plane departure
🛬	airplane arrival	aeroplane, airplane, arrivals, arriving, landing
🪂	parachute	hang-glide, parasail, skydive, parascend
💺	seat	chair
🚁	helicopter	vehicle
🚟	suspension railway	railway, suspension, cable
🚠	mountain cableway	cable, gondola, mountain, cableway
🚡	aerial tramway	aerial, cable, car, gondola, tramway
🛰️	satellite	space
🚀	rocket	space
🛸	flying saucer	UFO, spaceship
🛎️	bellhop bell	bell, bellhop, hotel, porter
🧳	luggage	packing, travel
⌛	hourglass done	sand, timer, hourglass
⏳	hourglass not done	hourglass, sand, timer
⌚	watch	clock
⏰	alarm clock	alarm, clock
⏱️	stopwatch	clock, time
⏲️	timer clock	clock, timer, time
🕰️	mantelpiece clock	clock, time
🕛	twelve o’clock	00, 12, 12:00, clock, o’clock, twelve
🕧	twelve-thirty	12, 12:30, clock, thirty, twelve, 12.30, half past twelve
🕐	one o’clock	00, 1, 1:00, clock, o’clock, one
🕜	one-thirty	1, 1:30, clock, one, thirty, 1.30, half past one
🕑	two o’clock	00, 2, 2:00, clock, o’clock, two
🕝	two-thirty	2, 2:30, clock, thirty, two, 2.30, half past two
🕒	three o’clock	00, 3, 3:00, clock, o’clock, three
🕞	three-thirty	3, 3:30, clock, thirty, three, 3.30, half past three
🕓	four o’clock	00, 4, 4:00, clock, four, o’clock
🕟	four-thirty	4, 4:30, clock, four, thirty, 4.30, half past four
🕔	five o’clock	00, 5, 5:00, clock, five, o’clock
🕠	five-thirty	5, 5:30, clock, five, thirty, 5.30, half past five
🕕	six o’clock	00, 6, 6:00, clock, o’clock, six
🕡	six-thirty	6, 6:30, clock, six, thirty, 6.30, half past six
🕖	seven o’clock	00, 7, 7:00, clock, o’clock, seven
🕢	seven-thirty	7, 7:30, clock, seven, thirty, 7.30, half past seven
🕗	eight o’clock	00, 8, 8:00, clock, eight, o’clock
🕣	eight-thirty	8, 8:30, clock, eight, thirty, 8.30, half past eight
🕘	nine o’clock	00, 9, 9:00, clock, nine, o’clock
🕤	nine-thirty	9, 9:30, clock, nine, thirty, 9.30, half past nine
🕙	ten o’clock	00, 10, 10:00, clock, o’clock, ten
🕥	ten-thirty	10, 10:30, clock, ten, thirty, 10.30, half past ten
🕚	eleven o’clock	00, 11, 11:00, clock, eleven, o’clock
🕦	eleven-thirty	11, 11:30, clock, eleven, thirty, 11.30, half past eleven
🌑	new moon	dark, moon
🌒	waxing crescent moon	crescent, moon, waxing
🌓	first quarter moon	moon, quarter
🌔	waxing gibbous moon	gibbous, moon, waxing
🌕	full moon	full, moon
🌖	waning gibbous moon	gibbous, moon, waning
🌗	last quarter moon	moon, quarter
🌘	waning crescent moon	crescent, moon, waning
🌙	crescent moon	crescent, moon
🌚	new moon face	face, moon
🌛	first quarter moon face	face, moon, quarter
🌜	last quarter moon face	face, moon, quarter
🌡️	thermometer	weather, sky & weather
☀️	sun	bright, rays, sunny, sky & weather
🌝	full moon face	bright, face, full, moon, full-moon face
🌞	sun with face	bright, face, sun
🪐	ringed planet	saturn, saturnine
⭐	star	
🌟	glowing star	glittery, glow, shining, sparkle, star
🌠	shooting star	falling, shooting, star
🌌	milky way	space, Milky, Way
☁️	cloud	weather, sky & weather
⛅	sun behind cloud	cloud, sun
⛈️	cloud with lightning and rain	cloud, rain, thunder, sky & weather
🌤️	sun behind small cloud	cloud, sun, sky & weather
🌥️	sun behind large cloud	cloud, sun, sky & weather
🌦️	sun behind rain cloud	cloud, rain, sun, sky & weather
🌧️	cloud with rain	cloud, rain, sky & weather
🌨️	cloud with snow	cloud, cold, snow, sky & weather
🌩️	cloud with lightning	cloud, lightning, sky & weather
🌪️	tornado	cloud, whirlwind, sky & weather
🌫️	fog	cloud, sky & weather
🌬️	wind face	blow, cloud, face, wind, sky & weather
🌀	cyclone	dizzy, hurricane, twister, typhoon
🌈	rainbow	rain
🌂	closed umbrella	clothing, rain, umbrella
☂️	umbrella	clothing, rain, sky & weather
☔	umbrella with rain drops	clothing, drop, rain, umbrella
⛱️	umbrella on ground	rain, sun, umbrella, sky & weather, beach, sand
⚡	high voltage	danger, electric, lightning, voltage, zap
❄️	snowflake	cold, snow, sky & weather
☃️	snowman	cold, snow, sky & weather
⛄	snowman without snow	cold, snow, snowman
☄️	comet	space, sky & weather
🪋	meteor	
🔥	fire	flame, tool
💧	droplet	cold, comic, drop, sweat
🌊	water wave	ocean, water, wave
👓	glasses	clothing, eye, eyeglasses, eyewear
🕶️	sunglasses	dark, eye, eyewear, glasses, Objects, sunnies
🥽	goggles	eye protection, swimming, welding
🥼	lab coat	doctor, experiment, scientist
🦺	safety vest	emergency, safety, vest, hi-vis, high-vis, jacket, life jacket
👔	necktie	clothing, tie
👕	t-shirt	clothing, shirt, tshirt, tee, tee-shirt
👖	jeans	clothing, pants, trousers
🧣	scarf	neck
🧤	gloves	hand
🧥	coat	jacket
🧦	socks	stocking
👗	dress	clothing, woman’s clothes
👘	kimono	clothing
🥻	sari	clothing, dress
🩱	one-piece swimsuit	bathing suit, swimming costume
🩲	briefs	bathing suit, one-piece, swimsuit, underwear, pants, bathers, speedos
🩳	shorts	bathing suit, pants, underwear, boardshorts, swim shorts, boardies
👙	bikini	clothing, swim, swim suit, two-piece
👚	woman’s clothes	clothing, woman, blouse, top
🪭	folding hand fan	cooling, dance, fan, flutter, hot, shy
👛	purse	clothing, coin, accessories
👜	handbag	bag, clothing, purse, accessories, tote
👝	clutch bag	bag, clothing, pouch, accessories
🛍️	shopping bags	bag, hotel, shopping, Objects
🎒	backpack	bag, rucksack, satchel, school
🩴	thong sandal	beach sandals, sandals, thong sandals, thongs, zōri, flip-flop, flipflop, zori, beach sandal, sandal, thong
👞	man’s shoe	clothing, man, shoe
👟	running shoe	athletic, clothing, shoe, sneaker, runners, trainer
🥾	hiking boot	backpacking, boot, camping, hiking
🥿	flat shoe	ballet flat, slip-on, slipper, pump
👠	high-heeled shoe	clothing, heel, shoe, woman, stiletto
👡	woman’s sandal	clothing, sandal, shoe, woman
🩰	ballet shoes	ballet, dance
👢	woman’s boot	boot, clothing, shoe, woman
🪮	hair pick	Afro, comb, hair, pick
👑	crown	clothing, king, queen
👒	woman’s hat	clothing, hat, woman
🎩	top hat	clothing, hat, top, tophat
🎓	graduation cap	cap, celebration, clothing, graduation, hat
🧢	billed cap	baseball cap
🪖	military helmet	army, helmet, military, soldier, warrior
⛑️	rescue worker’s helmet	aid, cross, face, hat, helmet, Objects
📿	prayer beads	beads, clothing, necklace, prayer, religion
💄	lipstick	cosmetics, makeup, make-up
💍	ring	diamond
💎	gem stone	diamond, gem, jewel, gemstone
🔇	muted speaker	mute, quiet, silent, speaker
🔈	speaker low volume	soft, low, quiet, speaker, volume
🔉	speaker medium volume	medium
🔊	speaker high volume	loud
📢	loudspeaker	loud, public address
📣	megaphone	cheering
📯	postal horn	horn, post, postal
🔔	bell	
🔕	bell with slash	bell, forbidden, mute, quiet, silent
🎼	musical score	music, score
🎵	musical note	music, note
🎶	musical notes	music, note, notes
🎙️	studio microphone	mic, microphone, music, studio, Objects
🎚️	level slider	level, music, slider, Objects
🎛️	control knobs	control, knobs, music, Objects
🎤	microphone	karaoke, mic
🎧	headphone	earbud
📻	radio	video, AM, FM, wireless
🎷	saxophone	instrument, music, sax
🎺	trumpet	instrument, music
🪊	trombone	
🪗	accordion	accordian, concertina, squeeze box
🎸	guitar	instrument, music
🎹	musical keyboard	instrument, keyboard, music, piano, organ
🎻	violin	instrument, music
🪕	banjo	music, stringed
🥁	drum	drumsticks, music, percussions
🪘	long drum	beat, conga, drum, rhythm
🪇	maracas	instrument, music, percussion, rattle, shake
🪈	flute	fife, music, pipe, recorder, woodwind
🪉	harp	
📱	mobile phone	cell, mobile, phone, telephone
📲	mobile phone with arrow	arrow, cell, mobile, phone, receive
☎️	telephone	phone, Objects, landline
📞	telephone receiver	phone, receiver, telephone
📟	pager	
📠	fax machine	fax
🔋	battery	
🪫	low battery	electronic, low energy
🔌	electric plug	electric, electricity, plug
💻	laptop	computer, pc, personal
🖥️	desktop computer	computer, desktop, Objects
🖨️	printer	computer, Objects
⌨️	keyboard	computer, Objects
🖱️	computer mouse	computer, Objects
🖲️	trackball	computer, Objects
💽	computer disk	computer, disk, minidisk, optical
💾	floppy disk	computer, disk, floppy, diskette
💿	optical disk	cd, computer, disk, optical
📀	dvd	blu-ray, computer, disk, optical
🧮	abacus	calculation
🎥	movie camera	camera, cinema, movie
🎞️	film frames	cinema, film, frames, movie, Objects
📽️	film projector	cinema, film, movie, projector, video, Objects
🎬	clapper board	clapper, movie, clapperboard, film
📺	television	tv, video
📷	camera	video
📸	camera with flash	camera, flash, video
📹	video camera	camera, video
📼	videocassette	tape, vhs, video, videotape
🔍	magnifying glass tilted left	glass, magnifying, search, tool
🔎	magnifying glass tilted right	glass, magnifying, search, tool
🕯️	candle	light, Objects
💡	light bulb	bulb, comic, electric, idea, light, globe
🔦	flashlight	electric, light, tool, torch
🏮	red paper lantern	bar, lantern, light, red
🪔	diya lamp	diya, lamp, oil
📔	notebook with decorative cover	book, cover, decorated, notebook
📕	closed book	book, closed
📖	open book	book, open
📗	green book	book, green
📘	blue book	blue, book
📙	orange book	book, orange
📚	books	book
📓	notebook	
📒	ledger	notebook
📃	page with curl	curl, document, page
📜	scroll	paper
📄	page facing up	document, page
📰	newspaper	news, paper
🗞️	rolled-up newspaper	news, newspaper, paper, rolled, Objects
📑	bookmark tabs	bookmark, mark, marker, tabs
🔖	bookmark	mark
🏷️	label	Objects, tag
🪙	coin	gold, metal, money, silver, treasure
💰	money bag	bag, dollar, money, moneybag
🪎	treasure chest	
💴	yen banknote	banknote, bill, currency, money, note, yen
💵	dollar banknote	banknote, bill, currency, dollar, money, note
💶	euro banknote	banknote, bill, currency, euro, money, note
💷	pound banknote	banknote, bill, currency, money, note, pound, sterling
💸	money with wings	banknote, bill, fly, money, wings
💳	credit card	card, credit, money
🧾	receipt	accounting, bookkeeping, evidence, proof
💹	chart increasing with yen	chart, graph, growth, money, yen, graph increasing with yen
✉️	envelope	email, letter, Objects, e-mail
📧	e-mail	email, letter, mail
📨	incoming envelope	e-mail, email, envelope, incoming, letter, receive
📩	envelope with arrow	arrow, e-mail, email, envelope, outgoing
📤	outbox tray	box, letter, mail, outbox, sent, tray, out tray
📥	inbox tray	box, inbox, letter, mail, receive, tray, in tray
📦	package	box, parcel
📫	closed mailbox with raised flag	closed, mail, mailbox, postbox, closed postbox with raised flag, letterbox, post, post box, closed letterbox with raised flag
📪	closed mailbox with lowered flag	closed, lowered, mail, mailbox, postbox, closed postbox with lowered flag, letterbox, post box, closed letterbox with lowered flag
📬	open mailbox with raised flag	mail, mailbox, open, postbox, open postbox with raised flag, post, post box, open letterbox with raised flag
📭	open mailbox with lowered flag	lowered, mail, mailbox, open, postbox, open postbox with lowered flag, post, post box, open letterbox with lowered flag
📮	postbox	mail, mailbox, post, post box
🗳️	ballot box with ballot	ballot, box, Objects
✏️	pencil	Objects
✒️	black nib	nib, pen, Objects
🖋️	fountain pen	fountain, pen, Objects
🖊️	pen	ballpoint, Objects
🖌️	paintbrush	painting, Objects
🖍️	crayon	Objects
📝	memo	pencil
🪌	eraser	
💼	briefcase	
📁	file folder	file, folder
📂	open file folder	file, folder, open
🗂️	card index dividers	card, dividers, index, Objects
📅	calendar	date
📆	tear-off calendar	calendar
🗒️	spiral notepad	note, pad, spiral, Objects
🗓️	spiral calendar	calendar, pad, spiral, Objects
📇	card index	card, index, rolodex
📈	chart increasing	chart, graph, growth, trend, upward, graph increasing
📉	chart decreasing	chart, down, graph, trend, graph decreasing
📊	bar chart	bar, chart, graph
📋	clipboard	
📌	pushpin	pin, drawing-pin
📍	round pushpin	pin, pushpin, round drawing-pin
📎	paperclip	
🖇️	linked paperclips	link, paperclip, Objects
📏	straight ruler	ruler, straight edge
📐	triangular ruler	ruler, set, triangle, set square
✂️	scissors	cutting, tool, Objects
🗃️	card file box	box, card, file, Objects
🗄️	file cabinet	cabinet, file, filing, Objects
🗑️	wastebasket	Objects, rubbish bin, trash, waste paper basket
🔒	locked	closed, padlock
🔓	unlocked	lock, open, unlock, padlock
🔏	locked with pen	ink, lock, nib, pen, privacy
🔐	locked with key	closed, key, lock, secure
🔑	key	lock, password
🗝️	old key	clue, key, lock, old, Objects
🪍	net with handle	
🔨	hammer	tool
🪓	axe	chop, hatchet, split, wood
⛏️	pick	mining, tool, Objects
⚒️	hammer and pick	hammer, pick, tool, Objects
🛠️	hammer and wrench	hammer, spanner, tool, wrench, Objects, hammer and spanner
🗡️	dagger	knife, weapon, Objects
⚔️	crossed swords	crossed, swords, weapon, Objects
💣	bomb	comic
🪃	boomerang	australia, rebound, repercussion
🏹	bow and arrow	archer, arrow, bow, Sagittarius, zodiac
🛡️	shield	weapon, Objects
🪚	carpentry saw	carpenter, lumber, saw, tool
🔧	wrench	spanner, tool
🪛	screwdriver	screw, tool
🔩	nut and bolt	bolt, nut, tool
⚙️	gear	cog, cogwheel, tool, Objects
🗜️	clamp	compress, tool, vice, Objects
⚖️	balance scale	balance, justice, Libra, scale, zodiac, Objects
🦯	white cane	accessibility, blind, guide cane, long mobility cane
🔗	link	
⛓️‍💥	broken chain	Objects, break, breaking, chain, cuffs, freedom
⛓️	chains	chain, Objects
🪝	hook	catch, crook, curve, ensnare, selling point, fishing
🧰	toolbox	chest, mechanic, tool
🧲	magnet	attraction, horseshoe, magnetic
🪜	ladder	climb, rung, step
🪏	shovel	
⚗️	alembic	chemistry, tool, Objects
🧪	test tube	chemist, chemistry, experiment, lab, science
🧫	petri dish	bacteria, biologist, biology, culture, lab
🧬	dna	biologist, evolution, gene, genetics, life
🔬	microscope	science, tool
🔭	telescope	science, tool
📡	satellite antenna	antenna, dish, satellite
💉	syringe	medicine, needle, shot, sick, ill, injection
🩸	drop of blood	bleed, blood donation, injury, medicine, menstruation
💊	pill	doctor, medicine, sick, capsule
🩹	adhesive bandage	bandage, injury, plaster, sticking plaster, bandaid, dressing
🩼	crutch	cane, disability, hurt, mobility aid, stick
🩺	stethoscope	doctor, heart, medicine
🩻	x-ray	bones, doctor, medical, skeleton
🚪	door	
🛗	elevator	accessibility, hoist, lift
🪞	mirror	reflection, reflector, speculum, looking glass
🪟	window	frame, fresh air, opening, transparent, view
🛏️	bed	hotel, sleep, Objects
🛋️	couch and lamp	couch, hotel, lamp, Objects, sofa, sofa and lamp
🪑	chair	seat, sit
🚽	toilet	facilities, loo, WC, lavatory
🪠	plunger	force cup, plumber, suction, toilet
🚿	shower	water
🛁	bathtub	bath
🪤	mouse trap	bait, mousetrap, snare, trap, mouse
🪒	razor	sharp, shave, cut-throat
🧴	lotion bottle	lotion, moisturizer, shampoo, sunscreen, moisturiser
🧷	safety pin	diaper, punk rock, nappy
🧹	broom	cleaning, sweeping, witch
🧺	basket	farming, laundry, picnic
🧻	roll of paper	paper towels, toilet paper, toilet roll
🪣	bucket	cask, pail, vat
🧼	soap	bar, bathing, cleaning, lather, soapdish
🫧	bubbles	burp, clean, soap, underwater
🪥	toothbrush	bathroom, brush, clean, dental, hygiene, teeth
🧽	sponge	absorbing, cleaning, porous
🧯	fire extinguisher	extinguish, fire, quench
🛒	shopping cart	cart, shopping, trolley, basket
🚬	cigarette	smoking
⚰️	coffin	death, Objects, casket
🪦	headstone	cemetery, grave, graveyard, tombstone
⚱️	funeral urn	ashes, death, funeral, urn, Objects
🧿	nazar amulet	bead, charm, evil-eye, nazar, talisman, amulet, evil eye
🪬	hamsa	amulet, Fatima, hand, Mary, Miriam, protection
🗿	moai	face, moyai, statue
🪧	placard	demonstration, picket, protest, sign
🪪	identification card	credentials, ID, license, security, driving, licence
🏧	ATM sign	atm, automated, bank, teller
🚮	litter in bin sign	litter, litter bin, garbage, trash
🚰	potable water	drinking, potable, water
♿	wheelchair symbol	access, disabled access
🚹	men’s room	lavatory, man, restroom, wc, bathroom, toilet, men’s, washroom
🚺	women’s room	lavatory, restroom, wc, woman, bathroom, toilet, ladies room, women’s toilet, ladies’ room
🚻	restroom	lavatory, WC, bathroom, toilet, washroom
🚼	baby symbol	baby, changing, change room
🚾	water closet	closet, lavatory, restroom, water, wc, bathroom, toilet, amenities
🛂	passport control	control, passport, border, security
🛃	customs	
🛄	baggage claim	baggage, claim
🛅	left luggage	baggage, locker, luggage
⚠️	warning	Symbols
🚸	children crossing	child, crossing, pedestrian, traffic
⛔	no entry	entry, forbidden, no, not, prohibited, traffic, denied
🚫	prohibited	entry, forbidden, no, not, denied
🚳	no bicycles	bicycle, bike, forbidden, no, prohibited
🚭	no smoking	forbidden, no, not, prohibited, smoking, denied
🚯	no littering	forbidden, litter, no, not, prohibited, denied
🚱	non-potable water	non-drinking, non-potable, water, non-drinkable water
🚷	no pedestrians	forbidden, no, not, pedestrian, prohibited, denied
📵	no mobile phones	cell, forbidden, mobile, no, phone
🔞	no one under eighteen	18, age restriction, eighteen, prohibited, underage
☢️	radioactive	sign, Symbols
☣️	biohazard	sign, Symbols
⬆️	up arrow	arrow, cardinal, direction, north, Symbols, up
↗️	up-right arrow	arrow, direction, intercardinal, northeast, Symbols
➡️	right arrow	arrow, cardinal, direction, east, Symbols
↘️	down-right arrow	arrow, direction, intercardinal, southeast, Symbols
⬇️	down arrow	arrow, cardinal, direction, down, south, Symbols
↙️	down-left arrow	arrow, direction, intercardinal, southwest, Symbols
⬅️	left arrow	arrow, cardinal, direction, west, Symbols
↖️	up-left arrow	arrow, direction, intercardinal, northwest, Symbols
↕️	up-down arrow	arrow, Symbols
↔️	left-right arrow	arrow, Symbols
↩️	right arrow curving left	arrow, Symbols
↪️	left arrow curving right	arrow, Symbols
⤴️	right arrow curving up	arrow, Symbols
⤵️	right arrow curving down	arrow, down, Symbols
🔃	clockwise vertical arrows	arrow, clockwise, reload
🔄	counterclockwise arrows button	anticlockwise, arrow, counterclockwise, withershins, anticlockwise arrows button
🔙	BACK arrow	arrow, back
🔚	END arrow	arrow, end
🔛	ON! arrow	arrow, mark, on, ON!
🔜	SOON arrow	arrow, soon
🔝	TOP arrow	arrow, top, up
🛐	place of worship	religion, worship
⚛️	atom symbol	atheist, atom, Symbols
🕉️	om	Hindu, religion, Symbols
✡️	star of David	David, Jew, Jewish, religion, star, Symbols, Judaism
☸️	wheel of dharma	Buddhist, dharma, religion, wheel, Symbols
☯️	yin yang	religion, tao, taoist, yang, yin, Symbols
✝️	latin cross	Christian, cross, religion, Symbols
☦️	orthodox cross	Christian, cross, religion, Symbols
☪️	star and crescent	islam, Muslim, religion, Symbols
☮️	peace symbol	peace, Symbols
🕎	menorah	candelabrum, candlestick, religion
🔯	dotted six-pointed star	fortune, star
🪯	khanda	religion, Sikh
♈	Aries	ram, zodiac
♉	Taurus	bull, ox, zodiac
♊	Gemini	twins, zodiac
♋	Cancer	crab, zodiac
♌	Leo	lion, zodiac
♍	Virgo	zodiac, virgin
♎	Libra	balance, justice, scales, zodiac
♏	Scorpio	scorpion, scorpius, zodiac
♐	Sagittarius	archer, zodiac, centaur
♑	Capricorn	goat, zodiac
♒	Aquarius	bearer, water, zodiac, water bearer
♓	Pisces	fish, zodiac
⛎	Ophiuchus	bearer, serpent, snake, zodiac
🔀	shuffle tracks button	arrow, crossed
🔁	repeat button	arrow, clockwise, repeat
🔂	repeat single button	arrow, clockwise, once
▶️	play button	arrow, play, right, triangle, Symbols
⏩	fast-forward button	arrow, double, fast, forward, fast forward button
⏭️	next track button	arrow, next scene, next track, triangle, Symbols
⏯️	play or pause button	arrow, pause, play, right, triangle, Symbols
◀️	reverse button	arrow, left, reverse, triangle, Symbols
⏪	fast reverse button	arrow, double, rewind
⏮️	last track button	arrow, previous scene, previous track, triangle, Symbols
🔼	upwards button	arrow, button, red, upward button
⏫	fast up button	arrow, double
🔽	downwards button	arrow, button, down, red, downward button
⏬	fast down button	arrow, double, down
⏸️	pause button	bar, double, pause, vertical, Symbols
⏹️	stop button	square, stop, Symbols
⏺️	record button	circle, record, Symbols
⏏️	eject button	eject, Symbols
🎦	cinema	camera, film, movie
🔅	dim button	brightness, dim, low
🔆	bright button	bright, brightness, brightness button
📶	antenna bars	antenna, bar, cell, mobile, phone
🛜	wireless	computer, internet, network, wi-fi, wifi
📳	vibration mode	cell, mobile, mode, phone, telephone, vibration, vibrate
📴	mobile phone off	cell, mobile, off, phone, telephone
♀️	female sign	woman, Symbols
♂️	male sign	man, Symbols
⚧️	transgender symbol	transgender, Symbols, trans
✖️	multiply	×, cancel, multiplication, sign, x, Symbols, heavy multiplication sign
➕	plus	+, math, sign, maths, add, addition
➖	minus	-, −, math, sign, heavy minus sign, maths, –, subtraction
➗	divide	÷, division, math, sign
🟰	heavy equals sign	equality, math, maths
♾️	infinity	forever, unbounded, universal, Symbols, eternal, unbound
‼️	double exclamation mark	!, !!, bangbang, exclamation, mark, Symbols, punctuation
⁉️	exclamation question mark	!, !?, ?, exclamation, interrobang, mark, punctuation, question, Symbols
❓	red question mark	?, mark, punctuation, question
❔	white question mark	?, mark, outlined, punctuation, question
❕	white exclamation mark	!, exclamation, mark, outlined, punctuation
❗	red exclamation mark	!, exclamation, mark, punctuation
〰️	wavy dash	dash, punctuation, wavy, Symbols
💱	currency exchange	bank, currency, exchange, money
💲	heavy dollar sign	currency, dollar, money
⚕️	medical symbol	aesculapius, medicine, staff, Symbols
♻️	recycling symbol	recycle, Symbols
⚜️	fleur-de-lis	Symbols
🔱	trident emblem	anchor, emblem, ship, tool, trident
📛	name badge	badge, name
🔰	Japanese symbol for beginner	beginner, chevron, Japanese, leaf
⭕	hollow red circle	circle, large, o, red
✅	check mark button	✓, button, check, mark, tick
☑️	check box with check	✓, box, check, Symbols, tick, tick box with tick, ballot
✔️	check mark	✓, check, mark, Symbols, tick, heavy tick mark
❌	cross mark	×, cancel, cross, mark, multiplication, multiply, x
❎	cross mark button	×, mark, square, x
➰	curly loop	curl, loop
➿	double curly loop	curl, double, loop
〽️	part alternation mark	mark, part, Symbols
✳️	eight-spoked asterisk	*, asterisk, Symbols
✴️	eight-pointed star	*, star, Symbols
❇️	sparkle	*, Symbols
©️	copyright	c, Symbols
®️	registered	r, Symbols, trademark
™️	trade mark	mark, tm, trademark, Symbols
🫟	splatter	
#️⃣	keycap: #	Symbols, keycap
*️⃣	keycap: *	Symbols, keycap
0️⃣	keycap: 0	Symbols, keycap
1️⃣	keycap: 1	Symbols, keycap
2️⃣	keycap: 2	Symbols, keycap
3️⃣	keycap: 3	Symbols, keycap
4️⃣	keycap: 4	Symbols, keycap
5️⃣	keycap: 5	Symbols, keycap
6️⃣	keycap: 6	Symbols, keycap
7️⃣	keycap: 7	Symbols, keycap
8️⃣	keycap: 8	Symbols, keycap
9️⃣	keycap: 9	Symbols, keycap
🔟	keycap: 10	keycap
🔠	input latin uppercase	ABCD, input, latin, letters, uppercase
🔡	input latin lowercase	abcd, input, latin, letters, lowercase
🔢	input numbers	1234, input, numbers
🔣	input symbols	〒♪&%, input
🔤	input latin letters	abc, alphabet, input, latin, letters
🅰️	A button (blood type)	a, blood type, Symbols
🆎	AB button (blood type)	ab, blood type
🅱️	B button (blood type)	b, blood type, Symbols
🆑	CL button	cl
🆒	COOL button	cool
🆓	FREE button	free
ℹ️	information	i, Symbols
🆔	ID button	id, identity
Ⓜ️	circled M	circle, m, Symbols
🆕	NEW button	new
🆖	NG button	ng
🅾️	O button (blood type)	blood type, o, Symbols
🆗	OK button	OK
🅿️	P button	parking, Symbols, P, car park, carpark
🆘	SOS button	help, sos
🆙	UP! button	mark, up, UP!
🆚	VS button	versus, vs
🈁	Japanese “here” button	“here”, Japanese, katakana, ココ
🈂️	Japanese “service charge” button	“service charge”, Japanese, katakana, サ, Symbols
🈷️	Japanese “monthly amount” button	“monthly amount”, ideograph, Japanese, 月, Symbols
🈶	Japanese “not free of charge” button	“not free of charge”, ideograph, Japanese, 有
🈯	Japanese “reserved” button	“reserved”, ideograph, Japanese, 指
🉐	Japanese “bargain” button	“bargain”, ideograph, Japanese, 得
🈹	Japanese “discount” button	“discount”, ideograph, Japanese, 割
🈚	Japanese “free of charge” button	“free of charge”, ideograph, Japanese, 無
🈲	Japanese “prohibited” button	“prohibited”, ideograph, Japanese, 禁
🉑	Japanese “acceptable” button	“acceptable”, ideograph, Japanese, 可
🈸	Japanese “application” button	“application”, ideograph, Japanese, 申
🈴	Japanese “passing grade” button	“passing grade”, ideograph, Japanese, 合
🈳	Japanese “vacancy” button	“vacancy”, ideograph, Japanese, 空
㊗️	Japanese “congratulations” button	“congratulations”, ideograph, Japanese, 祝, Symbols
㊙️	Japanese “secret” button	“secret”, ideograph, Japanese, 秘, Symbols
🈺	Japanese “open for business” button	“open for business”, ideograph, Japanese, 営
🈵	Japanese “no vacancy” button	“no vacancy”, ideograph, Japanese, 満
🔴	red circle	circle, geometric, red
🟠	orange circle	circle, orange
🟡	yellow circle	circle, yellow
🟢	green circle	circle, green
🔵	blue circle	blue, circle, geometric
🟣	purple circle	circle, purple
🟤	brown circle	brown, circle
⚫	black circle	circle, geometric
⚪	white circle	circle, geometric
🟥	red square	red, square
🟧	orange square	orange, square
🟨	yellow square	square, yellow
🟩	green square	green, square
🟦	blue square	blue, square
🟪	purple square	purple, square
🟫	brown square	brown, square
⬛	black large square	geometric, square
⬜	white large square	geometric, square
◼️	black medium square	geometric, square, Symbols
◻️	white medium square	geometric, square, Symbols
◾	black medium-small square	geometric, square
◽	white medium-small square	geometric, square
▪️	black small square	geometric, square, Symbols
▫️	white small square	geometric, square, Symbols
🔶	large orange diamond	diamond, geometric, orange
🔷	large blue diamond	blue, diamond, geometric
🔸	small orange diamond	diamond, geometric, orange
🔹	small blue diamond	blue, diamond, geometric
🔺	red triangle pointed up	geometric, red
🔻	red triangle pointed down	down, geometric, red
💠	diamond with a dot	comic, diamond, geometric, inside
🔘	radio button	button, geometric, radio
🔳	white square button	button, geometric, outlined, square
🔲	black square button	button, geometric, square
🏁	chequered flag	checkered, chequered, racing, checkered flag
🚩	triangular flag	post, red flag
🎌	crossed flags	celebration, cross, crossed, Japanese
🏴	black flag	waving
🏳️	white flag	waving, flag, surrender
🏳️‍🌈	rainbow flag	flag, pride, rainbow
🏳️‍⚧️	transgender flag	flag, light blue, pink, transgender, white, trans
🏴‍☠️	pirate flag	flag, Jolly Roger, pirate, plunder, treasure
🇦🇨	flag: Ascension Island	flag
🇦🇩	flag: Andorra	flag
🇦🇪	flag: United Arab Emirates	flag
🇦🇫	flag: Afghanistan	flag
🇦🇬	flag: Antigua & Barbuda	flag, flag: Antigua and Barbuda
🇦🇮	flag: Anguilla	flag
🇦🇱	flag: Albania	flag
🇦🇲	flag: Armenia	flag
🇦🇴	flag: Angola	flag
🇦🇶	flag: Antarctica	flag
🇦🇷	flag: Argentina	flag
🇦🇸	flag: American Samoa	flag
🇦🇹	flag: Austria	flag
🇦🇺	flag: Australia	flag
🇦🇼	flag: Aruba	flag
🇦🇽	flag: Åland Islands	flag
🇦🇿	flag: Azerbaijan	flag
🇧🇦	flag: Bosnia & Herzegovina	flag, flag: Bosnia and Herzegovina
🇧🇧	flag: Barbados	flag
🇧🇩	flag: Bangladesh	flag
🇧🇪	flag: Belgium	flag
🇧🇫	flag: Burkina Faso	flag
🇧🇬	flag: Bulgaria	flag
🇧🇭	flag: Bahrain	flag
🇧🇮	flag: Burundi	flag
🇧🇯	flag: Benin	flag
🇧🇱	flag: St. Barthélemy	flag, flag: St Barthélemy, flag: Saint-Barthélemy
🇧🇲	flag: Bermuda	flag
🇧🇳	flag: Brunei	flag
🇧🇴	flag: Bolivia	flag
🇧🇶	flag: Caribbean Netherlands	flag
🇧🇷	flag: Brazil	flag
🇧🇸	flag: Bahamas	flag
🇧🇹	flag: Bhutan	flag
🇧🇻	flag: Bouvet Island	flag
🇧🇼	flag: Botswana	flag
🇧🇾	flag: Belarus	flag
🇧🇿	flag: Belize	flag
🇨🇦	flag: Canada	flag
🇨🇨	flag: Cocos (Keeling) Islands	flag
🇨🇩	flag: Congo - Kinshasa	flag
🇨🇫	flag: Central African Republic	flag
🇨🇬	flag: Congo - Brazzaville	flag
🇨🇭	flag: Switzerland	flag
🇨🇮	flag: Côte d’Ivoire	flag
🇨🇰	flag: Cook Islands	flag
🇨🇱	flag: Chile	flag
🇨🇲	flag: Cameroon	flag
🇨🇳	flag: China	flag
🇨🇴	flag: Colombia	flag
🇨🇵	flag: Clipperton Island	flag
🇨🇶	flag: Sark	
🇨🇷	flag: Costa Rica	flag
🇨🇺	flag: Cuba	flag
🇨🇻	flag: Cape Verde	flag
🇨🇼	flag: Curaçao	flag
🇨🇽	flag: Christmas Island	flag
🇨🇾	flag: Cyprus	flag
🇨🇿	flag: Czechia	flag
🇩🇪	flag: Germany	flag
🇩🇬	flag: Diego Garcia	flag
🇩🇯	flag: Djibouti	flag
🇩🇰	flag: Denmark	flag
🇩🇲	flag: Dominica	flag
🇩🇴	flag: Dominican Republic	flag
🇩🇿	flag: Algeria	flag
🇪🇦	flag: Ceuta & Melilla	flag, flag: Ceuta and Melilla
🇪🇨	flag: Ecuador	flag
🇪🇪	flag: Estonia	flag
🇪🇬	flag: Egypt	flag
🇪🇭	flag: Western Sahara	flag
🇪🇷	flag: Eritrea	flag
🇪🇸	flag: Spain	flag
🇪🇹	flag: Ethiopia	flag
🇪🇺	flag: European Union	flag
🇫🇮	flag: Finland	flag
🇫🇯	flag: Fiji	flag
🇫🇰	flag: Falkland Islands	flag
🇫🇲	flag: Micronesia	flag
🇫🇴	flag: Faroe Islands	flag
🇫🇷	flag: France	flag
🇬🇦	flag: Gabon	flag
🇬🇧	flag: United Kingdom	flag
🇬🇩	flag: Grenada	flag
🇬🇪	flag: Georgia	flag
🇬🇫	flag: French Guiana	flag
🇬🇬	flag: Guernsey	flag
🇬🇭	flag: Ghana	flag
🇬🇮	flag: Gibraltar	flag
🇬🇱	flag: Greenland	flag
🇬🇲	flag: Gambia	flag
🇬🇳	flag: Guinea	flag
🇬🇵	flag: Guadeloupe	flag
🇬🇶	flag: Equatorial Guinea	flag
🇬🇷	flag: Greece	flag
🇬🇸	flag: South Georgia & South Sandwich Islands	flag, flag: South Georgia and South Sandwich Islands
🇬🇹	flag: Guatemala	flag
🇬🇺	flag: Guam	flag
🇬🇼	flag: Guinea-Bissau	flag
🇬🇾	flag: Guyana	flag
🇭🇰	flag: Hong Kong SAR China	flag
🇭🇲	flag: Heard Island & McDonald Islands	flag, flag: Heard & McDonald Islands, flag: Heard and McDonald Islands
🇭🇳	flag: Honduras	flag
🇭🇷	flag: Croatia	flag
🇭🇹	flag: Haiti	flag
🇭🇺	flag: Hungary	flag
🇮🇨	flag: Canary Islands	flag
🇮🇩	flag: Indonesia	flag
🇮🇪	flag: Ireland	flag
🇮🇱	flag: Israel	flag
🇮🇲	flag: Isle of Man	flag
🇮🇳	flag: India	flag
🇮🇴	flag: British Indian Ocean Territory	flag
🇮🇶	flag: Iraq	flag
🇮🇷	flag: Iran	flag
🇮🇸	flag: Iceland	flag
🇮🇹	flag: Italy	flag
🇯🇪	flag: Jersey	flag
🇯🇲	flag: Jamaica	flag
🇯🇴	flag: Jordan	flag
🇯🇵	flag: Japan	flag
🇰🇪	flag: Kenya	flag
🇰🇬	flag: Kyrgyzstan	flag
🇰🇭	flag: Cambodia	flag
🇰🇮	flag: Kiribati	flag
🇰🇲	flag: Comoros	flag
🇰🇳	flag: St. Kitts & Nevis	flag, flag: St Kitts & Nevis, flag: Saint Kitts and Nevis
🇰🇵	flag: North Korea	flag
🇰🇷	flag: South Korea	flag
🇰🇼	flag: Kuwait	flag
🇰🇾	flag: Cayman Islands	flag
🇰🇿	flag: Kazakhstan	flag
🇱🇦	flag: Laos	flag
🇱🇧	flag: Lebanon	flag
🇱🇨	flag: St. Lucia	flag, flag: St Lucia, flag: Saint Lucia
🇱🇮	flag: Liechtenstein	flag
🇱🇰	flag: Sri Lanka	flag
🇱🇷	flag: Liberia	flag
🇱🇸	flag: Lesotho	flag
🇱🇹	flag: Lithuania	flag
🇱🇺	flag: Luxembourg	flag
🇱🇻	flag: Latvia	flag
🇱🇾	flag: Libya	flag
🇲🇦	flag: Morocco	flag
🇲🇨	flag: Monaco	flag
🇲🇩	flag: Moldova	flag
🇲🇪	flag: Montenegro	flag
🇲🇫	flag: St. Martin	flag, flag: St Martin, flag: Saint Martin
🇲🇬	flag: Madagascar	flag
🇲🇭	flag: Marshall Islands	flag
🇲🇰	flag: North Macedonia	flag
🇲🇱	flag: Mali	flag
🇲🇲	flag: Myanmar (Burma)	flag
🇲🇳	flag: Mongolia	flag
🇲🇴	flag: Macao SAR China	flag
🇲🇵	flag: Northern Mariana Islands	flag
🇲🇶	flag: Martinique	flag
🇲🇷	flag: Mauritania	flag
🇲🇸	flag: Montserrat	flag
🇲🇹	flag: Malta	flag
🇲🇺	flag: Mauritius	flag
🇲🇻	flag: Maldives	flag
🇲🇼	flag: Malawi	flag
🇲🇽	flag: Mexico	flag
🇲🇾	flag: Malaysia	flag
🇲🇿	flag: Mozambique	flag
🇳🇦	flag: Namibia	flag
🇳🇨	flag: New Caledonia	flag
🇳🇪	flag: Niger	flag
🇳🇫	flag: Norfolk Island	flag
🇳🇬	flag: Nigeria	flag
🇳🇮	flag: Nicaragua	flag
🇳🇱	flag: Netherlands	flag
🇳🇴	flag: Norway	flag
🇳🇵	flag: Nepal	flag
🇳🇷	flag: Nauru	flag
🇳🇺	flag: Niue	flag
🇳🇿	flag: New Zealand	flag
🇴🇲	flag: Oman	flag
🇵🇦	flag: Panama	flag
🇵🇪	flag: Peru	flag
🇵🇫	flag: French Polynesia	flag
🇵🇬	flag: Papua New Guinea	flag
🇵🇭	flag: Philippines	flag
🇵🇰	flag: Pakistan	flag
🇵🇱	flag: Poland	flag
🇵🇲	flag: St. Pierre & Miquelon	flag, flag: St Pierre & Miquelon, flag: Saint-Pierre-et-Miquelon
🇵🇳	flag: Pitcairn Islands	flag
🇵🇷	flag: Puerto Rico	flag
🇵🇸	flag: Palestinian Territories	flag
🇵🇹	flag: Portugal	flag
🇵🇼	flag: Palau	flag
🇵🇾	flag: Paraguay	flag
🇶🇦	flag: Qatar	flag
🇷🇪	flag: Réunion	flag
🇷🇴	flag: Romania	flag
🇷🇸	flag: Serbia	flag
🇷🇺	flag: Russia	flag
🇷🇼	flag: Rwanda	flag
🇸🇦	flag: Saudi Arabia	flag
🇸🇧	flag: Solomon Islands	flag
🇸🇨	flag: Seychelles	flag
🇸🇩	flag: Sudan	flag
🇸🇪	flag: Sweden	flag
🇸🇬	flag: Singapore	flag
🇸🇭	flag: St. Helena, Ascension & Tristan da Cunha	flag, flag: St. Helena, flag: St Helena, flag: Saint Helena
🇸🇮	flag: Slovenia	flag
🇸🇯	flag: Svalbard & Jan Mayen	flag, flag: Svalbard and Jan Mayen
🇸🇰	flag: Slovakia	flag
🇸🇱	flag: Sierra Leone	flag
🇸🇲	flag: San Marino	flag
🇸🇳	flag: Senegal	flag
🇸🇴	flag: Somalia	flag
🇸🇷	flag: Suriname	flag
🇸🇸	flag: South Sudan	flag
🇸🇹	flag: São Tomé & Príncipe	flag, flag: São Tomé and Príncipe
🇸🇻	flag: El Salvador	flag
🇸🇽	flag: Sint Maarten	flag
🇸🇾	flag: Syria	flag
🇸🇿	flag: Eswatini	flag
🇹🇦	flag: Tristan da Cunha	flag
🇹🇨	flag: Turks & Caicos Islands	flag, flag: Turks and Caicos Islands
🇹🇩	flag: Chad	flag
🇹🇫	flag: French Southern and Antarctic Lands	flag, flag: French Southern Territories
🇹🇬	flag: Togo	flag
🇹🇭	flag: Thailand	flag
🇹🇯	flag: Tajikistan	flag
🇹🇰	flag: Tokelau	flag
🇹🇱	flag: Timor-Leste	flag
🇹🇲	flag: Turkmenistan	flag
🇹🇳	flag: Tunisia	flag
🇹🇴	flag: Tonga	flag
🇹🇷	flag: Türkiye	flag
🇹🇹	flag: Trinidad & Tobago	flag, flag: Trinidad and Tobago
🇹🇻	flag: Tuvalu	flag
🇹🇼	flag: Taiwan	flag
🇹🇿	flag: Tanzania	flag, flag: TanzaniaE
🇺🇦	flag: Ukraine	flag
🇺🇬	flag: Uganda	flag
🇺🇲	flag: U.S. Outlying Islands	flag, flag: US Outlying Islands
🇺🇳	flag: United Nations	flag
🇺🇸	flag: United States	flag
🇺🇾	flag: Uruguay	flag
🇺🇿	flag: Uzbekistan	flag
🇻🇦	flag: Vatican City	flag
🇻🇨	flag: St. Vincent & Grenadines	flag, flag: St Vincent & the Grenadines, flag: Saint Vincent and the Grenadines
🇻🇪	flag: Venezuela	flag
🇻🇬	flag: British Virgin Islands	flag
🇻🇮	flag: U.S. Virgin Islands	flag, flag: US Virgin Islands
🇻🇳	flag: Vietnam	flag
🇻🇺	flag: Vanuatu	flag
🇼🇫	flag: Wallis & Futuna	flag, flag: Wallis and Futuna
🇼🇸	flag: Samoa	flag
🇽🇰	flag: Kosovo	flag
🇾🇪	flag: Yemen	flag
🇾🇹	flag: Mayotte	flag
🇿🇦	flag: South Africa	flag
🇿🇲	flag: Zambia	flag
🇿🇼	flag: Zimbabwe	flag
🏴󠁧󠁢󠁥󠁮󠁧󠁿	flag: England	flag
🏴󠁧󠁢󠁳󠁣󠁴󠁿	flag: Scotland	flag
🏴󠁧󠁢󠁷󠁬󠁳󠁿	flag: Wales	flag
"""


if __name__ == "__main__":
    raise SystemExit(main())
