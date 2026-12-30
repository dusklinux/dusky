"""Tests for waybar/mako.sh, waybar/mako_common.sh, and rofi/rofi_mako.sh."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

WAYBAR_DIR = Path(__file__).resolve().parents[1]
USER_SCRIPTS_DIR = WAYBAR_DIR.parent
MAKO_SCRIPT = WAYBAR_DIR / "mako.sh"
COMMON_SCRIPT = WAYBAR_DIR / "mako_common.sh"
ROFI_SCRIPT = USER_SCRIPTS_DIR / "rofi/rofi_mako.sh"
DEFAULT_IGNORED_TOML = USER_SCRIPTS_DIR / "dusky/dusky_tray/ignored_apps.toml"


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


class MakoNotificationTests(unittest.TestCase):
    def build_env(
        self,
        root: Path,
        *,
        active=None,
        history=None,
        mode: str = "default",
        ignored_toml: str | None = None,
        local_share_toml: str | None = None,
        blacklist: str | None = None,
        times_raw: str | None = None,
        rofi_exit: int = 1,
        rofi_stdout: str = "",
        wrap_python: bool = False,
    ) -> dict[str, str]:
        bin_dir = root / "bin"
        runtime_dir = root / "runtime"
        config_dir = root / "config"
        home_dir = root / "home"
        for d in (bin_dir, runtime_dir, config_dir, home_dir):
            d.mkdir(exist_ok=True)

        if ignored_toml is not None:
            p = config_dir / "dusky/tray/ignored_apps.toml"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(ignored_toml, encoding="utf-8")
        if local_share_toml is not None:
            p = home_dir / ".local/share/dusky/dusky_tray/ignored_apps.toml"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(local_share_toml, encoding="utf-8")
        if blacklist is not None:
            (runtime_dir / "mako_rofi_blacklist").write_text(blacklist, encoding="utf-8")
        if times_raw is not None:
            (runtime_dir / "dusky_notif_times.json").write_text(times_raw, encoding="utf-8")

        active_file = root / "active.json"
        history_file = root / "history.json"
        mode_file = root / "mode.txt"
        active_file.write_text(
            active if isinstance(active, str) else json.dumps([] if active is None else active),
            encoding="utf-8",
        )
        history_file.write_text(
            history if isinstance(history, str) else json.dumps([] if history is None else history),
            encoding="utf-8",
        )
        mode_file.write_text(mode + "\n", encoding="utf-8")

        _write_exec(
            bin_dir / "makoctl",
            "#!/bin/sh\n"
            'case "$1" in\n'
            f'  list) cat "{active_file}" ;;\n'
            f'  history) cat "{history_file}" ;;\n'
            f'  mode) if [ "$#" -eq 1 ]; then cat "{mode_file}"; else printf "%s\\n" "$*" >> "{root / "makoctl_calls.txt"}"; fi ;;\n'
            f'  *) printf "%s\\n" "$*" >> "{root / "makoctl_calls.txt"}" ;;\n'
            "esac\n",
        )
        _write_exec(
            bin_dir / "systemctl",
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{root / "systemctl_calls.txt"}"\n'
            'case "$*" in\n'
            '  *is-enabled*dusky_notif_time.service*) '
            f'[ -f "{runtime_dir / "dusky_notif_times.json"}" ] ;;\n'
            "  *is-active*mako.service*|*restart*mako.service*) exit 0 ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
        )
        _write_exec(
            bin_dir / "rofi",
            f'#!/bin/sh\ncat > "{root / "rofi_input.bin"}"\n'
            f'printf "%s" "{rofi_stdout}"\nexit {rofi_exit}\n',
        )
        _write_exec(
            bin_dir / "notify-send",
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{root / "notify_calls.txt"}"\n',
        )
        _write_exec(
            bin_dir / "pkill",
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{root / "pkill_calls.txt"}"\nexit 0\n',
        )
        _write_exec(
            bin_dir / "gtk-launch",
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{root / "launch_calls.txt"}"\nexit 0\n',
        )
        if wrap_python:
            _write_exec(
                bin_dir / "python3",
                f'#!/bin/sh\nprintf "call\\n" >> "{root / "python_calls.txt"}"\n'
                f'exec "{sys.executable}" "$@"\n',
            )

        return os.environ | {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(config_dir),
            "XDG_RUNTIME_DIR": str(runtime_dir),
        }

    def run_waybar(self, env: dict[str, str], *args: str, script: Path = MAKO_SCRIPT, cwd: Path | None = None) -> dict:
        res = subprocess.run(
            ["bash", str(script), *args],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        return json.loads(res.stdout)

    def run_rofi(self, env: dict[str, str], script: Path = ROFI_SCRIPT, cwd: Path | None = None) -> list[str]:
        subprocess.run(
            ["bash", str(script)],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        rofi_in = Path(env["XDG_RUNTIME_DIR"]).parent / "rofi_input.bin"
        if not rofi_in.exists():
            return []
        return [r for r in rofi_in.read_text(encoding="utf-8").split("\x1e") if r]

    def test_parity_filtering_dedup_layouts_and_same_title(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            active = [
                {"id": 10, "app_name": "Signal", "summary": "New message", "body": "Hello"},
                {"id": 11, "app_name": "notify-send", "summary": "󰎟 Notifications", "body": "No notifications in buffer."},
            ]
            history = [
                {"id": 10, "app_name": "Signal", "summary": "New message", "body": "Hello"},
                {"id": 12, "app_name": "Mail", "summary": "Dismissed", "body": "Blacklisted"},
                {"id": 13, "app_name": "Mail", "summary": "", "body": "Empty summary"},
                {"id": 14, "app_name": "matugen-theme", "summary": "Theme Updated", "body": "Ignored"},
                {"id": 15, "app_name": "dusky-glance-custom", "summary": "Glance", "body": "Wildcard"},
                {"id": 16, "app_name": "Signal", "summary": "󰎟 Notifications", "body": "No notifications in buffer."},
                {"id": 17, "app_name": "notify-send", "summary": "󰎟 Notifications", "body": "Real inbox notice"},
            ]
            env = self.build_env(
                root,
                active=active,
                history=history,
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
                blacklist="12\n",
            )
            self.assertEqual(
                self.run_waybar(env, "--horizontal"),
                {"text": "󰂚 3", "tooltip": "3 pending notifications", "class": "pending"},
            )
            self.assertEqual(
                self.run_waybar(env, "--vertical"),
                {"text": " 3 \n 󰂚 ", "tooltip": "3 pending notifications", "class": "pending"},
            )
            rows = self.run_rofi(env)
            self.assertEqual(len(rows), 3)
            self.assertIn("[Signal]", "\n".join(rows))
            self.assertIn("Real inbox notice", "\n".join(rows))

            dnd_env = self.build_env(
                root, active=active, history=history, mode="default\ndo-not-disturb",
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"), blacklist="12\n",
            )
            self.assertEqual(
                self.run_waybar(dnd_env),
                {"text": "󰂛 3", "tooltip": "Do Not Disturb (3 pending)", "class": "dnd-pending"},
            )

    def test_empty_buffer_notice_parity_and_malformed_inputs(self):
        cases = (
            ("empty-list", "[ignored]\napps = []\n", "pending"),
            ("invalid-toml", "[ignored\napps = [", "pending"),
            ("non-list", '[ignored]\napps = "matugen-theme"\n', "pending"),
            ("mixed-types", '[ignored]\napps = [123, "matugen-theme"]\n', "empty"),
        )
        for label, toml_text, want_class in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                history = [
                    {"id": 1, "app_name": "notify-send", "summary": "󰎟 Notifications", "body": "No notifications in buffer."},
                    {"id": 2, "app_name": "matugen-theme", "summary": "Theme Updated"},
                ]
                env = self.build_env(root, history=history, ignored_toml=toml_text)
                self.assertEqual(self.run_waybar(env)["class"], want_class)
                rows = self.run_rofi(env)
                self.assertEqual(len(rows), 0 if want_class == "empty" else 1)
                if want_class == "empty":
                    self.assertIn("-a notify-send", (root / "notify_calls.txt").read_text(encoding="utf-8"))

        for bad_json in ("{broken", "123", "null"):
            with self.subTest(bad_json=bad_json), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                env = self.build_env(root, active=bad_json, history=bad_json, times_raw=bad_json)
                self.assertEqual(self.run_waybar(env)["class"], "empty")
                self.assertEqual(self.run_rofi(env), [])

    def test_candidate_precedence_repo_fallback_unreadable_and_xdg_rules(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            # Isolated copy proving repo-relative fallback beats host /usr/share without test hooks
            repo = root / "isolated_user_scripts"
            (repo / "waybar").mkdir(parents=True)
            (repo / "rofi").mkdir(parents=True)
            (repo / "dusky/dusky_tray").mkdir(parents=True)
            shutil.copy2(MAKO_SCRIPT, repo / "waybar/mako.sh")
            shutil.copy2(COMMON_SCRIPT, repo / "waybar/mako_common.sh")
            shutil.copy2(ROFI_SCRIPT, repo / "rofi/rofi_mako.sh")
            (repo / "dusky/dusky_tray/ignored_apps.toml").write_text(
                '[ignored]\napps = ["repo-unique-app"]\n', encoding="utf-8"
            )
            history = [{"id": 1, "app_name": "repo-unique-app", "summary": "From repo"}]
            env = self.build_env(root, history=history, ignored_toml=None)
            self.assertEqual(self.run_waybar(env, script=repo / "waybar/mako.sh")["class"], "empty")
            self.assertEqual(self.run_rofi(env, script=repo / "rofi/rofi_mako.sh"), [])

            # Relative/unset XDG_CONFIG_HOME falls back to $HOME/.config
            home_cfg = root / "home/.config/dusky/tray/ignored_apps.toml"
            home_cfg.parent.mkdir(parents=True, exist_ok=True)
            home_cfg.write_text('[ignored]\napps = ["home-cfg-app"]\n', encoding="utf-8")
            rel_cfg = root / "rel_cfg/dusky/tray/ignored_apps.toml"
            rel_cfg.parent.mkdir(parents=True, exist_ok=True)
            rel_cfg.write_text('[ignored]\napps = ["ignored-elsewhere"]\n', encoding="utf-8")
            env_rel = self.build_env(
                root,
                history=[{"id": 1, "app_name": "home-cfg-app", "summary": "Home"}],
                ignored_toml=None,
            )
            env_rel["XDG_CONFIG_HOME"] = "rel_cfg"
            self.assertEqual(self.run_waybar(env_rel, cwd=root)["class"], "empty")

            # Unreadable higher-priority candidate falls through to local/share
            if os.geteuid() != 0:
                unreadable = root / "config/dusky/tray/ignored_apps.toml"
                unreadable.parent.mkdir(parents=True, exist_ok=True)
                unreadable.write_text('[ignored]\napps = []\n', encoding="utf-8")
                unreadable.chmod(0o000)
                try:
                    env_u = self.build_env(
                        root,
                        history=[{"id": 1, "app_name": "local-app", "summary": "Local"}],
                        local_share_toml='[ignored]\napps = ["local-app"]\n',
                    )
                    self.assertEqual(self.run_waybar(env_u)["class"], "empty")
                finally:
                    unreadable.chmod(0o644)

    def test_runtime_cache_hit_invalidation_and_malformed_caching(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            history = [
                {"id": 1, "app_name": "alpha-app", "summary": "Alpha"},
                {"id": 2, "app_name": "bravo-app", "summary": "Bravo"},
            ]
            env = self.build_env(
                root, history=history, ignored_toml='[ignored]\napps = ["alpha-app"]\n', wrap_python=True
            )
            self.assertEqual(self.run_waybar(env)["text"], "󰂚 1")
            self.assertEqual(self.run_waybar(env)["text"], "󰂚 1")
            py_log = root / "python_calls.txt"
            self.assertEqual(len(py_log.read_text(encoding="utf-8").splitlines()), 1)

            # Same-byte-length edit invalidates nanosecond stat cache
            time.sleep(0.01)
            toml_path = root / "config/dusky/tray/ignored_apps.toml"
            toml_path.write_text('[ignored]\napps = ["bravo-app"]\n', encoding="utf-8")
            self.assertEqual(self.run_waybar(env)["text"], "󰂚 1")
            self.assertEqual(len(py_log.read_text(encoding="utf-8").splitlines()), 2)

            # Malformed TOML caches [] so subsequent polls do not spin Python
            time.sleep(0.01)
            toml_path.write_text("[broken", encoding="utf-8")
            self.assertEqual(self.run_waybar(env)["text"], "󰂚 2")
            self.assertEqual(self.run_waybar(env)["text"], "󰂚 2")
            self.assertEqual(len(py_log.read_text(encoding="utf-8").splitlines()), 3)

    def test_rofi_actions_sanitization_times_and_waybar_signals(self):
        # 1. Active item with empty app_name + Pango/control chars + times
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            active = [
                {
                    "id": 7,
                    "app_name": "",
                    "desktop_entry": "",
                    "summary": "Alert & <tag>\x1f\nline",
                    "body": "Body\r\n<b>clean</b>\x1e",
                },
                {"id": 6, "app_name": "Signal", "summary": "Older", "body": "Row 2"},
            ]
            env = self.build_env(
                root,
                active=active,
                times_raw='{"7": "2m & now"}',
                rofi_exit=0,
                rofi_stdout="0\n",
            )
            rows = self.run_rofi(env)
            self.assertEqual(len(rows), 2)
            self.assertIn("Alert &amp;   line", rows[0])
            self.assertIn("• 2m &amp; now", rows[0])
            self.assertIn("Body clean", rows[0])
            calls = (root / "makoctl_calls.txt").read_text(encoding="utf-8").splitlines()
            self.assertIn("invoke -n 7 default", calls)
            self.assertIn("dismiss --no-history -n 7", calls)
            self.assertEqual((root / "runtime/mako_rofi_blacklist").read_text(encoding="utf-8").splitlines(), ["7"])
            self.assertIn("-RTMIN+8 -x waybar", (root / "pkill_calls.txt").read_text(encoding="utf-8"))

        # 2. History item with empty desktop_entry falls back to app_name without dismiss
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            history = [{"id": 9, "app_name": "Signal", "desktop_entry": "", "summary": "Missed"}]
            env = self.build_env(root, history=history, rofi_exit=0, rofi_stdout="0\n")
            self.run_rofi(env)
            launch_log = root / "launch_calls.txt"
            for _ in range(50):
                if launch_log.exists() and launch_log.read_text(encoding="utf-8").strip():
                    break
                time.sleep(0.02)
            self.assertEqual(launch_log.read_text(encoding="utf-8").strip(), "Signal")
            self.assertFalse((root / "makoctl_calls.txt").exists())
            self.assertIn("-RTMIN+8 -x waybar", (root / "pkill_calls.txt").read_text(encoding="utf-8"))

        # 3. Alt+y delegates to mako.sh --clear; Alt+t toggles DND and signals Waybar
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            history = [{"id": 1, "app_name": "Signal", "summary": "Hi"}]
            env_clear = self.build_env(root, history=history, blacklist="99\n", rofi_exit=11)
            self.run_rofi(env_clear)
            self.assertFalse((root / "runtime/mako_rofi_blacklist").exists())
            self.assertIn("restart mako.service", (root / "systemctl_calls.txt").read_text(encoding="utf-8"))
            self.assertIn("-RTMIN+8 -x waybar", (root / "pkill_calls.txt").read_text(encoding="utf-8"))

            (root / "pkill_calls.txt").unlink()
            env_dnd = self.build_env(root, history=history, mode="do-not-disturb", rofi_exit=12)
            self.run_rofi(env_dnd)
            self.assertIn("mode -r do-not-disturb", (root / "makoctl_calls.txt").read_text(encoding="utf-8"))
            self.assertIn("Do Not Disturb Disabled", (root / "notify_calls.txt").read_text(encoding="utf-8"))
            self.assertIn("-RTMIN+8 -x waybar", (root / "pkill_calls.txt").read_text(encoding="utf-8"))
