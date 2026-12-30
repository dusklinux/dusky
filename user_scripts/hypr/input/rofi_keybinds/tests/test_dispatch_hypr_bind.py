#!/usr/bin/env python3
"""Isolated tests for dispatch_hypr_bind.lua (GitHub Issue #404 & regressions)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROFI_KEYBINDS_DIR = TESTS_DIR.parent
DISPATCH_SCRIPT = ROFI_KEYBINDS_DIR / "dispatch_hypr_bind.lua"
REPO_ROOT = ROFI_KEYBINDS_DIR.parents[3]
REAL_SOURCE_KEYBINDS = REPO_ROOT / ".config/hypr/source/keybinds.lua"
REAL_EDIT_KEYBINDS = REPO_ROOT / ".config/hypr/edit_here/source/keybinds.lua"

STUB_HYPRCTL = """#!/usr/bin/env python3
import json
import os
import sys

log_path = os.environ["STUB_HYPRCTL_LOG"]
args = sys.argv[1:]
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if len(args) >= 3 and args[0] == "-j" and args[1] == "getoption":
    opt = args[2]
    mock_map = json.loads(os.environ.get("STUB_GETOPTION_JSON", "{}"))
    if opt in mock_map:
        print(json.dumps(mock_map[opt]))
    else:
        print(json.dumps({"option": opt, "float": 1.0, "set": False}))
    sys.exit(0)

if os.environ.get("STUB_HYPRCTL_STDOUT_ERROR"):
    print(os.environ["STUB_HYPRCTL_STDOUT_ERROR"])
    sys.exit(int(os.environ.get("STUB_HYPRCTL_RC", "0")))

