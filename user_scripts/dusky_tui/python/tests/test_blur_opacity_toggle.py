"""Tests for hypr_blur_opacity_shadow_toggle.sh legacy overlay and state handling."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
REPO_ROOT = ROOT.parent
SCRIPT_PATH = ROOT / "hypr/hypr_blur_opacity_shadow_toggle.sh"
DEFAULT_OVERLAY = ROOT / "hypr/defaults/edit_here/appearance.lua"
BASE_APPEARANCE = REPO_ROOT / ".config/hypr/source/appearance.lua"

sys.path.insert(0, str(ROOT / "dusky_tui"))
from python.engines.lua import HyprlandLuaEngine

ALL_KEYS = (
    "decoration/blur/enabled",
    "decoration/shadow/enabled",
    "decoration/glow/enabled",
    "decoration/wobble/enabled",
    "decoration/motion_blur/enabled",
    "decoration/active_opacity",
    "decoration/inactive_opacity",
    "decoration/fullscreen_opacity",
    "window_rule/single_window_style/opacity",
    "window_rule/maximized_window_style/opacity",
    "window_rule/special_magic_style/opacity",
)


def _matching_brace(text: str, open_index: int) -> int:
    depth = 0
    for index in range(open_index, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
    raise AssertionError("Unmatched '{' in Lua fixture")


def _remove_table_field(text: str, field_name: str) -> str:
    pattern = re.compile(rf"(?m)^[ \t]*{re.escape(field_name)}[ \t]*=[ \t]*\{{")
    removed = 0
    while (match := pattern.search(text)) is not None:
        end = _matching_brace(text, match.end() - 1) + 1
        tail = re.match(r"[ \t]*,?[ \t]*(?:--[^\n]*)?\n?", text[end:])
        text = text[:match.start()] + text[end + (tail.end() if tail else 0):]
        removed += 1
    if not removed:
        raise AssertionError(f"Field {field_name!r} not found in Lua fixture")
    return text


def _remove_window_rule(text: str, rule_name: str) -> str:
    pattern = re.compile(r"(?m)^[ \t]*hl\.window_rule\([ \t]*\{")
    name_pattern = re.compile(rf'\bname[ \t]*=[ \t]*"{re.escape(rule_name)}"')
    pos = 0
    while (match := pattern.search(text, pos)) is not None:
        close_brace = _matching_brace(text, match.end() - 1)
        block = text[match.start():close_brace + 1]
        if name_pattern.search(block):
            tail = re.match(r"[ \t]*\)[ \t]*\n?", text[close_brace + 1:])
            if tail is None:
                raise AssertionError(f"Unclosed window_rule for {rule_name!r}")
            return text[:match.start()] + text[close_brace + 1 + tail.end():]
        pos = close_brace + 1
    raise AssertionError(f"Window rule {rule_name!r} not found in Lua fixture")


def _set_block_enabled(text: str, block_name: str, enabled: bool) -> str:
    pattern = re.compile(rf"(?m)^[ \t]*{re.escape(block_name)}[ \t]*=[ \t]*\{{")
    match = pattern.search(text)
    if match is None:
        raise AssertionError(f"Block {block_name!r} not found in Lua fixture")
    close_brace = _matching_brace(text, match.end() - 1)
    block = text[match.start():close_brace + 1]
    updated, count = re.subn(
        r"(\benabled[ \t]*=[ \t]*)(?:true|false)\b",
        rf"\1{'true' if enabled else 'false'}",
        block,
        count=1,
    )
    if count != 1:
        raise AssertionError(f"enabled key not found in block {block_name!r}")
    return text[:match.start()] + updated + text[close_brace + 1:]


def _set_global_opacity(text: str, key: str, value: float) -> str:
    updated, count = re.subn(
        rf"(?m)^([ \t]*{re.escape(key)}[ \t]*=[ \t]*)[0-9.]+",
        rf"\g<1>{value}",
        text,
        count=1,
    )
    if count != 1:
        raise AssertionError(f"Opacity key {key!r} not found in Lua fixture")
    return updated


def _set_rule_opacity(text: str, rule_name: str, value: float) -> str:
    pattern = re.compile(r"(?m)^[ \t]*hl\.window_rule\([ \t]*\{")
    name_pattern = re.compile(rf'\bname[ \t]*=[ \t]*"{re.escape(rule_name)}"')
    pos = 0
    while (match := pattern.search(text, pos)) is not None:
        close_brace = _matching_brace(text, match.end() - 1)
        block = text[match.start():close_brace + 1]
        if name_pattern.search(block):
            updated, count = re.subn(
                r"(\bopacity[ \t]*=[ \t]*)[0-9.]+",
                rf"\g<1>{value}",
                block,
                count=1,
            )
            if count != 1:
                raise AssertionError(f"opacity not found in rule {rule_name!r}")
            return text[:match.start()] + updated + text[close_brace + 1:]
        pos = close_brace + 1
    raise AssertionError(f"Window rule {rule_name!r} not found in Lua fixture")


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def _legacy_overlay_text() -> str:
    text = DEFAULT_OVERLAY.read_text(encoding="utf-8")
    for field in ("glow", "motion_blur", "wobble"):
        text = _remove_table_field(text, field)
    return text


class BlurOpacityToggleTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._temp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.config_home = self.home / ".config"
        self.runtime_dir = self.tmp / "runtime"
        self.runtime_dir.mkdir(mode=0o700)
        self.stub_bin = self.tmp / "bin"
        self.stub_bin.mkdir()

        _write_executable(
            self.stub_bin / "hyprctl",
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == "reload" ]]; then\n'
            '    exit "${HYPRCTL_RELOAD_RC:-0}"\n'
            "fi\n"
            'if [[ "${1:-}" == "configerrors" ]]; then\n'
            '    if [[ -n "${HYPRCTL_CONFIGERRORS:-}" ]]; then\n'
            '        printf \'%s\\n\' "$HYPRCTL_CONFIGERRORS"\n'
            "    fi\n"
            '    exit "${HYPRCTL_ERRORS_RC:-0}"\n'
            "fi\n"
            "exit 0\n",
        )
        for tool in ("notify-send", "makoctl", "pkill"):
            _write_executable(self.stub_bin / tool, "#!/usr/bin/env bash\nexit 0\n")

        self.cache_path = self.home / "dusky/settings/blur_opacity_toggle/restore.json"

    def tearDown(self):
        self._temp.cleanup()

    def _setup_hypr(
        self,
        overlay_text: str,
        *,
        base_text: str | None = None,
        config_home: Path | None = None,
    ) -> tuple[Path, Path, Path]:
        target_config = config_home or self.config_home
        hypr = target_config / "hypr"
        overlay = hypr / "edit_here/source/appearance.lua"
        base = hypr / "source/appearance.lua"
        animation = hypr / "source/animations/active/active.lua"
        overlay.parent.mkdir(parents=True, exist_ok=True)
        base.parent.mkdir(parents=True, exist_ok=True)
        animation.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text(overlay_text, encoding="utf-8")
        base.write_text(
            BASE_APPEARANCE.read_text(encoding="utf-8") if base_text is None else base_text,
            encoding="utf-8",
        )
        animation.write_text("hl.config({animations={enabled=true}})\n", encoding="utf-8")
        indicator = target_config / "dusky/settings/opacity_blur"
        return overlay, base, indicator

    def _load_lua_state(self, config_path: Path, config_home: Path | None = None) -> dict:
        engine = HyprlandLuaEngine(str(config_path))
        engine.module_root = ((config_home or self.config_home) / "hypr").resolve()
        state = engine.load_state()
        self.assertTrue(engine.loaded_files, f"Failed to load {config_path}")
        return state

    def _run_toggle(
        self,
        *args: str,
        xdg_config_home: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["XDG_RUNTIME_DIR"] = str(self.runtime_dir)
        env["PATH"] = f"{self.stub_bin}:{env.get('PATH', '')}"
        env.pop("HYPRLAND_INSTANCE_SIGNATURE", None)
        if xdg_config_home is None:
            env.pop("XDG_CONFIG_HOME", None)
        else:
            env["XDG_CONFIG_HOME"] = xdg_config_home
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(SCRIPT_PATH), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def _write_snapshot(self, master_overrides: dict | None = None) -> None:
        config = {
            key: (False if key.endswith("/enabled") else 1.0)
            for key in ALL_KEYS
        }
        if master_overrides:
            config.update(master_overrides)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps({"version": 1, "master": {"config": config, "ui": {}}, "opacity": None}, indent=2) + "\n",
            encoding="utf-8",
        )

    def test_master_round_trip_on_legacy_appearance(self):
        overlay, _, indicator = self._setup_hypr(_legacy_overlay_text())

        off_proc = self._run_toggle("toggle")
        self.assertEqual(off_proc.returncode, 0, off_proc.stderr)
        state = self._load_lua_state(overlay)
        self.assertFalse(state["decoration/blur/enabled"])
        self.assertFalse(state["decoration/shadow/enabled"])
        self.assertEqual(state["decoration/active_opacity"], 1.0)
        self.assertEqual(state["decoration/inactive_opacity"], 1.0)
        self.assertEqual(indicator.read_text(encoding="utf-8"), "False")
        snapshot = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(set(snapshot["master"]["config"]), set(ALL_KEYS))
        self.assertFalse(snapshot["master"]["config"]["decoration/wobble/enabled"])
        self.assertFalse(snapshot["master"]["config"]["decoration/motion_blur/enabled"])
        self.assertFalse(snapshot["master"]["config"]["decoration/glow/enabled"])
        first_snapshot = self.cache_path.read_bytes()

        repeat_off = self._run_toggle("off")
        self.assertEqual(repeat_off.returncode, 0, repeat_off.stderr)
        self.assertEqual(self.cache_path.read_bytes(), first_snapshot)

        on_proc = self._run_toggle("toggle")
        self.assertEqual(on_proc.returncode, 0, on_proc.stderr)
        restored = self._load_lua_state(overlay)
        self.assertTrue(restored["decoration/blur/enabled"])
        self.assertTrue(restored["decoration/shadow/enabled"])
        self.assertEqual(restored["decoration/active_opacity"], 0.85)
        self.assertEqual(restored["decoration/inactive_opacity"], 0.85)
        self.assertEqual(indicator.read_text(encoding="utf-8"), "True")
        self.assertFalse(self.cache_path.exists())
        text = overlay.read_text(encoding="utf-8")
        for absent in ("glow", "motion_blur", "wobble"):
            self.assertNotIn(absent, text)

    def test_master_on_without_snapshot_on_legacy_appearance(self):
        legacy = _legacy_overlay_text()
        legacy = _set_block_enabled(legacy, "blur", False)
        legacy = _set_block_enabled(legacy, "shadow", False)
        legacy = _set_global_opacity(legacy, "active_opacity", 1.0)
        legacy = _set_global_opacity(legacy, "inactive_opacity", 1.0)
        legacy = _set_rule_opacity(legacy, "special_magic_style", 1.0)
        overlay, _, indicator = self._setup_hypr(legacy)

        proc = self._run_toggle("on")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = self._load_lua_state(overlay)
        self.assertTrue(state["decoration/blur/enabled"])
        self.assertTrue(state["decoration/shadow/enabled"])
        self.assertEqual(state["decoration/active_opacity"], 0.85)
        self.assertEqual(state["decoration/inactive_opacity"], 0.85)
        self.assertEqual(state["decoration/fullscreen_opacity"], 1.0)
        self.assertEqual(indicator.read_text(encoding="utf-8"), "True")
        self.assertFalse(self.cache_path.exists())
        text = overlay.read_text(encoding="utf-8")
        for absent in ("glow", "motion_blur", "wobble"):
            self.assertNotIn(absent, text)

    def test_stale_snapshot_with_removed_optional_effects_restores_cleanly(self):
        legacy = _legacy_overlay_text()
        legacy = _set_block_enabled(legacy, "blur", False)
        legacy = _set_block_enabled(legacy, "shadow", False)
        legacy = _set_global_opacity(legacy, "active_opacity", 1.0)
        legacy = _set_global_opacity(legacy, "inactive_opacity", 1.0)
        legacy = _set_rule_opacity(legacy, "special_magic_style", 1.0)
        overlay, _, indicator = self._setup_hypr(legacy)

        self._write_snapshot({
            "decoration/wobble/enabled": True,
            "decoration/motion_blur/enabled": True,
        })
        proc = self._run_toggle("toggle")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.cache_path.exists())
        self.assertEqual(indicator.read_text(encoding="utf-8"), "False")
        state = self._load_lua_state(overlay)
        self.assertNotIn("decoration/wobble/enabled", state)
        self.assertNotIn("decoration/motion_blur/enabled", state)

        self._write_snapshot({
            "decoration/blur/enabled": True,
            "decoration/wobble/enabled": True,
        })
        proc = self._run_toggle("on")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.cache_path.exists())
        self.assertTrue(self._load_lua_state(overlay)["decoration/blur/enabled"])
        self.assertEqual(indicator.read_text(encoding="utf-8"), "True")

    def test_active_optional_effect_in_base_config_fails_loudly(self):
        base = _set_block_enabled(BASE_APPEARANCE.read_text(encoding="utf-8"), "wobble", True)
        overlay, _, _ = self._setup_hypr(_legacy_overlay_text(), base_text=base)
        before = overlay.read_bytes()

        off_proc = self._run_toggle("off")
        self.assertNotEqual(off_proc.returncode, 0)
        self.assertIn("Missing appearance settings: decoration/wobble/enabled", off_proc.stderr)
        self.assertEqual(overlay.read_bytes(), before)

        self._write_snapshot({"decoration/wobble/enabled": False})
        on_proc = self._run_toggle("on")
        self.assertNotEqual(on_proc.returncode, 0)
        self.assertIn("Missing appearance settings: decoration/wobble/enabled", on_proc.stderr)
        self.assertEqual(overlay.read_bytes(), before)

    def test_broken_base_config_refuses_to_assume_optional_effects_inactive(self):
        self._setup_hypr(_legacy_overlay_text(), base_text="hl.config({ decoration = {\n")

        proc = self._run_toggle("off")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Missing appearance settings:", proc.stderr)
        self.assertIn("decoration/wobble/enabled", proc.stderr)

    def test_targeted_only_missing_optional_effects_fail_loudly(self):
        self._setup_hypr(_legacy_overlay_text())
        expected = {
            "wobble": "decoration/wobble/enabled",
            "motion-blur": "decoration/motion_blur/enabled",
            "glow": "decoration/glow/enabled",
        }
        for flag, key in expected.items():
            with self.subTest(flag=flag):
                proc = self._run_toggle("toggle", "--only", flag)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f"Missing appearance settings: {key}", proc.stderr)
                self.assertIn("005_hypr_custom_config_setup.py --force --appearance", proc.stderr)

    def test_optional_opacity_rules_respect_base_activity(self):
        no_max = _remove_window_rule(DEFAULT_OVERLAY.read_text(encoding="utf-8"), "maximized_window_style")
        overlay, _, _ = self._setup_hypr(no_max)
        self.assertEqual(self._run_toggle("off").returncode, 0)
        self.assertEqual(self._run_toggle("on").returncode, 0)
        self.assertEqual(self._run_toggle("off", "--only", "opacity").returncode, 0)
        self.assertEqual(self._run_toggle("on", "--only", "opacity").returncode, 0)
        self.assertNotIn("maximized_window_style", overlay.read_text(encoding="utf-8"))

        no_magic = _remove_window_rule(DEFAULT_OVERLAY.read_text(encoding="utf-8"), "special_magic_style")
        self._setup_hypr(no_magic)
        for args in (("off",), ("off", "--only", "opacity")):
            with self.subTest(args=args):
                proc = self._run_toggle(*args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(
                    "Missing appearance settings: window_rule/special_magic_style/opacity",
                    proc.stderr,
                )

    def test_xdg_config_home_absolute_and_relative_fallback(self):
        custom_xdg = self.tmp / "custom_xdg"
        overlay, _, indicator = self._setup_hypr(_legacy_overlay_text(), config_home=custom_xdg)
        rofi = custom_xdg / "matugen/generated/rofi-colors.rasi"
        rofi.parent.mkdir(parents=True)
        rofi.write_text("    surface: #11223366;\n", encoding="utf-8")
        waybar = custom_xdg / "waybar/style.css"
        waybar.parent.mkdir(parents=True)
        waybar.write_text(
            "/* WAYBAR_OPAQUE_SWITCH_START\nwindow { background: transparent; }\nWAYBAR_OPAQUE_SWITCH_END */\n",
            encoding="utf-8",
        )

        off_proc = self._run_toggle("toggle", xdg_config_home=str(custom_xdg))
        self.assertEqual(off_proc.returncode, 0, off_proc.stderr)
        self.assertFalse(self._load_lua_state(overlay, config_home=custom_xdg)["decoration/blur/enabled"])
        self.assertEqual(rofi.read_text(encoding="utf-8"), "    surface: #112233ff;\n")
        self.assertIn("/* WAYBAR_OPAQUE_SWITCH_START */", waybar.read_text(encoding="utf-8"))
        self.assertEqual(indicator.read_text(encoding="utf-8"), "False")
        self.assertTrue(self.cache_path.exists())
        self.assertFalse((custom_xdg / "dusky/settings/blur_opacity_toggle/restore.json").exists())

        on_proc = self._run_toggle("toggle", xdg_config_home=str(custom_xdg))
        self.assertEqual(on_proc.returncode, 0, on_proc.stderr)
        self.assertEqual(rofi.read_text(encoding="utf-8"), "    surface: #11223366;\n")
        self.assertIn("/* WAYBAR_OPAQUE_SWITCH_START\n", waybar.read_text(encoding="utf-8"))
        self.assertEqual(indicator.read_text(encoding="utf-8"), "True")
        self.assertFalse(self.cache_path.exists())

        home_overlay, _, home_indicator = self._setup_hypr(_legacy_overlay_text(), config_home=self.config_home)
        rel_proc = self._run_toggle("off", xdg_config_home="relative/config")
        self.assertEqual(rel_proc.returncode, 0, rel_proc.stderr)
        self.assertFalse(self._load_lua_state(home_overlay)["decoration/blur/enabled"])
        self.assertEqual(home_indicator.read_text(encoding="utf-8"), "False")
        self.assertFalse((self.home / "relative").exists())

    def test_failed_hyprctl_leaves_suspended_master_snapshot_intact(self):
        self._setup_hypr(DEFAULT_OVERLAY.read_text(encoding="utf-8"))
        self.assertEqual(self._run_toggle("off").returncode, 0)
        before_bytes = self.cache_path.read_bytes()

        reload_fail = self._run_toggle(
            "off", "--only", "blur",
            extra_env={"HYPRCTL_RELOAD_RC": "1"},
        )
        self.assertNotEqual(reload_fail.returncode, 0)
        self.assertEqual(self.cache_path.read_bytes(), before_bytes)

        config_err = self._run_toggle(
            "off", "--only", "shadow",
            extra_env={"HYPRCTL_CONFIGERRORS": "synthetic error"},
        )
        self.assertNotEqual(config_err.returncode, 0)
        self.assertIn("synthetic error", config_err.stderr)
        self.assertEqual(self.cache_path.read_bytes(), before_bytes)

        ok_proc = self._run_toggle("off", "--only", "blur")
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        updated = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertFalse(updated["master"]["config"]["decoration/blur/enabled"])
        self.assertTrue(updated["master"]["config"]["decoration/shadow/enabled"])

    def test_broken_user_appearance_reports_load_failure(self):
        overlay, _, _ = self._setup_hypr("hl.config({ decoration = {\n")

        proc = self._run_toggle("toggle")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"Failed to load appearance config: {overlay}", proc.stderr)
        self.assertNotIn("Missing appearance settings:", proc.stderr)


if __name__ == "__main__":
    unittest.main()