print("ok")
sys.exit(int(os.environ.get("STUB_HYPRCTL_RC", "0")))
"""


def wait_for_file(path: Path, timeout: float = 2.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            content = path.read_text(encoding="utf-8")
            if content:
                return content
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for marker file: {path}")


@unittest.skipUnless(shutil.which("luajit"), "luajit is required")
class DispatchHyprBindTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dusky_dispatch_test_")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.bin_dir = self.root / "bin"
        self.log_path = self.root / "hyprctl.log"

        self.home.mkdir()
        self.bin_dir.mkdir()

        stub = self.bin_dir / "hyprctl"
        stub.write_text(STUB_HYPRCTL, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        self.source_dir = self.home / ".config/hypr/source"
        self.edit_dir = self.home / ".config/hypr/edit_here/source"
        self.source_dir.mkdir(parents=True)
        self.edit_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_cfg(self, rel_path: str, content: str, *, base: Path | None = None) -> Path:
        target = (base or (self.home / ".config/hypr")) / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def run_dispatch(
        self,
        desc: str,
        fallback_dsp: str = "HL.Dispatcher(exec_cmd)",
        fallback_arg: str = "185",
        *,
        extra_env: dict[str, str | None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["STUB_HYPRCTL_LOG"] = str(self.log_path)
        env.pop("XDG_CONFIG_HOME", None)
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return subprocess.run(
            ["luajit", str(DISPATCH_SCRIPT), desc, fallback_dsp, fallback_arg],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

    def hyprctl_calls(self) -> list[list[str]]:
        if not self.log_path.exists():
            return []
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def test_issue_404_unbind_before_custom_bind(self) -> None:
        marker = self.root / "after_unbind.txt"
        self.write_cfg(
            "source/keybinds.lua",
            'hl.bind("SUPER + Q", hl.dsp.exec_cmd("false"), { description = "Old Bind" })\n',
        )
        self.write_cfg(
            "edit_here/source/keybinds.lua",
            f'hl.unbind("SUPER + Q")\n'
            f'hl.bind("SUPER + Q", hl.dsp.exec_cmd("printf ok > \'{marker}\'"), '
            f'{{ description = "Custom After Unbind" }})\n',
        )
        res = self.run_dispatch("Custom After Unbind")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        self.assertEqual(wait_for_file(marker), "ok")

    def test_unbind_preserves_duplicate_description_sibling_and_normalizes_keys(self) -> None:
        marker_a = self.root / "dup_a.txt"
        marker_b = self.root / "dup_b.txt"
        marker_plus = self.root / "plus.txt"
        self.write_cfg(
            "source/keybinds.lua",
            f'hl.bind("SUPER + SHIFT + A", hl.dsp.exec_cmd("printf A > \'{marker_a}\'"), {{ description = "Dup" }})\n'
            f'hl.bind("SUPER + SHIFT + B", hl.dsp.exec_cmd("printf B > \'{marker_b}\'"), {{ description = "Dup" }})\n'
            f'hl.bind("SUPER + plus", hl.dsp.exec_cmd("printf plus > \'{marker_plus}\'"), {{ description = "Plus Bind" }})\n',
        )
        self.write_cfg(
            "edit_here/source/keybinds.lua",
            'hl.unbind("shift + super + b")\n',
        )
        res = self.run_dispatch("Dup")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(wait_for_file(marker_a), "A")
        self.assertFalse(marker_b.exists())

        res_plus = self.run_dispatch("Plus Bind")
        self.assertEqual(res_plus.returncode, 0, res_plus.stderr)
        self.assertEqual(wait_for_file(marker_plus), "plus")

    def test_bind_handle_unbind_and_remove(self) -> None:
        self.write_cfg(
            "source/keybinds.lua",
            'local h1 = hl.bind("SUPER + F1", hl.dsp.window.close(), { description = "Handle Unbind" })\n'
            'h1:unbind()\n'
            'local h2 = hl.bind("SUPER + F2", hl.dsp.window.pin(), { description = "Handle Remove" })\n'
            'h2:remove()\n',
        )
        for desc in ("Handle Unbind", "Handle Remove"):
            res = self.run_dispatch(desc)
            self.assertEqual(res.returncode, 1)
            self.assertIn("cannot resolve Lua keybinding", res.stderr)
        self.assertEqual(self.hyprctl_calls(), [])

    @unittest.skipUnless(
        REAL_SOURCE_KEYBINDS.exists() and REAL_EDIT_KEYBINDS.exists(),
        "Repo keybinds.lua fixtures not found",
    )
    def test_global_home_and_real_repo_source_keybinds(self) -> None:
        self.write_cfg(
            "edit_here/source/default_apps.lua",
            'terminal = "foot"\nbrowser = "firefox"\nfileManager = "luciole"\ntextEditor = "nvim"\n',
        )
        shutil.copy2(REAL_SOURCE_KEYBINDS, self.source_dir / "keybinds.lua")
        shutil.copy2(REAL_EDIT_KEYBINDS, self.edit_dir / "keybinds.lua")

        # Line 167 ("Dusky Papers") uses global HOME; "Close Window" is well past line 167.
        res = self.run_dispatch("Close Window", "HL.Dispatcher(window.close)", "42")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        # Top-level hl.config({ cursor = { zoom_disable_aa = true } }) must NOT fire during load.
        self.assertEqual(self.hyprctl_calls(), [["dispatch", "hl.dsp.window.close()"]])

    def test_shadowed_cond_bind_and_function_binds(self) -> None:
        marker_cond = self.root / "cond.txt"
        marker_exec = self.root / "exec_cmd.txt"
        marker_load_leak = self.root / "load_leak.txt"
        self.write_cfg(
            "source/keybinds.lua",
            f"""
hl.config({{ cursor = {{ zoom_disable_aa = true }} }})
hl.exec_cmd("printf leak > '{marker_load_leak}'")

local function is_target_app_active()
    local w = hl.get_active_window()
    return w ~= nil
end

local function cond_bind(key, default_dsp, flags)
    hl.bind(key, function()
        if is_target_app_active() then
            hl.dispatch(hl.dsp.pass({{ window = "activewindow" }}))
        elseif type(default_dsp) == "function" then
            default_dsp()
        else
            hl.dispatch(default_dsp)
        end
    end, flags)
end

cond_bind("ALT + 3", hl.dsp.exec_cmd("printf cond > '{marker_cond}'"), {{ description = "Cond Exec" }})

cond_bind("ALT + 6", function()
    hl.notification.create({{ text = "Passthrough Enabled", timeout = 3000 }})
    hl.dispatch(hl.dsp.submap("keybinds_disabled"))
end, {{ description = "Enable Game Mode" }})

hl.bind("SUPER + equal", function()
    local z = hl.get_config("cursor.zoom_factor")
    hl.config({{ cursor = {{ zoom_factor = z * 1.25 }} }})
end, {{ description = "Zoom In" }})

hl.bind("ALT + F7", function()
    hl.timer(function()
        hl.dispatch(hl.dsp.dpms({{ action = "disable" }}))
    end, {{ timeout = 50, type = "oneshot" }})
end, {{ description = "Screen Off DPMS" }})

hl.bind("SUPER + F9", function()
    hl.exec_cmd("printf direct > '{marker_exec}'")
end, {{ description = "Direct hl.exec_cmd" }})
""",
        )

        # 1) cond_bind -> exec_cmd, and no load-phase leaks
        res = self.run_dispatch("Cond Exec")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(wait_for_file(marker_cond), "cond")
        self.assertFalse(marker_load_leak.exists())
        self.assertEqual(self.hyprctl_calls(), [])

        # 2) Game Mode -> notification.create (eval) + submap (dispatch)
        res = self.run_dispatch("Enable Game Mode")
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self.hyprctl_calls()
        self.assertEqual(
            calls,
            [
                ["eval", 'hl.notification.create({ text = "Passthrough Enabled", timeout = 3000 })'],
                ["dispatch", 'hl.dsp.submap("keybinds_disabled")'],
            ],
        )

        # 3) Zoom In -> getoption + eval hl.config (never hyprctl keyword)
        self.log_path.unlink()
        res = self.run_dispatch(
            "Zoom In",
            extra_env={
                "STUB_GETOPTION_JSON": json.dumps(
                    {"cursor:zoom_factor": {"option": "cursor:zoom_factor", "float": 2.0, "set": True}}
                )
            },
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self.hyprctl_calls()
        self.assertEqual(
            calls,
            [
                ["-j", "getoption", "cursor:zoom_factor"],
                ["eval", "hl.config({ cursor = { zoom_factor = 2.5 } })"],
            ],
        )
        self.assertTrue(all(c[0] != "keyword" for c in calls))

        # 4) Timer -> bounded sleep then dispatch dpms
        self.log_path.unlink()
        t0 = time.monotonic()
        res = self.run_dispatch("Screen Off DPMS")
        elapsed = time.monotonic() - t0
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertEqual(
            self.hyprctl_calls(),
            [["dispatch", 'hl.dsp.dpms({ action = "disable" })']],
        )

        # 5) Direct hl.exec_cmd inside closure
        res = self.run_dispatch("Direct hl.exec_cmd")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(wait_for_file(marker_exec), "direct")

    def test_multiline_and_special_char_exec_cmd_and_table_serialization(self) -> None:
        marker = self.root / "multiline.txt"
        self.write_cfg(
            "source/keybinds.lua",
            f"""
hl.bind("SUPER + D", hl.dsp.exec_cmd([[
    VAL="hello 'single' \\"double\\" `printf tick`"
    if true; then
        printf '%s' "$VAL" > '{marker}'
    fi
    # trailing comment without newline]]), {{ description = "Smart Float" }})

hl.bind("SUPER + F10", hl.dsp.exec_cmd("   "), {{ description = "Blank Exec" }})

hl.bind("SUPER + F11", hl.dsp.custom.action({{
    "first",
    nested = {{ ["end"] = true, ["a-b"] = "line1\\nline2\\r\\t\\"q\\"\\\\" }},
}}), {{ description = "Complex Table" }})
""",
        )

        res = self.run_dispatch("Smart Float")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(wait_for_file(marker), 'hello \'single\' "double" tick')

        res_blank = self.run_dispatch("Blank Exec")
        self.assertEqual(res_blank.returncode, 1)

        res_tbl = self.run_dispatch("Complex Table")
        self.assertEqual(res_tbl.returncode, 0, res_tbl.stderr)
        calls = self.hyprctl_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "dispatch")
        payload = calls[0][1]
        self.assertNotIn("\n", payload)
        self.assertNotIn("\r", payload)
        self.assertEqual(
            payload,
            'hl.dsp.custom.action({ "first", nested = { ["a-b"] = "line1\\nline2\\r\\t\\"q\\"\\\\", ["end"] = true } })',
        )

    def test_module_load_diagnostics_and_unknown_hl_proxy(self) -> None:
        # (a) Missing optional edit_here/source/keybinds.lua stays silent
        self.write_cfg(
            "source/keybinds.lua",
            'hl.future_api.register({ mode = "beta" })\n'
            'hl.bind("SUPER + C", hl.dsp.window.close(), { description = "Close" })\n',
        )
        res = self.run_dispatch("Close")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        self.assertEqual(self.hyprctl_calls(), [["dispatch", "hl.dsp.window.close()"]])

        # (b) Syntax error in edit_here/source/keybinds.lua logs loudly to stderr
        self.write_cfg("edit_here/source/keybinds.lua", "hl.bind( broken syntax\n")
        res_syn = self.run_dispatch("Close")
        self.assertEqual(res_syn.returncode, 0)
        self.assertIn("failed to load 'edit_here.source.keybinds'", res_syn.stderr)

        # (c) Missing inner require inside edit_here/source/keybinds.lua is NOT swallowed
        self.write_cfg("edit_here/source/keybinds.lua", 'require("no_such_inner_helper")\n')
        res_inner = self.run_dispatch("Close")
        self.assertEqual(res_inner.returncode, 0)
        self.assertIn("no_such_inner_helper", res_inner.stderr)

    def test_xdg_config_home_absolute_and_relative(self) -> None:
        marker_xdg = self.root / "xdg.txt"
        marker_home = self.root / "home.txt"
        custom_xdg = self.root / "custom_xdg"

        self.write_cfg(
            "source/keybinds.lua",
            f'hl.bind("SUPER + X", hl.dsp.exec_cmd("printf home > \'{marker_home}\'"), {{ description = "Where" }})\n',
        )
        self.write_cfg(
            "source/keybinds.lua",
            f'hl.bind("SUPER + X", hl.dsp.exec_cmd("printf xdg > \'{marker_xdg}\'"), {{ description = "Where" }})\n',
            base=custom_xdg / "hypr",
        )

        # Absolute XDG_CONFIG_HOME is honored
        res_abs = self.run_dispatch("Where", extra_env={"XDG_CONFIG_HOME": str(custom_xdg)})
        self.assertEqual(res_abs.returncode, 0, res_abs.stderr)
        self.assertEqual(wait_for_file(marker_xdg), "xdg")
        self.assertFalse(marker_home.exists())

        # Relative XDG_CONFIG_HOME falls back to $HOME/.config
        res_rel = self.run_dispatch("Where", extra_env={"XDG_CONFIG_HOME": "relative/config"})
        self.assertEqual(res_rel.returncode, 0, res_rel.stderr)
        self.assertEqual(wait_for_file(marker_home), "home")

    def test_opaque_hl_dispatcher_guard_native_fallback_and_stdout_error(self) -> None:
        self.write_cfg("source/keybinds.lua", "-- empty\n")

        # Opaque HL.Dispatcher(...) must fail clearly without invoking hyprctl
        res_opaque = self.run_dispatch("Missing Desc", "HL.Dispatcher(exec_cmd)", "185")
        self.assertEqual(res_opaque.returncode, 1)
        self.assertIn("cannot resolve Lua keybinding 'Missing Desc'", res_opaque.stderr)
        self.assertEqual(self.hyprctl_calls(), [])

        # Native Hyprland dispatcher fallback succeeds cleanly
        res_native = self.run_dispatch("Unlisted", "workspace", "2")
        self.assertEqual(res_native.returncode, 0, res_native.stderr)
        self.assertEqual(self.hyprctl_calls(), [["dispatch", "workspace", "2"]])

        # hyprctl exiting 0 with "error: ..." on stdout is caught and forwarded to stderr
        res_err = self.run_dispatch(
            "Unlisted",
            "workspace",
            "2",
            extra_env={
                "STUB_HYPRCTL_RC": "0",
                "STUB_HYPRCTL_STDOUT_ERROR": "error: 3 invalid argument",
            },
        )
        self.assertEqual(res_err.returncode, 1)
        self.assertIn("error: 3 invalid argument", res_err.stderr)


if __name__ == "__main__":
    unittest.main()
